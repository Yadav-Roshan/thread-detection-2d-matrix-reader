"""HTTP API (see docs/API.md)."""
from __future__ import annotations

import asyncio
import logging
import os
import time
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import cv2
import numpy as np
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel

from src.cameras.manager import ROLES, CameraManager, encode_jpeg
from src.cameras.webcam import is_usable_frame
from src.core import config
import re

from dataclasses import dataclass, replace as dc_replace

from src.inspection.pipeline import (MANUAL_FORMAT, CodeStep, manual_code_step, overall, run_code_retry_step,
                                     run_code_step, run_thread_step, to_data_url)
from src.inspection.thread_classifier import DetectionParams, ThreadClassifier
from src.outputs.hercules_server import HerculesServer
from src.outputs.pdf_report import ReportWriter
from src.storage.settings_store import SettingsStore, clamp_roi

router = APIRouter()


class State:
    cameras = CameraManager()
    settings = SettingsStore()
    reports = ReportWriter(lambda: State.settings.get_report_directory())
    hercules = HerculesServer()
    last_scan: Optional[CodeStep] = None   # Hercules: last scanjobno result, paired with the next threadpresence
    job_number: Optional[str] = None       # bypass mode: operator-entered number for the next thread check
    recheck: Optional["PendingRecheck"] = None  # part whose thread check was NOK; a re-check keeps its number
    classifier: Optional[ThreadClassifier] = None
    classifier_path: Optional[str] = None
    classifier_lock = threading.Lock()
    # Serialises every inspection AND every change of last_scan / job_number / recheck, so the UI
    # (FastAPI threadpool) and Hercules (asyncio server) can never interleave on the part identity.
    inspect_lock = threading.RLock()
    shutting_down = False
    # Startup progress. The HTTP server answers as soon as it listens, while the model and the cameras
    # are brought up in the background, so the operator never faces a window that does nothing.
    startup: dict = {"ready": False, "stage": "starting", "detail": "", "error": None, "warning": None,
                     "started": time.monotonic(), "ready_at": None}
    startup_lock = threading.Lock()


def begin_startup() -> None:
    """Restart the startup clock, so a station that initialises again reports its own timings."""
    with State.startup_lock:
        State.startup.update(stage="starting", detail="", ready=False, error=None, warning=None,
                             started=time.monotonic(), ready_at=None)


def set_startup(stage: str, detail: str = "", ready: bool = False, error: Optional[str] = None,
                warning: Optional[str] = None) -> dict:
    """Record a startup stage and print it, so the console shows progress instead of staying blank."""
    with State.startup_lock:
        State.startup.update(stage=stage, detail=detail, ready=ready, error=error, warning=warning)
        if ready:
            State.startup["ready_at"] = time.monotonic()
        else:
            State.startup["ready_at"] = None      # ready_s must be null while not ready
        elapsed = time.monotonic() - State.startup["started"]
    line = f"[{elapsed:5.1f}s] {stage}" + (f" — {detail}" if detail else "")
    (logging.getLogger("station.startup").error if error else logging.getLogger("station.startup").info)(line)
    return startup_status()


def startup_status() -> dict:
    with State.startup_lock:
        started, ready_at = State.startup["started"], State.startup["ready_at"]
        data = {key: value for key, value in State.startup.items() if key not in ("started", "ready_at")}
    data["elapsed_s"] = round(time.monotonic() - started, 1)
    data["ready_s"] = round(ready_at - started, 1) if ready_at else None
    return data


def get_classifier() -> ThreadClassifier:
    with State.classifier_lock:
        if State.classifier is None:
            for candidate in dict.fromkeys((config.MODEL_PATH, config.BUNDLED_MODEL_PATH)):
                try:
                    State.classifier = ThreadClassifier.load(candidate)
                    State.classifier_path = str(candidate)
                    break
                except (FileNotFoundError, ValueError) as exc:  # missing or from an older version
                    logging.getLogger("station.model").warning("Model %s not usable: %s", candidate, exc)
            if State.classifier is None:
                logging.getLogger("station.model").warning(
                    "No usable model found — training a new one from %s. This can take several minutes "
                    "and the station is not ready until it finishes.", config.DATA_DIR)
                State.classifier = ThreadClassifier.train(config.DATA_DIR)
                State.classifier.save(config.MODEL_SAVE_PATH)
                State.classifier_path = str(config.MODEL_SAVE_PATH)
                logging.getLogger("station.model").info("Thread model trained and saved to %s",
                                                        State.classifier_path)
        return State.classifier


def _role(role: str) -> str:
    if role not in ROLES:
        raise HTTPException(status_code=404, detail=f"Unknown camera role '{role}'")
    return role


# ------------------------------------------------------------------ models
class SelectRequest(BaseModel):
    role: str
    index: int


class ReleaseRequest(BaseModel):
    role: str


class LoginRequest(BaseModel):
    password: str


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


class InspectRequest(BaseModel):
    operator: str = ""
    job_number: str = ""


class BypassRequest(BaseModel):
    enabled: bool
    password: str = ""


class JobRequest(BaseModel):
    job_number: str = ""


_JOB_RE = re.compile(r"^[A-Za-z0-9._/\-]{1,64}$")


def _clean_job(value: str) -> Optional[str]:
    job = (value or "").strip()
    if not job:
        return None
    if not _JOB_RE.match(job):
        raise HTTPException(status_code=400, detail="Job number: 1-64 letters, digits, - _ . / only")
    if job.upper() == "UNREAD":
        raise HTTPException(status_code=400, detail="'UNREAD' is reserved for parts whose code was not read")
    return job


def _bypass() -> bool:
    return State.settings.get_bypass_code_reader()


@dataclass
class PendingRecheck:
    """A part whose identity is known but whose thread check was NOK: the next thread check reuses it."""
    code: CodeStep
    attempts: int            # thread checks done so far for this part
    last_state: str
    since: str
    touched: float = 0.0     # monotonic time of the last check (expiry)

    @property
    def part(self) -> str:
        return self.code.decoded_number or ""

    def as_dict(self) -> dict:
        timeout = config.RECHECK_TIMEOUT_MIN * 60
        expires = max(0, int(timeout - (time.monotonic() - self.touched))) if timeout > 0 else None
        return {"part": self.part, "source": "job" if self.code.result.get("format") == MANUAL_FORMAT else "2d",
                "attempts": self.attempts, "last_state": self.last_state, "since": self.since,
                "expires_in_s": expires}

    def expired(self) -> bool:
        timeout = config.RECHECK_TIMEOUT_MIN * 60
        return timeout > 0 and time.monotonic() - self.touched > timeout


