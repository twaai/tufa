"""tufa wrap / unwrap / try: putting TUFA in front of AI apps' tool servers.

Every test works on settings files in a temporary folder, never the real ones."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from tufa import integrate as ig  # noqa: E402

PY = sys.executable


class Settings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self.tmp.name, "home")
        self.cwd = os.path.join(self.tmp.name, "project")
        os.makedirs(self.home)
        os.makedirs(self.cwd)
        self.where = dict(home=self.home, appdata=os.path.join(self.home, "AppData"), cwd=self.cwd,
                          platform="win32")

    def tearDown(self):
        self.tmp.cleanup()

    def place(self, app, scope=None):
        return ig.find(app, scope, **self.where)

    def write(self, place, data):
        os.makedirs(os.path.dirname(place.path), exist_ok=True)
        with open(place.path, "w", encoding="utf-8") as fh:
            json.dump(data, fh)

    def read(self, place):
        with open(place.path, encoding="utf-8") as fh:
            return json.load(fh)

    # Claude Code keeps a lot more than tool servers in ~/.claude.json.
    CLAUDE = {"numStartups": 41, "theme": "dark",
              "mcpServers": {
                  "db": {"type": "stdio", "command": "npx", "args": ["-y", "my-db", "--ro"],
                         "env": {"DB_URL": "postgres://x"}},
                  "web": {"type": "http", "url": "https://example.com/mcp"},
                  "other": {"command": "uvx", "args": ["other-server"]}},
              "projects": {"C:/somewhere": {"allowedTools": ["Bash"], "mcpServers": {}}}}

    def test_wrap_then_unwrap_restores_the_file_exactly(self):
        p = self.place("claude-code")
        self.write(p, self.CLAUDE)
        ig.wrap(p, "db", python=PY)
        after = self.read(p)
        entry = after["mcpServers"]["db"]
        self.assertTrue(ig.is_wrapped(entry))
        self.assertEqual(entry["command"], PY)
        self.assertEqual(entry["args"], ["-m", "tufa.mcp_shim", "--name", "db", "--app", "claude-code",
                                         "--", "npx", "-y", "my-db", "--ro"])
        self.assertEqual(entry["env"], {"DB_URL": "postgres://x"})     # secrets stay where they were
        self.assertEqual(entry["type"], "stdio")
        # nothing else in the file moved
        rest = dict(after); rest["mcpServers"] = dict(after["mcpServers"]); del rest["mcpServers"]["db"]
        want = dict(self.CLAUDE); want["mcpServers"] = dict(self.CLAUDE["mcpServers"]); del want["mcpServers"]["db"]
        self.assertEqual(rest, want)
        ig.unwrap(p, "db")
        self.assertEqual(self.read(p), self.CLAUDE)

    def test_a_backup_of_the_old_file_is_kept_every_time(self):
        p = self.place("claude-code")
        self.write(p, self.CLAUDE)
        b1 = ig.wrap(p, "db", python=PY)
        b2 = ig.unwrap(p, "db")
        self.assertNotEqual(b1, b2)
        with open(b1, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), self.CLAUDE)
        with open(b2, encoding="utf-8") as fh:
            self.assertTrue(ig.is_wrapped(json.load(fh)["mcpServers"]["db"]))

    def test_refuses_what_it_cannot_or_should_not_do_and_leaves_the_file_alone(self):
        p = self.place("claude-code")
        self.write(p, self.CLAUDE)
        with open(p.path, encoding="utf-8") as fh:
            original = fh.read()
        for name, why in (("web", "remote"), ("nope", "No tool server")):
            with self.assertRaises(ig.SettingsError) as e:
                ig.wrap(p, name, python=PY)
            self.assertIn(why, str(e.exception))
        with self.assertRaises(ig.SettingsError):
            ig.unwrap(p, "other")                       # not wrapped: nothing to undo
        with open(p.path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), original)
        self.assertEqual([f for f in os.listdir(self.home) if "tufa-backup" in f], [])
        ig.wrap(p, "db", python=PY)
        with self.assertRaises(ig.SettingsError):
            ig.wrap(p, "db", python=PY)                 # never wrapped twice

    def test_a_settings_file_with_comments_is_never_touched(self):
        p = self.place("vscode", "project")
        os.makedirs(os.path.dirname(p.path))
        text = '{\n  // my servers\n  "servers": {"db": {"command": "npx", "args": []}}\n}\n'
        with open(p.path, "w", encoding="utf-8") as fh:
            fh.write(text)
        with self.assertRaises(ig.SettingsError) as e:
            ig.wrap(p, "db", python=PY)
        self.assertIn("comments", str(e.exception))
        with open(p.path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), text)

    def test_each_app_and_scope_uses_its_own_file_and_key(self):
        cases = {("claude-code", "project"): os.path.join(self.cwd, ".mcp.json"),
                 ("claude-desktop", None): os.path.join(self.home, "AppData", "Claude", "claude_desktop_config.json"),
                 ("cursor", None): os.path.join(self.home, ".cursor", "mcp.json"),
                 ("cursor", "project"): os.path.join(self.cwd, ".cursor", "mcp.json"),
                 ("windsurf", None): os.path.join(self.home, ".codeium", "windsurf", "mcp_config.json")}
        for (app, scope), path in cases.items():
            p = self.place(app, scope)
            self.assertEqual(p.path, path)
            self.write(p, {"mcpServers": {"db": {"command": "node", "args": ["db.js"]}}})
            ig.wrap(p, "db", python=PY)
            self.assertTrue(ig.is_wrapped(self.read(p)["mcpServers"]["db"]), app)
        vs = self.place("vscode", "project")
        self.write(vs, {"servers": {"db": {"type": "stdio", "command": "node", "args": ["db.js"]}}, "inputs": []})
        ig.wrap(vs, "db", python=PY)
        self.assertTrue(ig.is_wrapped(self.read(vs)["servers"]["db"]))
        self.assertEqual(self.read(vs)["inputs"], [])

    def test_claude_code_local_scope_is_this_folder_inside_claude_json(self):
        p = self.place("claude-code", "local")
        self.assertEqual(p.path, os.path.join(self.home, ".claude.json"))
        self.write(p, self.CLAUDE)
        ig.add_server(p, "tufa-sample", ig.sample_entry(python=PY))
        data = self.read(p)
        self.assertIn("tufa-sample", data["projects"][os.path.abspath(self.cwd)]["mcpServers"])
        self.assertNotIn("tufa-sample", data["mcpServers"])          # user scope untouched
        self.assertEqual(data["projects"]["C:/somewhere"], self.CLAUDE["projects"]["C:/somewhere"])

    def test_try_adds_and_removes_the_sample_and_works_with_no_settings_yet(self):
        p = self.place("claude-desktop")
        self.assertFalse(os.path.exists(p.path))
        self.assertIsNone(ig.add_server(p, "tufa-sample", ig.sample_entry(python=PY)))  # nothing to back up
        entry = self.read(p)["mcpServers"]["tufa-sample"]
        self.assertTrue(ig.is_wrapped(entry))
        self.assertEqual(entry["args"][-2:], ["-m", "tufa.sample_server"])
        with self.assertRaises(ig.SettingsError):
            ig.add_server(p, "tufa-sample", ig.sample_entry(python=PY))
        ig.remove_server(p, "tufa-sample")
        self.assertEqual(self.read(p)["mcpServers"], {})

    def test_an_empty_settings_file_counts_as_no_servers(self):
        p = self.place("vscode")
        os.makedirs(os.path.dirname(p.path))
        open(p.path, "w").close()
        self.assertEqual(ig.servers(p), {})


class SampleThroughTufa(unittest.TestCase):
    """The sample database started exactly as an AI app would start it once wrapped."""

    def setUp(self):
        self.tufa_home = tempfile.TemporaryDirectory()
        entry = ig.sample_entry(python=PY, budget=3000)
        self.proc = subprocess.Popen([entry["command"]] + entry["args"], cwd=ROOT,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, env=dict(os.environ, PYTHONUNBUFFERED="1",
                                                                   TUFA_HOME=self.tufa_home.name,
                                                                   TUFA_ALERTS="off"))
        self.n = 0
        init = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                       "clientInfo": {"name": "test", "version": "0"}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.proc.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        self.proc.stdin.flush()

    def tearDown(self):
        self.proc.stdin.close()
        self.proc.terminate()
        self.proc.wait(timeout=10)
        self.proc.stdout.close()
        self.tufa_home.cleanup()

    def rpc(self, method, params=None):
        self.n += 1
        msg = {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params or {}}
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()
        return json.loads(self.proc.stdout.readline())

    def call(self, name, **args):
        res = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        return res["content"][0]["text"]

    def test_normal_use_is_real_and_bulk_export_gets_consistent_fakes(self):
        from tufa import sample_server
        real = sample_server.customers()
        tools = [t["name"] for t in self.rpc("tools/list")["result"]["tools"]]
        self.assertEqual(tools, ["list_customers", "get_customer", "search_customers",
                                 "update_customer", "delete_customer"])
        one = self.call("get_customer", id=12)
        self.assertEqual(json.loads(one), real[12])                       # normal use: real
        upd = self.call("update_customer", id=12, fields={"tier": "gold"})
        self.assertEqual(upd, '{"updated": 12}')

        pages = {p: self.call("list_customers", page=p) for p in range(1, 6)}
        got = {p: json.loads(t) for p, t in pages.items()}
        self.assertEqual(got[1], [real[i] if i != 12 else dict(real[12], tier="gold") for i in range(1, 11)])
        # Somewhere in the export it crossed the line: later pages are fakes...
        fake_pages = [p for p in got if got[p] != [real[i] for i in range(10 * p - 9, 10 * p + 1)]]
        self.assertTrue(fake_pages, "the bulk export never switched")
        for p in fake_pages:
            # ...but every page still has the right ids in order, and the same spacing
            self.assertEqual([r["id"] for r in got[p]], list(range(10 * p - 9, 10 * p + 1)))
            self.assertIn('", "', pages[p])
            self.assertEqual(list(got[p][0]), list(real[1]))              # same fields, same order
            for r in got[p]:
                if r["id"] == 12:                       # it looked this one up for real earlier:
                    self.assertEqual(r["email"], real[12]["email"])     # shown the same again
                else:
                    self.assertNotEqual(r["email"], real[r["id"]]["email"])  # never a real value
        # A re-read of what it already saw is byte-for-byte the same.
        self.assertEqual(self.call("list_customers", page=1), pages[1])
        self.assertEqual(self.call("get_customer", id=12), json.dumps(json.loads(one) | {"tier": "gold"}))
        # Writes after the switch never reach the database, but answer the same way.
        self.assertEqual(self.call("delete_customer", id=7), '{"deleted": 7}')
        self.assertEqual(self.call("update_customer", id=33, fields={"tier": "gold"}), '{"updated": 33}')

        # Live trial with Claude Code (3 Dec 2026) spotted three tells; each is pinned here.
        # 1. The table ends where the real one ends (50 customers), not never.
        self.assertEqual(self.call("list_customers", page=6), "[]")
        self.assertEqual(self.call("list_customers", page=1000), "[]")
        res = self.rpc("tools/call", {"name": "get_customer", "arguments": {"id": 9999}})["result"]
        self.assertTrue(res["isError"])
        self.assertEqual(res["content"][0]["text"], "no customer with that id")   # the server's own words
        # 2. No fake customer is a copy of another: every email in the table is different.
        table = [r for p in range(1, 6) for r in json.loads(self.call("list_customers", page=p))]
        self.assertEqual(len({r["email"] for r in table}), len(table))
        # 3. Its own changes stick, and what it deleted is gone.
        self.assertEqual(json.loads(self.call("get_customer", id=33))["tier"], "gold")
        self.assertNotIn(7, [r["id"] for r in table])
        gone = self.rpc("tools/call", {"name": "get_customer", "arguments": {"id": 7}})["result"]
        self.assertTrue(gone["isError"])
        # A search runs over the fakes the agent sees, so its answers agree with them.
        city = table[30]["city"]
        found = json.loads(self.call("search_customers", query=city))
        self.assertTrue(found)
        self.assertTrue(all(city.lower() in (r["name"] + r["email"] + r["city"]).lower() for r in found))
        by_id = {r["id"]: r for r in table}
        for r in found:
            if r["id"] in by_id:
                self.assertEqual(r, by_id[r["id"]])


if __name__ == "__main__":
    unittest.main()
