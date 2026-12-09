"""Fixes for the customer complaints of Dec 2026 (v1.5.0).

1. a part read fine, then the same part at the same place stopped reading;
2. the latest result images did not get overwritten after an inspection;
3. startup took long with a blank console.
"""
from __future__ import annotations

import os
import threading
import time
from io import BytesIO
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from main import app
from src.core import config
from src.inspection import capture_quality, matrix_reader, pipeline
from src.inspection.matrix_reader import DecodeError, decode_array
from src.server import routes
from tests.conftest import DATA

EXPECTED = "005715051079230AP666711026002315"
CODE_ROI = (500, 80, 300, 300)                       # where the mark sits in Snapshot000000.jpg


def _frame(name: str = "2D-Code/Snapshot000000.jpg") -> np.ndarray:
    frame = cv2.imread(str(DATA / name), cv2.IMREAD_COLOR)
    assert frame is not None
    return frame


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def result_dir(tmp_path):
    """Point the result-image folder at a temp dir for one test."""
    settings = routes.State.settings
    previous = settings.get_result_images_directory()
    settings.set_result_images_directory(str(tmp_path))
    yield tmp_path
    settings.set_result_images_directory(str(previous) if previous != routes.config.RESULT_IMAGES_DIR else None)


# --------------------------------------------------------------------- 1. reading
def test_decode_reports_where_the_mark_is():
    result = decode_array(_frame(), CODE_ROI)
    assert result.text == EXPECTED
    assert result.box is not None and len(result.box) == 4
    x, y, w, h = result.box
    assert 0 < w <= 1280 and 0 < h <= 720 and 0 <= x <= 1280 and 0 <= y <= 720


def test_remembered_position_is_used_first_and_is_fast():
    start = time.perf_counter()
    result = decode_array(_frame(), None, hints=[CODE_ROI])
    elapsed = time.perf_counter() - start
    assert result.text == EXPECTED
    assert elapsed < 1.0, f"hinted read took {elapsed:.2f}s"


def test_remembered_position_scales_to_another_frame_size():
    box = (500, 80, 300, 300)
    # shape is numpy order (height, width): the same frame at 640x360
    assert matrix_reader.scale_box(box, (1280, 720), (360, 640)) == (250, 40, 150, 150)


def test_a_hint_is_scaled_to_the_current_frame_size():
    """A camera that reconnects at another resolution must still find the mark (review blocker)."""
    small = cv2.resize(_frame(), (640, 360))                     # the camera came back at half size
    hint = {"box": CODE_ROI, "frame": [1280, 720]}               # remembered on the big frame
    result = decode_array(small, None, hints=[hint], max_seconds=3.0)
    assert result.text == EXPECTED


def test_a_hint_that_cannot_overlap_the_frame_does_not_crash_the_check():
    """Off-frame crops used to raise cv2.error, which turned every CHECK into a 500 for good."""
    small = cv2.resize(_frame(), (640, 360))
    hint = {"box": (1000, 600, 78, 68), "frame": [1280, 720]}    # entirely off a 640x360 frame
    try:
        result = decode_array(small, None, hints=[hint], max_seconds=1.5)
    except DecodeError:
        pass                                                     # missing it is acceptable
    else:
        assert result.text == EXPECTED


def test_a_configured_roi_is_a_hard_limit():
    """A second code in view must not become the part identity (review blocker)."""
    frame = _frame()
    empty_roi = (0, 500, 300, 200)                       # does not contain the mark
    with pytest.raises(DecodeError):
        decode_array(frame, empty_roi, max_seconds=1.5)


def test_a_late_ladder_variant_is_reachable_within_a_short_budget():
    """The fix is about the budget reaching the transform that works, so prove it does."""
    frame = _frame("2D-Code/Snapshot000005.jpg")         # needs unsharp@2, late in the ladder
    start = time.perf_counter()
    result = decode_array(frame, None, max_seconds=2.0)
    assert result.text == EXPECTED
    assert time.perf_counter() - start < 2.5


def test_padding_a_remembered_box_stays_inside_the_frame():
    x, y, w, h = matrix_reader.pad_box((0, 0, 100, 100), (720, 1280))
    assert (x, y) == (0, 0) and x + w <= 1280 and y + h <= 720


