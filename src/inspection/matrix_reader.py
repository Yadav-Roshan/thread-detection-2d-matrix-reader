"""ROI-based Data Matrix reader for low-resolution borescope images."""
from __future__ import annotations

import argparse
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

import cv2
import numpy as np
import zxingcpp

# Only Data Matrix is accepted, and only it is asked for: zxing otherwise scans every symbology,
# which measured ~2x slower per call on the same station image (49 ms -> 23 ms at 2x upscale).
_DATA_MATRIX = getattr(getattr(zxingcpp, "BarcodeFormat", None), "DataMatrix", None)

# Transform ladders, in the order measured to work on the real station frames (see docs/DECODE_NOTES.md):
# an unsharp mask at 2-3x upscaling is what makes a dot-peened / laser-etched mark decodable; plain
# upscaling, CLAHE and Otsu decoded none of the failed frames on their own.
_CROP_LADDER: tuple[tuple[float, str], ...] = (
    (2.0, "unsharp"), (1.5, "unsharp"), (3.0, "unsharp"), (3.0, "raw"), (5.0, "unsharp"),
    (1.5, "raw"), (2.0, "raw"), (3.0, "clahe"), (4.0, "raw"), (3.0, "otsu"), (3.0, "adaptive"),
    (5.0, "raw"), (4.0, "clahe"), (5.0, "clahe"), (6.0, "unsharp"), (2.0, "adaptive"),
    (2.0, "clahe"), (4.0, "otsu"), (3.0, "invert"),
)
# A plain adaptive threshold at native scale is what finds an unmarked-position code in the whole
# frame (measured: 0.34 s on a 1280x720 frame), so it sits early here.
_FRAME_LADDER: tuple[tuple[float, str], ...] = (
    (1.0, "raw"), (1.0, "adaptive"), (1.5, "unsharp"), (1.5, "adaptive"),
    (2.0, "unsharp"), (1.5, "raw"), (2.0, "adaptive"), (2.0, "raw"), (1.5, "clahe"), (1.5, "otsu"),
)
# How the total time budget is shared between stages, so a slow stage can never starve the later
# ones. The old reader spent its whole 4 s budget on 9 of its 124 variants and gave up. The last
# stage always takes whatever is left, so no budget is ever returned unused.
_STAGE_SHARE: dict[str, float] = {"hint": 0.5, "roi": 0.5, "frame": 0.35, "window": 0.5}
_STAGE_SHARE_NO_HINT: dict[str, float] = {"frame": 0.45, "window": 1.0}


@dataclass(frozen=True)
class DecodeResult:
    text: str
    format: str
    source: str
    roi: tuple[int, int, int, int]
    scale: float
    preprocessing: str
    # The code's own quad in *original* image coordinates (None when the decoder reports none).
    # Remembered so the next read can start from where the mark was, and used to draw it.
    box: Optional[tuple[int, int, int, int]] = None


class DecodeError(RuntimeError):
    pass


