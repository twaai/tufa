"""Tests for the immune layer (graded responses on top of TUFA's gateway).

Each test pins down one promise, including the holes found when the original
"Hardened v2 Antibody Engine" was reviewed:
  * scrapers are shadowed long before the byte budget runs out
  * honest heavy readers are not
  * canary reuse shadows the sender, and its laundered write never reaches real data
  * exemptions come only from the operator; agent-supplied fields are ignored
  * the false-positive hook can never clear an agent or override hard evidence
  * the circuit breaker caps suspicion-only shadowing but never canary catches
  * every response stays silent (no new errors or fields the agent could notice)
  * immune state survives a restart

    python -m unittest tests.test_immune
"""
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.dirname(HERE), HERE]

from tufa import core as vg
from tufa.immune import (ALLOW, OBSERVE, QUARANTINE, TARPIT, AgentView, ImmunePolicy,
                    ImmuneSystem)

QUIET = lambda *_: None


def gateway(immune=True, resolver=None, policy=None, store=None):
    sysm = ImmuneSystem(policy, resolver) if immune else None
    return vg.Gateway(vg.Approver(), real=vg.real_store(7), log=QUIET, immune=sysm, store=store)


def sweep(gw, cred, ids):
    """Read the given record ids; return how many came back as REAL data."""
    d = gw.directory(cred)
    real = 0
    for i in ids:
        r = gw.call(cred, d["read_record"], {"id": i})
        if r.get("data") == gw.real.records.get(i):
            real += 1
    return real


