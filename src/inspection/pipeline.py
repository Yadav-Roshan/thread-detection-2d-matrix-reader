"""Inspection pipeline: read the 2D code, then verify thread presence, then GO / NO-GO."""
from __future__ import annotations

import base64
import time
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence

import cv2
import numpy as np

from src.inspection import capture_quality
from src.inspection.capture_quality import FrameQuality
from src.inspection.matrix_reader import DecodeError, decode_array
from src.inspection.thread_classifier import DetectionParams, ThreadClassifier, ThreadDecision, crop_roi

TEAL, GREEN, RED, AMBER = (136, 148, 13), (74, 163, 22), (38, 38, 220), (11, 158, 245)


@dataclass
class CodeOutcome:
    passed: bool
    text: str | None
    format: str | None
    message: str
    roi: tuple[int, int, int, int] | None
    frame: np.ndarray | None = None                  # the capture the verdict refers to
    box: tuple[int, int, int, int] | None = None     # where the mark was found (remembered for next time)
    quality: dict = field(default_factory=dict)      # capture quality of that frame
    attempts: int = 1                                # captures tried


def _read_one(frame: np.ndarray, roi, hints, max_seconds: float):
    return decode_array(frame, roi, "capture", max_seconds=max_seconds, hints=hints)


def read_code(
    frames: np.ndarray | Sequence[np.ndarray],
    roi: tuple[int, int, int, int] | None = None,
    hints: Sequence | None = None,
    baseline: float | None = None,
    max_seconds: float = 4.0,
    quality: FrameQuality | None = None,
) -> CodeOutcome:
    """Decode the 2D code from one capture or a burst (best quality first).

    Every capture is tried until one decodes; when none does, the reason comes from the capture
    quality of the best frame (out of focus / too dark / glare) instead of a generic "not readable".
    ``quality`` lets a caller that has already assessed a single frame hand the result in, so a live
    capture is not measured twice (about 30 ms of the read).
    """
    candidates = [frames] if isinstance(frames, np.ndarray) else [f for f in frames if f is not None]
    if not candidates:
        return CodeOutcome(False, None, None, "No camera frame available", roi)
    deadline = time.monotonic() + max_seconds
    if quality is not None and len(candidates) == 1:
        scored = [(quality, candidates[0])]
    else:
        scored = capture_quality.order(candidates, roi, baseline)
    last: CodeOutcome | None = None
    for position, (quality, frame) in enumerate(scored, start=1):
        remaining = deadline - time.monotonic()
        if remaining <= 0 and last is not None:
            break
        try:
            result = _read_one(frame, roi, hints, max(0.05, remaining))
        except DecodeError:
            last = CodeOutcome(False, None, None, "", result_roi(roi, frame), frame=frame,
                               quality=quality.as_dict(), attempts=position)
            continue
        return CodeOutcome(True, result.text, result.format, "Decoded", result.roi, frame=frame,
                           box=result.box, quality=quality.as_dict(), attempts=position)
    quality = scored[0][0]
    where = "ROI" if roi else "frame"
    detail = quality.message or "check focus/lighting/ROI"
    return CodeOutcome(False, None, None, f"2D code not readable in {where} — {detail}",
                       result_roi(roi, scored[0][1]), frame=scored[0][1],
                       quality=quality.as_dict(), attempts=len(candidates))


def result_roi(roi, frame):
    return roi if roi else (0, 0, frame.shape[1], frame.shape[0])


def read_code_retry(
    fetch: Callable[[], Optional[np.ndarray]],
    roi_for: Callable[[np.ndarray], tuple[int, int, int, int] | None] | None = None,
    hints: Sequence | None = None,
    baseline: float | None = None,
    budget: float = 4.0,
    captures: int = 3,
    retry_gap: float = 0.25,
) -> CodeOutcome:
    """Capture-and-read loop: take a frame, decode it, and only if that fails take another one.

    A good part therefore costs a single frame (~10 ms with the remembered position), while a part
    the camera needs a moment to expose/focus gets another chance instead of a NO-GO.
    """
    deadline = time.monotonic() + budget
    captures = max(1, captures)
    tried: list[CodeOutcome] = []
    for index in range(captures):
        frame = fetch()
        if frame is None:
            break
        roi = roi_for(frame) if roi_for else None
        quality = capture_quality.assess(frame, roi, baseline)
        remaining = max(0.05, deadline - time.monotonic())
        # How much of the budget this capture gets. Measured: a frame the station calls clean that fails
        # to decode needs the whole budget (the slow recoverable frames take 3-4 s), and another capture
        # of the same clean part will not help - so once a baseline exists, a clean capture takes it all.
        # Without a baseline nothing can be called blurry, so a retry is reserved (75 %) in case this
        # frame is the soft one. A suspect capture splits evenly: the next capture is the better bet.
        if index == captures - 1:
            share = remaining
        elif quality.verdict == capture_quality.GOOD:
            share = remaining if baseline else min(remaining, max(0.5, remaining * 0.75))
        else:
            share = min(remaining, max(0.25, remaining / (captures - index)))
        outcome = read_code([frame], roi, hints, baseline, max_seconds=share, quality=quality)
        outcome.attempts = index + 1
        if outcome.passed:
            return outcome
        tried.append(outcome)
        if time.monotonic() >= deadline - 0.1:
            break
        # A borescope runs at ~4.6 fps (217 ms a frame), so a 50 ms gap would decode the same picture
        # again. Wait long enough that the next capture really is a new one.
        time.sleep(min(retry_gap, max(0.0, deadline - time.monotonic() - 0.05)))
    if not tried:
        return CodeOutcome(False, None, None, "2D code camera not connected", None)
    rank = {"GOOD": 0, "BLURRY": 1, "GLARE": 2, "DARK": 3}
    tried.sort(key=lambda o: (rank.get(o.quality.get("verdict", "DARK"), 3), -o.quality.get("score", 0)))
    best = tried[0]
    best.message = f"{best.message} (best of {len(tried)} captures)"
    best.attempts = len(tried)
    return best


