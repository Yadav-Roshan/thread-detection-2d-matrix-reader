# Why the 2D code sometimes stopped reading — measurements (Dec 2026)

Customer complaint: *"the application sometimes reads the 2D code and suddenly stops reading on the same
part at the same distance and place"* — now with a fixture, so position, distance and lighting geometry
are constant.

## Where the evidence came from

`data/New-Bugs/` holds 27 inspection reports from the station: 19 filed as `UNREAD_...pdf` (2D code NOT
READ) and 8 as `<part>_<HHMMSS>.pdf` (read, for two part numbers). Each PDF embeds the code-camera frame
it was judged on, so the frames the reader failed on were decoded again offline:

- 19 failing frames, 8 good frames, all 1000x562 (the PDF downscale of the 1280x720 capture).
- The mark sits in the *same place* in every frame: median box `(497, 306, 78, 68)`, spread ≤ 2 px in
  y/w/h. The fixture claim is true — position was never the variable.

**These frames are customer data and are not in the repository** (`data/New-Bugs/` is gitignored). The
counts below therefore cannot be reproduced from a clean clone; they can be re-measured by extracting
the images from those reports again, which is what the script in "Reproducing" does when the folder is
present.

## Finding 1 — the reader ran out of time before it ran out of ideas

The old `decode_array` built 124 preprocessing variants × 4 manual rotations = **496 zxing calls** per
image, and shared one 4 s deadline across all of them. Measured on a real failing frame, the deadline
expired after **36 calls, all from its cheap fast-variant set** (12 variants, 1.0-2.0x upscaling). It
never reached the transforms that work — the old set had no unsharp mask at all, and nothing after the
first few variants was ever tried. Whether a part read therefore depended on the first few milliseconds
of a marginal variant, i.e. on sensor noise:

| | old reader | now |
|---|---|---|
| Calls before the deadline | 36 of 496 | whole ladder, per-stage budgets |
| Failed frames recovered | 3 / 19 | 8 / 19 with a remembered position, 7 / 19 full-frame |
| Good frames read | 8 / 8 | 8 / 8 |
| Median read time (good part) | 0.10 – 4 s | **50–100 ms** end to end (decoder alone ~10 ms) |

Two other measured costs were pure waste: zxing was asked to decode *every* symbology (49 ms vs
**23 ms** restricted to Data Matrix) and every variant was rotated manually although `try_rotate=True`
already does it (4x the calls for the same answer).

## Finding 2 — which preprocessing actually works

The winner on real station frames is an **unsharp mask at 2-3x upscaling** (7 of the 10 frames that
decode at all). Plain upscaling, CLAHE and Otsu never decoded a failed frame; a plain adaptive threshold
at native scale is what finds a mark whose position is not known yet (0.34 s for a whole 1280x720 frame).
Both are now in the ladder, in measured order.

## Finding 3 — most "not read" captures were simply bad captures

Of the 19 failing frames, **11 cannot be decoded by any preprocessing tried** (16 transforms × 5 scales,
long deadlines); the other 8 decode with the ladder in this build. The 11 are not decoder problems:

| group | count | mean brightness | clipped pixels | sharpness at the mark |
|---|---|---|---|---|
| good reads | 8 | 96-131 | 0.1-2.4 % | **506-670** |
| soft / out of focus | 9 | 82-94 | 0 % | **262-494** |
| too dark | 4 | 72-78 | 0 % | 282-318 |
| blown out | 6 | 123-168 | 2.1-10.9 % | 444-494 |

(sharpness = variance of the Laplacian at 2x, code region, reference width 1000 px)

The 17:42-17:44 reports are all in the blown-out group and the 11:42-11:58 ones in the dark group, which
points at the light level changing over the shift — consistent with auto-exposure or ambient light, not
with the decoder. **Inferred, not proven**: the frames show the effect, not its cause.