def _clear_recheck(reason: str) -> None:
    if State.recheck is not None:
        logging.getLogger("station.recheck").info("re-check for %s cleared (%s)", State.recheck.part, reason)
    State.recheck = None


def _pending_recheck() -> Optional[PendingRecheck]:
    """The part waiting for a re-check, dropping it once it has expired. Call with inspect_lock held."""
    if State.recheck is not None and State.recheck.expired():
        _clear_recheck(f"expired after {config.RECHECK_TIMEOUT_MIN:g} min")
    return State.recheck


def _identified(code: Optional[CodeStep]) -> bool:
    return code is not None and bool(code.result.get("passed")) and bool(code.decoded_number)


def _note_thread_outcome(code: Optional[CodeStep], passed: bool, state: str, attempt: int) -> bool:
    """After a thread check: keep the part for a re-check when NOK, clear it on GO. Returns recheck_pending.
    Call with inspect_lock held."""
    if passed or not _identified(code):
        _clear_recheck("thread OK" if passed else "part identity unknown")
        return False
    State.recheck = PendingRecheck(code=code, attempts=attempt, last_state=state,
                                   since=datetime.now(timezone.utc).isoformat(), touched=time.monotonic())
    logging.getLogger("station.recheck").info("re-check pending for %s (attempt %d %s)", code.decoded_number, attempt, state)
    return True


def _recheck_code(pending: PendingRecheck) -> CodeStep:
    """The stored identity, marked as coming from the earlier read."""
    kept = "job number" if pending.as_dict()["source"] == "job" else "2D code"
    result = {**pending.code.result, "message": f"Thread re-check - {kept} kept from the earlier read (not read again)"}
    return dc_replace(pending.code, result=result)


def _keep_after_error(code: Optional[CodeStep], attempt: int) -> None:
    """The thread check could not run (camera / processing error): keep the part so the check can simply be
    repeated. An error is not a thread check, so the attempt counter does not advance."""
    if not _identified(code):
        return
    if attempt > 1 and State.recheck is not None:
        State.recheck.last_state = "ERROR"
        State.recheck.touched = time.monotonic()
    else:
        _note_thread_outcome(code, False, "ERROR", 0)


def _station_mode() -> dict:
    with State.inspect_lock:
        pending = _pending_recheck()
        return {"bypass_code_reader": _bypass(), "job_number": State.job_number,
                "recheck": pending.as_dict() if pending else None}


# ------------------------------------------------------------------ health
@router.get("/api/health")
def health() -> dict:
    return {"status": "ok"}


# ------------------------------------------------------------------ cameras
@router.get("/api/camera/devices")
def camera_devices() -> dict:
    return {"devices": State.cameras.discover(), "active": State.cameras.active()}


@router.post("/api/camera/select")
def camera_select(body: SelectRequest) -> dict:
    _role(body.role)
    ok, message = State.cameras.select(body.role, body.index)
    if ok:
        State.settings.set_cameras(State.cameras.active())
        with State.startup_lock:      # clear only the "camera did not open" warning: never fake readiness
            State.startup["warning"] = None
    return {"success": ok, "message": message, "active": State.cameras.active()}


@router.post("/api/camera/release")
def camera_release(body: ReleaseRequest) -> dict:
    State.cameras.release(_role(body.role))
    State.settings.set_cameras(State.cameras.active())
    return {"success": True, "active": State.cameras.active()}


@router.get("/api/camera/{role}/status")
def camera_status(role: str) -> dict:
    cam = State.cameras.get(_role(role))
    connected = bool(cam and cam.is_connected())
    width, height = cam.size() if cam else (0, 0)
    return {"connected": connected, "index": cam.index if cam else None, "width": width, "height": height}


@router.get("/api/camera/{role}/stream")
async def camera_stream(role: str, request: Request):
    _role(role)

    async def frames():
        while not State.shutting_down:
            if await request.is_disconnected():
                break
            frame = State.cameras.frame(role)
            if frame is not None:
                payload = await run_in_threadpool(encode_jpeg, frame, 75)
                yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + payload + b"\r\n"
            await asyncio.sleep(0.05)

    return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store"})


@router.post("/api/camera/{role}/save-frame")
def camera_save_frame(role: str) -> dict:
    frame = State.cameras.frame(_role(role))
    if frame is None:
        raise HTTPException(status_code=503, detail=f"{role} camera is not connected")
    config.FRAMES_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{role}_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]}.png"
    path = config.FRAMES_DIR / filename
    if not cv2.imwrite(str(path), frame, [cv2.IMWRITE_PNG_COMPRESSION, 0]):
        raise HTTPException(status_code=500, detail="Failed to write frame image")
    return {"success": True, "path": str(path), "filename": filename}


# ------------------------------------------------------------------ config
@router.get("/api/config/rois")
def get_rois() -> dict:
    return State.settings.get_rois()


