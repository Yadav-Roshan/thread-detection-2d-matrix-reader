"""Capture quality: says *why* a 2D code could not be read, in terms an operator can act on.

Measured on the 27 real station reports (19 "not read", 8 "read", see docs/DECODE_NOTES.md), the
frames that failed were never a decoder problem: the mark itself was soft, dark or blown out.
Sharpeness at the code region separated reads from failures cleanly (Laplacian variance at 2x on a
1000 px wide frame: reads 506-670, failures 262-494), so the reader keeps a rolling baseline of the
sharpness it achieves on good parts and reports how far a bad capture is below it.

Thresholds are deliberately expressed relative to that baseline: the station's own lens, working
distance and lighting set the absolute numbers, and a fixed threshold would be wrong on another
machine.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional, Sequence

import cv2
import numpy as np

REFERENCE_WIDTH = 1000          # metrics are measured at this width so they do not follow camera resolution
DARK_MEAN = 80.0                # measured failures: mean 72-78; soft-but-lit frames: 82-94
GLARE_CLIPPED = 0.06            # share of blown-out pixels; good frames measured 0.1-2.4 %
BLUR_RATIO = 0.72               # a frame this much softer than the station baseline is out of focus
PAD = 0.35                      # padding around the code box, in box units

GOOD, DARK, GLARE, BLURRY = "GOOD", "DARK", "GLARE", "BLURRY"


@dataclass(frozen=True)
class FrameQuality:
    """Quality of one capture, and the operator-facing reason when it is not usable."""
    score: float                # sharpness proxy (Laplacian variance at 2x, reference width)
    mean: float                 # mean brightness 0-255
    clipped: float              # share of pixels at/over 250
    verdict: str                # GOOD | DARK | GLARE | BLURRY
    message: str = ""

    @property
    def usable(self) -> bool:
        return self.verdict == GOOD

    def as_dict(self) -> dict:
        return {"score": round(self.score, 1), "mean": round(self.mean, 1),
                "clipped": round(self.clipped, 3), "verdict": self.verdict, "message": self.message}


_ADVICE = {
    DARK: "frame too dark — switch the ring light on / raise the exposure, or move the probe out of shadow",
    GLARE: "glare on the part — tilt the light or the probe so the code is not blown out",
    BLURRY: "code out of focus — clean the lens and set the working distance, then CHECK again",
}


def _region(frame: np.ndarray, roi: Optional[Sequence[int]], shape: tuple[int, ...]) -> np.ndarray:
    height, width = shape[:2]
    if roi:
        x, y, w, h = (int(v) for v in roi[:4])
        px, py = int(round(PAD * w)), int(round(PAD * h))
        x0, y0 = max(0, x - px), max(0, y - py)
        x1, y1 = min(width, x + w + px), min(height, y + h + py)
        if x1 - x0 >= 16 and y1 - y0 >= 16:
            return frame[y0:y1, x0:x1]
    # No known code position yet: the middle half of the frame, where a fixtured mark sits.
    return frame[height // 4:height - height // 4, width // 4:width - width // 4]


def sharpness(frame: np.ndarray, roi: Optional[Sequence[int]] = None) -> float:
    """Focus proxy of the code region: Laplacian variance at 2x, normalised to the reference width."""
    if frame is None or frame.size == 0:
        return 0.0
    patch = _region(frame, roi, frame.shape)
    gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY) if patch.ndim == 3 else patch
    if gray.shape[1] < 8 or gray.shape[0] < 8:
        return 0.0
    scale = REFERENCE_WIDTH / gray.shape[1]
    up = cv2.resize(gray, None, fx=2.0 * scale, fy=2.0 * scale,
                    interpolation=cv2.INTER_CUBIC if scale >= 1 else cv2.INTER_AREA)
    return float(cv2.Laplacian(up, cv2.CV_64F).var())


def assess(frame: np.ndarray, roi: Optional[Sequence[int]] = None,
           baseline: Optional[float] = None) -> FrameQuality:
    """Judge one capture. ``baseline`` = sharpness the station normally achieves on a good part."""
    patch = _region(frame, roi, frame.shape)
    gray = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY) if patch.ndim == 3 else patch
    mean = float(gray.mean()) if gray.size else 0.0
    clipped = float((gray >= 250).mean()) if gray.size else 0.0
    score = sharpness(frame, roi)
    if mean <= DARK_MEAN:
        verdict = DARK
    elif clipped >= GLARE_CLIPPED:
        verdict = GLARE
    elif baseline and baseline > 0 and score < BLUR_RATIO * baseline:
        verdict = BLURRY
    else:
        verdict = GOOD
    return FrameQuality(score=score, mean=mean, clipped=clipped, verdict=verdict,
                        message="" if verdict == GOOD else _ADVICE[verdict])


_RANK = {GOOD: 0, BLURRY: 1, GLARE: 2, DARK: 3}


def order(frames: Iterable[np.ndarray], roi: Optional[Sequence[int]] = None,
          baseline: Optional[float] = None) -> list[tuple[FrameQuality, np.ndarray]]:
    """Frames with their quality, best first: sharpest and best exposed, unusable ones last.

    The reader uses this to try the capture most likely to decode first; a burst never gets averaged
    together, because a blurred frame must not be blended into a sharp one.
    """
    scored = [(assess(frame, roi, baseline), frame) for frame in frames if frame is not None]
    scored.sort(key=lambda item: (_RANK[item[0].verdict], -item[0].score))
    return scored


def best(frames: Iterable[np.ndarray], roi: Optional[Sequence[int]] = None,
         baseline: Optional[float] = None) -> tuple[Optional[np.ndarray], FrameQuality]:
    """Highest-quality frame of a burst (sharpest first, unusable ones last)."""
    scored = order(frames, roi, baseline)
    if not scored:
        return None, FrameQuality(0.0, 0.0, 0.0, DARK, _ADVICE[DARK])
    return scored[0][1], scored[0][0]
