# CamShaft 2D Matrix & Thread Inspection — API contract

Backend: FastAPI on `http://127.0.0.1:8000`, serves the static Next.js export from `frontend/out`.
All paths are same-origin (frontend uses relative URLs via `apiUrl()`).

Two camera roles: `code` (2D Data Matrix camera) and `thread` (thread bore camera).
ROI = `{ "x": int, "y": int, "width": int, "height": int }` in **natural image pixels**.

## Cameras (server-side OpenCV, like cut-mark-station)

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/camera/devices` | – | `{ devices: [{index, label, width, height}], active: {code: int\|null, thread: int\|null} }` |
| POST | `/api/camera/select` | `{ role: "code"\|"thread", index: int }` | `{ success: bool, message: str, active: {...} }` |
| POST | `/api/camera/release` | `{ role }` | `{ success, active }` |
| GET | `/api/camera/{role}/stream` | – | MJPEG `multipart/x-mixed-replace` (use as `<img src>`) |
| GET | `/api/camera/{role}/status` | – | `{ connected: bool, index: int\|null, width: int, height: int }` |
| POST | `/api/camera/{role}/save-frame` | – | `{ success, path, filename }` |

## Configuration (SETUP)

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/config/rois` | – | `{ code: ROI\|null, thread: ROI\|null }` |
| POST | `/api/config/rois` | `{ code: ROI\|null, thread: ROI\|null }` | same as GET |
| GET | `/api/config/detection` | – | `DetectionParams` |
| POST | `/api/config/detection` | `DetectionParams` | `DetectionParams` |
| GET | `/api/config/detection-defaults` | – | `DetectionParams` |
| POST | `/api/auth/login` | `{ password }` | `{ success, message }` |
| POST | `/api/auth/change-password` | `{ old_password, new_password }` | `{ success, message }` |

`DetectionParams`:
```json
{
  "min_ridge_area": 75000,      // native px² of tangential thread ridges needed for PRESENT
  "min_ridge_band_px": 180,     // radial depth of the ridge zone (far view → small)
  "min_purity": 0.45,           // share of fine texture that is thread-ordered (0–1)
  "min_ridge_density": 0.26,    // ridge share of the ring zone (part faces / scenes stay below)
  "min_classifier_margin": 0.0, // SVM margin needed for PRESENT
  "max_novelty": 2.0           // reject views unlike training bores (hand, wrong scene)
}
```

## Inspection

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/api/inspect` | JSON `{ operator: str }` — LIVE: grabs a frame from both server cameras, uses saved ROIs, writes PDF | `InspectionResult` |
| POST | `/api/inspect/offline` | multipart `code_image`, `thread_image`, `operator` (SETUP → Offline test; saved ROIs applied; writes PDF) | `InspectionResult` |

`InspectionResult`:
```json
{
  "timestamp": "ISO-8601",
  "operator": "Ravi",
  "mode": "online" | "offline" | "hercules",
  "overall_result": "GO" | "NO_GO",
  "decoded_number": "ABC123" | null,
  "code_result": { "passed": true, "text": "ABC123", "format": "DataMatrix", "message": "Decoded" },
  "thread_result": {
    "passed": true,
    "state": "PRESENT" | "ABSENT" | "NOT_VISIBLE",
    "message": "...",
    "evidence": { "ridge_area": 120000, "ridge_band_px": 300, "purity": 0.7, "symmetry": 8, "coverage": 1, "classifier_margin": 1.2, "novelty": 0.6 }
  },
  "code_image": "data:image/jpeg;base64,...",   // full-frame annotated capture
  "thread_image": "data:image/jpeg;base64,...", // full-frame annotated capture
  "report_id": "2026/11/01/GO/ABC123_130405.pdf",   // null if PDF failed
  "report_url": "/api/reports/file/2026/11/01/GO/ABC123_130405.pdf"
}
```
GO only if the code decoded **and** thread state is PRESENT. A failed decode is still reported (decoded_number `null`) and is NO_GO.
Errors: 400 bad input, 503 when a required camera isn't connected (`detail` explains which).

## Reports (PDF files — no database)

Same scheme as cut-mark-station — date-wise, then verdict-wise:
`<report directory>/<YYYY>/<MM>/<DD>/<GO|NO_GO>/<part>_<HHMMSS>.pdf` (part = decoded 2D number, `UNREAD` if not read).
The report directory is chosen in SETUP → Reports.

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/reports?limit=50` | – | `ReportRecord[]` newest first (scans the current report directory) |
| GET | `/api/reports/by-part/{decoded_number}` | – | `ReportRecord[]` |
| GET | `/api/reports/file/{report_id}` | – | the PDF inline (`application/pdf`, open in new tab) |
| GET | `/api/report/directory` | – | `{ directory, default, structure }` |
| POST | `/api/report/set-directory` | `{ directory: str \| null }` (null/"" = default) | `{ success, directory }` · 400 with `detail` if not absolute / not writable |
| POST | `/api/report/browse-directory` | – | `{ directory: str \| null }` — opens the native Windows folder picker **on the station PC** (blocks until the user picks/cancels; null = cancelled). Does NOT save — UI fills the input, user clicks Save. 501 if unavailable. |