So the fix is on the capture side: the code camera is read from up to three captures within the time
budget, each a new frame decoded as it arrives (the retry waits longer than one camera frame), and a
failed read reports the measured reason ("code out of focus", "frame too dark", "glare on the part")
instead of the generic "check focus/lighting/ROI". The blur threshold is
relative to a rolling baseline of the sharpness this station reaches on successful reads, because the
absolute numbers depend on the lens, the working distance and the light of that particular machine.

## Finding 4 — result images silently kept the old picture (Windows file locks)

`os.replace()` into the result-image folder fails with `WinError 5` while another process holds the
target open — an image viewer, the Explorer preview pane, a PDF viewer — or when the file has the
read-only attribute. Reproduced locally:

```
replace FAILED while held open -> PermissionError [WinError 5] Access is denied
replace FAILED on read-only    -> PermissionError [WinError 5] Access is denied
```

That exception was caught and logged as a warning, so from the operator's side the feature "stopped
working" the moment he opened the file. The writer now retries the atomic replace, then rewrites the file
in place (allowed while a reader shares the handle), verifies the size it wrote, and reports the outcome
in the inspection payload (`result_images`). With the 2D reader bypassed the code image used to be skipped
altogether — it is now annotated with the typed job number and written as well.

## Finding 5 — startup blocked before it answered anything

Measured (no cameras attached): **9.7 s** from process start to the first `/api/health` response —
3.4 s of imports, 2.5 s unpickling the model, ~6 s of camera warm-up inside the lifespan, and nothing
printed in between (hence the blank console). The server now answers immediately and loads the model and
opens the cameras in a background thread, printing a line per stage; the browser opens as soon as the
server answers, and the page shows its own starting banner until `/api/station/ready` says the station is
usable. A camera that has only sent black warm-up frames is not "ready", and `isready` on the Hercules
link says no until a real frame is there.

## Reproducing

```bash
uv run python -m pytest tests/test_customer_fixes_2026_12.py -v
uv run python -m src.inspection.matrix_reader data/2D-Code/Snapshot000000.jpg --seconds 5
```

The customer-frame counts are not reproducible from a clean clone: the frames live in the reports under
`data/New-Bugs/`, which is customer data and is gitignored. Re-measuring them means extracting the
embedded images from those PDFs again and decoding them with `decode_array` (a one-off script was used
for this work; the repository ships no such tool).

## What an independent review of this fix changed

An independent review (Claude, on the full diff) found one real blocker and several gaps. All fixed,
each with a regression test:

- **Blocker — a remembered position outlived its frame size.** The box was stored but not the frame
  size it was measured on, and it was never rescaled. If the code camera came back at a lower
  resolution (reconnect, another device picked) a box near the right or bottom edge cropped outside
  the image, OpenCV raised `cv2.error`, and because only `DecodeError` was handled every subsequent
  CHECK returned HTTP 500 — permanently, since the hint is only rewritten after a *successful* read.
  The hint now carries its frame size, is rescaled and clipped, impossible boxes are dropped, and a
  degenerate crop can only cost one candidate.
- **A read-only viewer really can beat the write.** Opening with read-sharing only blocks both the
  atomic replace and the in-place rewrite. The writer now falls back to a numbered copy
  (`code_result_1.jpg`) and reports it, so there is always a fresh image instead of a stale one.
- **The Hercules line still skipped the code image on a bypass.** `manual_code_step` had no frame
  there, so `code_result.jpg` never updated on that path even after the fix. It now captures and
  saves, and the payload carries the annotated frame.
- **Stage budgets could leave 31% unused** and a hint suppressed the candidate-window search
  entirely. The last stage now takes whatever is left, and the window stage runs whenever nothing
  else found the mark.
- **Per-capture budgets adapt to what the station knows about itself.** With no sharpness baseline yet, a
  clean capture gets 75 % of the remaining time so a retry stays possible; once the station has measured its
  own baseline a clean capture takes all of it, because a clean frame that fails needs the time and another
  capture of the same part will not help. A suspect capture always splits the budget with the next one.
