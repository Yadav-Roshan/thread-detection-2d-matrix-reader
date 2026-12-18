"""Packaged-exe regression checks: hits the real CamShaft_Inspection_Station.exe over HTTP (no mocks).

Usage (station running, e.g. started with PORT=8766 OPEN_BROWSER=0):
    uv run --no-project python scripts/regress_packaged.py http://127.0.0.1:8766

Checks startup/readiness, the exported UI + a _next asset, the core read endpoints, the result-image
endpoints (directory shape, latest 404/image with X-Saved-At, view page script) and that error paths
answer JSON instead of a traceback. Exits non-zero if any check fails. Also tail and grep the station
log for Traceback/ERROR afterwards.
"""
import json
import re
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
results = []


def call(method, path, body=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status, dict(res.headers), res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{detail}]" if detail and not ok else ""))


# 1. wait for the server to answer, measure time
t0 = time.monotonic()
status, headers, body = 0, {}, b""
for _ in range(120):
    try:
        status, headers, body = call("GET", "/api/station/ready", timeout=5)
        if status == 200:
            break
    except Exception:
        pass
    time.sleep(0.5)
first_answer = time.monotonic() - t0
check("server answers /api/station/ready within 60s", status == 200, f"status={status} t={first_answer:.1f}s")
print(f"     first /api/station/ready answer after {first_answer:.2f}s")

# wait until actually ready (model + cameras loaded in background)
ready_body = {}
for _ in range(120):
    status, headers, body = call("GET", "/api/station/ready")
    try:
        ready_body = json.loads(body)
    except Exception:
        ready_body = {}
    if ready_body.get("ready"):
        break
    time.sleep(0.5)
print("     ready payload keys:", sorted(ready_body.keys()))
check("station reports ready (keys present)", "ready" in ready_body and isinstance(ready_body.get("ready"), bool),
      str(ready_body)[:120])

# 2. UI + static assets
status, headers, body = call("GET", "/")
html = body.decode("utf-8", "replace")
check("GET / -> 200 html", status == 200 and "text/html" in headers.get("content-type", ""),
      f"{status} {headers.get('content-type')}")
assets = re.findall(r'(?:src|href)="(/_next/[^"]+)"', html)
check("index references _next assets", len(assets) > 0, f"found {len(assets)}")
if assets:
    status, headers, body = call("GET", assets[0])
    check("first _next asset loads", status == 200 and len(body) > 0, f"{assets[0]} -> {status}")

# 3. core endpoints
for path in ("/api/health", "/api/station/mode", "/api/config/rois", "/api/config/detection",
             "/api/model/status", "/api/camera/devices", "/api/config/hercules", "/api/hercules/status",
             "/api/report/directory", "/api/reports"):
    try:
        status, headers, body = call("GET", path)
    except Exception as exc:
        check(f"GET {path}", False, repr(exc))
        continue
    try:
        parsed = json.loads(body)
        shape_ok = parsed is not None
    except Exception:
        shape_ok = False
    check(f"GET {path} -> 200 JSON", status == 200 and shape_ok, f"{status} {body[:90]!r}")

# 4. result-images endpoints
status, headers, body = call("GET", "/api/result-images/directory")
dir_body = json.loads(body) if status == 200 else {}
keys = {"directory", "default", "files", "modified", "pending"}
check("GET /api/result-images/directory shape", status == 200 and keys <= set(dir_body.keys()),
      str(sorted(dir_body.keys())))
check("directory pending+modified types",
      isinstance(dir_body.get("pending"), list) and isinstance(dir_body.get("modified"), dict),
      f"pending={dir_body.get('pending')!r} modified={type(dir_body.get('modified')).__name__}")

status, headers, body = call("GET", "/api/result-images/latest/code")
check("GET /api/result-images/latest/code -> 200 image or 404", status in (200, 404), str(status))
if status == 200:
    check("latest served as image/jpeg with X-Saved-At",
          headers.get("content-type", "").startswith("image/jpeg") and bool(headers.get("x-saved-at")),
          f"{headers.get('content-type')} saved_at={headers.get('x-saved-at')}")
else:
    check("latest 404 is JSON detail", b"no result image" in body, body[:120].decode("utf-8", "replace"))
status, headers, body = call("GET", "/api/result-images/latest/bogus")
check("latest with unknown role rejected (400/404, JSON)", status in (400, 404) and body.startswith(b"{"),
      f"{status} {body[:80]!r}")

status, headers, body = call("GET", "/api/result-images/view")
view = body.decode("utf-8", "replace")
needles = ["/api/result-images/latest/", "X-Saved-At", "fetch(", "setInterval", "URL.revokeObjectURL"]
missing = [n for n in needles if n not in view]
check("GET /api/result-images/view 200 no-store html",
      status == 200 and headers.get("cache-control") == "no-store", str(status))
check("view page has blob-refresh script", not missing, "missing " + ",".join(missing))

# 5. error handling paths return JSON, not a traceback
status, headers, body = call("POST", "/api/inspect", {})
check("POST /api/inspect without camera -> graceful 4xx/503 JSON",
      status in (400, 409, 503) and body.startswith(b"{"), f"{status} {body[:100]!r}")
status, headers, body = call("GET", "/api/reports/by-part/__no_such_part__")
check("unknown report by-part -> 200/404 JSON", status in (200, 404) and body.startswith((b"{", b"[")),
      f"{status} {body[:80]!r}")
status, headers, body = call("GET", "/api/no-such-endpoint")
check("unknown endpoint -> 404 JSON", status == 404 and body.startswith(b"{"), f"{status} {body[:80]!r}")

failed = [r for r in results if not r[1]]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
sys.exit(1 if failed else 0)
