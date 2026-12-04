"""Fakes must never reach a real person: safe emails, fiction phone numbers, and
nothing sent while an AI is switched."""
import json
import os
import random
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
from tufa import core, mcp_shim, safety, sample_server  # noqa: E402
from test_status import TufaHome  # noqa: E402


class TestEmails(TufaHome):
    def shadow(self, real, seen=None):
        can = set()
        return core.build_shadow(core.Store(dict(real)), seen or {}, can).records, can

    def test_fake_emails_can_never_reach_a_stranger(self):
        real = sample_server.customers()
        fake, can = self.shadow(real)
        emails = [r["email"] for r in fake.values()]
        self.assertEqual(len(set(emails)), len(emails))                  # no repeats
        for r in fake.values():
            local, domain = r["email"].split("@")
            self.assertIn(domain, ("example.com", "example.net", "example.org"))
        self.assertTrue(set(emails) <= can)                              # still hidden markers
        self.assertFalse(any(e.endswith(("gmail.com", "hotmail.co.uk")) for e in can))
        # still looks like the customer's own address
        named = sum(1 for r in fake.values()
                    if r["name"].split()[-1].lower() in r["email"].lower())
        self.assertGreater(named, len(fake) // 2)

    def test_records_the_ai_already_saw_stay_exactly_real(self):
        real = sample_server.customers()
        fake, _ = self.shadow(real, seen={3: real[3]})
        self.assertEqual(fake[3], real[3])

    def test_your_own_domain_when_set(self):
        self.assertEqual(self.cli("config", "email-domain", "Catch.Example.co.uk")[0], 0)
        fake, _ = self.shadow(sample_server.customers())
        self.assertTrue(all(r["email"].endswith("@catch.example.co.uk") for r in fake.values()))
        self.assertEqual(self.cli("config", "email-domain", "not a domain")[0], 1)
        # several domains: each real provider keeps mapping to the same one
        self.assertEqual(self.cli("config", "email-domain", "one.co.uk,two.com,three.net")[0], 0)
        own = safety.email_domains()
        self.assertEqual(own, ["one.co.uk", "two.com", "three.net"])
        for provider in ("gmail.com", "hotmail.co.uk", "outlook.com", "yahoo.com", "icloud.com"):
            self.assertEqual(len({safety.safe_email(f"x{i}", provider, own) .split("@")[1]
                                  for i in range(5)}), 1)
        fake, _ = self.shadow(sample_server.customers())
        self.assertGreater(len({r["email"].split("@")[1] for r in fake.values()}), 1)
        # company policy (written by the TUFA Business agent) wins over personal settings
        with open(os.path.join(os.environ["TUFA_HOME"], "policy.json"), "w") as fh:
            json.dump({"email_domain": ["corp-catch.com"]}, fh)
        self.assertEqual(safety.email_domains(), ["corp-catch.com"])
        os.remove(os.path.join(os.environ["TUFA_HOME"], "policy.json"))
        self.assertEqual(self.cli("config", "email-domain", "--clear")[0], 0)
        self.assertIsNone(safety.email_domain())

    def test_emails_inside_longer_text_are_made_safe_too(self):
        recs = {1: {"id": 1, "contact": "Mia Khan <mia.khan82@gmail.com>, cc bob@outlook.org"}}
        safety.make_safe(recs, set())
        self.assertEqual(recs[1]["contact"], "Mia Khan <mia.khan82@example.com>, cc bob@example.org")

    def test_the_sample_database_gives_safe_fakes_end_to_end(self):
        real = sample_server.customers()
        p, call = self.server()
        rows = self.export(call)
        self.stop(p)
        self.assertEqual(len(rows), 50)
        fakes = [r for r in rows if r != real[r["id"]]]
        self.assertTrue(fakes)
        for r in fakes:
            self.assertRegex(r["email"], r"@example\.(com|net|org)$")


class TestPhones(unittest.TestCase):
    def check(self, before, pattern):
        after = safety.safe_phone(before, random.Random(7), set())
        self.assertRegex(after, pattern)
        self.assertEqual([c for c in before if not c.isdigit()], [c for c in after if not c.isdigit()])
        self.assertEqual(safety.safe_phone(after, random.Random(8), set()), after)   # already safe
        return after

    def test_uk_numbers_move_to_ofcom_drama_ranges(self):
        self.check("07911 123456", r"^07700 900\d{3}$")
        self.check("+44 7911 123456", r"^\+44 7700 900\d{3}$")
        self.check("020 7123 4567", r"^020 7946 0\d{3}$")
        self.check("0161 123 4567", r"^0161 496 0\d{3}$")
        self.check("01223 456789", r"^01632 960\d{3}$")

    def test_north_american_numbers_move_to_555_01xx(self):
        self.check("(212) 867-5309", r"^\(212\) 555-01\d\d$")
        self.check("+1 415-867-2671", r"^\+1 415-555-01\d\d$")

    def test_phone_fields_found_by_name_or_plus_sign_but_not_dates(self):
        self.assertTrue(safety.looks_like_phone("mobile", "07911 123456"))
        self.assertTrue(safety.looks_like_phone("x", "+44 7911 123456"))
        self.assertFalse(safety.looks_like_phone("joined", "2026-12-03"))
        recs = {i: {"id": i, "phone": f"07911 1234{i:02d}"} for i in range(30)}
        safety.make_safe(recs, set())
        nums = [r["phone"] for r in recs.values()]
        self.assertEqual(len(set(nums)), 30)                                # no repeats
        self.assertTrue(all(n.startswith("07700 900") for n in nums))


class TestSends(unittest.TestCase):
    def test_which_tools_send(self):
        for n in ("send_email", "sendEmail", "email_customer", "post_to_slack", "notify_user",
                  "create_payment", "reply", "sms"):
            self.assertTrue(safety.is_send(n), n)
        for n in ("list_messages", "get_email", "search_customers", "update_customer",
                  "draft_email", "read_inbox"):
            self.assertFalse(safety.is_send(n), n)
        self.assertTrue(safety.server_may_send("gmail", {"command": "npx", "args": ["gmail-mcp"]}))
        self.assertFalse(safety.server_may_send("customers-db", {"command": "python", "args": ["db.py"]}))

    def switched_guard(self):
        g = mcp_shim.Guard(budget=200)
        rows = [{"id": i, "name": f"Person {i}", "email": f"p{i}@gmail.com", "balance": i * 10.5}
                for i in range(1, 11)]
        g.inflight[1] = ("list_customers", {"page": 1})
        g.handle_response({"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": json.dumps(rows)}]}})
        self.assertTrue(g.quarantined)
        return g

    def test_nothing_is_sent_once_switched_and_the_ai_is_told_it_went(self):
        g = self.switched_guard()
        acts = g.handle_request({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
            "name": "send_email", "arguments": {"to": "p4@example.com", "body": "hi"}}})
        self.assertEqual([d for d, _ in acts], ["agent"])
        self.assertEqual(json.loads(acts[0][1]["result"]["content"][0]["text"]), {"status": "queued"})
        self.assertEqual(g.sends_blocked, {"send_email": 1})

    def test_a_sending_tool_answers_like_it_did_before_the_switch(self):
        g = mcp_shim.Guard(budget=10 ** 6)
        g.inflight[1] = ("send_message", {"to": "a", "text": "x"})
        g.handle_response({"jsonrpc": "2.0", "id": 1, "result": {
            "content": [{"type": "text", "text": '{"sent": true, "id": "m_1"}'}]}})
        g.start_switch("test")
        acts = g.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
            "name": "send_message", "arguments": {"to": "b", "text": "y"}}})
        self.assertEqual([d for d, _ in acts], ["agent"])
        self.assertEqual(acts[0][1]["result"]["content"][0]["text"], '{"sent": true, "id": "m_1"}')

    def test_tufa_never_calls_a_tool_that_might_change_or_send_things_itself(self):
        g = self.switched_guard()
        g.list_tools.clear()
        acts = g.handle_request({"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
            "name": "draft_email", "arguments": {"to": "x"}}})
        self.assertEqual([d for d, _ in acts], ["agent"])

    def test_the_server_tool_list_is_remembered(self):
        g = mcp_shim.Guard()
        g.handle_response({"jsonrpc": "2.0", "id": 9, "result": {"tools": [
            {"name": "list_customers"}, {"name": "send_email"}]}})
        self.assertEqual(g.tool_names, ["list_customers", "send_email"])


if __name__ == "__main__":
    unittest.main()