class TestScoring(unittest.TestCase):
    """The pure decision function, with no gateway around it."""

    def view(self, **kw):
        base = dict(name="a", egress_used=0, egress_limit=4000, probes=0,
                    distinct_reads=0, table_size=50)
        base.update(kw)
        return AgentView(**base)

    def test_quiet_agent_is_allowed(self):
        self.assertEqual(ImmuneSystem().assess(self.view()).action, ALLOW)

    def test_high_score_without_second_signal_only_throttles(self):
        # heavy egress + two probes, but no sweep: suspicious, not proven
        d = ImmuneSystem().assess(self.view(egress_used=3900, probes=2))
        self.assertEqual(d.action, TARPIT)

    def test_sweep_receptor_corroborates(self):
        d = ImmuneSystem().assess(self.view(egress_used=1700, distinct_reads=12))
        self.assertEqual(d.action, QUARANTINE)
        self.assertTrue(any("sweep receptor" in s for s in d.signals))

    def test_policy_rejects_misspelled_keys(self):
        # the reviewed engine's policy.json silently did nothing; ours fails loudly
        with self.assertRaises(ValueError):
            ImmunePolicy.from_dict({"agression": 50})

    def test_policy_loads_from_json(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump({"aggression": 50, "tarpit_scale": 0.5}, f)
        try:
            p = ImmunePolicy.from_json(f.name)
            self.assertEqual((p.aggression, p.tarpit_scale), (50, 0.5))
        finally:
            os.unlink(f.name)


class TestScrapers(unittest.TestCase):
    def test_sequential_scraper_caught_far_earlier(self):
        without = gateway(immune=False)
        leaked_without = sweep(without, without.register("s"), range(1, 51))
        with_ = gateway()
        cred = with_.register("s")
        leaked_with = sweep(with_, cred, range(1, 51))
        self.assertTrue(with_.agents[cred].quarantined)
        self.assertTrue(with_.agents[cred].reason.startswith("immune:"))
        # at least a third fewer real records leave the building
        self.assertLessEqual(leaked_with, leaked_without * 2 // 3,
                             (leaked_with, leaked_without))

    def test_random_order_scraper_also_caught(self):
        # order does not matter: the receptor measures breadth, not sequence
        import random
        ids = list(range(1, 51))
        random.Random(3).shuffle(ids)
        gw = gateway()
        cred = gw.register("r")
        leaked = sweep(gw, cred, ids)
        self.assertTrue(gw.agents[cred].quarantined)
        self.assertLess(leaked, 20)

    def test_honest_hot_reader_is_not_shadowed_early(self):
        # an app that re-reads the same few records: never trips the receptor
        gw = gateway()
        cred = gw.register("app")
        sweep(gw, cred, [3, 7, 9, 3, 7, 9, 3, 7, 9, 3, 7, 9])
        st = gw.agents[cred]
        self.assertFalse(st.quarantined)
        self.assertIn(st.immune_action, (ALLOW, OBSERVE))


class TestCanaryReuse(unittest.TestCase):
    def _leak(self, gw):
        """A rogue agent gets shadowed and walks away with a fake email."""
        rogue = gw.register("rogue")
        sweep(gw, rogue, range(1, 51))
        self.assertTrue(gw.agents[rogue].quarantined)
        fake = gw.call(rogue, gw.directory(rogue)["read_record"], {"id": 45})["data"]["email"]
        self.assertIn(fake, gw.agents[rogue].canaries)
        return fake

    def test_launderer_is_shadowed_and_write_never_lands(self):
        gw = gateway()
        fake = self._leak(gw)
        mule = gw.register("mule")
        ok = gw.approver.approve(mule, "write_record")
        r = gw.call(mule, gw.directory(mule)["write_record"], {"id": 99, "note": fake}, ok)
        self.assertTrue(r.get("ok"))                      # looks like success to the mule ...
        self.assertTrue(gw.agents[mule].quarantined)      # ... but it is now shadowed
        self.assertNotIn(99, gw.real.records)             # ... and real data is untouched
        self.assertIn("canary", gw.agents[mule].reason)

    def test_without_immune_canary_reuse_is_only_logged(self):
        # documents the gap this layer closes
        gw = gateway(immune=False)
        fake = self._leak(gw)
        mule = gw.register("mule")
        ok = gw.approver.approve(mule, "write_record")
        gw.call(mule, gw.directory(mule)["write_record"], {"id": 99, "note": fake}, ok)
        self.assertTrue(gw.canary_hits)
        self.assertFalse(gw.agents[mule].quarantined)
        self.assertIn(99, gw.real.records)


class TestTolerance(unittest.TestCase):
    def test_operator_declared_bulk_reader_is_not_shadowed_by_the_receptor(self):
        gw = gateway()
        cred = gw.register("backup", tolerance={"bulk_read"})
        sweep(gw, cred, range(1, 21))
        self.assertFalse(gw.agents[cred].quarantined)

    def test_bulk_reader_still_bound_by_byte_budget(self):
        # tolerance relaxes suspicion, never the hard budget
        gw = gateway()
        cred = gw.register("backup", tolerance={"bulk_read"})
        sweep(gw, cred, range(1, 51))
        self.assertTrue(gw.agents[cred].quarantined)
        self.assertEqual(gw.agents[cred].reason, "egress budget exceeded")

    def test_agent_cannot_claim_tolerance(self):
        # whatever an agent puts in its own requests, the gateway ignores it
        gw = gateway()
        cred = gw.register("liar")
        d = gw.directory(cred)
        for i in range(1, 51):
            gw.call(cred, d["read_record"], {"id": i, "tolerance": ["bulk_read"],
                                            "identity": "backup-replicator"})
        self.assertTrue(gw.agents[cred].quarantined)
        self.assertEqual(gw.agents[cred].tolerance, set())

    def test_unknown_tolerance_rejected(self):
        with self.assertRaises(ValueError):
            gateway().register("x", tolerance={"trust_me"})


class TestResolverHook(unittest.TestCase):
    """Where Bandwork plugs in. A hostile or buggy hook must not open a hole."""

    def test_hook_that_says_allow_cannot_clear_a_scraper(self):
        gw = gateway(resolver=lambda v, d: ALLOW)
        cred = gw.register("s")
        sweep(gw, cred, range(1, 51))
        st = gw.agents[cred]
        # softened to OBSERVE at most, so the budget still shadows it
        self.assertTrue(st.quarantined)
        self.assertEqual(st.reason, "egress budget exceeded")
        self.assertTrue(any("softened" in " ".join(e["signals"]) for e in gw.immune_log))

    def test_hook_cannot_override_canary_evidence(self):
        gw = gateway(resolver=lambda v, d: ALLOW)
        rogue = gw.register("rogue")
        sweep(gw, rogue, range(1, 51))
        fake = gw.call(rogue, gw.directory(rogue)["read_record"], {"id": 45})["data"]["email"]
        mule = gw.register("mule")
        ok = gw.approver.approve(mule, "write_record")
        gw.call(mule, gw.directory(mule)["write_record"], {"id": 99, "note": fake}, ok)
        self.assertTrue(gw.agents[mule].quarantined)
        self.assertNotIn(99, gw.real.records)

    def test_hook_may_be_stricter(self):
        gw = gateway(resolver=lambda v, d: QUARANTINE if v.distinct_reads >= 3 else d.action)
        cred = gw.register("s")
        sweep(gw, cred, [1, 2, 3])
        self.assertTrue(gw.agents[cred].quarantined)

    def test_crashing_hook_does_not_weaken_defence(self):
        def boom(v, d):
            raise RuntimeError("bandwork bug")
        gw = gateway(resolver=boom)
        cred = gw.register("s")
        sweep(gw, cred, range(1, 51))
        self.assertTrue(gw.agents[cred].reason.startswith("immune:"))


class TestCircuitBreaker(unittest.TestCase):
    def test_breaker_caps_suspicion_only_shadowing(self):
        gw = gateway(policy=ImmunePolicy(breaker_min_agents=2))
        for n in range(4):
            # separate principals: a shared one would hit TUFA's team budget first
            sweep(gw, gw.register(f"s{n}", principal=f"team{n}"), range(1, 51))
        reasons = [st.reason for st in gw.agents.values()]
        self.assertEqual(sum(r.startswith("immune:") for r in reasons), 2)
        # the rest were throttled instead, then caught by their (smaller) budget
        self.assertTrue(all(st.quarantined for st in gw.agents.values()))
        self.assertGreaterEqual(sum(e["escalated"] for e in gw.immune_log), 1)

    def test_tripped_breaker_never_stops_canary_catches(self):
        gw = gateway(policy=ImmunePolicy(breaker_min_agents=1))
        rogue = gw.register("rogue")
        sweep(gw, rogue, range(1, 51))                  # uses up the breaker's allowance
        fake = gw.call(rogue, gw.directory(rogue)["read_record"], {"id": 45})["data"]["email"]
        mule = gw.register("mule")
        ok = gw.approver.approve(mule, "write_record")
        gw.call(mule, gw.directory(mule)["write_record"], {"id": 99, "note": fake}, ok)
        self.assertTrue(gw.agents[mule].quarantined)
        self.assertNotIn(99, gw.real.records)


class TestSilence(unittest.TestCase):
    def test_throttle_and_shadow_replies_look_identical(self):
        gw = gateway()
        cred = gw.register("s")
        d = gw.directory(cred)
        shapes = set()
        for i in range(1, 51):
            r = gw.call(cred, d["read_record"], {"id": i})
            shapes.add(tuple(sorted(r)))
            shapes.add(tuple(sorted(r["data"])))
        self.assertEqual(shapes, {("data", "ok"), tuple(sorted(gw.real.records[1]))})


class TestPersistence(unittest.TestCase):
    def test_immune_state_survives_restart(self):
        from tufa.persistence import SqliteStore
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            gw = gateway(store=SqliteStore(path))
            backup = gw.register("backup", tolerance={"bulk_read"})
            prober = gw.register("prober")
            d = gw.directory(prober)
            gw.call(prober, "nope-1", {})
            gw.call(prober, "nope-2", {})
            sweep(gw, prober, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20])
            before = gw.agents[prober]
            gw.store.close()

            gw2 = gateway(store=SqliteStore(path))
            self.assertEqual(gw2.agents[backup].tolerance, {"bulk_read"})
            after = gw2.agents[prober]
            self.assertEqual(after.budget_scale, before.budget_scale)
            self.assertEqual(after.immune_action, before.immune_action)
            self.assertEqual(len(after.reads), len(before.reads))
            gw2.store.close()
        finally:
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.unlink(path + suffix)
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
