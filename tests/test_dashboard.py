#!/usr/bin/env python3
"""Operator dashboard + status endpoint, over a real in-process HTTP server.

The dashboard is operator-only telemetry. These tests pin three things that must
never regress: the status endpoint refuses anyone without the operator token, a
quarantined agent is reported as such, and the telemetry carries no secret an
agent could use (route tokens, real or shadow record contents).
"""
from __future__ import annotations

import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tufa import serve
from tufa.client import register, Client

OP = "operator-token-for-tests"


class TestDashboard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = serve.build(seed=7, port=0, operator_token=OP)
        cls.base = "http://%s:%d" % cls.srv.server_address[:2]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _get(self, path, token=None):
        req = urllib.request.Request(self.base + path)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            r = urllib.request.urlopen(req, timeout=10)
            return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def test_dashboard_page_serves(self):
        status, body = self._get("/dashboard")
        self.assertEqual(status, 200)
        self.assertIn("TUFA Console", body)

    def test_status_requires_operator_token(self):
        self.assertEqual(self._get("/v1/admin/status")[0], 401)
        self.assertEqual(self._get("/v1/admin/status", "wrong")[0], 401)
        self.assertEqual(self._get("/v1/admin/status", OP)[0], 200)

    def test_quarantined_agent_is_reported_without_leaking_secrets(self):
        cred = register(self.base, OP, "rogue_dash", "team-d")
        c = Client(self.base, cred)
        d = c.directory()
        for i in range(1, 51):                      # trip the egress budget
            c.call(d["read_record"], {"id": i})

        status, body = self._get("/v1/admin/status", OP)
        self.assertEqual(status, 200)
        snap = json.loads(body)
        agent = [a for a in snap["agents"] if a["name"] == "rogue_dash"][0]
        self.assertTrue(agent["quarantined"])
        # With the immune layer on (the server default) the sequential sweep is
        # caught by the sweep receptor before the byte budget runs out; with it
        # off, the budget catches it. Either way it must be shadowed.
        self.assertTrue(agent["reason"] == "egress budget exceeded"
                        or agent["reason"].startswith("immune:"), agent["reason"])
        self.assertGreater(agent["seen"], 0)
        # the immune decision log is part of the same telemetry and must be just
        # as clean: it names the agent, never its credential
        self.assertTrue(snap["immune"]["enabled"])
        self.assertNotIn(cred, body, "a full credential leaked into operator telemetry")

        # the live route tokens for this agent must not appear anywhere in the
        # telemetry: knowing them would let a leaked snapshot drive the agent
        tokens = list(self.srv.gateway.agents[cred].routes.keys())
        for tok in tokens:
            self.assertNotIn(tok, body, "a route token leaked into operator telemetry")
        # no real customer email (a sensitive field) is present either
        real_email = self.srv.gateway.real.records[40]["email"]
        self.assertNotIn(real_email, body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