@router.post("/api/config/rois")
def set_rois(body: dict) -> dict:
    try:
        return State.settings.set_rois(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/config/detection")
def get_detection() -> dict:
    return State.settings.get_detection().as_dict()


@router.get("/api/config/detection-defaults")
def detection_defaults() -> dict:
    return DetectionParams().as_dict()


@router.post("/api/config/detection")
def set_detection(body: dict) -> dict:
    try:
        return State.settings.set_detection(body).as_dict()
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/auth/login")
def login(body: LoginRequest) -> dict:
    if State.settings.check_password(body.password):
        return {"success": True, "message": "Authentication successful"}
    return {"success": False, "message": "Invalid password"}


@router.post("/api/auth/change-password")
def change_password(body: ChangePasswordRequest) -> dict:
    ok, message = State.settings.change_password(body.old_password, body.new_password)
    return {"success": ok, "message": message}


@router.get("/api/model/status")
def model_status() -> dict:
    classifier = get_classifier()
    return {"model_path": State.classifier_path, "metrics": classifier.metrics}


@router.post("/api/model/train")
def model_train() -> dict:
    classifier = ThreadClassifier.train(config.DATA_DIR)
    classifier.save(config.MODEL_SAVE_PATH)
    with State.classifier_lock:
        State.classifier = classifier
        State.classifier_path = str(config.MODEL_SAVE_PATH)
    return {"model_path": str(config.MODEL_SAVE_PATH), "metrics": classifier.metrics}


# ------------------------------------------------------------------ inspection
def _rois_for(frame: np.ndarray, role: str):
    roi = State.settings.get_rois()[role]
    return clamp_roi(roi, frame.shape[1], frame.shape[0])


_RESULT_FILES = {"code": "code_result.jpg", "thread": "thread_result.jpg"}

# A viewer that opens a result image read-only (Photos, the Explorer preview pane, a viewer on a shared
# folder) blocks every write to that name until it lets go. When that happens the new image goes to a
# numbered copy AND the canonical name is remembered and retried by one background worker per camera, so
# the file the operator watches catches up the moment the viewer releases it instead of staying old until
# the next part (v1.5.0 shipped only the numbered copy: the watched name stayed old for good).
_LOCK_RETRY_INTERVAL_S = 0.3      # first wait before retrying a blocked canonical name
_LOCK_RETRY_MAX_INTERVAL_S = 3.0  # backoff cap
_LOCK_RETRY_WINDOW_S = 600.0      # stop after this long (a viewer left open on the file all shift)
_write_locks = {role: threading.Lock() for role in _RESULT_FILES}   # one write lock per camera, never shared
_state_lock = threading.Lock()    # guards the dicts below only — never held across file I/O
_locked: dict[str, dict] = {}     # role -> {"path", "data", "deadline"} the canonical name is still owed
_wake: dict[str, threading.Event] = {}  # role -> the ONE retry worker's wake-up event
_LATEST_RESULT: dict[str, bytes] = {}   # role -> JPEG of the newest inspection, served over HTTP
_LATEST_SAVED_AT: dict[str, str] = {}   # role -> when that JPEG was produced (local ISO, shown as X-Saved-At)


def _touch(path: Path) -> None:
    """Bump the timestamp so previews refresh (cosmetic only: the image is already on disk)."""
    try:
        os.utime(path, None)
    except OSError:
        pass


def _drop_stale_copies(requested: Path) -> None:
    """Delete the numbered copies left by earlier locked writes once the canonical name is current."""
    for stale in requested.parent.glob(f"{requested.stem}_[0-9]{requested.suffix}"):
        try:
            stale.unlink()
        except OSError:
            pass                                      # a viewer still holds that copy open; next time


def _arm_locked_retry(role: str, requested: Path, data: bytes) -> None:
    """Remember an image that could not take the canonical name and wake this camera's retry worker.

    One long-lived worker per camera: a locked inspection only replaces the remembered image (a newer
    inspection supersedes an older one) instead of spawning threads that all rewrite the file. The
    caller holds ``_write_locks[role]``.
    """
    with _state_lock:
        _locked[role] = {"path": requested, "data": data,
                         "deadline": time.monotonic() + _LOCK_RETRY_WINDOW_S}
        wake = _wake.get(role)
        if wake is None:
            wake = _wake[role] = threading.Event()
            threading.Thread(target=_retry_locked_write, args=(role, wake),
                             name=f"result-image-{role}", daemon=True).start()
    wake.set()


def _retry_locked_write(role: str, wake: threading.Event) -> None:
    """Put the newest image on the canonical name as soon as the program holding it lets go."""
    log = logging.getLogger("station.results")
    delay = _LOCK_RETRY_INTERVAL_S

    def leave(*, forget_entry: bool) -> None:
        """Exit under one _state_lock hold, so a new arm can never latch onto a worker that is leaving."""
        with _state_lock:
            if forget_entry:
                _locked.pop(role, None)
            if _wake.get(role) is wake:                  # keep a newer worker's event
                _wake.pop(role, None)

    try:
        while True:
            try:
                folder = State.settings.get_result_images_directory()   # reads a file: never under _state_lock
            except Exception:
                folder = None
            with _state_lock:
                entry = _locked.get(role)
                if entry is None:
                    if _wake.get(role) is wake:
                        _wake.pop(role, None)
                    return                                # already written, or superseded and finished
                if State.shutting_down or (folder is not None and folder != entry["path"].parent):
                    _locked.pop(role, None)               # shutdown or changed result folder: nothing to retry
                    if _wake.get(role) is wake:
                        _wake.pop(role, None)
                    return
                remaining = entry["deadline"] - time.monotonic()
                if remaining <= 0:
                    _locked.pop(role, None)
                    if _wake.get(role) is wake:
                        _wake.pop(role, None)
                    log.warning("result image %s is still locked by another program after %.0f min — close the "
                                "viewer / preview showing it so the station can update the file",
                                entry["path"], _LOCK_RETRY_WINDOW_S / 60)
                    return
            if wake.wait(min(delay, remaining)):
                wake.clear()                              # a newer image arrived: try it straight away
                delay = _LOCK_RETRY_INTERVAL_S
            with _write_locks[role]:
                try:
                    folder = State.settings.get_result_images_directory()   # may have changed during the wait
                except Exception:
                    folder = None
                with _state_lock:
                    entry = _locked.get(role)
                    if entry is None:
                        if _wake.get(role) is wake:
                            _wake.pop(role, None)
                        return                            # a normal write landed meanwhile
                    if State.shutting_down or (folder is not None and folder != entry["path"].parent):
                        _locked.pop(role, None)           # shut down or folder changed during the wait: don't write
                        if _wake.get(role) is wake:
                            _wake.pop(role, None)
                        return
                try:
                    # canonical name only: the numbered copies are a normal inspection's job, and a retry
                    # must never churn them while the canonical file is still held
                    method, path = _write_image(entry["path"], entry["data"], attempts=1, allow_copy=False)
                except OSError:
                    delay = min(_LOCK_RETRY_MAX_INTERVAL_S, delay * 2)
                    continue                              # still held: wait and try again
                with _state_lock:
                    _locked.pop(role, None)
                    if _wake.get(role) is wake:           # exit atomically: no new arm can latch onto us
                        _wake.pop(role, None)
                _touch(path)
                _drop_stale_copies(path)
                log.info("result image %s caught up (%s, %d bytes) once the other program released it",
                         path, method, len(entry["data"]))
                return
    except Exception:                                     # a dead worker must never leave a camera stuck
        log.exception("result image retry worker for %s stopped unexpectedly", role)
        leave(forget_entry=True)
        return
    finally:
        with _state_lock:
            if _wake.get(role) is wake:
                _wake.pop(role, None)


def _write_image(path: Path, payload: bytes, attempts: int = 3, allow_copy: bool = True) -> tuple[str, Path]:
    """Write ``payload`` to ``path``, surviving a Windows viewer holding the previous image open.

    ``os.replace`` fails with WinError 5 while another process has the target open (Photos, the
    Explorer preview pane, a PDF viewer) or when the file carries the read-only attribute - which is
    exactly the case the station hit: once the operator opened the result image, every later
    inspection silently kept the old picture. So: clear read-only, try the atomic replace, then fall
    back to rewriting the file in place (allowed while a reader shares the handle). A viewer that
    opens with read-sharing only still blocks both, so the last resort is a numbered copy next to it:
    the operator then gets a fresh image under another name instead of a stale one. ``allow_copy=False``
    (the background catch-up worker) gives up on the canonical name instead of writing a copy.
    """
    last: Exception | None = None
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            os.chmod(path, 0o666)                     # clears the read-only attribute on Windows
        except OSError:
            pass
    for attempt in range(attempts):
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_bytes(payload)
            os.replace(tmp, path)
            return "replace", path
        except OSError as exc:
            last = exc
            try:
                tmp.unlink()
            except OSError:
                pass
            time.sleep(0.02 * (attempt + 1))
    try:
        previous = path.read_bytes() if path.exists() else b""
    except OSError:
        previous = b""
    try:
        with open(path, "wb") as handle:              # in-place rewrite: works while a viewer holds it
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        return "in-place", path
    except OSError as exc:
        last = exc                                     # report what the last resort saw, not the first
        try:                                           # a half-written file is worse than the old one
            if previous:
                with open(path, "wb") as handle:
                    handle.write(previous)
                    handle.flush()
                    os.fsync(handle.fileno())
        except OSError:
            pass
    if not allow_copy:                                 # the background retry only ever touches the canonical name
        raise last or OSError(f"could not write {path}")
    for index in range(1, 6):
        alternate = path.with_name(f"{path.stem}_{index}{path.suffix}")
        try:
            with open(alternate, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            return "alternate", alternate
        except OSError:
            continue
    raise last or OSError(f"could not write {path}")


def _save_result_image(role: str, image: np.ndarray) -> dict:
    """Overwrite the single latest annotated result image for this camera, and report what happened."""
    filename = _RESULT_FILES[role]
    folder = State.settings.get_result_images_directory()
    status = {"role": role, "file": filename, "path": None, "ok": False, "method": None, "error": None,
              "saved_at": None, "pending": False}
    try:
        if image is None or getattr(image, "size", 0) == 0:
            raise ValueError("no image to save")
        ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 90])
        if not ok:
            raise RuntimeError("JPEG encoding failed")
        data = buf.tobytes()
        requested = folder / filename
        saved_at = datetime.now().astimezone().isoformat(timespec="seconds")
        with _write_locks[role]:                      # one writer per camera: never stalls the other camera
            with _state_lock:
                _LATEST_RESULT[role] = data           # the HTTP copy is always this inspection
                _LATEST_SAVED_AT[role] = saved_at
            try:
                method, path = _write_image(requested, data)
            except OSError:
                # the canonical name AND every numbered copy are held: remember this image and let this
                # camera's retry worker keep trying the canonical name until the program lets go
                status["pending"] = True
                _arm_locked_retry(role, requested, data)
                raise
            if path == requested:                     # the newest image is on the watched name: stop any retry
                with _state_lock:
                    _locked.pop(role, None)
            written = path.stat().st_size
            if written != len(data):                  # prove the operator's copy is this inspection
                raise RuntimeError(f"size mismatch after write ({written} != {len(data)})")
            _touch(path)
            if path == requested:
                _drop_stale_copies(requested)         # under the write lock: a newer _1 can never be hit
            else:
                _arm_locked_retry(role, requested, data)
        status.update(ok=True, path=str(path), method=method, pending=path != requested,
                      saved_at=saved_at)              # `file` stays the watched name, never the numbered copy
        if path != requested:
            status["error"] = (f"{requested.name} is locked by another program — the new image was "
                               f"saved as {path.name} and will replace {requested.name} once that "
                               f"program is closed")
        logging.getLogger("station.results").info("result image %s written (%s, %d bytes)",
                                                  path, method, len(data))
    except Exception as exc:  # never block the line because of a result image, but never hide it either
        status["error"] = str(exc)
        status["saved_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        logging.getLogger("station.results").error("Could not save %s result image in %s: %s",
                                                   role, folder, exc)
    return status