`report_id` example: `2026/11/01/GO/005715051079230AP666711026002315_130405.pdf`

`ReportRecord`: `{ report_id, timestamp, decoded_number (null if unread), overall_result, report_url }`

## Result images folder

The latest annotated images are overwritten on every run as `<folder>/code_result.jpg` and `<folder>/thread_result.jpg`.

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/result-images/directory` | – | `{ directory, default, files, modified, pending }` (`modified` = last write time of each result file from `stat`; `pending` = file names a viewer is holding open, they catch up when it closes) |
| GET | `/api/result-images/latest/{role}` | – | the newest result JPEG for `code` / `thread` (`image/jpeg`, `Cache-Control: no-store`, `X-Saved-At` = capture time). Served from memory once this run has produced an image; before that it reads the canonical file from disk (the read is brief, but an overwrite landing in that instant can fall back to `in-place`), and it answers 404 when no file exists yet. |
| GET | `/api/result-images/view` | – | self-refreshing HTML page showing both latest result images (reloads `/latest/<role>` every 2 s and shows the `X-Saved-At` time, so a stale picture cannot pass for a new one); link to it as "live view" instead of watching the files in an image viewer |
| POST | `/api/result-images/set-directory` | `{ directory: str \| null }` (null = default) | `{ success, directory }` · 400 with `detail` |
| POST | `/api/result-images/browse-directory` | – | `{ directory: str \| null }` (native picker on the station PC; does not save) |

## Bypass 2D matrix reader (job number entered by the operator)

A persisted station flag. When ON, the 2D code camera/reader is not used: the operator types a **job number**
on the INSPECTION screen for each part, CHECK runs the thread check only, and the report is filed under the
job number. The job number is **cleared after every thread check** (manual CHECK or Hercules `threadpresence`).
Turning the flag ON/OFF requires the SETUP password; the state survives restarts.

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/station/mode` | – | `StationMode` |
| POST | `/api/station/bypass` | `{ enabled: bool, password: str }` | `StationMode` · **403** `detail` "Invalid password" |
| POST | `/api/station/job` | `{ job_number: str }` ("" clears) | `StationMode` · 400 if bypass is OFF or the number has invalid characters |

`StationMode`: `{ "bypass_code_reader": bool, "job_number": str | null }` (job_number = the number waiting for
the next thread check; poll it together with `/api/hercules/status` so the box clears after a Hercules cycle).

Job number rules: 1–64 characters, letters, digits, `-`, `_`, `.`, `/` (trimmed).

**Manual CHECK in bypass mode:** `POST /api/inspect` body `{ operator, job_number }` — `job_number` required
(400 "Enter the job number" if empty). Only the thread camera must be connected. Response is the normal
`InspectionResult` with:
- `decoded_number` = job number, `code_image` = `null`
- `code_result` = `{ "passed": true, "text": "<job>", "format": "Job number (manual)", "message": "2D reader bypassed — job number entered by operator" }`
- `job_number_cleared: true`
- GO / NO-GO depends on the thread result only.

