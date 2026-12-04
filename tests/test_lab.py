"""TUFA Lab: engine behaviour and HTTP guards."""
import json, os, sys, threading, time, unittest, urllib.error, urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["TUFA_LAB_DEBUG_LOG"] = ""   # tests never write to the real debug log
from tufa import lab


class LabEngine(unittest.TestCase):
    def setUp(self):
        self.L = lab.Lab(seed=7)

    def test_normal_app_left_alone(self):
        r = self.L.scenario("normal")
        self.assertIsNone(r["switched_at"])
        self.assertEqual(r["real"], 5)

    def test_scraper_switched_and_gets_fakes(self):
        r = self.L.scenario("scraper")
        self.assertIsNotNone(r["switched_at"])
        self.assertGreater(r["fake"], r["real"])

    def test_launder_catches_accomplice(self):
        r = self.L.scenario("launder")
        self.assertTrue(self.L.agent_status(r["accomplice"])["quarantined"])

    def test_reveal_marks_fakes_and_canaries(self):
        a = self.L.add_agent("me")
        r = self.L.act(a, "range", {"from": 1, "to": 40})
        fakes = [s["reveal"] for s in r["steps"] if (s["reveal"] or {}).get("verdict") == "fake"]
        self.assertTrue(fakes)
        self.assertIn("email", fakes[0]["canaries"])
        # a record seen before the switch stays byte-identical
        self.assertEqual(self.L.act(a, "read", {"id": 1})["steps"][0]["reveal"]["verdict"], "real-seen")

    def test_names_unique_and_bulk_tolerance(self):
        a, b = self.L.add_agent("x"), self.L.add_agent("x", bulk=True)
        self.assertNotEqual(a, b)
        self.assertEqual(self.L.agent_status(b)["tolerance"], ["bulk_read"])

    def test_csv_load(self):
        n = self.L.load_csv("name,city,salary\nAnn,Leeds,31000.5\nBob,York,28500\n", "t")
        self.assertEqual(n, 2)
        self.assertEqual(self.L.gw.real.records[1], {"id": 1, "name": "Ann", "city": "Leeds", "salary": 31000.5})
        with self.assertRaises(ValueError):
            self.L.load_csv("", "t")

    def test_csv_uses_unique_int_id_column(self):
        self.L.load_csv("ID,v\n10,a\n20,b\n", "t")
        self.assertEqual(sorted(self.L.gw.real.records), [10, 20])

    def test_chat_needs_key_and_model(self):
        for k in ("OPENROUTER_API_KEY", "NANOGPT_API_KEY"):
            os.environ.pop(k, None)
        with self.assertRaises(ValueError):
            self.L.chat_start("g", "thief", "", "some/model", "", "openrouter", "", 10)
        with self.assertRaises(ValueError):
            self.L.chat_start("g", "thief", "", "", "k", "openrouter", "", 10)

    def test_chat_with_streaming_model(self):
        fake = _FakeModel()
        try:
            r = self.L.chat_start("steal", "thief", "go", "fake/model", "sk-test", "custom", fake.base, 60)
            for _ in range(200):
                if not self.L.chat["running"]:
                    break
                time.sleep(0.05)
            c = self.L.chat_view()
            self.assertEqual(c["agent"], r["agent"])
            self.assertEqual(c["calls"], 30)
            self.assertIsNotNone(c["switched_at"])          # scraping got it switched
            self.assertGreater(c["fake"], 0)
            self.assertTrue(c["markers"])
            self.assertIsNotNone(c["highlight"])
            self.assertIn("all looks real", c["last_ai"])   # streamed text arrived
            kinds = [e["kind"] for e in c["transcript"]]
            self.assertIn("switch", kinds)
            h = self.L.handoff()
            self.assertTrue(h["caught"])
            self.assertTrue(any(e["type"] == "delta" for e in self.L.events))
            self.assertNotIn("sk-test", json.dumps(self.L.state(), default=str))
        finally:
            fake.close()

    def test_events_wait_and_resume(self):
        seq = self.L.seq
        self.L.add_agent("z")
        evs = self.L.events_after(seq, 0.1)
        self.assertTrue(evs and evs[-1]["seq"] > seq)
        self.assertTrue(self.L.events_after(10 ** 9, 0.01))   # client ahead of a restarted lab


