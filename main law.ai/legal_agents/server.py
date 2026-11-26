"""
server.py  -  Web frontend for the Legal Agents system
======================================================
Zero-dependency (standard library only) local web server. It wraps the existing
LegalOrchestrator in a small JSON API and serves static/index.html.

    python server.py                 # opens http://127.0.0.1:8000
    python server.py --port 9000
    python server.py --no-browser

Runs on YOUR machine only (127.0.0.1). Documents never leave it.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import threading
import traceback
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from orchestrator import LegalOrchestrator                       # noqa: E402
from legal_case_review_agent import load_documents                # noqa: E402
from legal_drafting_agent import LEGAL_GROUNDS_MAP, TITLE_MAP     # noqa: E402

STATIC = BASE / "static"
UPLOADS = Path("/tmp/uploads") if os.environ.get("VERCEL") else BASE / "uploads"
UPLOADS.mkdir(parents=True, exist_ok=True)

MAX_BODY = 30 * 1024 * 1024
ALLOWED_EXT = {".txt", ".md", ".pdf"}

LOCK = threading.RLock()
ORCH = LegalOrchestrator()
META: dict = {"pages": 0, "warnings": []}


# ---------------- helpers ----------------
def _clean(v):
    v = (v or "").strip() if isinstance(v, str) else v
    return v or None


def snapshot() -> dict:
    s = ORCH.state
    draft = s["draft"]
    return {
        "docs": [Path(p).name for p in ORCH.docs],
        "pages": META["pages"],
        "warnings": META["warnings"],
        "done": {
            "review": bool(s["review"]),
            "research": bool(s["research"]) and "error" not in (s["research"] or {}),
            "draft": bool(draft) and "error" not in (draft or {}),
            "verification": bool(s["verification"]),
        },
        "doc_type": s["doc_type"],
        "draft_types": [{"key": k, "label": TITLE_MAP.get(k, k)} for k in LEGAL_GROUNDS_MAP],
        "release_status": ORCH.release_status(),
    }


def payload(result=None) -> dict:
    return {"result": result, "state": snapshot(), "export": ORCH.export()}


def safe_name(name: str) -> str:
    name = Path(name or "").name
    name = re.sub(r"[^A-Za-z0-9._ \-]", "_", name).strip(" .")
    return name or "document.txt"


# ---------------- API handlers (each takes a dict, returns a dict) ----------------
def api_state(_b):
    return payload()


def api_documents(_b):
    pages = [{"doc": p.doc_name, "page": p.page_no, "text": p.text}
             for p in load_documents(ORCH.docs) if p.page_no != 0]
    return {"pages": pages}


def api_upload(b):
    name = safe_name(b.get("name", ""))
    if Path(name).suffix.lower() not in ALLOWED_EXT:
        raise ValueError(f"Unsupported file type. Allowed: {', '.join(sorted(ALLOWED_EXT))}")
    raw = base64.b64decode(b.get("data", ""), validate=False)
    (UPLOADS / name).write_bytes(raw)
    return {"name": name, "bytes": len(raw)}


def api_load(b):
    if b.get("sample"):
        paths = [str(BASE / "sample_fir.txt")]
    else:
        names = [safe_name(n) for n in b.get("files", [])]
        paths = [str(UPLOADS / n) for n in names if (UPLOADS / n).exists()]
    if not paths:
        raise ValueError("No documents to load.")
    info = ORCH.load_documents(paths)
    META["pages"], META["warnings"] = info["pages"], info["warnings"]
    return payload(info)


def api_reset(_b):
    global ORCH
    ORCH = LegalOrchestrator()
    META["pages"], META["warnings"] = 0, []
    return payload()


def api_review(_b):
    return payload(ORCH.do_review())


def api_research(b):
    return payload(ORCH.do_research(_clean(b.get("query"))))


def api_draft(b):
    return payload(ORCH.do_draft(b.get("type", "bail"), _clean(b.get("verified_by")),
                                 _clean(b.get("verified_on"))))


def api_verify(_b):
    return payload(ORCH.do_verify())


def api_full(b):
    if not ORCH.docs:
        return payload({"error": "No documents loaded. Upload a document first."})
    ORCH.run_full(b.get("type", "bail"), _clean(b.get("verified_by")), _clean(b.get("verified_on")))
    return payload(ORCH.export())


def api_chat(b):
    q = (b.get("question") or "").strip()
    if not q:
        raise ValueError("Empty question.")
    return payload(ORCH.do_chat(q))


POST_ROUTES = {
    "/api/upload": api_upload, "/api/load": api_load, "/api/reset": api_reset,
    "/api/review": api_review, "/api/research": api_research, "/api/draft": api_draft,
    "/api/verify": api_verify, "/api/full": api_full, "/api/chat": api_chat,
}
GET_ROUTES = {"/api/state": api_state, "/api/documents": api_documents}


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    server_version = "LegalAgentsUI/1.0"

    def log_message(self, fmt, *args):          # quieter console
        if "/api/" in (args[0] if args else ""):
            sys.stderr.write("  %s\n" % (fmt % args))

    def _send(self, code, body: bytes, ctype="application/json; charset=utf-8", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj, extra=None):
        self._send(code, json.dumps(obj, default=str).encode("utf-8"), extra=extra)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            f = STATIC / "index.html"
            if not f.exists():
                return self._json(404, {"error": "static/index.html is missing"})
            return self._send(200, f.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/export":
            with LOCK:
                data = json.dumps(ORCH.export(), indent=2, default=str).encode("utf-8")
            return self._send(200, data, extra={"Content-Disposition": 'attachment; filename="pipeline.json"'})
        fn = GET_ROUTES.get(path)
        if not fn:
            return self._json(404, {"error": "Not found"})
        try:
            with LOCK:
                self._json(200, fn({}))
        except Exception as e:                                  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"error": str(e)})

    def do_POST(self):
        path = urlparse(self.path).path
        fn = POST_ROUTES.get(path)
        if not fn:
            return self._json(404, {"error": "Not found"})
        # CSRF guard: a custom header forces a CORS preflight for any other website.
        if self.headers.get("X-Requested-With") != "legal-ui":
            return self._json(403, {"error": "Forbidden"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                return self._json(413, {"error": "File too large (30 MB max)."})
            body = json.loads(self.rfile.read(n) or b"{}")
            with LOCK:
                self._json(200, fn(body))
        except ValueError as e:
            self._json(400, {"error": str(e)})
        except Exception as e:                                  # noqa: BLE001
            traceback.print_exc()
            self._json(500, {"error": f"{type(e).__name__}: {e}"})


def main() -> None:
    ap = argparse.ArgumentParser(description="Legal Agents web UI")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()

    httpd = None
    for port in range(a.port, a.port + 15):
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if httpd is None:
        sys.exit(f"Could not bind to a port in {a.port}-{a.port + 14}.")

    url = f"http://127.0.0.1:{httpd.server_port}"
    print(f"\n  Legal Agents UI running at  {url}\n  Press Ctrl+C to stop.\n")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  Stopped.")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