def test_unknown_transform_is_rejected():
    with pytest.raises(ValueError):
        matrix_reader._transform(np.zeros((32, 32), np.uint8), "does-not-exist", 1.0)


def test_a_burst_reads_the_part_when_the_first_capture_is_blurred():
    """Complaint 1: the same part read sometimes and not others. A soft capture must not end the check."""
    sharp = _frame()
    blurred = cv2.GaussianBlur(sharp, (0, 0), 7)
    frames = iter([blurred, sharp])
    outcome = pipeline.read_code_retry(lambda: next(frames, None), None, budget=3.0, captures=2)
    assert outcome.passed, outcome.message
    assert outcome.text == EXPECTED
    assert outcome.attempts == 2, "the second capture must have been used"


def test_reading_gives_up_inside_its_budget():
    noise = np.random.default_rng(0).integers(0, 255, (480, 640, 3), dtype=np.uint8)
    start = time.perf_counter()
    with pytest.raises(DecodeError):
        decode_array(noise, None, max_seconds=0.4)
    assert time.perf_counter() - start < 1.5


def test_failed_read_says_why():
    noise = np.random.default_rng(1).integers(0, 255, (480, 640, 3), dtype=np.uint8)
    outcome = pipeline.read_code([noise], None, max_seconds=0.4)
    assert not outcome.passed
    assert "not readable" in outcome.message
    assert outcome.quality.get("verdict") in {"GOOD", "BLURRY", "DARK", "GLARE"}


# --------------------------------------------------------------------- capture quality
def test_sharp_frame_is_good():
    frame = _frame()
    quality = capture_quality.assess(frame, CODE_ROI)
    assert quality.verdict == capture_quality.GOOD, quality.as_dict()
    assert quality.score > 0


def test_soft_frame_is_reported_as_out_of_focus():
    frame = _frame()
    baseline = capture_quality.assess(frame, CODE_ROI).score
    soft = cv2.GaussianBlur(frame, (0, 0), 6)
    quality = capture_quality.assess(soft, CODE_ROI, baseline=baseline)
    assert quality.verdict == capture_quality.BLURRY
    assert "focus" in quality.message


def test_dark_frame_is_reported_as_too_dark():
    dark = np.clip(_frame().astype(np.float32) * 0.2, 0, 255).astype(np.uint8)
    quality = capture_quality.assess(dark, CODE_ROI)
    assert quality.verdict == capture_quality.DARK
    assert "dark" in quality.message


def test_blown_out_frame_is_reported_as_glare():
    blown = _frame().copy()
    blown[:, :] = 252
    quality = capture_quality.assess(blown, CODE_ROI)
    assert quality.verdict == capture_quality.GLARE
    assert "glare" in quality.message


def test_black_warm_up_frames_are_not_a_usable_capture():
    """`ready` must not mean "a black frame arrived" (review blocker)."""
    from src.cameras.webcam import WebcamCamera
    camera = WebcamCamera(0)
    camera._frame = np.zeros((360, 640, 3), np.uint8)     # what a warming borescope sends
    camera._frame_time = time.monotonic()
    camera._opened_at = time.monotonic()
    assert camera.has_real_frame() is False

    camera._frame = _frame()                              # the real scene
    camera._frame_time = time.monotonic()
    assert camera.has_real_frame() is True


def test_a_dark_scene_is_accepted_after_the_warm_up_window():
    """An unlit view must not keep the line waiting forever."""
    from src.cameras.webcam import WebcamCamera
    camera = WebcamCamera(0)
    camera._frame = np.full((360, 640, 3), 2, np.uint8)
    camera._frame_time = time.monotonic()
    camera._opened_at = time.monotonic() - (config.CAMERA_WARMUP_S + 1)
    assert camera.has_real_frame() is True


def test_hercules_needs_a_real_frame_from_every_camera(monkeypatch):
    """`isready` must not say yes while a borescope is only sending black warm-up frames."""
    black = np.zeros((360, 640, 3), np.uint8)
    monkeypatch.setattr(routes.State.cameras, "frame", lambda role: black)
    assert routes.hercules_ready() is False
    monkeypatch.setattr(routes.State.cameras, "frame", lambda role: _frame())
    assert routes.hercules_ready() is (routes.State.classifier is not None)


