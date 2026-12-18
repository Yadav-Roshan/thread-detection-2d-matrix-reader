"""The Dec 18 complaint: "the result image sometimes does not overwrite — it keeps showing the old one".

A viewer (Photos, the Explorer preview pane, a viewer on a shared folder) that opens code_result.jpg
read-only blocks every write to that name while it is open. v1.5.0 put the new image on a numbered
copy (code_result_1.jpg) and stopped there, so the name the operator watches stayed old for good —
even after the viewer was closed, until the next part was inspected. Now one background worker per
camera retries the canonical name (never the numbered copies) and catches up as soon as the file is
released, and the newest image is served over HTTP — including a self-refreshing page at
/api/result-images/view — so the result can be watched without locking the file or a stale viewer.
"""
from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from main import app
from src.server import routes
from tests.conftest import DATA
from tests.test_customer_fixes_2026_12 import _frame, _hold, _release

JPEG_MAGIC = b"\xff\xd8"


def _stop_workers() -> None:
    """Forget pending catch-ups and wake any worker so it exits before the next test starts."""
    with routes._state_lock:
        routes._locked.clear()
        events = list(routes._wake.values())
    for event in events:
        event.set()
    assert _wait_until(lambda: not routes._wake, timeout=3.0), "a retry worker did not exit"


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def result_dir(tmp_path):
    """Point the result-image folder at a temp dir for one test."""
    settings = routes.State.settings
    previous = settings.get_result_images_directory()
    previous_shutdown, routes.State.shutting_down = routes.State.shutting_down, False  # as on a live station
    settings.set_result_images_directory(str(tmp_path))
    _stop_workers()
    with routes._state_lock:
        routes._LATEST_RESULT.clear()
        routes._LATEST_SAVED_AT.clear()
    yield tmp_path
    routes.State.shutting_down = previous_shutdown
    settings.set_result_images_directory(str(previous) if previous != routes.config.RESULT_IMAGES_DIR else None)
    _stop_workers()
    with routes._state_lock:
        routes._LATEST_RESULT.clear()
        routes._LATEST_SAVED_AT.clear()


@pytest.fixture()
def fast_retry(monkeypatch):
    """Short waits so the background retry is observable inside a test."""
    monkeypatch.setattr(routes, "_LOCK_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr(routes, "_LOCK_RETRY_MAX_INTERVAL_S", 0.05)
    monkeypatch.setattr(routes, "_LOCK_RETRY_WINDOW_S", 10.0)   # longer than any _wait_until below


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_locked_result_image_catches_up_when_the_viewer_releases_it(result_dir, fast_retry):
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)          # a viewer that denies writing
    try:
        status = routes._save_result_image("code", _frame())
        assert status["ok"] is True and status["method"] == "alternate", status
        assert status["pending"] is True
        assert path.read_bytes() == b"old picture", "the locked file must not be touched while it is held"
        tail = Path(status["path"])
        payload = tail.read_bytes()
    finally:
        _release(held)
    assert _wait_until(lambda: path.read_bytes() == payload), "the canonical image never caught up"
    assert _wait_until(lambda: not tail.exists()), "the numbered copy should be removed once caught up"
    assert path.read_bytes()[:2] == JPEG_MAGIC


def test_a_newer_result_supersedes_the_pending_retry(result_dir, fast_retry):
    """The image that finally lands on code_result.jpg must be the newest inspection, never an older one."""
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        routes._save_result_image("code", _frame("2D-Code/Snapshot000000.jpg"))
        second = routes._save_result_image("code", _frame("Thread/Snapshot000000.jpg"))
        newer = Path(second["path"]).read_bytes()
        older = path.read_bytes()
    finally:
        _release(held)
    assert older == b"old picture"
    assert _wait_until(lambda: path.read_bytes() == newer), "an older queued image landed on the canonical name"


def test_a_successful_write_clears_a_pending_retry(result_dir, fast_retry):
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        routes._save_result_image("code", _frame("2D-Code/Snapshot000000.jpg"))
        assert "code" in routes._locked
    finally:
        _release(held)
    direct = routes._save_result_image("code", _frame("Thread/Snapshot000000.jpg"))
    assert direct["method"] == "replace" and direct["pending"] is False
    assert routes._locked.get("code") is None
    assert path.read_bytes()[:2] == JPEG_MAGIC