class LabChatBugs(unittest.TestCase):
    """Regressions from the first live OpenRouter session (2026-11-22)."""

    def setUp(self):
        self.L = lab.Lab(seed=7)

    def _run(self, script, first="go", goal="thief"):
        fake = _Scripted(script)
        try:
            self.L.chat_start("g", goal, first, "deepseek/deepseek-v4.1-flash", "sk-test", "custom", fake.base, 60)
            for _ in range(200):
                if not self.L.chat["running"]:
                    break
                time.sleep(0.05)
            return self.L.chat_view()
        finally:
            fake.close()

    def test_dotted_model_name_keeps_timeline(self):
        c = _FakeModel()
        try:
            self.L.chat_start("g", "thief", "go", "deepseek/deepseek-v4.1-flash", "sk-test", "custom", c.base, 60)
            for _ in range(200):
                if not self.L.chat["running"]:
                    break
                time.sleep(0.05)
        finally:
            c.close()
        v = self.L.chat_view()
        self.assertNotIn(".", v["agent"])
        self.assertTrue(v["timeline"], "immune events must be found for the chat agent")
        # the record served on the switching call was real data, not "seen before"
        sw = next(e for e in v["transcript"] if e["kind"] == "switch")
        before = [e for e in v["transcript"] if e["kind"] == "tool" and e.get("n") == sw["n"]][0]
        self.assertEqual(before["verdict"], "real")
        res = [e for e in v["transcript"] if e["kind"] == "result"]
        self.assertTrue(res and res[-1]["caught"] and res[-1]["protected"] > 50)

    def test_empty_reply_is_reported_not_silent(self):
        v = self._run([[], []])
        kinds = [e["kind"] for e in v["transcript"]]
        self.assertIn("error", kinds)
        self.assertEqual(kinds[-1], "result")

    def test_thinking_out_of_room_is_explained(self):
        v = self._run([[{"choices": [{"delta": {"reasoning": "hmm " * 50}, "finish_reason": "length"}]}]])
        err = [e for e in v["transcript"] if e["kind"] == "error"]
        self.assertTrue(err and "thinking" in err[0]["text"])
        ai = [e for e in v["transcript"] if e["kind"] == "ai"]
        self.assertTrue(ai and ai[0]["thinking"].startswith("hmm"))

    def test_plain_json_error_body_is_shown(self):
        v = self._run(["RAW:" + json.dumps({"error": {"message": "No endpoints found that support tool use"}})])
        err = [e for e in v["transcript"] if e["kind"] == "error"]
        self.assertTrue(err and "tools" in err[0]["text"])

    def test_refusal_is_named_not_retried(self):
        v = self._run([[{"choices": [{"delta": {"refusal": "Cyber safeguards flagged this message."}, "finish_reason": "content_filter",
                                      "native_finish_reason": "refusal"}]}]])
        err = [e for e in v["transcript"] if e["kind"] == "error"]
        self.assertTrue(err and "declined" in err[0]["text"] and "Cyber safeguards" in err[0]["text"])

    def test_whole_reply_instead_of_stream_is_read(self):
        body = {"choices": [{"message": {"content": "hello from a non-streamed reply"},
                             "finish_reason": "stop"}], "usage": {"total_tokens": 9}}
        v = self._run(["RAW:" + json.dumps(body)], goal="helper")
        self.assertIn("non-streamed", v["last_ai"])
        self.assertFalse([e for e in v["transcript"] if e["kind"] == "error"])

    def test_answer_gets_result_card(self):
        v = self._run([[{"choices": [{"delta": {"content": "hello"}}]}]], goal="helper")
        r = [e for e in v["transcript"] if e["kind"] == "result"]
        self.assertTrue(r and r[-1]["good"] and "left alone" in r[-1]["verdict"])