_NOT_SCANNED = {"passed": False, "text": None, "format": None, "message": "2D code not scanned before thread check"}


def _write_report(code: Optional[CodeStep], thread, operator: str, mode: str, timestamp: datetime,
                  attempt: int = 1) -> Optional[str]:
    try:
        return State.reports.write(
            timestamp=timestamp, operator=operator, mode=mode, overall=overall(code, thread), attempt=attempt,
            decoded_number=code.decoded_number if code else None,
            code_result=code.result if code else _NOT_SCANNED,
            thread_result=thread.result,
            code_image=code.image if code else None, thread_image=thread.image)
    except Exception as exc:  # a report failure must never block the line
        logging.getLogger("station.report").exception("PDF generation failed: %s", exc)
        return None


def _camera_usable(role: str) -> bool:
    """The camera is open and no longer sending black warm-up frames."""
    return is_usable_frame(State.cameras.frame(role), State.cameras.opened_for(role))


def _frame_warmup(role: str, frame: Optional[np.ndarray]) -> Optional[str]:
    """The reason this frame cannot be inspected yet, or None.

    Startup no longer blocks the port until the cameras deliver a real frame, so a ``threadpresence``
    (or an operator pressing CHECK) in the first seconds could average black frames into a false NOK -
    and write a NO-GO report for it. v1.4.1 was protected by accident (the port was not up yet); the
    inspection path has to gate itself, on the exact frame it is about to score.
    """
    if is_usable_frame(frame, State.cameras.opened_for(role)):
        return None
    return f"{role} camera is still warming up — try again in a moment"


