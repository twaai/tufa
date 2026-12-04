#!/usr/bin/env python3
"""TUFA data plane: the gateway in its own process.

The agent gets a URL and one credential. It never gets the real store, the approver
key, the shadow, or a reference to any object in this process. That is the whole
point of the file.

    python -m tufa.serve --port 8080 --operator-token s3cret --seed 7
    python -m tufa.serve --demo            # ephemeral port, prints a ready credential

Endpoints
    POST /v1/register   operator token   {"name": n, "principal": p, "tolerance": [..]} -> {"credential": c}
    GET  /v1/directory  agent credential -> {"action": "token", ...}
    POST /v1/call       agent credential {"route", "args", "approval"}
    GET  /healthz                        -> {"ok": true}

The data plane is the only reachable surface. Registration is the control plane's
job; it is mounted here on a separate token so the pilot has one process, and the
README says plainly that in a real deployment it belongs on another host, unreachable
from the agent's network.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tufa import core as ad

MAX_BODY = 64 * 1024
VERSION = "0.1.0"

_DASH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")
try:
    with open(_DASH, encoding="utf-8") as _f:
        DASHBOARD_HTML = _f.read()
except OSError:
    DASHBOARD_HTML = "<!doctype html><title>TUFA</title><p>dashboard.html not found next to serve.py</p>"


class Handler(BaseHTTPRequestHandler):
    server_version = f"tufa/{VERSION}"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # --- plumbing ---
    def log_message(self, fmt, *args):          # silence by default: logs leak routes
        if self.server.verbose:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str) -> None:
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _auth(self) -> str:
        h = self.headers.get("Authorization", "")
        if not h.startswith("Bearer "):
            return ""
        return h[7:].strip()

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return None
        if n > MAX_BODY:
            # Drain a bounded amount of the oversized body before we reject it.
            # On Windows, closing a socket that still has unread request bytes
            # sends a TCP reset, which the client sees as ConnectionReset
            # instead of our clean 400. Draining lets the 400 arrive. We cap the
            # drain so a bogus huge Content-Length can't make us read forever.
            remaining = min(n, 2 * MAX_BODY)
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 16 * 1024))
                if not chunk:
                    break
                remaining -= len(chunk)
            return None
        try:
            doc = json.loads(self.rfile.read(n).decode())
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
        return doc if isinstance(doc, dict) else None

    # --- routes ---
    def do_GET(self):
        if self.path == "/healthz":
            return self._send(200, {"ok": True, "version": VERSION})
        if self.path in ("/", "/dashboard"):
            # Static page; it holds no secret. The operator pastes the operator
            # token into it, and it polls the status endpoint below with that
            # token as a bearer header (never in the URL, so it stays out of logs).
            return self._send_html(DASHBOARD_HTML)
        if self.path == "/v1/admin/status":
            if not self._operator_ok():
                return self._send(401, {"error": "unauthorized"})
            return self._send(200, self.server.gateway.snapshot())
        if self.path != "/v1/directory":
            return self._send(404, {"error": "not found"})
        cred = self._auth()
        gw = self.server.gateway
        if cred not in gw.agents:
            return self._send(401, {"error": "unauthorized"})
        return self._send(200, gw.directory(cred))

    def do_POST(self):
        if self.path == "/v1/register":
            if not self._operator_ok():
                return self._send(401, {"error": "unauthorized"})
            doc = self._body() or {}
            name = str(doc.get("name") or "agent")[:64]
            principal = str(doc.get("principal") or "default")[:64]
            # Tolerance is an operator declaration: it is only accepted here, behind
            # the operator token, never from an agent's own calls.
            tol = doc.get("tolerance") or []
            if not isinstance(tol, list) or not all(isinstance(t, str) for t in tol):
                return self._send(400, {"error": "bad tolerance"})
            try:
                cred = self.server.gateway.register(name, principal, set(tol))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, {"credential": cred})

        if self.path == "/v1/call":
            cred = self._auth()
            gw = self.server.gateway
            if cred not in gw.agents:
                return self._send(401, {"error": "unauthorized"})
            doc = self._body()
            if doc is None:
                return self._send(400, {"error": "bad request"})
            out = gw.call(cred, doc.get("route", ""), doc.get("args") or {}, doc.get("approval"))
            return self._send(200, out)

        return self._send(404, {"error": "not found"})

    def _operator_ok(self) -> bool:
        token = self._auth()
        want = self.server.operator_token
        return bool(want) and secrets.compare_digest(token, want)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, gateway, operator_token, verbose=False):
        super().__init__(addr, Handler)
        self.gateway = gateway
        self.operator_token = operator_token
        self.verbose = verbose


def build(seed=None, bind="127.0.0.1", port=0, operator_token=None, verbose=False,
          state_path=None, immune=True, immune_policy=None):
    store = None
    if state_path:
        from tufa.persistence import SqliteStore
        store = SqliteStore(state_path)
    immune_sys = None
    if immune:
        from tufa.immune import ImmunePolicy, ImmuneSystem
        pol = ImmunePolicy.from_json(immune_policy) if immune_policy else ImmunePolicy()
        immune_sys = ImmuneSystem(pol)
    gw = ad.Gateway(ad.Approver(), real=ad.real_store(seed),
                    log=lambda m: sys.stderr.write(m + "\n") if verbose else None,
                    store=store, immune=immune_sys)
    srv = Server((bind, port), gw, operator_token or secrets.token_urlsafe(24), verbose)
    return srv


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bind", default="127.0.0.1",
                    help="loopback by default; put a real proxy in front for anything else")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--operator-token", default=os.environ.get("TUFA_OPERATOR_TOKEN"))
    ap.add_argument("--demo", action="store_true", help="start on an ephemeral port and print a credential")
    ap.add_argument("--state", default=os.environ.get("TUFA_STATE"),
                    help="path to a SQLite state file; state survives restarts when set")
    ap.add_argument("--no-immune", action="store_true",
                    help="turn off the graded immune layer (original on/off rules only)")
    ap.add_argument("--immune-policy", default=os.environ.get("TUFA_IMMUNE_POLICY"),
                    help="JSON file overriding immune thresholds (see immune_policy.json)")
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()

    srv = build(a.seed, a.bind, a.port, a.operator_token, a.verbose, a.state,
                immune=not a.no_immune, immune_policy=a.immune_policy)
    host, port = srv.server_address[:2]
    print(f"LISTENING {host}:{port}", flush=True)
    if a.demo:
        cred = srv.gateway.register("agent", "demo")
        print(f"CREDENTIAL {cred}", flush=True)
    else:
        print("operator token: set (not printed)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
