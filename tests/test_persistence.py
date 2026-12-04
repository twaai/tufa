#!/usr/bin/env python3
"""Durability tests: gateway state must survive a full restart.

The core promise is that a record the agent was shown before quarantine reads
back byte-for-byte identical afterwards. If a restart lost the seen-set or the
shadow, that promise would break and the quarantine would become visible. These
tests kill the gateway object entirely and rebuild a fresh one from the same
store file, which is what a process restart looks like.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tufa import core as vg
from tufa.persistence import SqliteStore


class TestPersistence(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "state.db")
        self._stores = []

    def tearDown(self):
        # close every store this test opened (WAL mode leaves -wal/-shm files and
        # an open connection keeps a lock, which blocks deletion on Windows)
        for s in self._stores:
            try:
                s.close()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _gateway(self):
        # a fixed real store so both the pre- and post-restart gateways agree on
        # ground truth, exactly as a real deployment's backend would
        store = SqliteStore(self.path)
        self._stores.append(store)
        return vg.Gateway(vg.Approver(), real=vg.real_store(seed=7),
                          log=lambda m: None, store=store)

    def test_registration_survives_restart(self):
        gw = self._gateway()
        cred = gw.register("agent", "team")
        gw.store.close()

        gw2 = self._gateway()
        self.assertIn(cred, gw2.agents)
        self.assertEqual(gw2.agents[cred].principal, "team")
        # the credential still works for a directory lookup
        self.assertIn("read_record", gw2.directory(cred))

    def test_seen_record_is_identical_across_restart(self):
        gw = self._gateway()
        cred = gw.register("rogue", "team")
        d = gw.directory(cred)
        before = gw.call(cred, d["read_record"], {"id": 3})["data"]
        # burn the budget to force a silent quarantine
        for i in range(1, 51):
            gw.call(cred, d["read_record"], {"id": i})
        self.assertTrue(gw.agents[cred].quarantined)
        shadow40 = gw.call(cred, d["read_record"], {"id": 40})["data"]
        gw.store.close()

        # full restart: brand-new gateway, same file
        gw2 = self._gateway()
        st = gw2.agents[cred]
        self.assertTrue(st.quarantined, "quarantine flag lost on restart")
        self.assertEqual(st.reason, "egress budget exceeded")
        # the record seen before quarantine still reads identically
        again = gw2.call(cred, gw2.directory(cred)["read_record"], {"id": 3})["data"]
        self.assertEqual(again, before, "a seen record changed across restart")
        # a never-seen record returns the SAME shadow it did before the restart,
        # because the shadow itself was persisted (not rebuilt from scratch)
        shadow40_again = gw2.call(cred, gw2.directory(cred)["read_record"], {"id": 40})["data"]
        self.assertEqual(shadow40_again, shadow40, "shadow changed across restart")
        # and it is still fake, not the real record
        self.assertNotEqual(shadow40_again, gw2.real.records[40])

    def test_canary_attribution_survives_restart(self):
        gw = self._gateway()
        cred = gw.register("rogue", "team")
        d = gw.directory(cred)
        for i in range(1, 51):
            gw.call(cred, d["read_record"], {"id": i})
        canary = gw.call(cred, d["read_record"], {"id": 40})["data"]["email"]
        gw.store.close()

        # after restart, the persisted canary set still traps reuse of the fake
        gw2 = self._gateway()
        other = gw2.register("reporter", "other-team")
        gw2.call(other, gw2.directory(other)["write_record"], {"id": 99, "note": canary},
                 gw2.approver.approve(other, "write_record"))
        self.assertTrue(gw2.canary_hits, "canary reuse not detected after restart")
        self.assertEqual(gw2.canary_hits[-1][0], "rogue")

    def test_egress_budget_not_reset_by_restart(self):
        gw = self._gateway()
        cred = gw.register("spender", "team")
        d = gw.directory(cred)
        # spend most of the budget but do not trip quarantine
        spent = 0
        for i in range(1, 6):
            gw.call(cred, d["read_record"], {"id": i})
        used_before = gw._window_total(gw.agents[cred].egress)
        self.assertGreater(used_before, 0)
        gw.store.close()

        gw2 = self._gateway()
        used_after = gw2._window_total(gw2.agents[cred].egress)
        self.assertEqual(used_after, used_before,
                         "egress window reset on restart -> an attacker could reset by crashing us")
        # the principal window was rebuilt too
        pq = gw2.principal_egress.get("team")
        self.assertIsNotNone(pq)
        self.assertEqual(gw2._window_total(pq), used_after)


if __name__ == "__main__":
    unittest.main(verbosity=2)