def _require_usable(role: str, frame: Optional[np.ndarray]) -> None:
    message = _frame_warmup(role, frame)
    if message:
        raise HTTPException(status_code=503, detail=message)


def _code_hints() -> Optional[list[dict]]:
    """Where the code was read last time, plus the frame size it was measured on.

    The size has to travel with the box: after a reconnect the camera can come back at another
    resolution, and a box from a 1280-wide frame lands off the edge of a 640-wide one.
    """
    if _bypass():
        return None
    hint = State.settings.get_code_hint()
    return [{"box": hint["box"], "frame": hint["frame"]}] if hint else None


def _remember_code(code: CodeStep, frame: Optional[np.ndarray]) -> None:
    """Learn the mark position and the sharpness of a good capture, so the next read is a fast crop
    and the capture-quality advice is calibrated to this station."""
    if not (code.result.get("passed") and code.box and frame is not None):
        return
    if code.result.get("format") == MANUAL_FORMAT:
        return
    try:
        State.settings.set_code_hint(code.box, (frame.shape[1], frame.shape[0]), code.decoded_number)
    except Exception as exc:
        logging.getLogger("station.reader").warning("Could not remember the code position: %s", exc)
    score = float((code.quality or {}).get("score") or 0)
    if score > 0:
        try:
            State.settings.note_sharpness(score)
        except Exception as exc:
            logging.getLogger("station.reader").warning("Could not update the sharpness baseline: %s", exc)


def _payload(code: Optional[CodeStep], thread, operator: str, mode: str, timestamp: datetime,
             report_id: Optional[str], elapsed_ms: Optional[int] = None, attempt: int = 1,
             recheck_pending: bool = False, result_images: Optional[dict] = None) -> dict:
    return {
        "timestamp": timestamp.astimezone(timezone.utc).isoformat(),
        "attempt": attempt,
        "recheck": attempt > 1,
        "recheck_pending": recheck_pending,
        "elapsed_ms": elapsed_ms,
        "operator": operator,
        "mode": mode,
        "overall_result": overall(code, thread),
        "decoded_number": code.decoded_number if code else None,
        "code_result": code.result if code else _NOT_SCANNED,
        "code_quality": (code.quality or {}) if code else {},
        "thread_result": thread.result,
        "code_image": to_data_url(code.image) if code is not None and code.image is not None and attempt == 1 else None,
        "thread_image": to_data_url(thread.image),
        "result_images": result_images or {},
        "report_id": report_id,
        "report_url": f"/api/reports/file/{report_id}" if report_id else None,
    }


def _elapsed_ms(start: float) -> int:
    return int(round((time.perf_counter() - start) * 1000))


def _run_inspection(code_frame: Optional[np.ndarray], thread_frame: np.ndarray, operator: str, mode: str,
                    started: Optional[float] = None, job_number: Optional[str] = None,
                    use_recheck: bool = False, new_part: bool = False,
                    fetch_code: Optional[Callable[[], Optional[np.ndarray]]] = None) -> dict:
    """``started`` = perf_counter() when the inspection began (frame capture for live checks).
    With ``job_number`` the 2D reader is bypassed and the number is used as the part identity.
    With ``fetch_code`` the code is read from a live burst (best capture of a few frames), so a
    momentarily soft/dark frame is retried instead of turning the part into a NO-GO.
    With ``use_recheck`` only the thread is checked and the kept part identity is reused; the kept part is
    read under the lock, so a "New part" / scan that happened meanwhile is respected.
    ``new_part`` (a normal CHECK) drops any kept part and any unpaired Hercules scan first."""
    started = started if started is not None else time.perf_counter()
    with State.inspect_lock:
        pending = None
        if use_recheck:
            pending = _pending_recheck()
            if pending is None:
                raise HTTPException(status_code=400, detail="No part waiting for a thread re-check")
        if new_part:
            _clear_recheck("new part (CHECK)")
            State.last_scan = None
        attempt = pending.attempts + 1 if pending else 1
        try:
            if pending:
                code = _recheck_code(pending)
            elif job_number:
                bypass_frame = fetch_code() if fetch_code is not None else code_frame
                code = manual_code_step(job_number, bypass_frame)
            elif fetch_code is not None:
                code = run_code_retry_step(fetch_code, lambda frame: _rois_for(frame, "code"),
                                           _code_hints(), State.settings.sharpness_baseline(),
                                           budget=config.CODE_READ_BUDGET_S,
                                           captures=config.CODE_READ_CAPTURES)
            else:
                if code_frame is None:
                    raise HTTPException(status_code=400, detail="No 2D code image supplied")
                code = run_code_step(code_frame, _rois_for(code_frame, "code"), None,
                                     State.settings.sharpness_baseline())
            thread = run_thread_step(thread_frame, _rois_for(thread_frame, "thread"),
                                     get_classifier(), State.settings.get_detection())
        except ValueError as exc:
            if mode != "offline" and pending:
                _keep_after_error(pending.code, attempt)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception:
            if mode != "offline" and pending:
                _keep_after_error(pending.code, attempt)
            raise
        result_images = {}
        if code.image is not None and not pending:
            result_images["code"] = _save_result_image("code", code.image)
            if mode != "offline":      # an uploaded image says nothing about where the live mark sits
                _remember_code(code, code.image)
        result_images["thread"] = _save_result_image("thread", thread.image)
        now = datetime.now().astimezone()
        report_id = _write_report(code, thread, operator, mode, now, attempt)
        kept = _note_thread_outcome(code, thread.passed, thread.result["state"], attempt) if mode != "offline" else False
        if job_number and State.job_number == job_number:
            State.job_number = None                 # one job number per thread check (a newer one typed meanwhile stays)
    elapsed = _elapsed_ms(started)
    quality = (code.quality or {}).get("verdict", "")
    logging.getLogger("station.inspect").info(
        "%s check: part=%s code=%s%s thread=%s -> %s attempt=%d report=%s time=%dms",
        mode, code.decoded_number, "OK" if code.result["passed"] else "NOREAD",
        f" ({quality})" if quality and not code.result["passed"] else "",
        thread.result["state"], overall(code, thread), attempt, report_id, elapsed)
    return _payload(code, thread, operator, mode, now, report_id, elapsed, attempt, kept, result_images)