**Hercules in bypass mode:** `isready` → ready when the thread camera is live; `scanjobno` → replies with the
entered job number (or `scan_fail_reply`, default `noread`, if none is entered); `threadpresence` → thread check,
PDF filed under **the job number Hercules was told at `scanjobno`** (after a `noread` the cycle is unidentified:
NO-GO, `threadnok`, even if a number is typed later), and that job number is cleared. A number typed after the
scan is kept for the next part. Without a scan, `threadpresence` uses the typed number directly.
Job numbers may contain letters, digits and `- _ . /`; `UNREAD` is reserved. In report file names every
character other than letters, digits and `-` is written as `~XX` (hex), so `A/B`, `A.B` and `A-B` never collide. Hercules `scan` events carry the same manual `code_result`
and `code_image: null`.

Offline test (SETUP) is unchanged — it always reads the 2D code from the uploaded image.

## Thread re-check (keep the part number, check the thread again)

When a thread check is **NOK** (thread ABSENT / NOT_VISIBLE, or the thread camera failed) for a part whose
identity is known (2D code read, or job number in bypass mode), the station keeps that part as a
**pending re-check**. The next thread check then reuses the stored part number — the 2D code is **not** read again.

- Hercules: just send `threadpresence` again (no `scanjobno`, no new command needed).
- Operator: **Re-check thread** button (`POST /api/inspect/recheck`).
- Every attempt writes its own PDF; the PDF and the result carry the attempt number.

The pending re-check is **cleared** when: the thread check passes (GO); a new part starts — Hercules
`scanjobno`, a normal CHECK (`POST /api/inspect`), a new job number typed in bypass mode; the operator presses
**New part** (`POST /api/station/recheck/clear`); bypass is toggled; or it **expires** — no check for
`RECHECK_TIMEOUT_MIN` minutes (default 15, `.env`; 0 = never). A normal CHECK and New part also drop an
unpaired Hercules `scanjobno` result, so a later `threadpresence` can never be filed under an old scan.
A camera or processing error is not counted as an attempt; the part stays kept with `last_state: "ERROR"`.
All of this is serialised with the inspections, so UI and Hercules commands can't interleave on the part.

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/api/inspect/recheck` | `{ operator: str }` | `InspectionResult` (thread only, stored part) · 400 "No part waiting for a thread re-check" · 503 thread camera missing |
| POST | `/api/station/recheck/clear` | – | `StationMode` |

`StationMode` gains `recheck`:
```json
{ "bypass_code_reader": false, "job_number": null,
  "recheck": { "part": "005715051079230AP666711026002315", "source": "2d" | "job",
               "attempts": 1, "last_state": "ABSENT" | "NOT_VISIBLE" | "ERROR", "since": "ISO-8601",
               "expires_in_s": 897 | null } | null }
