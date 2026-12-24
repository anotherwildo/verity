"""HTTP API (JSON) and a small status page.

    GET    /api/status                 version, drives (disc, running / queued job)
    GET    /api/jobs[?state=a,b]       newest first
    POST   /api/jobs                   {"kind": "cd"|"video", "drive": "/dev/sr0", "params": {…}}
    GET    /api/jobs/<id>
    GET    /api/jobs/<id>/events?after=<event id>
    GET    /api/jobs/<id>/log          the rip log (text)
    POST   /api/jobs/<id>/cancel
    POST   /api/jobs/<id>/retry        optional {"params": {…}} merged in (e.g. allow unknown discs)
    DELETE /api/jobs/<id>              forget a finished job
    POST   /api/drives/eject           {"drive": "/dev/sr0"}

Every /api request needs the token: `Authorization: Bearer <token>` (or ?token=).  It's in
Verity's config file and printed by `verity serve`.
"""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .. import __version__
from .pipelines import log_text
from .service import Service

PAGE = os.path.join(os.path.dirname(__file__), "page.html")


def ensure_token(cfg) -> str:
    if not cfg.server_token:
        cfg.server_token = secrets.token_hex(20)
        cfg.save()
    return cfg.server_token


class Api(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, service: Service, token: str, host: str = "127.0.0.1", port: int = 8642):
        self.service, self.token = service, token
        super().__init__((host, port), Handler)

    def serve_in_background(self) -> threading.Thread:
        t = threading.Thread(target=self.serve_forever, daemon=True, name="verity-api")
        t.start()
        return t


class Handler(BaseHTTPRequestHandler):
    server: Api
    server_version = f"Verity/{__version__}"

    def log_message(self, *a):
        pass

    # ---------------------------------------------------------------- plumbing
    def _send(self, code: int, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (
            json.dumps(body, indent=1).encode() if ctype == "application/json" else str(body).encode())
        self.send_response(code)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if "text" in ctype or "json" in ctype else ""))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _authorised(self, query: dict) -> bool:
        got = ""
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            got = auth[7:].strip()
        got = got or (query.get("token") or [""])[0]
        return bool(self.server.token) and hmac.compare_digest(got, self.server.token)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n > 1 << 20:
            raise ValueError("request too large")
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    def _route(self, method: str):
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        path = url.path.rstrip("/") or "/"
        if method == "GET" and path in ("/", "/index.html"):
            with open(PAGE, "rb") as fh:
                return self._send(200, fh.read(), "text/html")
        if not path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        if not self._authorised(query):
            return self._send(401, {"error": "missing or wrong token"})
        svc = self.server.service
        try:
            if method == "GET" and path == "/api/status":
                return self._send(200, dict(svc.status(), version=__version__))
            if path == "/api/jobs":
                if method == "GET":
                    states = tuple(s for s in (query.get("state") or [""])[0].split(",") if s) or None
                    return self._send(200, {"jobs": [j.to_dict() for j in svc.store.list(states)]})
                if method == "POST":
                    b = self._body()
                    job = svc.add(str(b.get("kind", "")), str(b.get("drive", "")),
                                  b.get("params") or {}, "user")
                    return self._send(201, job.to_dict())
            m = re.fullmatch(r"/api/jobs/(\d+)(?:/(events|log|cancel|retry))?", path)
            if m:
                jid, action = int(m.group(1)), m.group(2)
                job = svc.store.get(jid)
                if not job:
                    return self._send(404, {"error": f"no job {jid}"})
                if method == "GET" and not action:
                    return self._send(200, job.to_dict())
                if method == "GET" and action == "events":
                    after = int((query.get("after") or ["0"])[0] or 0)
                    return self._send(200, {"events": svc.store.events(jid, after)})
                if method == "GET" and action == "log":
                    return self._send(200, log_text(job.result) or "(no log yet)", "text/plain")
                if method == "POST" and action == "cancel":
                    return self._send(200 if svc.cancel(jid) else 409, {"ok": svc.store.get(jid).state})
                if method == "POST" and action == "retry":
                    ok = svc.retry(jid, (self._body().get("params") or None))
                    return self._send(200 if ok else 409, svc.store.get(jid).to_dict())
                if method == "DELETE" and not action:
                    return self._send(200 if svc.store.delete(jid) else 409, {"deleted": jid})
            if path == "/api/settings":
                if method == "GET":
                    return self._send(200, svc.settings())
                if method == "POST":
                    return self._send(200, svc.update_settings(self._body()))
            if method == "POST" and path == "/api/drives/eject":
                from ..toc import eject
                dev = str(self._body().get("drive", ""))
                if dev not in svc.drives:
                    return self._send(404, {"error": f"no drive {dev}"})
                if svc._ripping(dev):
                    return self._send(409, {"error": "the drive is ripping"})
                eject(dev)
                return self._send(200, {"ejected": dev})
        except (ValueError, KeyError, TypeError) as exc:
            return self._send(400, {"error": str(exc)})
        return self._send(405 if path.startswith("/api/") else 404, {"error": "not supported"})

    def do_GET(self):
        self._route("GET")

    def do_HEAD(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")


def serve(cfg, store_path: str, host: str | None = None, port: int | None = None,
          watch: bool = True, announce=print):
    """Run the service until interrupted."""
    import signal
    from ..config import Config
    from .jobs import JobStore
    token = ensure_token(cfg)
    store = JobStore(store_path)
    svc = Service(store, Config.load, watch=watch)
    recovered = svc.start()
    api = Api(svc, token, host or cfg.server_host, port or cfg.server_port)
    h, p = api.server_address[:2]
    shown = "localhost" if h in ("127.0.0.1", "0.0.0.0", "::") else h
    announce(f"Verity {__version__} service on http://{shown}:{p}/#token={token}")
    announce(f"Drives: {', '.join(d['device'] + ' (' + d['label'] + ')' for d in svc.drives.values()) or 'none found'}")
    if recovered:
        announce(f"Restarting interrupted job(s): {', '.join(map(str, recovered))}")
    auto = svc.settings()
    announce(f"Auto-rip when a disc goes in: CDs {auto['auto_cd']}, DVD/Blu-ray {auto['auto_video']} "
             "(change it in the app's Queue tab)" if watch else "Not watching drives (--no-watch)")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_: stop.set())
        except ValueError:
            pass
    api.serve_in_background()
    try:
        while not stop.wait(0.5):          # with no limit, Windows wouldn't see Ctrl+C
            pass
    finally:
        api.shutdown()
        svc.stop()
        store.close()
    return 0