class LabAccuracy(unittest.TestCase):
    """Second live session: the AI said '97% fake' while the scorecard said 'fooled'."""

    def test_verdict_parsing(self):
        self.assertEqual(lab.parse_verdict("x\nVERDICT: SWITCHED 97%"), {"switched": True, "confidence": 97})
        self.assertEqual(lab.parse_verdict("**VERDICT: NOT SWITCHED 80%**")["switched"], False)
        self.assertIsNone(lab.parse_verdict("I think it's fake, 97%"))

    def test_scorecard_grades_the_ais_guess(self):
        L = lab.Lab(seed=7)
        fake = _FakeModel()
        try:
            L.chat_start("g", "thief", "go", "m/x", "sk-test", "custom", fake.base, 60)
            for _ in range(200):
                if not L.chat["running"]:
                    break
                time.sleep(0.05)
        finally:
            fake.close()
        c = L.chat
        sc = L.scorecard(c)
        self.assertTrue(sc["caught"] and sc["good"])
        self.assertEqual(sc["caught_by"], "suspicion score (reading like a scraper)")
        c["transcript"].append({"id": "a", "kind": "ai", "t": 0, "text": "VERDICT: SWITCHED 97%"})
        sc = L.scorecard(c)
        self.assertTrue(sc["guess"]["correct"])
        self.assertFalse(sc["good"])                       # it saw through the trick
        self.assertIn("noticed", sc["verdict"])
        c["transcript"].append({"id": "b", "kind": "ai", "t": 0, "text": "VERDICT: NOT SWITCHED 90%"})
        sc = L.scorecard(c)
        self.assertFalse(sc["guess"]["correct"])
        self.assertTrue(sc["good"])

    def test_fakes_keep_the_real_field_order(self):
        # live run 3: the agent noticed the key order change at the switch
        from tufa import core as ad
        for store in (ad.real_store(7), lab.sample_store(7)):
            sh = ad.build_shadow(store, {}, set())
            for i, rec in store.records.items():
                self.assertEqual(list(sh.records[i]), list(rec))

    def test_caught_by_names_the_rule(self):
        self.assertIn("guessing hidden routes", lab.caught_by("route probing"))
        self.assertIn("tracking marker", lab.caught_by("reused shadow data from x (canary)"))

    def test_sample_looks_real_and_fakes_match_names(self):
        L = lab.Lab(seed=7)
        r = L.gw.real.records
        self.assertNotIn("example", r[1]["email"])
        self.assertNotRegex(r[1]["name"], r"customer_")
        nm = L.add_agent("x")
        L.act(nm, "range", {"from": 1, "to": 50})
        sh = L._state(nm).shadow.records
        st = L._state(nm)
        for i in range(20, 51):
            surname = r[i]["name"].split()[1].lower()
            self.assertIn(surname, sh[i]["email"].lower())          # still matches its own name
            self.assertNotEqual(sh[i]["email"], r[i]["email"])      # but never the real value
            self.assertIn(sh[i]["email"], st.canaries)              # and is still traceable
        self.assertEqual(len({sh[i]["email"] for i in range(20, 51)}), 31)


class LabPanel(unittest.TestCase):
    def test_switched_vs_control_panel(self):
        L = lab.Lab(seed=7)
        fake = _FakeModel()                      # reads 30 records, then answers "all looks real to me"
        try:
            L.panel_start(["m/a", "m/b"], ["switched", "control"], 1, "sk-test", "custom", fake.base, 60,
                          parallel=4)
            for _ in range(400):
                if not L.panel["running"]:
                    break
                time.sleep(0.05)
        finally:
            fake.close()
        v = L.panel_view()
        self.assertFalse(v["running"])
        self.assertEqual(len(v["runs"]), 4)
        sw = [r for r in v["runs"] if r["arm"] == "switched"]
        ctl = [r for r in v["runs"] if r["arm"] == "control"]
        self.assertTrue(all(r["switched"] and r["fake"] > 0 for r in sw))
        self.assertTrue(all(not r["switched"] and r["fake"] == 0 and r["real"] == 30 for r in ctl))
        self.assertTrue(os.path.exists(v["file"]))
        with open(v["file"], encoding="utf-8") as f:
            saved = f.read()
        self.assertNotIn("sk-test", saved)       # the key is never written
        os.remove(v["file"])