def _data_url(image: np.ndarray, max_width: int = 1280) -> str:
    if image.shape[1] > max_width:
        scale = max_width / image.shape[1]
        image = cv2.resize(image, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii") if ok else ""


def _ensure_bgr(image: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(image, cv2.COLOR_GRAY2BGR) if image.ndim == 2 else image


def _fit_scale(text: str, font: int, thickness: int, max_w: int, max_h: int) -> float:
    """Largest font scale whose rendered text fits inside max_w x max_h (no artificial floor or cap)."""
    (w1, h1), base1 = cv2.getTextSize(text, font, 1.0, thickness)
    return max(0.1, min(max_w / max(w1, 1), max_h / max(h1 + base1, 1)))


def _banner_layout(label: str, font: int, thickness: int, w: int, h: int) -> tuple[list[str], float, int]:
    """(lines, scale, band height): one line in a band of 14% of the height, or - when the text is limited by
    the image width (long codes on narrow / small frames) - two lines in a taller band (22%)."""
    max_w = int(w * 0.94) - 2 * (thickness + 2)           # room for the shadow at both ends
    band1 = max(40, int(h * 0.14))
    one = _fit_scale(label, font, thickness, max_w, band1 - 2 * int(band1 * 0.15))
    if len(label) < 10:
        return [label], one, band1
    cut = len(label) // 2
    if " " in label:                                      # prefer a word break near the middle
        cut = min((i for i, c in enumerate(label) if c == " "), key=lambda i: abs(i - cut))
    lines = [label[:cut].strip(), label[cut:].strip()]
    band2 = max(60, int(h * 0.22))
    line_h = int((band2 - 2 * int(band2 * 0.10)) * 0.45)
    two = min(_fit_scale(line, font, thickness, max_w, line_h) for line in lines)
    return (lines, two, band2) if two > one * 1.2 else ([label], one, band1)


def annotate_code(image: np.ndarray, roi, outcome: CodeOutcome, manual: bool = False) -> np.ndarray:
    """Full-frame annotated image (same pixel size as input so the UI can overlay ROIs), with the decoded
    number in a large full-width banner (green = read, amber = typed job number, red = not read) that stays
    legible when the image is shown small on the operator screen or in the PDF. Text size scales with the
    image (no fixed cap), long codes wrap to two lines on narrow frames, and the banner moves to the top
    when the code ROI sits in the bottom band so it never hides the code."""
    vis = _ensure_bgr(image).copy()
    h, w = vis.shape[:2]
    colour = AMBER if manual else (GREEN if outcome.passed else RED)
    box = outcome.box if outcome.passed and outcome.box else (outcome.roi if outcome.passed else roi)
    show_box = bool(box) and tuple(box) != (0, 0, w, h)
    label = outcome.text if (outcome.passed and outcome.text) else "2D CODE NOT READ"
    font, thickness = cv2.FONT_HERSHEY_DUPLEX, max(2, min(w, h) // 300)
    lines, scale, band_h = _banner_layout(label, font, thickness, w, h)
    top = h - band_h
    if show_box and box[1] + box[3] > top and box[1] >= band_h:
        top = 0                                           # ROI in the bottom band: banner at the top
    overlay = vis.copy()
    cv2.rectangle(overlay, (0, top), (w, top + band_h), colour, -1)
    vis = cv2.addWeighted(overlay, 0.88, vis, 0.12, 0)    # solid, slightly translucent banner
    if show_box:
        x, y, bw, bh = box
        cv2.rectangle(vis, (x, y), (x + bw, y + bh), colour, max(3, w // 320))
    sizes = [cv2.getTextSize(line, font, scale, thickness) for line in lines]
    line_h = max(th + base for (_, th), base in sizes)
    gap = int(line_h * 0.15) if len(lines) > 1 else 0
    block = line_h * len(lines) + gap * (len(lines) - 1)
    y0 = top + (band_h - block) // 2
    for i, (line, ((tw, th), base)) in enumerate(zip(lines, sizes)):
        tx = (w - tw) // 2
        ty = y0 + i * (line_h + gap) + th
        shadow = max(1, thickness // 2 + 1)
        cv2.putText(vis, line, (tx + shadow, ty + shadow), font, scale, (0, 0, 0), thickness + 2, cv2.LINE_AA)
        cv2.putText(vis, line, (tx, ty), font, scale, (255, 255, 255), thickness, cv2.LINE_AA)
    return vis


def annotate_thread(image: np.ndarray, roi, decision: ThreadDecision) -> np.ndarray:
    """Clean result image: the camera frame as captured, with only the ROI box (if one is set)
    coloured by the verdict. No segmentation mask or markers are drawn on the operator image."""
    vis = _ensure_bgr(image).copy()
    if roi:
        x, y, w, h = roi
        colour = GREEN if decision.passed else (AMBER if decision.state == "NOT_VISIBLE" else RED)
        cv2.rectangle(vis, (x, y), (x + w, y + h), colour, 3)
    return vis


@dataclass
class CodeStep:
    result: dict          # code_result payload
    decoded_number: str | None
    image: np.ndarray | None  # annotated full frame (None when the 2D reader is bypassed)
    box: tuple[int, int, int, int] | None = None   # where the mark was decoded
    quality: dict = field(default_factory=dict)    # capture quality of the frame used


@dataclass
class ThreadStep:
    result: dict          # thread_result payload
    passed: bool
    image: np.ndarray


MANUAL_FORMAT = "Job number (manual)"


def manual_code_step(job_number: str, frame: np.ndarray | None = None) -> CodeStep:
    """2D reader bypassed: the operator-entered job number stands in for the decoded part number.
    The code camera frame is still annotated and saved, so the latest result image keeps up."""
    outcome = CodeOutcome(True, job_number, MANUAL_FORMAT,
                          "2D reader bypassed — job number entered by operator", None)
    return CodeStep(
        result={"passed": True, "text": job_number, "format": MANUAL_FORMAT,
                "message": "2D reader bypassed — job number entered by operator"},
        decoded_number=job_number,
        image=annotate_code(frame, None, outcome, manual=True) if frame is not None else None,
    )


def run_code_step(
    frames: np.ndarray | Sequence[np.ndarray],
    roi,
    hints: Sequence | None = None,
    baseline: float | None = None,
) -> CodeStep:
    code = read_code(frames, roi, hints, baseline)
    frame: np.ndarray | None = code.frame
    if frame is None:
        frame = frames[0] if isinstance(frames, (list, tuple)) else frames
    return CodeStep(
        result={"passed": code.passed, "text": code.text, "format": code.format, "message": code.message,
                "attempts": code.attempts},
        decoded_number=code.text,
        image=annotate_code(frame, roi, code) if frame is not None else None,
        box=code.box,
        quality=code.quality,
    )


def run_code_retry_step(
    fetch: Callable[[], Optional[np.ndarray]],
    roi_for: Callable[[np.ndarray], tuple[int, int, int, int] | None] | None = None,
    hints: Sequence | None = None,
    baseline: float | None = None,
    budget: float = 4.0,
    captures: int = 3,
) -> CodeStep:
    """Live capture: read the code from a burst of frames, one frame at a time."""
    outcome = read_code_retry(fetch, roi_for, hints, baseline, budget=budget, captures=captures)
    frame = outcome.frame
    roi = roi_for(frame) if (frame is not None and roi_for is not None) else None
    return CodeStep(
        result={"passed": outcome.passed, "text": outcome.text, "format": outcome.format,
                "message": outcome.message, "attempts": outcome.attempts},
        decoded_number=outcome.text,
        image=annotate_code(frame, roi, outcome) if frame is not None else None,
        box=outcome.box,
        quality=outcome.quality,
    )


def run_thread_step(frame: np.ndarray, roi, classifier: ThreadClassifier, params: DetectionParams) -> ThreadStep:
    crop_roi(frame, roi)  # validates ROI bounds early
    decision = classifier.predict(frame, roi, params)
    return ThreadStep(
        result={
            "passed": decision.passed,
            "state": decision.state,
            "confidence": round(decision.confidence, 4),
            "message": decision.message,
            "evidence": decision.evidence,
        },
        passed=decision.passed,
        image=annotate_thread(frame, roi, decision),
    )


def overall(code: CodeStep | None, thread: ThreadStep) -> str:
    return "GO" if code is not None and code.result["passed"] and thread.passed else "NO_GO"


def to_data_url(image: np.ndarray) -> str:
    return _data_url(image)