- **"Ready" on a black warm-up frame.** Opening a camera without waiting for a frame made startup
  fast but let a `threadpresence` in the first seconds average black frames into a false NOK. Ready
  now waits briefly (`CAMERA_WARMUP_S`, default 6 s) for a real frame - the HTTP port still answers
  immediately.
- Smaller: the browser now opens when startup *fails* instead of waiting 180 s; camera opens are
  serialised against a UI device listing; each re-initialisation reports its own timings.

### Second review, before publishing

A second review of the finished change set blocked the release again, on two things that first round had
missed. Both were real and both are fixed:

- **A configured ROI stopped being a limit.** The rewritten reader searched the ROI first and then the
  whole frame, so a code outside the ROI — a label, the next part — could become the part's identity and
  name its report. On a poka-yoke that is a safety setting, not a hint. Reproduced with an ROI at
  `(0,500,300,200)` that does not contain the mark: the old code decoded the part number anyway. The ROI
  is a hard boundary again, remembered boxes are clipped into it, and there is a test for it.
- **"A real frame" meant "any frame".** `_wait_for_first_frames` only checked that a frame existed, and a
  warming borescope's black frame is a frame, so `ready` appeared immediately; nothing on the inspection
  path consulted it either. Now `WebcamCamera.has_real_frame()` rejects black warm-up frames (accepting a
  genuinely dark scene after the warm-up window), `/api/station/ready` and `isready` both use it, and the
  retry path pulls a *newer* frame instead of re-reading a 4.6 fps buffer.
- Also from that round: the startup warning for a camera that did not open now survives "ready" instead of
  disappearing with the banner; `CODE_READ_CAPTURES` is actually used; a failed `os.utime` no longer marks
  a successful write as failed; stale numbered copies are cleaned up; and the release notes were corrected
  (the old reader had no unsharp mask at all, the count is 8/19 with a hint and 7/19 without, and the
  9.66 s "before" figure was measured on a machine with cameras configured but not attached).

### Third review, same evening

Two more blockers, both real, both fixed:

- **`isready` could say no forever on a dark scene.** `hercules_ready` used a strict black-frame test with
  no grace period, while `/api/station/ready` had one — so a borescope looking into an unlit bore would
  keep the Hercules link at `readyno` indefinitely, which v1.4.1 never did. Both now share
  `is_usable_frame(frame, opened_for)`, so a dark scene counts once the camera has been open for
  `CAMERA_WARMUP_S`.
- **`code_result.jpg` still went stale on a bypassed Hercules line without `scanjobno`.** `_hercules_part`
  builds the part identity from the typed job number on that path, and passed no frame; the thread check
  saved only the thread image. It now captures the code frame there too and saves both.
- Also: picking a camera no longer sets `ready=True` (it would have hidden a failed startup), `ready_s` is
  null while not ready, the candidate-window stage divides the remaining time across the windows still to
  try, the startup frame wait outlasts the dark-scene grace, and the "distinct captures" / "sharpest first"
  wording matches what the code does.

### Fourth review, and the seam behind all of them

Eight of the ten blockers across these reviews had one cause: startup used to hold the port until the
cameras delivered a real frame, and this rewrite made startup non-blocking. Every consumer of "the station
is up" then had to be told to check for a real frame instead — `ready`, `isready`, `/api/inspect`,
`/api/inspect/recheck`, `scanjobno`, `threadpresence`. Missing one meant a warm-up frame could be scored:
a black frame goes through the shipped model as `NOT_VISIBLE`, i.e. `threadnok`, a NO-GO PDF, and a part
kept for re-check.

They now all go through `is_usable_frame(frame, opened_for)` on the frame about to be inspected, with a test
per path, and a dark scene counts once the camera has been open for `CAMERA_WARMUP_S`. The thread verdict
judges the exact frame it is about to score; the code check judges the code camera's current frame and then
reads a fresh one, where the worst case is a `noread` rather than a false NOK. A new readiness consumer must
use the same helper — that is the rule this seam taught.

Also from that round: the live read was measuring the same capture twice (`capture_quality.assess`), about
30 ms per capture; `read_code` now accepts the measurement from its caller.