@router.post("/api/inspect")
def inspect_online(body: InspectRequest) -> dict:
    started = time.perf_counter()
    if _bypass():
        job = _clean_job(body.job_number) or State.job_number
        if not job:
            raise HTTPException(status_code=400, detail="Enter the job number")
        thread_frame = State.cameras.averaged_frame("thread")
        if thread_frame is None:
            raise HTTPException(status_code=503, detail="thread camera not connected — select it on the feed")
        _require_usable("thread", thread_frame)   # a black warm-up frame would be a false NOK
        result = _run_inspection(None, thread_frame, body.operator, "online", started, job_number=job,
                                 new_part=True, fetch_code=lambda: State.cameras.frame("code"))
        return {**result, "job_number_cleared": True}
    code_frame = State.cameras.frame("code")
    thread_frame = State.cameras.averaged_frame("thread")  # 3-frame mean for repeatability
    missing = [name for name, frame in (("2D code", code_frame), ("thread", thread_frame)) if frame is None]
    if missing:   # nothing is changed (the kept part stays) when a camera is missing
        raise HTTPException(status_code=503,
                            detail=" and ".join(missing) + " camera not connected — select it on the feed")
    _require_usable("thread", thread_frame)   # a black warm-up frame would be a false NOK
    _require_usable("code", code_frame)
    return _run_inspection(None, thread_frame, body.operator, "online", started, new_part=True,
                           fetch_code=lambda: State.cameras.frame("code"))


@router.post("/api/inspect/recheck")
def inspect_recheck(body: InspectRequest) -> dict:
    """Check the thread again for the part kept after a NOK - the 2D code is not read again."""
    started = time.perf_counter()
    with State.inspect_lock:
        if _pending_recheck() is None:
            raise HTTPException(status_code=400, detail="No part waiting for a thread re-check")
    thread_frame = State.cameras.averaged_frame("thread")
    if thread_frame is None:
        raise HTTPException(status_code=503, detail="thread camera not connected — select it on the feed")
    _require_usable("thread", thread_frame)
    return _run_inspection(None, thread_frame, body.operator, "online", started, use_recheck=True)


def _decode_upload(raw: bytes, name: str) -> np.ndarray:
    if not raw:
        raise HTTPException(status_code=400, detail=f"{name} is empty")
    image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        raise HTTPException(status_code=400, detail=f"{name} is not a supported image")
    return image


@router.post("/api/inspect/offline")
async def inspect_offline(
    code_image: UploadFile = File(...),
    thread_image: UploadFile = File(...),
    operator: str = Form(""),
) -> dict:
    started = time.perf_counter()
    code_frame = _decode_upload(await code_image.read(), "2D code image")
    thread_frame = _decode_upload(await thread_image.read(), "Thread image")
    return await run_in_threadpool(_run_inspection, code_frame, thread_frame, operator, "offline", started)


# ------------------------------------------------------------------ hercules handlers
def hercules_ready() -> bool:
    """Ready for Hercules only when every camera in use sends a frame that is not a black warm-up frame.

    ``isready`` answering yes while a borescope is still spinning its LED up is what makes the next
    ``threadpresence`` average black into a false NOK.
    """
    roles = ("thread",) if _bypass() else ROLES
    return State.classifier is not None and all(_camera_usable(role) for role in roles)


_NO_JOB = {"passed": False, "text": None, "format": MANUAL_FORMAT,
           "message": "No job number entered on the station when Hercules asked (scanjobno replied noread)"}


def hercules_scan() -> tuple[str, dict]:
    cfg = State.hercules.config
    started = time.perf_counter()
    if _bypass():
        with State.inspect_lock:
            _clear_recheck("new part (scanjobno)")
            job = State.job_number
            # A noread is remembered too: the next threadpresence then belongs to an UNIDENTIFIED part and is
            # never filed under a number typed after Hercules was told "noread".
            bypass_frame = State.cameras.frame("code")   # so code_result.jpg still updates on a bypassed line
            State.last_scan = (manual_code_step(job, bypass_frame) if job
                               else CodeStep(result=dict(_NO_JOB), decoded_number=None, image=None))
            code = State.last_scan
            result_images = {}
            if code.image is not None:
                result_images["code"] = _save_result_image("code", code.image)
            code_result = code.result
        result = {"timestamp": datetime.now(timezone.utc).isoformat(), "elapsed_ms": _elapsed_ms(started),
                  "mode": "hercules", "operator": "Hercules", "decoded_number": job,
                  "code_result": code_result, "code_quality": code.quality,
                  "result_images": result_images,
                  "code_image": to_data_url(code.image) if code.image is not None else None}
        return (job if job else cfg["scan_fail_reply"]), result
    frame = State.cameras.frame("code")
    if frame is None:
        raise RuntimeError("2D code camera not connected")
    warmup = _frame_warmup("code", frame)
    if warmup:                                   # black warm-up frame: let the PLC retry instead
        raise RuntimeError(warmup)
    with State.inspect_lock:
        _clear_recheck("new part (scanjobno)")
        code = run_code_retry_step(lambda: State.cameras.frame("code"),
                                   lambda f: _rois_for(f, "code"), _code_hints(),
                                   State.settings.sharpness_baseline(), budget=config.CODE_READ_BUDGET_S,
                                   captures=config.CODE_READ_CAPTURES)
        result_images = {}
        if code.image is not None:
            result_images["code"] = _save_result_image("code", code.image)
            _remember_code(code, code.image)
        State.last_scan = code
    reply = code.decoded_number if code.result["passed"] else cfg["scan_fail_reply"]
    result = {"timestamp": datetime.now(timezone.utc).isoformat(), "elapsed_ms": _elapsed_ms(started),
              "mode": "hercules", "operator": "Hercules",
              "decoded_number": code.decoded_number, "code_result": code.result,
              "code_quality": code.quality, "result_images": result_images,
              "code_image": to_data_url(code.image) if code.image is not None else None}
    return reply, result