```
`InspectionResult` (and Hercules `thread` event results) gain:
`"attempt": 1` (1 = first check, 2+ = re-check), `"recheck": true|false`, `"recheck_pending": true|false`
(true when this result left the part waiting for a re-check). For a re-check, `code_image` is `null` and
`code_result.message` says the number is from the earlier read.

## Hercules (TCP server; Hercules connects as client)

| Method | Path | Body | Response |
|---|---|---|---|
| GET | `/api/config/hercules` | – | `HerculesConfig` |
| POST | `/api/config/hercules` | `HerculesConfig` | `HerculesConfig` (server restarts listener) |
| GET | `/api/hercules/status` | – | `HerculesStatus` (poll ~1 s) |

`HerculesConfig` (all strings editable in SETUP → Hercules):
```json
{
  "enabled": false, "bind_host": "0.0.0.0", "port": 9000,
  "ready_expect": "isready",        "ready_reply": "readyyes",  "not_ready_reply": "readyno",
  "scan_expect": "scanjobno",       "scan_fail_reply": "noread",      // success reply = decoded 2D number
  "thread_expect": "threadpresence", "thread_ok_reply": "threadok", "thread_nok_reply": "threadnok",
  "error_reply": "error"
}
```
Flow: Hercules `isready` → `readyyes` (both cameras live) / `readyno`; `scanjobno` → decoded number / `noread`;
`threadpresence` → PDF report for the part (last scan, else the part kept for a re-check) and the reply follows
the **verdict**: `threadok` only for GO (part identified AND thread present); `threadnok` for any NO-GO, including
a thread check for a part the station could not identify (UNREAD).

`HerculesStatus`:
```json
{
  "enabled": true, "listening": true, "bind_host": "0.0.0.0", "port": 9000,
  "client_connected": true, "client_addr": "192.168.1.5:50122", "last_error": null,
  "last_event": {
    "seq": 7, "kind": "connect" | "disconnect" | "ready" | "scan" | "thread" | "error",
    "message": "scanjobno", "reply": "ABC123", "timestamp": "ISO-8601",
    "result": InspectionResult | null   // scan: code_result+code_image (+decoded_number); thread: full result incl. report_url
  } | null
}
```
The INSPECTION screen should poll this and, when `seq` changes with a `scan`/`thread` result, show it exactly like a manual CHECK.

## Misc
`GET /api/health` → `{ status: "ok" }` — answers as soon as the process listens, before the thread
model and the cameras are up, so a launcher/monitor can tell "process alive" from "station usable".

`GET /api/station/ready` → startup progress (v1.5.0):

```jsonc
{ "ready": true, "stage": "ready", "detail": "all cameras open",
  "error": null, "warning": null, "elapsed_s": 4.6, "ready_s": 3.6 }
```

`stage` is one of `starting`, `loading thread model`, `thread model ready`, `opening cameras`,
`waiting for the first frames`, `ready`, `startup failed`. `ready` means the station can be used: the
thread model is loaded and any configured camera is sending frames that are not black warm-up frames. If
a configured camera did not open (or only sent black), `ready` is still true so the operator can pick one
on the feed, and `warning` carries the reason — the UI keeps showing it after startup. `error` means
startup itself failed. `ready_s` is null while not ready.

`isready` on the Hercules link is stricter than `ready`: it also requires a non-black frame from every
camera in use, so a `threadpresence` cannot average warm-up frames into a false NOK.

### Result images in the inspection payload (v1.5.0, `pending` in v1.5.1)

Every result that carries images now also reports what happened to the latest JPEG files:

```jsonc
"result_images": {
  "code":   { "role": "code", "file": "code_result.jpg", "path": "…\\result_images\\code_result.jpg",
              "ok": true, "method": "replace", "error": null, "pending": false,
              "saved_at": "2026-12-09T14:32:07+05:30" },
  "thread": { … }
}
```

`method` is `replace` (atomic), `in-place` (a viewer held the file open) or `alternate` (the viewer
denied writing, so the image was saved as `code_result_1.jpg` and `error` says which file is locked).
With `alternate`, `pending: true` means the canonical name is retried in the background (one worker per
camera, every 0.3 s, backing off to 3 s, for 10 minutes; it writes only the canonical name) and catches
up — the numbered copy is removed — the moment the other program closes the file. `file` is always the
watched name (`code_result.jpg`); `path` is the file actually written (`…_1.jpg` for `alternate`). After
the window the station logs a warning and `/api/result-images/directory` stops listing the file as pending.
`ok: false` with an `error` means the image could not be written at all — the inspection itself still
stands, this field is about the picture on disk. It can also come with `pending: true` (the canonical
file and every numbered copy are held open): the same background worker keeps trying the canonical name
and catches up when the viewer closes. `saved_at` is set on failures too (when the image was produced),
so a UI can tell whether a later write to the canonical file was this inspection's image.

`code_quality` (also new) reports the capture the code verdict came from:
`{ "score": 621, "mean": 96, "clipped": 0.004, "verdict": "GOOD", "message": "" }` — verdict is one of
`GOOD`, `BLURRY`, `DARK`, `GLARE`, `clipped` is the share of blown-out pixels, and `message` is the
operator advice shown when a read failed.
