# CamShaft 2D Matrix & Thread Inspection

Shop-floor POKA YOKE station (FastAPI + OpenCV + Next.js), styled and structured like `cut-mark-station`:

1. Read the Data Matrix on the camshaft (camera 01).
2. Verify the tapped hole has thread, using a borescope (camera 02).
3. GO only if the code is read **and** thread is PRESENT. Every inspection writes a **PDF report** (no database).

## v1.5.0 — fixes for the December customer complaints

- **The 2D code no longer "sometimes reads, then stops".** The reader's whole 4 s budget was spent on
  36 of its 496 decode attempts; the preprocessing that actually decodes these marks was never
  reached. It now searches in measured order with a per-stage budget, remembers where the mark sat
  (a fixture never moves it), tries up to three captures, and reports *why* a read failed
  ("code out of focus", "frame too dark", "glare on the part") instead of a generic message.
  Measurements and the frame-level evidence: [`docs/DECODE_NOTES.md`](docs/DECODE_NOTES.md).
- **The latest result image is always rewritten.** `os.replace` failed silently whenever a viewer held
  the file open or it was read-only; that is now recovered, and the UI prints
  "Result images updated at HH:MM:SS" (or the exact error). The bypass path used to skip the code
  image entirely — it no longer does, in the UI and on the Hercules line.
- **Startup answers in about 3 s instead of 9.7 s, and prints what it is doing.** The model and cameras
  load in the background; the browser opens when the station is usable and the UI shows a starting banner.

## Run

```powershell
uv sync
cd frontend; npm install; npm run build; cd ..
uv run python main.py          # http://127.0.0.1:8000  (PORT env var to change)
```

Camera assignments, ROIs, detection settings, Hercules settings and the report folder are saved under `config/`
and restored at startup.

## Operation

- **INSPECTION** (live cameras only): pick each camera on its feed once, then press **CHECK** (or Enter),
  or let Hercules drive the station.
- **SETUP** (password, same as cut-mark-station):
  - **ROIs** (optional; without them the full frame is used)
  - **Offline test** (upload a code image and a thread image)
  - **Reports** (choose the report folder and look up PDFs by part number)
  - **Detection** gates
  - **Hercules** link

## Latest result images

Every run overwrites one annotated image per camera beside the app:
`result_images\code_result.jpg` and `result_images\thread_result.jpg` (no history kept). The folder can be changed in SETUP → Reports.

The station never gives up on those two files silently. An image viewer (Photos, the Explorer preview pane,
a viewer on a shared folder) that keeps `code_result.jpg` open blocks every write to that name: the new image
is then saved as `code_result_1.jpg` and one background worker per camera retries the canonical name (never
the numbered copies) for up to 10 minutes, so it catches up — and the numbered copy is removed — the moment
the viewer is closed. A result note on screen says when that is happening and changes to "caught up" by
itself once the file is updated (it polls `/api/result-images/directory` while a copy is pending).

A viewer that *did* let the station overwrite the file still shows the picture it opened: Photos and the
Explorer preview pane do not reload. For watching results on screen use
`http://127.0.0.1:8000/api/result-images/view` — a page that reloads both latest images every 2 seconds
from `/api/result-images/latest/<role>`, never holds the files open, and shows the time the station saved
each image (`X-Saved-At`) so an old picture cannot pass for a new one. The station UI links to it as
"live view" under the result note.

Not every inspection rewrites both files: a thread re-check (second thread attempt on the same part) keeps
the earlier `code_result.jpg` on purpose, and a Hercules `threadpresence` with no scanned/typed part number
updates only `thread_result.jpg`. The result payload's `result_images` says which files were written.

## Bypass 2D reader (job number)

A switch on the INSPECTION screen (SETUP password needed to turn it on or off; remembered across restarts).
When on, the 2D code camera is not used: the operator types a job number for each part, CHECK verifies the
thread only, the report is filed under the job number, and the number is cleared after every thread check.
Hercules: `isready` needs only the thread camera, `scanjobno` replies with the typed job number (`noread` if
none), `threadpresence` checks the thread and clears the job number.

## Thread re-check (keep the part number)