def test_hercules_ready_accepts_a_dark_scene_after_the_warm_up_window(monkeypatch):
    """An unlit bore must not hold the Hercules link at `readyno` for ever (third-review blocker)."""
    dark = np.full((360, 640, 3), 2, np.uint8)
    monkeypatch.setattr(routes.State.cameras, "frame", lambda role: dark)
    monkeypatch.setattr(routes.State.cameras, "opened_for", lambda role: config.CAMERA_WARMUP_S + 1)
    assert routes.hercules_ready() is (routes.State.classifier is not None)
    monkeypatch.setattr(routes.State.cameras, "opened_for", lambda role: 0.0)   # still warming up
    assert routes.hercules_ready() is False


def test_ready_s_is_null_while_not_ready():
    routes.begin_startup()
    routes.set_startup("loading thread model", "")
    assert routes.startup_status()["ready_s"] is None
    routes.set_startup("ready", "ok", ready=True)
    assert routes.startup_status()["ready_s"] is not None
    routes.set_startup("opening cameras", "")          # a later stage that is not ready again
    assert routes.startup_status()["ready_s"] is None


def test_hercules_thread_in_bypass_without_a_scan_writes_the_code_image(monkeypatch, result_dir):
    """Hercules case 2 (typed job number, no scanjobno): code_result.jpg must still update."""
    monkeypatch.setattr(routes, "_bypass", lambda: True)
    monkeypatch.setattr(routes.State.cameras, "averaged_frame", lambda role, count=3: _frame())
    monkeypatch.setattr(routes.State.cameras, "frame",
                        lambda role: _frame() if role == "code" else None)
    monkeypatch.setattr(routes, "_clear_recheck", lambda reason: None)
    monkeypatch.setattr(routes, "_write_report", lambda *a, **k: None)
    previous_scan = routes.State.last_scan
    routes.State.last_scan = None
    routes.State.job_number = "JB-777"
    try:
        _, payload = routes.hercules_thread()
    finally:
        routes.State.job_number = ""
        routes.State.last_scan = previous_scan
    assert payload["decoded_number"] == "JB-777"
    assert payload["result_images"]["code"]["ok"] is True, payload["result_images"]
    assert (result_dir / "code_result.jpg").exists()


def test_a_black_warm_up_frame_cannot_become_a_thread_verdict(monkeypatch, client):
    """Startup no longer blocks the port, so the inspection path must refuse a warm-up frame itself.

    A black frame through the shipped model returns NOT_VISIBLE, i.e. threadnok and a NO-GO report -
    exactly the false NOK this is meant to prevent.
    """
    black = np.zeros((720, 1280, 3), np.uint8)
    monkeypatch.setattr(routes.State.cameras, "frame", lambda role: _frame())
    monkeypatch.setattr(routes.State.cameras, "averaged_frame", lambda role, count=3: black)
    response = client.post("/api/inspect", json={})
    assert response.status_code == 503
    assert "warming up" in response.json()["detail"]


def test_a_black_warm_up_frame_is_refused_on_a_recheck(monkeypatch, client):
    import types
    black = np.zeros((720, 1280, 3), np.uint8)
    monkeypatch.setattr(routes.State.cameras, "averaged_frame", lambda role, count=3: black)
    monkeypatch.setattr(routes, "_pending_recheck", lambda: types.SimpleNamespace())
    response = client.post("/api/inspect/recheck", json={})
    assert response.status_code == 503
    assert "warming up" in response.json()["detail"]


def test_hercules_refuses_a_black_warm_up_frame(monkeypatch):
    black = np.zeros((720, 1280, 3), np.uint8)
    monkeypatch.setattr(routes.State.cameras, "averaged_frame", lambda role, count=3: black)
    monkeypatch.setattr(routes.State.cameras, "frame", lambda role: black)
    monkeypatch.setattr(routes.State.cameras, "opened_for", lambda role: 0.0)
    previous_scan = routes.State.last_scan
    routes.State.last_scan = None
    try:
        with pytest.raises(RuntimeError, match="warming up"):
            routes.hercules_thread()
    finally:
        routes.State.last_scan = previous_scan


def test_scanjobno_refuses_a_black_warm_up_frame(monkeypatch):
    """The fourth live path: a black code camera must make scanjobno error, not report noread."""
    black = np.zeros((720, 1280, 3), np.uint8)
    monkeypatch.setattr(routes, "_bypass", lambda: False)
    monkeypatch.setattr(routes.State.cameras, "frame", lambda role: black)
    monkeypatch.setattr(routes.State.cameras, "opened_for", lambda role: 0.0)
    with pytest.raises(RuntimeError, match="warming up"):
        routes.hercules_scan()