def test_a_viewer_that_never_lets_go_is_reported_and_given_up_on(result_dir, monkeypatch, caplog):
    monkeypatch.setattr(routes, "_LOCK_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr(routes, "_LOCK_RETRY_MAX_INTERVAL_S", 0.02)
    monkeypatch.setattr(routes, "_LOCK_RETRY_WINDOW_S", 0.15)
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        with caplog.at_level(logging.WARNING, logger="station.results"):
            status = routes._save_result_image("code", _frame())
            assert status["pending"] is True
            assert _wait_until(lambda: "code" not in routes._locked, timeout=3.0), "the retry never gave up"
        joined = "\n".join(record.getMessage() for record in caplog.records)
        assert "still locked" in joined and "code_result.jpg" in joined
        assert path.read_bytes() == b"old picture"
    finally:
        _release(held)


def test_latest_endpoint_serves_the_newest_image_even_while_the_file_is_locked(client, result_dir, fast_retry):
    """Watch the result over HTTP: it is the newest inspection and reading it never touches the file."""
    assert client.get("/api/result-images/latest/code").status_code == 404
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        first = routes._save_result_image("code", _frame("2D-Code/Snapshot000000.jpg"))
        first_tail = Path(first["path"]).read_bytes()
        response = client.get("/api/result-images/latest/code")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/jpeg"
        assert response.headers["cache-control"] == "no-store"
        assert response.content == first_tail
        assert response.content[:2] == JPEG_MAGIC

        second = routes._save_result_image("code", _frame("Thread/Snapshot000000.jpg"))
        assert client.get("/api/result-images/latest/code").content == Path(second["path"]).read_bytes()
        assert path.read_bytes() == b"old picture", "the locked file is still untouched"
    finally:
        _release(held)


def test_directory_reports_a_pending_catch_up(client, result_dir, fast_retry):
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        routes._save_result_image("code", _frame())
        assert client.get("/api/result-images/directory").json()["pending"] == ["code_result.jpg"]
    finally:
        _release(held)
    assert _wait_until(lambda: client.get("/api/result-images/directory").json()["pending"] == [])


def test_latest_endpoint_falls_back_to_the_file_on_disk_after_a_restart(client, result_dir):
    """No inspection in this process yet: the endpoint serves the file the last run saved."""
    with routes._state_lock:
        routes._LATEST_RESULT.pop("thread", None)
    payload = (DATA / "Thread/Snapshot000000.jpg").read_bytes()
    (result_dir / "thread_result.jpg").write_bytes(payload)
    response = client.get("/api/result-images/latest/thread")
    assert response.status_code == 200 and response.content == payload
    assert client.get("/api/result-images/latest/bogus").status_code in (400, 404, 422)


def test_a_blocked_result_payload_still_works_through_the_api(client, result_dir, fast_retry):
    """End to end: an inspection whose result image is locked still returns the fresh image to the UI."""
    from io import BytesIO
    code_file, thread_file = DATA / "2D-Code/Snapshot000003.jpg", DATA / "Thread/Snapshot000000.jpg"
    files = {"code_image": ("code.jpg", BytesIO(code_file.read_bytes()), "image/jpeg"),
             "thread_image": ("thread.jpg", BytesIO(thread_file.read_bytes()), "image/jpeg")}
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        body = client.post("/api/inspect/offline", files=files, data={"operator": "t"}).json()
    finally:
        _release(held)
    code = body["result_images"]["code"]
    assert code["ok"] is True and code["pending"] is True and "locked" in code["error"].lower()
    assert body["code_image"].startswith("data:image/jpeg;base64,")
    assert _wait_until(lambda: path.read_bytes()[:2] == JPEG_MAGIC)
    assert _wait_until(lambda: routes._locked.get("code") is None)


def test_a_blocked_camera_keeps_exactly_one_retry_worker(result_dir, fast_retry):
    """Every locked inspection replaces the remembered image; it must not pile up threads."""
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        before = {thread.ident for thread in threading.enumerate()}
        for _ in range(5):
            routes._save_result_image("code", _frame())
        started = [thread for thread in threading.enumerate()
                   if thread.name == "result-image-code" and thread.ident not in before]
        assert len(started) == 1, [(thread.name, thread.ident) for thread in threading.enumerate()]
    finally:
        _release(held)
    assert _wait_until(lambda: path.read_bytes()[:2] == JPEG_MAGIC)
    assert _wait_until(lambda: "code" not in routes._wake)


def test_the_retry_never_touches_the_numbered_copies(result_dir, fast_retry):
    """The catch-up worker writes the canonical name only — it must not churn code_result_1.jpg."""
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        status = routes._save_result_image("code", _frame())
        tail = Path(status["path"])
        tail.write_bytes(b"viewer holds the copy")
        time.sleep(0.3)                            # several retry cycles while the canonical name stays held
        assert tail.read_bytes() == b"viewer holds the copy"
        assert not (result_dir / "code_result_2.jpg").exists()
        assert path.read_bytes() == b"old picture"
    finally:
        _release(held)
    assert _wait_until(lambda: path.read_bytes()[:2] == JPEG_MAGIC)


def test_the_live_view_page_refreshes_both_cameras(client):
    """The page an operator can leave open instead of Photos / the Explorer preview pane."""
    response = client.get("/api/result-images/view")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    body = response.text
    for needle in ("/api/result-images/latest/", "setInterval", "2000", '"code"', '"thread"',
                   "X-Saved-At", "fetch("):
        assert needle in body, needle


def test_latest_endpoint_reports_when_the_image_was_saved(client, result_dir, fast_retry):
    """A viewer must be able to tell a stale picture from a fresh one: X-Saved-At is the capture time."""
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        status = routes._save_result_image("code", _frame())
        response = client.get("/api/result-images/latest/code")
    finally:
        _release(held)
    assert response.headers.get("x-saved-at") == status["saved_at"]
    assert status["saved_at"] and status["saved_at"][:2] == "20"


def test_directory_reports_when_each_result_file_was_last_written(client, result_dir):
    status = routes._save_result_image("code", _frame())
    body = client.get("/api/result-images/directory").json()
    assert body["pending"] == []
    assert body["modified"]["code_result.jpg"] >= status["saved_at"]


def test_shutdown_stops_the_worker_and_clears_the_pending_entry(result_dir, fast_retry):
    """Shutting the station down must not leave a pending entry that no thread will ever retry."""
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        assert routes._save_result_image("code", _frame())["pending"] is True
        routes.State.shutting_down = True
        assert _wait_until(lambda: "code" not in routes._wake and "code" not in routes._locked, timeout=3.0)
    finally:
        routes.State.shutting_down = False
        _release(held)


def test_after_the_worker_gives_up_a_new_locked_image_gets_a_fresh_worker(result_dir, monkeypatch):
    monkeypatch.setattr(routes, "_LOCK_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr(routes, "_LOCK_RETRY_MAX_INTERVAL_S", 0.02)
    monkeypatch.setattr(routes, "_LOCK_RETRY_WINDOW_S", 0.15)
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        routes._save_result_image("code", _frame())
        assert _wait_until(lambda: not routes._wake and "code" not in routes._locked, timeout=3.0), \
            "the worker did not give up"
        monkeypatch.setattr(routes, "_LOCK_RETRY_WINDOW_S", 10.0)
        assert routes._save_result_image("code", _frame())["pending"] is True
        assert "code" in routes._wake, "no new worker was started after the old one gave up"
    finally:
        _release(held)
    assert _wait_until(lambda: path.read_bytes()[:2] == JPEG_MAGIC)


def test_a_locked_code_camera_never_stalls_the_thread_image(result_dir, fast_retry):
    """Each camera has its own write lock: the thread camera must not wait for the code camera's retry."""
    code_path = result_dir / "code_result.jpg"
    code_path.write_bytes(b"old picture")
    held = _hold(code_path, share_read_only=True)
    try:
        assert routes._save_result_image("code", _frame())["pending"] is True
        started = time.monotonic()
        thread = routes._save_result_image("thread", _frame())
        elapsed = time.monotonic() - started
        assert thread["ok"] is True and thread["pending"] is False, thread
        assert elapsed < 1.0, f"the thread camera waited {elapsed:.2f}s for the code camera's lock"
    finally:
        _release(held)
    assert _wait_until(lambda: code_path.read_bytes()[:2] == JPEG_MAGIC)


def test_canonical_and_every_copy_held_still_arms_the_retry(result_dir, fast_retry):
    """The worst case: a viewer holds code_result.jpg and the numbered copies too. The payload reports a
    failure, the newest image is still on the HTTP endpoint, and the worker catches the canonical file
    up — removing the held copies — once everything is released."""
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    copies = [result_dir / f"code_result_{index}.jpg" for index in range(1, 6)]
    for copy in copies:
        copy.write_bytes(b"viewer holds the copy")
    held = [_hold(path, share_read_only=True)] + [_hold(copy, share_read_only=True) for copy in copies]
    try:
        status = routes._save_result_image("code", _frame())
        assert status["ok"] is False and status["pending"] is True, status
        assert status["error"], "a failed result image must say why"
        assert status["saved_at"], "the failure needs a timestamp too"
        assert routes._locked.get("code") is not None
        assert routes._LATEST_RESULT["code"][:2] == JPEG_MAGIC
        assert path.read_bytes() == b"old picture" and copies[0].read_bytes() == b"viewer holds the copy"
    finally:
        for handle in held:
            _release(handle)
    assert _wait_until(lambda: path.read_bytes()[:2] == JPEG_MAGIC), "the canonical image never caught up"
    assert _wait_until(lambda: all(not copy.exists() for copy in copies)), "stale copies should be removed"
    assert _wait_until(lambda: routes._locked.get("code") is None)


def test_a_copy_write_still_names_the_canonical_file(client, result_dir, fast_retry):
    """The UI matches the status against the canonical name (pending / modified from /directory): a
    status that reported the numbered copy as `file` could never be recognised as caught up."""
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    held = _hold(path, share_read_only=True)
    try:
        status = routes._save_result_image("code", _frame())
        assert status["pending"] is True
        assert status["file"] == "code_result.jpg", "file must be the watched name, not the copy"
        assert Path(status["path"]).name == "code_result_1.jpg"
        body = client.get("/api/result-images/directory").json()
        assert status["file"] in body["pending"] and status["file"] in body["modified"]
    finally:
        _release(held)
    assert _wait_until(lambda: path.read_bytes()[:2] == JPEG_MAGIC)
    assert client.get("/api/result-images/directory").json()["pending"] == []


def test_a_crashing_worker_does_not_stick_the_camera(result_dir, fast_retry, monkeypatch, caplog):
    """An unexpected error inside the retry worker must leave the camera free for a fresh worker."""
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    real_write = routes._write_image

    def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(routes, "_write_image", boom)
    with caplog.at_level(logging.ERROR, logger="station.results"):
        with routes._write_locks["code"]:
            routes._arm_locked_retry("code", path, b"data")
        assert _wait_until(lambda: "code" not in routes._wake and "code" not in routes._locked, timeout=3.0)
    assert "stopped unexpectedly" in "\n".join(record.getMessage() for record in caplog.records)

    monkeypatch.setattr(routes, "_write_image", real_write)
    status = routes._save_result_image("code", _frame())
    assert status["ok"] is True and status["pending"] is False, status
    assert path.read_bytes()[:2] == JPEG_MAGIC


def test_changing_the_result_folder_drops_a_pending_retry(result_dir, fast_retry):
    """The worker must not write a pending image into the folder the operator just moved away from."""
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    other = result_dir / "other"
    other.mkdir()
    held = _hold(path, share_read_only=True)
    try:
        assert routes._save_result_image("code", _frame())["pending"] is True
        routes.State.settings.set_result_images_directory(str(other))
        assert _wait_until(lambda: "code" not in routes._locked and "code" not in routes._wake, timeout=3.0)
        assert path.read_bytes() == b"old picture", "the old folder must not be written after the switch"
    finally:
        _release(held)


def test_a_folder_change_while_the_worker_waits_never_writes_the_old_folder(result_dir, fast_retry):
    """The worker may have decided to write and be waiting for the write lock when the operator switches
    folders: it re-reads the folder inside the lock, so the old folder is still not written (the file here
    is free again, unlike test_changing_the_result_folder_drops_a_pending_retry)."""
    path = result_dir / "code_result.jpg"
    path.write_bytes(b"old picture")
    other = result_dir / "other"
    other.mkdir()
    with routes._write_locks["code"]:
        routes._arm_locked_retry("code", path, b"new image")
        time.sleep(0.2)                            # the worker is now blocked on the write lock
        routes.State.settings.set_result_images_directory(str(other))
    assert _wait_until(lambda: "code" not in routes._locked and "code" not in routes._wake, timeout=3.0)
    assert path.read_bytes() == b"old picture", "the old folder was written after the switch"
    assert not (other / "code_result.jpg").exists(), "the new folder got an image meant for the old one"


def test_each_camera_has_its_own_write_lock(result_dir, fast_retry):
    """A writer busy with the code camera must not delay the thread camera (the reason for per-camera locks)."""
    entered, release = threading.Event(), threading.Event()

    def hold_code_lock():
        with routes._write_locks["code"]:
            entered.set()
            release.wait(5.0)

    blocker = threading.Thread(target=hold_code_lock, name="test-code-lock-holder")
    blocker.start()
    try:
        assert entered.wait(2.0), "the test never got the code write lock"
        started = time.monotonic()
        status = routes._save_result_image("thread", _frame())
        elapsed = time.monotonic() - started
        assert status["ok"] is True and status["pending"] is False, status
        assert elapsed < 0.5, f"the thread camera waited {elapsed:.2f}s for the code camera's lock"
    finally:
        release.set()
        blocker.join(3.0)
