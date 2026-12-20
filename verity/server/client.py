"""Talk to a running `verity serve` (same computer or another one)."""
from __future__ import annotations

import json
import urllib.error
import urllib.request


class ClientError(RuntimeError):
    pass


class Client:
    def __init__(self, base: str, token: str, timeout: float = 15):
        self.base, self.token, self.timeout = base.rstrip("/"), token, timeout

    @classmethod
    def from_config(cls, cfg, server: str = "", token: str = ""):
        host = cfg.server_host if cfg.server_host not in ("0.0.0.0", "::", "") else "127.0.0.1"
        if not token and not cfg.server_token:
            from ..config import Config
            cfg.server_token = Config.load().server_token     # added by setup.sh while the app was open
        return cls(server or f"http://{host}:{cfg.server_port}", token or cfg.server_token)

    def call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as fh:
                raw = fh.read().decode("utf-8", "replace")
                ctype = fh.headers.get_content_type()
        except urllib.error.HTTPError as exc:
            try:
                msg = json.loads(exc.read().decode()).get("error") or str(exc)
            except Exception:
                msg = str(exc)
            raise ClientError(msg) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise ClientError(f"Verity's service isn't running at {self.base} "
                              f"(start it with `verity serve`): {exc}") from exc
        return json.loads(raw) if ctype == "application/json" else raw

    def status(self):
        return self.call("GET", "/api/status")

    def settings(self):
        return self.call("GET", "/api/settings")

    def set_settings(self, **changes):
        return self.call("POST", "/api/settings", changes)

    def jobs(self, states=""):
        return self.call("GET", "/api/jobs" + (f"?state={states}" if states else ""))["jobs"]

    def add(self, kind, drive="", params=None):
        return self.call("POST", "/api/jobs", {"kind": kind, "drive": drive, "params": params or {}})

    def job(self, jid):
        return self.call("GET", f"/api/jobs/{jid}")

    def events(self, jid, after=0):
        return self.call("GET", f"/api/jobs/{jid}/events?after={after}")["events"]

    def log(self, jid):
        return self.call("GET", f"/api/jobs/{jid}/log")

    def cancel(self, jid):
        return self.call("POST", f"/api/jobs/{jid}/cancel")

    def retry(self, jid, params=None):
        return self.call("POST", f"/api/jobs/{jid}/retry", {"params": params} if params else {})

    def remove(self, jid):
        return self.call("DELETE", f"/api/jobs/{jid}")