def _hercules_part() -> tuple[Optional[CodeStep], int]:
    """Which part a threadpresence belongs to (call with inspect_lock held):
    1. the last scanjobno result - exactly what Hercules was told, even "noread";
    2. bypass mode without a scan: the typed job number;
    3. the part kept for a thread re-check (not expired);
    4. otherwise unknown (NO-GO, UNREAD, threadnok)."""
    code, State.last_scan = State.last_scan, None
    if code is not None:
        if _bypass() and code.decoded_number and State.job_number == code.decoded_number:
            State.job_number = None                     # the scanned job number is used up by this check
        return code, 1
    if _bypass() and State.job_number:
        # The code camera frame is captured here too, so code_result.jpg keeps up on this path as well.
        code = manual_code_step(State.job_number, State.cameras.frame("code"))
        State.job_number = None                         # one job number per thread check
        _clear_recheck("new job number")
        return code, 1
    pending = _pending_recheck()
    if pending is not None:
        return _recheck_code(pending), pending.attempts + 1
    return None, 1


def hercules_thread() -> tuple[str, dict]:
    cfg = State.hercules.config
    started = time.perf_counter()
    frame = State.cameras.averaged_frame("thread")
    with State.inspect_lock:
        code, attempt = _hercules_part()
        if frame is None:
            _keep_after_error(code, attempt)            # threadpresence can simply be sent again
            raise RuntimeError("Thread camera not connected")
        warmup = _frame_warmup("thread", frame)
        if warmup:
            _keep_after_error(code, attempt)            # a warm-up frame is not a thread check
            raise RuntimeError(warmup)
        try:
            thread = run_thread_step(frame, _rois_for(frame, "thread"), get_classifier(), State.settings.get_detection())
        except Exception:
            _keep_after_error(code, attempt)
            raise
        result_images = {"thread": _save_result_image("thread", thread.image)}
        if code is not None and code.image is not None and attempt == 1:
            # a fresh code capture (scanjobno or a typed job number); a re-check keeps the earlier image
            result_images["code"] = _save_result_image("code", code.image)
        now = datetime.now().astimezone()
        report_id = _write_report(code, thread, "Hercules", "hercules", now, attempt)
        pending = _note_thread_outcome(code, thread.passed, thread.result["state"], attempt)
    # The reply follows the station verdict: threadok only for a GO (identified part AND thread present).
    reply = cfg["thread_ok_reply"] if overall(code, thread) == "GO" else cfg["thread_nok_reply"]
    return reply, _payload(code, thread, "Hercules", "hercules", now, report_id, _elapsed_ms(started),
                           attempt, pending, result_images)


State.hercules.set_handlers(ready=hercules_ready, scan=hercules_scan, thread=hercules_thread)


@router.get("/api/station/ready")
def station_ready() -> dict:
    """Startup progress (the UI and the browser launcher wait for ``ready``)."""
    return startup_status()


@router.get("/api/station/mode")
def station_mode() -> dict:
    return _station_mode()


@router.post("/api/station/bypass")
def station_bypass(body: BypassRequest) -> dict:
    if not State.settings.check_password(body.password):
        raise HTTPException(status_code=403, detail="Invalid password")
    with State.inspect_lock:
        State.settings.set_bypass_code_reader(body.enabled)
        State.job_number = None
        State.last_scan = None
        _clear_recheck("bypass toggled")
    logging.getLogger("station").info("2D reader bypass %s", "ON" if body.enabled else "OFF")
    return _station_mode()


@router.post("/api/station/job")
def station_job(body: JobRequest) -> dict:
    if not _bypass():
        raise HTTPException(status_code=400, detail="Job number entry is only used when the 2D reader is bypassed")
    job = _clean_job(body.job_number)
    with State.inspect_lock:
        if job and job != State.job_number:
            _clear_recheck("new job number")
        State.job_number = job
    return _station_mode()


@router.post("/api/station/recheck/clear")
def station_recheck_clear() -> dict:
    with State.inspect_lock:
        _clear_recheck("operator pressed New part")
        State.last_scan = None                          # an unpaired Hercules scan belongs to the old part too
    return _station_mode()


@router.get("/api/config/hercules")
def get_hercules_config() -> dict:
    return State.hercules.config


@router.post("/api/config/hercules")
async def set_hercules_config(body: dict) -> dict:
    try:
        cfg = State.settings.set_hercules({**State.hercules.config, **body})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return await State.hercules.apply_config(cfg)


@router.get("/api/hercules/status")
def hercules_status() -> dict:
    return State.hercules.status()


# ------------------------------------------------------------------ reports (PDF)
class DirectoryRequest(BaseModel):
    directory: Optional[str] = None


@router.get("/api/report/directory")
def get_report_directory() -> dict:
    return {"directory": str(State.settings.get_report_directory()), "default": str(config.PDF_DIR),
            "structure": "<directory>/<YYYY>/<MM>/<DD>/<GO|NO_GO>/<part>_<HHMMSS>.pdf"}


@router.post("/api/report/set-directory")
def set_report_directory(body: DirectoryRequest) -> dict:
    try:
        path = State.settings.set_report_directory(body.directory)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "directory": str(path)}


def _browse_folder(initial: str, title: str = "Select report folder") -> Optional[str]:
    import tkinter
    from tkinter import filedialog
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        chosen = filedialog.askdirectory(parent=root, initialdir=initial, mustexist=False,
                                         title=title)
    finally:
        root.destroy()
    return chosen or None


@router.post("/api/report/browse-directory")
def browse_report_directory() -> dict:
    """Open the native folder picker on the station PC (the server runs on the same machine)."""
    try:
        chosen = _browse_folder(str(State.settings.get_report_directory()))
    except Exception as exc:
        raise HTTPException(status_code=501,
                            detail=f"Folder picker unavailable here, type the path instead ({exc})") from exc
    return {"directory": chosen}


@router.get("/api/reports")
def reports(limit: int = 50) -> list[dict]:
    return State.reports.recent(limit)


@router.get("/api/reports/by-part/{decoded_number:path}")  # job numbers may contain "/"
def reports_by_part(decoded_number: str) -> list[dict]:
    return State.reports.by_part(decoded_number)


