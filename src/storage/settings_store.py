"""JSON-backed station settings: ROIs, detection gates, SETUP password hash."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from src.core import config
from src.inspection.thread_classifier import DetectionParams

_lock = threading.Lock()
ROI_KEYS = ("x", "y", "width", "height")


def _read(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def normalize_roi(value: Any) -> dict | None:
    """None / missing / zero-size → None (use full frame). Otherwise a validated int ROI."""
    if not value:
        return None
    try:
        roi = {key: int(round(float(value[key]))) for key in ROI_KEYS}
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("ROI needs numeric x, y, width, height") from exc
    if roi["width"] <= 0 or roi["height"] <= 0:
        return None
    if roi["x"] < 0 or roi["y"] < 0:
        raise ValueError("ROI x and y must be ≥ 0")
    return roi


def roi_tuple(roi: dict | None) -> tuple[int, int, int, int] | None:
    return None if roi is None else tuple(roi[key] for key in ROI_KEYS)  # type: ignore[return-value]


def clamp_roi(roi: dict | None, width: int, height: int) -> tuple[int, int, int, int] | None:
    """Clip a saved ROI to the actual frame; fall back to full frame if nothing remains."""
    if roi is None:
        return None
    x, y = min(roi["x"], width - 1), min(roi["y"], height - 1)
    w, h = min(roi["width"], width - x), min(roi["height"], height - y)
    if w < 16 or h < 16:
        return None
    return (x, y, w, h)


class SettingsStore:
    def __init__(self, directory: Path | None = None):
        self.dir = Path(directory or config.CONFIG_DIR)

    @property
    def _rois_path(self) -> Path:
        return self.dir / "rois.json"

    @property
    def _detection_path(self) -> Path:
        return self.dir / "detection.json"

    @property
    def _auth_path(self) -> Path:
        return self.dir / "auth.json"

    # ROIs
    def get_rois(self) -> dict:
        data = _read(self._rois_path, {})
        return {"code": normalize_roi(data.get("code")), "thread": normalize_roi(data.get("thread"))}

    def set_rois(self, data: dict) -> dict:
        rois = {"code": normalize_roi(data.get("code")), "thread": normalize_roi(data.get("thread"))}
        with _lock:
            _write(self._rois_path, rois)
        return rois

    # Camera assignment (reopened at startup)
    def get_cameras(self) -> dict:
        data = _read(self.dir / "cameras.json", {})
        return {role: (int(data[role]) if isinstance(data.get(role), int) else None) for role in ("code", "thread")}

    def set_cameras(self, active: dict) -> None:
        with _lock:
            _write(self.dir / "cameras.json", {role: active.get(role) for role in ("code", "thread")})

    # Report directory (PDFs: <dir>/<YYYY>/<MM>/<DD>/<GO|NO_GO>/...)
    @staticmethod
    def _validate_directory(directory: str | None, default: Path, what: str) -> tuple[Path, bool]:
        text = (directory or "").strip().strip('"')
        path = Path(text).expanduser() if text else Path(default)
        if text and not path.is_absolute():
            raise ValueError(f"{what} must be an absolute path, e.g. D:/Reports")
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / ".write_test"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
        except OSError as exc:
            raise ValueError(f"Cannot write to {path}: {exc.strerror or exc}") from exc
        return path, bool(text)

    def get_report_directory(self) -> Path:
        value = _read(self.dir / "report_config.json", {}).get("output_directory")
        return Path(value) if value else Path(config.PDF_DIR)

    def set_report_directory(self, directory: str | None) -> Path:
        path, custom = self._validate_directory(directory, config.PDF_DIR, "Report directory")
        with _lock:
            data = _read(self.dir / "report_config.json", {})
            data["output_directory"] = str(path) if custom else None
            _write(self.dir / "report_config.json", data)
        return path

    # Result images folder (latest code_result.jpg + thread_result.jpg, overwritten every run)
    def get_result_images_directory(self) -> Path:
        value = _read(self.dir / "report_config.json", {}).get("result_images_directory")
        return Path(value) if value else Path(config.RESULT_IMAGES_DIR)

    def set_result_images_directory(self, directory: str | None) -> Path:
        path, custom = self._validate_directory(directory, config.RESULT_IMAGES_DIR, "Result images folder")
        with _lock:
            data = _read(self.dir / "report_config.json", {})
            data["result_images_directory"] = str(path) if custom else None
            _write(self.dir / "report_config.json", data)
        return path

    # Remembered code position + the sharpness this station achieves on a good part.
    # A fixed fixture never moves the mark, so the last good position is a reliable hint (a full-frame
    # search becomes a ~10 ms crop read), and a rolling sharpness baseline is what makes the capture
    # quality check meaningful on a machine whose lens/lighting differs from the one it was tuned on.
    @property
    def _hint_path(self) -> Path:
        return self.dir / "code_hint.json"

    def get_code_hint(self) -> dict | None:
        data = _read(self._hint_path, {})
        box, frame = data.get("box"), data.get("frame")
        if not (isinstance(box, list) and len(box) == 4 and isinstance(frame, list) and len(frame) == 2):
            return None
        return {"box": [int(v) for v in box], "frame": [int(v) for v in frame],
                "text": data.get("text"), "baseline": float(data.get("baseline") or 0.0),
                "updated": data.get("updated")}

    def code_hint_box(self) -> tuple[int, int, int, int] | None:
        hint = self.get_code_hint()
        return tuple(hint["box"]) if hint else None  # type: ignore[return-value]

    def sharpness_baseline(self) -> float | None:
        hint = self.get_code_hint()
        baseline = hint["baseline"] if hint else 0.0
        return baseline or None

    def _update_hint(self, **changes) -> dict:
        with _lock:
            data = _read(self._hint_path, {})
            data.update({k: v for k, v in changes.items() if v is not None})
            _write(self._hint_path, data)
        return data

    def set_code_hint(self, box, frame, text: str | None = None) -> dict:
        return self._update_hint(box=[int(v) for v in box], frame=[int(v) for v in frame], text=text,
                                 updated=datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def note_sharpness(self, score: float) -> float:
        """Fold the sharpness of a successful read into the station baseline (slow EMA).

        Only successful reads feed it, so it describes "what this station achieves when it works".
        """
        with _lock:
            data = _read(self._hint_path, {})
            previous = float(data.get("baseline") or 0.0)
            baseline = score if previous <= 0 else 0.9 * previous + 0.1 * score
            data["baseline"] = round(max(1.0, baseline), 2)
            _write(self._hint_path, data)
        return data["baseline"]

    # Station mode (persisted across restarts)
    def get_bypass_code_reader(self) -> bool:
        return bool(_read(self.dir / "station.json", {}).get("bypass_code_reader", False))

    def set_bypass_code_reader(self, enabled: bool) -> bool:
        with _lock:
            data = _read(self.dir / "station.json", {})
            data["bypass_code_reader"] = bool(enabled)
            _write(self.dir / "station.json", data)
        return bool(enabled)

    # Hercules link
    def get_hercules(self) -> dict:
        from src.outputs.hercules_server import normalize_config
        try:
            return normalize_config(_read(self.dir / "hercules.json", {}))
        except ValueError:
            return normalize_config({})

    def set_hercules(self, data: dict) -> dict:
        from src.outputs.hercules_server import normalize_config
        cfg = normalize_config(data)
        with _lock:
            _write(self.dir / "hercules.json", cfg)
        return cfg

    # Detection gates
    # Values that were the factory defaults in earlier versions. A saved value equal to one of
    # these was never chosen by an engineer, so it follows the current (safer) default instead.
    _OLD_DETECTION_DEFAULTS = {
        "min_ridge_area": (75000.0,),
        "min_ridge_band_px": (120.0, 180.0),
        "min_purity": (0.40,),
        "min_classifier_margin": (0.25,),
        "max_novelty": (1.0, 2.0),
    }
    DETECTION_SCHEMA = 2

    def get_detection(self) -> DetectionParams:
        data = _read(self._detection_path, {})
        if data and data.get("_schema") != self.DETECTION_SCHEMA:
            migrated = {k: v for k, v in data.items()
                        if not k.startswith("_") and float(v) not in self._OLD_DETECTION_DEFAULTS.get(k, ())}
            params = DetectionParams.from_mapping(migrated)
            with _lock:
                _write(self._detection_path, {**params.as_dict(), "_schema": self.DETECTION_SCHEMA})
            return params
        return DetectionParams.from_mapping({k: v for k, v in data.items() if not k.startswith("_")})

    def set_detection(self, data: dict) -> DetectionParams:
        unknown = set(data) - set(DetectionParams().as_dict())
        if unknown:
            raise ValueError(f"Unknown detection parameter(s): {', '.join(sorted(unknown))}")
        params = DetectionParams.from_mapping({**self.get_detection().as_dict(), **data})
        values = params.as_dict()
        if any(v < 0 for v in values.values()):
            raise ValueError("Detection parameters must be non-negative")
        if values["min_purity"] > 1:
            raise ValueError("min_purity must be between 0 and 1")
        with _lock:
            _write(self._detection_path, {**values, "_schema": self.DETECTION_SCHEMA})
        return params

    # Auth (sha256, same scheme as cut-mark-station)
    def _hash(self) -> str:
        return _read(self._auth_path, {}).get("password_hash") or config.DEFAULT_PASSWORD_HASH

    def check_password(self, password: str) -> bool:
        return hashlib.sha256(password.encode()).hexdigest() == self._hash()

    def change_password(self, old: str, new: str) -> tuple[bool, str]:
        if not self.check_password(old):
            return False, "Old password is incorrect"
        if len(new) < 6:
            return False, "New password must be at least 6 characters"
        with _lock:
            _write(self._auth_path, {"password_hash": hashlib.sha256(new.encode()).hexdigest()})
        return True, "Password changed successfully"