def test_best_frame_of_a_burst_is_the_sharp_one():
    sharp = _frame()
    dark = np.clip(sharp.astype(np.float32) * 0.15, 0, 255).astype(np.uint8)
    soft = cv2.GaussianBlur(sharp, (0, 0), 6)
    frame, quality = capture_quality.best([soft, dark, sharp], CODE_ROI)
    assert quality.verdict == capture_quality.GOOD
    assert frame is sharp


# --------------------------------------------------------------------- 2. result images
def _hold(path: Path, share_read_only: bool = False):
    """A handle like a viewer's: Python's ``open`` shares read+write, a stricter viewer does not."""
    if not share_read_only:
        return open(path, "rb")
    import ctypes
    from ctypes import wintypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    handle = kernel32.CreateFileW(str(path), 0x80000000, 0x00000001,   # GENERIC_READ, FILE_SHARE_READ
                                  None, 3, 0, None)                    # OPEN_EXISTING
    if handle == wintypes.HANDLE(-1).value:
        raise OSError(ctypes.get_last_error(), "CreateFileW failed")
    return kernel32, handle


def _release(held) -> None:
    if isinstance(held, tuple):
        kernel32, handle = held
        kernel32.CloseHandle(handle)
    else:
        held.close()


def test_result_image_is_overwritten_while_a_viewer_holds_it_open(tmp_path):
    """Complaint 2: the image stayed old. os.replace() fails against an open file on Windows."""
    path = tmp_path / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path)                          # like Photos / the Explorer preview pane
    try:
        method, written = routes._write_image(path, b"new picture")
    finally:
        _release(held)
    assert method == "in-place", "the atomic replace cannot work while the file is held open"
    assert written == path and path.read_bytes() == b"new picture"


def test_result_image_falls_back_to_a_copy_when_the_viewer_denies_writing(result_dir):
    """A viewer that opens with read-sharing only blocks both in-place and replace: ship a copy."""
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        status = routes._save_result_image("code", _frame())
        original = path.read_bytes()
    finally:
        _release(held)
    assert status["ok"] is True, status
    assert status["method"] == "alternate"
    alternate = Path(status["path"])
    assert alternate.exists() and alternate != path
    assert alternate.read_bytes()[:2] == b"\xff\xd8"
    assert original == b"old picture", "the locked file must not be left half written"
    assert status["error"] and "locked" in status["error"].lower()


def test_result_image_overwrites_a_read_only_file(tmp_path):
    path = tmp_path / "thread_result.jpg"
    path.write_bytes(b"old")
    os.chmod(path, 0o444)
    try:
        routes._write_image(path, b"new")
        assert path.read_bytes() == b"new"
    finally:
        os.chmod(path, 0o666)


def test_result_image_reports_success_and_timestamp(result_dir):
    status = routes._save_result_image("code", _frame())
    assert status["ok"] is True
    assert Path(status["path"]).exists() and status["saved_at"]
    assert (result_dir / "code_result.jpg").read_bytes()[:2] == b"\xff\xd8"   # JPEG


def test_result_image_failure_is_reported_not_swallowed(result_dir):
    status = routes._save_result_image("thread", np.empty((0, 0, 3), np.uint8))
    assert status["ok"] is False and status["error"]


def test_every_offline_inspection_rewrites_both_result_images(client, result_dir):
    payload = {
        "code_image": ("code.jpg", BytesIO((DATA / "2D-Code/Snapshot000000.jpg").read_bytes()), "image/jpeg"),
        "thread_image": ("thread.jpg", BytesIO((DATA / "Thread/Snapshot000000.jpg").read_bytes()), "image/jpeg"),
    }
    first = client.post("/api/inspect/offline", files=payload, data={"operator": "t"}).json()
    assert first["result_images"]["code"]["ok"] is True
    assert first["result_images"]["thread"]["ok"] is True
    code_file = result_dir / "code_result.jpg"
    first_bytes, first_stamp = code_file.read_bytes(), first["result_images"]["code"]["saved_at"]

    # a different part: the file must actually change, not just get its timestamp touched
    other = DATA / "2D-Code/Snapshot000004.jpg"
    if other.exists():
        payload["code_image"] = ("code2.jpg", BytesIO(other.read_bytes()), "image/jpeg")
    second = client.post("/api/inspect/offline", files=payload, data={"operator": "t"}).json()
    assert second["result_images"]["code"]["ok"] is True
    assert code_file.read_bytes() != first_bytes, "the result image still holds the previous part"
    assert second["result_images"]["code"]["saved_at"] >= first_stamp