If the 2D code was read (or a job number entered) but the thread check is NOK, the station keeps the part
number. Checking the thread again does **not** read the 2D code again: Hercules simply sends `threadpresence`
again, or the operator presses **Re-check thread** (shortcut `R`). Each attempt gets its own PDF with the attempt
number. The kept part is dropped on GO, when a new part starts (`scanjobno`, CHECK, a new job number), with
**New part**, or after `RECHECK_TIMEOUT_MIN` minutes without a check (default 15). Enter/Space always run a
normal CHECK, never a re-check. Camera/processing errors keep the part and don't count as attempts.

## Hercules (station = TCP server, Hercules = client)

| Hercules sends | Station replies |
|---|---|
| `isready` | `readyyes` (both cameras live) / `readyno` |
| `scanjobno` | the decoded 2D number / `noread` |
| `threadpresence` | `threadok` only for GO / `threadnok` otherwise (also for an unidentified part), and writes the PDF report (last scanned number, else the part kept for re-check) |
| anything else | `error` |

All strings, the listen address and the port can be edited in SETUP → Hercules. Default port is 9000.

## Reports

PDFs use the same date-wise, verdict-wise layout as cut-mark-station:

```
<report folder>\YYYY\MM\DD\GO|NO_GO\<2D number>_<HHMMSS>.pdf     (UNREAD_<HHMMSS>.pdf if the code wasn't read)
```
Characters other than letters, digits and `-` in a part / job number are written as `~XX` in the file name
(e.g. `JOB/7` → `JOB~2F7_101500.pdf`), so different numbers never share a file name.

Choose the folder in SETUP → Reports. **Browse…** opens the Windows folder picker on the station PC; you can
also type a path. The default folder is `reports\pdf`. The logo is `assets\logo.jpeg`.

## Thread decision (fail-safe)

`src/inspection/thread_evidence.py` measures thread crests: fine ridges running tangentially around the bore.
`src/inspection/thread_classifier.py` reports PRESENT only when all three gates pass:

- **novelty:** rejects a hand or obstruction in view, or the wrong scene
- **visibility:** rejects a borescope that is too far away, defocus, or partial obstruction
- **SVM margin:** rejects a plain drilled bore

Otherwise the result is ABSENT or NOT_VISIBLE, and both are NO-GO.

Cross-validated on 117 images (PRESENT = positive): accuracy 96.6%, precision 100% (0 of 32 thread-less
bores accepted, no false GO), recall 95.3% (81 of 85 threads; the rest are safe NO-GO re-checks).
Part faces seen from outside (the 2D-Code images, each held out in turn), hand / far / room scenes are all
rejected. Frames that must never pass can be added to `data/Reject` and the model retrained.

## Windows executable (production)

```powershell
.\scripts\build_executable.ps1
```

This builds the UI, runs PyInstaller (onedir layout, same as cut-mark-station) and produces:

- `dist\CamShaft_Inspection_Station\CamShaft_Inspection_Station.exe`
- `dist\CamShaft_Inspection_Station-win64.zip` (about 140 MB)

To install, copy and extract the zip on the station PC and double-click the exe. The browser opens by itself.
Keep the whole folder together (`_internal\` is required). The `config\`, `reports\` and `logs\` folders are
created beside the exe. An optional `.env` beside the exe can override `PORT`, `HOST`, `OPEN_BROWSER` and
`CAMERA_PROBE_MAX`. Operator notes are in `packaging\OPERATOR_README.txt`, shipped as `README.txt`.

## Updating a station

Put the single file `Update_Station.bat` in the station folder (next to the exe) and double-click it. It downloads
the latest release from GitHub (offline PC: copy the release zip into the folder first), stops the station,
replaces only the program files and restarts it. `config`, `reports`, `logs`, `result_images`, retrained models
and data are kept; the previous version is kept in `_previous_version` and is restored automatically if the
install fails. The window stays open with the result; details are in `Update_Station.log`. It is not blocked by
PC script-execution policies (the PowerShell part is embedded and loaded as text) and uses the system proxy.
Source: `packaging/Update_Station.ps1`, packed into the .bat by `scripts/make_updater.py`.

## Tests

```powershell
uv run pytest -q              # backend incl. PDF + Hercules TCP protocol
cd frontend; npx tsc --noEmit # TypeScript
cd frontend; npm run test:e2e # UI (mocked API)
# packaged exe regression (start CamShaft_Inspection_Station.exe first, e.g. PORT=8766 OPEN_BROWSER=0):
uv run --no-project python scripts/regress_packaged.py http://127.0.0.1:8766
```

See `docs/API.md` for the HTTP API.