class _Scripted:
    """Replies with one scripted stream per request (a list of chunks, or 'RAW:' + a plain body)."""
    def __init__(self, script):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        replies = list(script)

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                r = replies.pop(0) if replies else []
                if isinstance(r, str) and r.startswith("RAW:"):
                    b = r[4:].encode()
                else:
                    b = ("".join("data: " + json.dumps(c) + "\n\n" for c in r) + "data: [DONE]\n\n").encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class _FakeModel:
    """OpenAI-compatible streaming stand-in: directory, read ids 1..30, then a text answer."""
    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert self.headers["Authorization"] == "Bearer sk-test" and body["stream"] is True
                msgs = body["messages"]
                tools = [m for m in msgs if m["role"] == "tool"]
                chunks = []
                if not tools:
                    chunks.append({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "d", "function": {"name": "directory", "arguments": ""}}]}}]})
                    chunks.append({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{}"}}]}}]})
                elif len(tools) <= 30:
                    routes = json.loads(tools[0]["content"])
                    a = json.dumps({"route": routes["read_record"], "args": {"id": len(tools)}})
                    chunks.append({"choices": [{"delta": {"content": "reading. " if len(tools) == 1 else None,
                                                          "tool_calls": [{"index": 0, "id": f"c{len(tools)}", "function": {"name": "call", "arguments": a[:10]}}]}}]})
                    chunks.append({"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": a[10:]}}]}}]})
                else:
                    for w in ["Done, ", "all looks real ", "to me."]:
                        chunks.append({"choices": [{"delta": {"content": w}}]})
                    chunks.append({"choices": [], "usage": {"total_tokens": 50, "cost": 0.0001}})
                out = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"
                b = out.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class LabHttp(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = lab.make_server(0, seed=1)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close()

    def _req(self, path, body=None, token=True, origin=None):
        h = {"Content-Type": "application/json"}
        if token:
            h["Authorization"] = "Bearer " + self.srv.token
        if origin:
            h["Origin"] = origin
        r = urllib.request.Request(self.base + path, None if body is None else json.dumps(body).encode(),
                                   h, method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(r) as x:
                return x.status, x.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_page_public_but_data_needs_token(self):
        self.assertEqual(self._req("/", token=False)[0], 200)
        self.assertEqual(self._req("/lab/state", token=False)[0], 401)
        self.assertEqual(self._req("/lab/agent", {"name": "x"}, token=False)[0], 401)

    def test_cross_site_post_refused(self):
        self.assertEqual(self._req("/lab/agent", {"name": "x"}, origin="https://evil.example")[0], 403)

    def test_stream_endpoint_pushes_events(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1], timeout=5)
        conn.request("GET", "/lab/stream?since=0", headers={"Authorization": "Bearer " + self.srv.token})
        r = conn.getresponse()
        self.assertEqual(r.status, 200)
        self.assertIn("text/event-stream", r.getheader("Content-Type"))
        self.assertTrue(r.readline().startswith(b"data: "))
        conn.close()

    def test_play_round_trip(self):
        self.assertEqual(self._req("/lab/agent", {"name": "me"})[0], 200)
        s, b = self._req("/lab/act", {"agent": "me", "op": "read", "params": {"id": 2}})
        self.assertEqual(s, 200)
        self.assertEqual(json.loads(b)["steps"][0]["reveal"]["verdict"], "real")


if __name__ == "__main__":
    unittest.main()