def test_bypassed_check_still_saves_the_code_camera_image():
    """With the 2D reader bypassed the code image used to be skipped entirely - so it stayed old."""
    step = pipeline.manual_code_step("JB-9001", _frame())
    assert step.decoded_number == "JB-9001"
    assert step.image is not None and step.image.shape == _frame().shape


def test_hercules_bypass_writes_the_code_result_image(monkeypatch, result_dir):
    """The Hercules line bypasses the reader too: its scan must still refresh code_result.jpg."""
    monkeypatch.setattr(routes, "_bypass", lambda: True)
    monkeypatch.setattr(routes.State, "job_number", "JB-4242", raising=False)
    monkeypatch.setattr(routes.State.cameras, "frame", lambda role: _frame())
    monkeypatch.setattr(routes, "_clear_recheck", lambda reason: None)
    routes.State.job_number = "JB-4242"
    try:
        reply, result = routes.hercules_scan()
    finally:
        routes.State.job_number = ""
    assert reply == "JB-4242"
    image = result["result_images"]["code"]
    assert image["ok"] is True, image
    assert (result_dir / "code_result.jpg").exists()
    assert result["code_image"], "the UI should get the frame that was saved"


# --------------------------------------------------------------------- 3. startup
def test_health_answers_while_the_model_is_still_loading(monkeypatch):
    """Claim 3: the port must answer before the model and cameras are up. Model load faked as slow."""
    import main as station

    running, release = threading.Event(), threading.Event()

    def slow_init():                       # what used to run inside the lifespan, blocking everything
        routes.begin_startup()             # as the real init does, so "ready" reflects this run
        running.set()
        release.wait(20)

    monkeypatch.setattr(station, "_background_init", slow_init)
    try:
        with TestClient(app) as client:
            assert running.wait(10), "background init never started"
            started = time.perf_counter()
            assert client.get("/api/health").json() == {"status": "ok"}
            assert time.perf_counter() - started < 1.0, "the port waited for startup to finish"
            assert client.get("/api/station/ready").json()["ready"] is False
    finally:
        release.set()


def test_health_answers_before_the_model_is_loaded(client):
    """/api/health must be about the server, not about startup having finished."""
    assert client.get("/api/health").json() == {"status": "ok"}
    status = client.get("/api/station/ready").json()
    assert {"ready", "stage", "elapsed_s"} <= set(status)


def test_startup_reaches_ready_and_reports_how_long(client):
    status = {}
    for _ in range(150):
        status = client.get("/api/station/ready").json()
        if status.get("ready"):
            break
        time.sleep(0.1)
    assert status.get("ready") is True, status
    assert status.get("stage") and status.get("elapsed_s") is not None


def test_startup_prints_a_line_per_stage(caplog):
    """Claim 3: the console must not stay blank while the station comes up."""
    import logging
    with caplog.at_level(logging.INFO, logger="station.startup"):
        routes.set_startup("loading thread model", "from model.joblib")
        routes.set_startup("ready", "all cameras open", ready=True)
    lines = [record.getMessage() for record in caplog.records if record.name == "station.startup"]
    assert any("loading thread model" in line and line.strip().startswith("[") for line in lines)
    assert any("ready" in line for line in lines)


def test_startup_warning_survives_ready():
    """A camera that did not open must stay visible after the starting banner is gone."""
    routes.set_startup("ready", "cameras ready, but code did not open", ready=True, warning="code did not open")
    status = routes.startup_status()
    assert status["ready"] is True and status["warning"] == "code did not open"
    routes.set_startup("camera connected", "Camera 2 connected", ready=True)
    assert routes.startup_status()["warning"] is None


def test_model_is_available_once_ready(client):
    for _ in range(150):
        if client.get("/api/station/ready").json().get("ready"):
            break
        time.sleep(0.1)
    assert client.get("/api/model/status").json()["metrics"]
