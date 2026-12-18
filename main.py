"""CamShaft 2D Matrix & Thread Inspection station — FastAPI backend that also serves the built UI."""
from __future__ import annotations

import logging
import threading
import time
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from src.core import config
from src.core.logger import setup_logging
from src.server.routes import State, begin_startup, get_classifier, router, set_startup

log = setup_logging()
log_ready = logging.getLogger("station.startup")


def _wait_for_first_frames(roles: list[str], timeout: float) -> list[str]:
    """Roles still without a frame after ``timeout`` seconds.

    A camera that has only just opened still sends black warm-up frames. ``require_frame=False``
    makes startup fast, but declaring the station "ready" on a black frame means a threadpresence in
    the first seconds averages black and answers a false NOK - so wait briefly for a real frame.
    """
    deadline = time.monotonic() + timeout
    missing = list(roles)
    while missing and time.monotonic() < deadline:
        missing = [role for role in missing if not State.cameras.has_real_frame(role)]
        if missing:
            time.sleep(0.1)
    return missing


def _background_init() -> None:
    """Load the model and open the cameras *after* the server is listening.

    Startup used to do all of this inside the lifespan: ~2.5 s to unpickle the model plus up to 9 s
    per camera waiting for its first frame, all before the first HTTP response — and with nothing
    printed in between, which is what the blank console on the shop floor was.
    """
    try:
        begin_startup()
        set_startup("loading thread model", "from " + str(config.MODEL_PATH))
        started = time.perf_counter()
        get_classifier()
        set_startup("thread model ready", f"{State.classifier_path} in {time.perf_counter() - started:.1f}s")

        targets = []
        saved = State.settings.get_cameras()
        for role, env_index in (("code", config.CODE_CAMERA_INDEX), ("thread", config.THREAD_CAMERA_INDEX)):
            index = int(env_index) if env_index not in (None, "") else saved.get(role)
            if index is not None:
                targets.append((role, index))
        if not targets:
            set_startup("ready", "no cameras configured — pick them on the feed", ready=True)
            return

        set_startup("opening cameras", ", ".join(f"{role} #{index}" for role, index in targets))
        opened: list[str] = []
        failed: list[str] = []
        # One after the other: the manager holds its lock while connecting, so parallel threads would
        # queue on it anyway - and this way a device listing from the UI cannot race the open.
        for role, index in targets:
            if State.cameras.get(role) is not None:
                # The operator picked a camera while we were starting: keep their choice.
                log_ready.info("startup: %s camera already open - keeping the operator's choice", role)
                opened.append(role)
                continue
            ok, message = State.cameras.select(role, index, require_frame=False)
            log_ready.info("startup: %s camera: %s", role, message)
            (opened if ok else failed).append(role)

        if opened:
            set_startup("waiting for the first frames", ", ".join(opened))
            # The wait must outlast the dark-scene grace, or the last camera would be cut off just
            # before its frame would have counted.
            silent = _wait_for_first_frames(opened, config.CAMERA_WARMUP_S + 1.5)
            for role in silent:
                log_ready.warning("startup: %s camera opened but sent no usable frame within %.1fs",
                                  role, config.CAMERA_WARMUP_S)
            failed.extend(silent)
            opened = [role for role in opened if role not in silent]

        if failed:
            detail = f"cameras ready, but {', '.join(failed)} did not open — check the cable"
            # Usable (the operator can pick cameras), but the operator must keep seeing why: a warning
            # stays in the UI after "ready" instead of vanishing with the starting banner.
            set_startup("ready", detail, ready=True, warning=detail)
        else:
            set_startup("ready", "all cameras open", ready=True)
    except Exception as exc:  # a broken startup must be visible, not a silent hang
        log_ready.exception("startup failed: %s", exc)
        set_startup("startup failed", str(exc), error=str(exc))


@asynccontextmanager
async def lifespan(_: FastAPI):
    log.info("station starting: %s (data folder: %s)", config.BASE_DIR, config.DATA_DIR)
    State.shutting_down = False              # a fresh run: an earlier shutdown (in-process restart) is over
    threading.Thread(target=_background_init, name="station-init", daemon=True).start()
    # Bound on this loop (fast) so the operator line keeps its Hercules link while the rest starts.
    await State.hercules.apply_config(State.settings.get_hercules())
    hstat = State.hercules.status()
    log.info("startup: Hercules %s", f"listening on {hstat['bind_host']}:{hstat['port']}" if hstat["listening"]
             else ("disabled" if not hstat["enabled"] else f"error: {hstat['last_error']}"))
    log.info("startup: reports -> %s", State.settings.get_report_directory())
    log.info("startup: 2D reader %s", "BYPASSED (job number entry)" if State.settings.get_bypass_code_reader() else "active")
    yield
    State.shutting_down = True
    await State.hercules.stop()
    State.cameras.shutdown()


app = FastAPI(title="CamShaft 2D Matrix & Thread Inspection", version="2.0.0", lifespan=lifespan)
app.include_router(router)

if (config.FRONTEND_OUT / "_next").exists():
    app.mount("/_next", StaticFiles(directory=config.FRONTEND_OUT / "_next"), name="next-static")


@app.get("/{path:path}", include_in_schema=False)
def frontend(path: str = ""):
    if path.startswith("api/"):
        raise HTTPException(status_code=404, detail="Not found")
    if not (config.FRONTEND_OUT / "index.html").exists():
        raise HTTPException(status_code=503, detail="Frontend not built: cd frontend && npm install && npm run build")
    requested = (config.FRONTEND_OUT / path).resolve()
    if path and requested.is_file() and config.FRONTEND_OUT.resolve() in requested.parents:
        return FileResponse(requested)
    return FileResponse(config.FRONTEND_OUT / "index.html")


def _port_free(host: str, port: int) -> bool:
    import socket
    with socket.socket() as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _open_browser_when_ready(url: str) -> None:
    """Open the UI as soon as the server answers, not when startup finishes.

    The window used to appear only after the model and the cameras were up, so the operator stared at
    nothing for seconds. The page now shows its own "Starting the station" banner, so the earliest
    possible window is the better one - and it still opens when startup fails.
    """
    import json
    import threading
    import urllib.request
    import webbrowser

    def wait_and_open():
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(url + "api/station/ready", timeout=1) as response:
                    status = json.loads(response.read().decode("utf-8"))
                elapsed = time.monotonic() - started
                webbrowser.open(url)
                log.info("station answered in %.1fs - browser opened (ready=%s, stage=%s)",
                         elapsed, status.get("ready"), status.get("stage"))
                return
            except Exception:
                pass
            time.sleep(0.1)
        webbrowser.open(url)                              # never leave the operator without a window
        log.error("station did not answer in time - opening the UI anyway")

    started = time.monotonic()
    threading.Thread(target=wait_and_open, daemon=True).start()


def run_application() -> None:
    url = f"http://{'127.0.0.1' if config.HOST in ('0.0.0.0', '') else config.HOST}:{config.PORT}/"
    if not _port_free(config.HOST, config.PORT):
        log.error("Port %s is already in use - the station is probably already running. Opening %s",
                  config.PORT, url)
        if config.OPEN_BROWSER:
            import webbrowser
            webbrowser.open(url)
        return
    if config.OPEN_BROWSER:
        _open_browser_when_ready(url)
    log.info("Starting station on %s — the model and the cameras load in the background", url)
    uvicorn.run(app, host=config.HOST, port=config.PORT, reload=False, log_config=None, loop="asyncio")


if __name__ == "__main__":
    run_application()