# ------------------------------------------------------------------ helpers
def _gray(image: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image


def _unsharp(gray: np.ndarray, sigma: float, amount: float = 1.7) -> np.ndarray:
    """Unsharp mask: restores the module edges that cubic upscaling smears."""
    return cv2.addWeighted(gray, amount, cv2.GaussianBlur(gray, (0, 0), sigma), 1 - amount, 0)


def _transform(gray: np.ndarray, name: str, scale: float) -> np.ndarray:
    up = gray if scale == 1.0 else cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    if name == "raw":
        return up
    if name == "unsharp":
        return _unsharp(up, 1.2 * scale)
    if name == "clahe":
        return cv2.createCLAHE(clipLimit=3.0, tileGridSize=(8, 8)).apply(up)
    if name == "otsu":
        return cv2.threshold(up, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
    if name == "adaptive":
        block = max(3, int(round(31 * scale)) | 1)
        if block >= min(up.shape[:2]):
            return up
        return cv2.adaptiveThreshold(up, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, block, 2)
    if name == "invert":
        return 255 - up
    raise ValueError(f"Unknown transform {name}")


def _ladder(crop: np.ndarray, order: Sequence[tuple[float, str]]) -> Iterable[tuple[str, np.ndarray, float]]:
    gray = _gray(crop)
    for scale, name in order:
        yield f"{name}@{scale:g}", _transform(gray, name, scale), scale


def _validate_roi(roi: tuple[int, int, int, int], shape: tuple[int, ...]) -> tuple[int, int, int, int]:
    if len(roi) != 4 or any(int(v) != v for v in roi):
        raise ValueError("ROI must be four integer values: x y width height")
    x, y, w, h = map(int, roi)
    height, width = shape[:2]
    if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > width or y + h > height:
        raise ValueError(f"ROI {(x, y, w, h)} is outside image bounds {(width, height)}")
    return x, y, w, h


def _read_barcodes(image: np.ndarray):
    if _DATA_MATRIX is None:                      # older zxing-cpp without a format selector
        return zxingcpp.read_barcodes(image, try_rotate=True, try_downscale=True)
    return zxingcpp.read_barcodes(image, try_rotate=True, try_downscale=True, formats=_DATA_MATRIX)


def _box_from(barcode, scale: float, offset: tuple[int, int]) -> Optional[tuple[int, int, int, int]]:
    """The decoded quad back in original-image pixels (defensive: not every backend reports one)."""
    position = getattr(barcode, "position", None)
    if position is None:
        return None
    try:
        points = (position.top_left, position.top_right, position.bottom_right, position.bottom_left)
        xs = [float(p.x) / scale + offset[0] for p in points]
        ys = [float(p.y) / scale + offset[1] for p in points]
    except Exception:
        return None
    x0, y0 = int(round(min(xs))), int(round(min(ys)))
    return x0, y0, max(1, int(round(max(xs))) - x0), max(1, int(round(max(ys))) - y0)


def _decode_crop(crop: np.ndarray, deadline: float, offset: tuple[int, int],
                 order: Sequence[tuple[float, str]] = _CROP_LADDER):
    """Try the transform ladder on one crop. Returns (text, scale, preprocessing, box)."""
    for preprocessing, variant, scale in _ladder(crop, order):
        if time.monotonic() >= deadline:
            return None
        # zxing rotates itself (try_rotate): rotating here as well was 4x the work for the same answer.
        for barcode in _read_barcodes(variant):
            if not barcode.text or str(getattr(barcode, "format", "")).replace(" ", "").lower() != "datamatrix":
                continue
            return barcode.text, scale, preprocessing, _box_from(barcode, scale, offset)
    return None


def _candidate_windows(image: np.ndarray, limit: int = 6) -> list[tuple[int, int, int, int]]:
    """Square windows ranked by Data-Matrix-like texture (dense, high-contrast module edges)."""
    gray = _gray(image)
    height, width = gray.shape
    energy = cv2.morphologyEx(gray, cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8)).astype(np.float32)
    integral = cv2.integral(energy)
    windows: list[tuple[float, tuple[int, int, int, int]]] = []
    for size in sorted({int(min(height, width) * f) for f in (0.35, 0.5, 0.7)}):
        if size < 48:
            continue
        stride = max(16, size // 4)
        for y in range(0, height - size + 1, stride):
            for x in range(0, width - size + 1, stride):
                total = integral[y + size, x + size] - integral[y, x + size] - integral[y + size, x] + integral[y, x]
                windows.append((float(total) / size ** 1.5, (x, y, size, size)))
    windows.sort(key=lambda item: -item[0])
    chosen: list[tuple[int, int, int, int]] = []
    for _, win in windows:
        x, y, s, _ = win
        if all(abs(x - cx) > s // 3 or abs(y - cy) > s // 3 for cx, cy, _, _ in chosen):
            chosen.append(win)
        if len(chosen) >= limit:
            break
    return chosen


def pad_box(box: Sequence[int], shape: tuple[int, ...], pad: float = 0.45) -> tuple[int, int, int, int]:
    """A crop around a remembered code box, padded so a small shift in the fixture still fits."""
    x, y, w, h = (int(v) for v in box[:4])
    px, py = int(round(pad * w)), int(round(pad * h))
    height, width = shape[:2]
    x0, y0 = max(0, x - px), max(0, y - py)
    x1, y1 = min(width, x + w + px), min(height, y + h + py)
    return x0, y0, max(1, x1 - x0), max(1, y1 - y0)


def scale_box(box: Sequence[int], frame: Sequence[int], shape: tuple[int, ...]) -> tuple[int, int, int, int]:
    """A box remembered for another frame size (a camera can come back at a different resolution)."""
    sx = shape[1] / max(1, int(frame[0]))
    sy = shape[0] / max(1, int(frame[1]))
    x, y, w, h = (int(v) for v in box[:4])
    return int(round(x * sx)), int(round(y * sy)), max(1, int(round(w * sx))), max(1, int(round(h * sy)))


def _hint_crops(hints: Sequence, shape: tuple[int, ...]) -> list[tuple[int, int, int, int]]:
    """Crops around boxes a previous read found, rescaled to this frame and clipped to it.

    A hint is either a bare box or ``{"box": (...), "frame": (width, height)}`` where ``frame`` is
    the size the box was saved at. The size matters: the camera can come back at another resolution
    after a reconnect, or another device gets picked, and a box from a 1280-wide frame is simply off
    the right edge of a 640-wide one. Cropping outside the image makes OpenCV raise, which used to
    turn every later CHECK into a 500 with no way out but deleting the remembered position.
    """
    height, width = shape[:2]
    crops: list[tuple[int, int, int, int]] = []
    for hint in hints or ():
        box, frame = hint, None
        if isinstance(hint, Mapping):
            box, frame = hint.get("box"), hint.get("frame")
        try:
            x, y, w, h = (int(v) for v in box[:4])          # type: ignore[index]
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        if frame is not None:
            try:
                fw, fh = int(frame[0]), int(frame[1])       # type: ignore[index]
            except (TypeError, ValueError, IndexError):
                fw = fh = 0
            if fw > 0 and fh > 0:
                x, y, w, h = scale_box((x, y, w, h), (fw, fh), shape)
        if x >= width or y >= height or x + w <= 0 or y + h <= 0:
            continue                                        # cannot overlap this frame at all
        crops.append(pad_box((x, y, w, h), shape))
    return crops


def _clip_crop(box: tuple[int, int, int, int], limit: tuple[int, int, int, int]) -> tuple[int, int, int, int] | None:
    """The part of ``box`` inside ``limit`` (None when that is too small to decode)."""
    x0, y0 = max(box[0], limit[0]), max(box[1], limit[1])
    x1 = min(box[0] + box[2], limit[0] + limit[2])
    y1 = min(box[1] + box[3], limit[1] + limit[3])
    if x1 - x0 < 16 or y1 - y0 < 16:
        return None
    return x0, y0, x1 - x0, y1 - y0


# ------------------------------------------------------------------ entry points
def decode_array(
    image: np.ndarray,
    roi: tuple[int, int, int, int] | None = None,
    source: str = "upload",
    max_seconds: float = 3.0,
    hints: Sequence | None = None,
) -> DecodeResult:
    """Decode a Data Matrix.

    ``roi``   - optional region of interest; ``None`` searches the whole frame. When it is set, it is a
    hard limit: nothing outside it is ever decoded, so a second code in view (a label, the next part)
    cannot become the part's identity.
    ``hints`` - candidate boxes tried *first*: either ``(x, y, w, h)`` or
    ``{"box": (...), "frame": (width, height)}`` where ``frame`` is the frame size the box was
    measured on (see :func:`_hint_crops`). With a fixed fixture the mark never moves, so a hint turns
    a full-frame search into one crop read - measured 10-100 ms against 170-340 ms.

    The time budget is split between stages so a slow stage cannot starve the rest; the last stage
    always takes whatever is left.
    """
    if max_seconds <= 0:
        raise ValueError("max_seconds must be positive")
    deadline = time.monotonic() + max_seconds
    if image is None or image.ndim not in (2, 3):
        raise ValueError("image must be a decoded 2D or 3D array")
    if getattr(image, "size", 0) == 0:
        raise DecodeError("the frame is empty")
    if image.ndim == 2:
        image = cv2.cvtColor(image, cv2.COLOR_GRAY2BGR)
    height, width = image.shape[:2]
    full = (0, 0, width, height)
    x, y, w, h = _validate_roi(roi, image.shape) if roi is not None else full

    stages: list[tuple[str, list[tuple[int, int, int, int]]]] = []
    limited = roi is not None                     # an ROI is a hard boundary, not a head start
    if hints:
        crops = _hint_crops(hints, image.shape)
        if limited:                               # a remembered box may reach outside the ROI
            crops = [clipped for clipped in (_clip_crop(crop, (x, y, w, h)) for crop in crops) if clipped]
        if crops:
            stages.append(("hint", crops))
    if limited:
        stages.append(("roi", [(x, y, w, h)]))
    else:
        stages.append(("frame", [full]))
        windows = _candidate_windows(image)
        if windows:
            stages.append(("window", windows))

    shares = _STAGE_SHARE if any(stage == "hint" for stage, _ in stages) else _STAGE_SHARE_NO_HINT
    for position, (stage, windows) in enumerate(stages):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        share = 1.0 if position == len(stages) - 1 else shares.get(stage, 0.25)
        stage_deadline = min(deadline, time.monotonic() + max(0.05, remaining * share))
        order = _FRAME_LADDER if stage == "frame" else _CROP_LADDER
        for index, (ax, ay, aw, ah) in enumerate(windows):
            now = time.monotonic()
            if now >= stage_deadline:
                break
            crop = image[ay:ay + ah, ax:ax + aw]
            if crop.size == 0 or min(crop.shape[:2]) < 8:
                continue
            # Windows are candidates, not certainties: split what is left across the ones still to try,
            # so a busy but code-free region cannot swallow the stage and nothing is left unused.
            window_deadline = min(stage_deadline,
                                  now + max(0.05, (stage_deadline - now) / max(1, len(windows) - index)))
            try:
                found = _decode_crop(crop, window_deadline, (ax, ay), order)
            except cv2.error as exc:      # a degenerate crop must cost one candidate, never the check
                logging.getLogger("station.reader").debug("crop %s not decodable: %s", (ax, ay, aw, ah), exc)
                continue
            if found:
                text, scale, preprocessing, box = found
                return DecodeResult(text=text, format="DataMatrix", source=source, roi=(ax, ay, aw, ah),
                                    scale=scale, preprocessing=preprocessing, box=box)
    where = f"ROI {roi}" if roi is not None else "the full frame"
    raise DecodeError(f"No Data Matrix decoded from {where} within {max_seconds:g}s")


def decode_image(path: str | Path, roi: tuple[int, int, int, int] | None = None,
                 max_seconds: float = 3.0) -> DecodeResult:
    path = Path(path)
    image = cv2.imread(str(path), cv2.IMREAD_COLOR)
    if image is None:
        raise FileNotFoundError(f"Could not read image: {path}")
    return decode_array(image, roi, str(path), max_seconds=max_seconds)


def decode_directory(directory: str | Path, rois: Mapping[str, tuple[int, int, int, int]]) -> dict[str, DecodeResult]:
    directory = Path(directory)
    results: dict[str, DecodeResult] = {}
    for name, roi in rois.items():
        results[name] = decode_image(directory / name, roi)
    return results


def _parse_roi(values: list[str]) -> tuple[int, int, int, int]:
    if len(values) != 4:
        raise argparse.ArgumentTypeError("ROI requires x y width height")
    try:
        return tuple(map(int, values))  # type: ignore[return-value]
    except ValueError as exc:
        raise argparse.ArgumentTypeError("ROI values must be integers") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description="Decode a Data Matrix from a supplied image")
    parser.add_argument("image", type=Path, nargs="?", help="image to decode")
    parser.add_argument("--roi", nargs=4, metavar=("X", "Y", "W", "H"), required=False)
    parser.add_argument("--batch", type=Path, help="JSON file: {image_name: [x,y,w,h]}")
    parser.add_argument("--seconds", type=float, default=3.0, help="time budget per image")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    args = parser.parse_args()
    if args.batch:
        config = json.loads(args.batch.read_text(encoding="utf-8"))
        directory = Path(config.get("directory", args.batch.parent))
        raw_rois = config.get("rois", config)
        rois = {name: tuple(values) for name, values in raw_rois.items()}
        output = {name: decode_image(directory / name, roi, max_seconds=args.seconds).__dict__
                  for name, roi in rois.items()}
    elif args.image:
        output = decode_image(args.image, tuple(map(int, args.roi)) if args.roi else None,
                              max_seconds=args.seconds).__dict__
    else:
        parser.error("provide IMAGE [--roi X Y W H], or --batch FILE")
    print(json.dumps(output, indent=None if args.json else 2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