@router.get("/api/reports/file/{report_id:path}")
def report_file(report_id: str):
    try:
        path = State.reports.resolve(report_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Report not found") from exc
    return FileResponse(path, media_type="application/pdf", filename=path.name,
                        content_disposition_type="inline")


# ------------------------------------------------------------------ result images folder
@router.get("/api/result-images/directory")
def get_result_images_directory() -> dict:
    folder = State.settings.get_result_images_directory()
    modified: dict[str, str] = {}
    for filename in _RESULT_FILES.values():            # stat only: never opens or locks the file
        try:
            stamp = (folder / filename).stat().st_mtime
        except OSError:
            continue
        modified[filename] = datetime.fromtimestamp(stamp).astimezone().isoformat(timespec="seconds")
    with _state_lock:
        pending = sorted(entry["path"].name for entry in _locked.values())
    return {"directory": str(folder),
            "default": str(config.RESULT_IMAGES_DIR),
            "files": list(_RESULT_FILES.values()),
            "modified": modified,      # last write time of each result file (stat; tells a UI whether a catch-up landed)
            "pending": pending}        # names a viewer is holding open; they catch up when it is closed


@router.get("/api/result-images/latest/{role}")
def latest_result_image(role: str):
    """The newest result JPEG for a camera, served from memory — reading it never locks the file.

    A viewer that keeps ``code_result.jpg`` / ``thread_result.jpg`` open blocks the station from
    overwriting them. Anyone who just needs the latest image can open this URL instead (the
    ``Cache-Control: no-store`` header keeps browsers from showing an older copy, and ``X-Saved-At``
    says when that image was produced, so an old picture cannot pass for a new one). Before the first
    inspection of this process it falls back to the file on disk.
    """
    _role(role)
    saved_at = None
    with _state_lock:
        data = _LATEST_RESULT.get(role)
        saved_at = _LATEST_SAVED_AT.get(role)
    if data is None:
        path = State.settings.get_result_images_directory() / _RESULT_FILES[role]
        try:
            data = path.read_bytes()
            saved_at = saved_at or datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(
                timespec="seconds")
        except OSError as exc:
            raise HTTPException(status_code=404, detail="no result image has been saved yet") from exc
    headers = {"Cache-Control": "no-store"}
    if saved_at:
        headers["X-Saved-At"] = saved_at
    return Response(content=data, media_type="image/jpeg", headers=headers)


_RESULT_VIEW_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Latest result images</title>
<style>
  body { margin: 0; background: #0f1115; color: #e6e8ec; font: 14px/1.4 system-ui, "Segoe UI", sans-serif; }
  main { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; padding: 12px; min-height: 100vh; box-sizing: border-box; }
  @media (max-width: 820px) { main { grid-template-columns: 1fr; } }
  section { background: #171a21; border: 1px solid #262a34; border-radius: 8px; padding: 10px; display: flex; flex-direction: column; }
  h2 { margin: 0 0 8px; font-size: 13px; font-weight: 600; letter-spacing: .04em; text-transform: uppercase; color: #9aa3b2; }
  img { width: 100%; height: auto; border-radius: 4px; background: #000; }
  .st { margin-top: 6px; font-size: 12px; color: #7d8798; }
</style>
</head>
<body>
<main>
  <section>
    <h2>2D code camera &mdash; code_result.jpg</h2>
    <img id="code" alt="Latest 2D code result">
    <div class="st" id="code-st">waiting for the first image&hellip;</div>
  </section>
  <section>
    <h2>Thread camera &mdash; thread_result.jpg</h2>
    <img id="thread" alt="Latest thread result">
    <div class="st" id="thread-st">waiting for the first image&hellip;</div>
  </section>
</main>
<script>
  var roles = ["code", "thread"];
  var busy = {};
  function show(role, text) { document.getElementById(role + "-st").textContent = text; }
  function refresh(role) {
    if (busy[role]) return;                        // one request in flight per camera
    busy[role] = true;
    var img = document.getElementById(role);
    fetch("/api/result-images/latest/" + role + "?t=" + Date.now(), { cache: "no-store" })
      .then(function (res) {
        if (res.status === 404) { show(role, "no result image yet"); return null; }
        if (!res.ok) { throw new Error("HTTP " + res.status); }
        var saved = res.headers.get("X-Saved-At") || "";
        return res.blob().then(function (blob) { return { blob: blob, saved: saved }; });
      })
      .then(function (out) {
        if (!out) return;
        var url = URL.createObjectURL(out.blob);
        var old = img.getAttribute("data-url");
        img.src = url;
        img.setAttribute("data-url", url);
        if (old) URL.revokeObjectURL(old);
        // the time the station produced the image, never the poll time: a stale image must not look fresh
        show(role, out.saved ? "image saved at " + out.saved.slice(11, 19) : "updated " + new Date().toLocaleTimeString());
      })
      .catch(function () {
        show(role, img.getAttribute("data-url") ? "station not answering" : "no result image yet");
      })
      .then(function () { busy[role] = false; });
  }
  roles.forEach(refresh);
  setInterval(function () { roles.forEach(refresh); }, 2000);
</script>
</body>
</html>
"""


@router.get("/api/result-images/view")
def result_images_view():
    """Self-refreshing page of the latest result images, for anyone who watches the results on screen.

    An image viewer (Photos, the Explorer preview pane) shows the image it opened and does not reload it
    when the station overwrites the file; this page fetches the newest JPEG every 2 seconds and never
    holds the file open. Point the operator's browser at http://127.0.0.1:8000/api/result-images/view.
    """
    return HTMLResponse(content=_RESULT_VIEW_HTML, headers={"Cache-Control": "no-store"})


@router.post("/api/result-images/set-directory")
def set_result_images_directory(body: DirectoryRequest) -> dict:
    try:
        path = State.settings.set_result_images_directory(body.directory)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"success": True, "directory": str(path)}


@router.post("/api/result-images/browse-directory")
def browse_result_images_directory() -> dict:
    try:
        chosen = _browse_folder(str(State.settings.get_result_images_directory()), "Select result images folder")
    except Exception as exc:
        raise HTTPException(status_code=501,
                            detail=f"Folder picker unavailable here, type the path instead ({exc})") from exc
    return {"directory": chosen}
