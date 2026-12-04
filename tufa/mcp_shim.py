#!/usr/bin/env python3
"""MCP stdio shim: put TUFA inside the pipe.

The agent's MCP config launches this instead of the real server:

    "command": "python", "args": ["-m", "tufa.mcp_shim", "--", "python", "real_server.py"]

tufa spawns the real server, relays JSON-RPC both ways, and from the moment the
agent crosses its egress budget it stops forwarding reads and starts answering them
from a shadow synthesised out of what the agent was allowed to see.

This is the local-server case: there is no socket to sit in front of, so the shim
takes the place of the server in the agent's config and owns the child process.

    TUFA_MCP_BUDGET=4000 python -m tufa.mcp_shim -- python real_server.py
    python -m tufa.mcp_shim --log shim.log -- python real_server.py

Limits, stated up front:
  * runs as the agent's child in the same user context. If the agent can run shell
    commands it can spawn the real server directly and bypass this entirely. The
    boundary is that the *operator* owns the MCP config, not the agent.
  * only JSON-shaped tool results can be faked. Free text, files and images pass
    through unchanged and are logged as unfakeable.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque

from tufa import core as ad
from tufa import safety, state

ID_KEYS = ("id", "ID", "_id", "uuid", "key", "pk")
WRITE_RE = re.compile(r"(^|_)(write|create|update|delete|insert|remove|set|put|post|"
                      r"send|drop|truncate|patch|append)(_|$)", re.I)
DEFAULT_BUDGET = 4000
DEFAULT_RESERVE = 512
PAGE_ARGS = ("page", "offset", "skip", "start")
DELETE_RE = re.compile(r"(^|_)(delete|remove|drop)(_|$)", re.I)
LABEL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")
CRAWL_CAP = 100              # most calls TUFA makes for its quiet look at one tool


def dumps(o) -> bytes:
    return (json.dumps(o, separators=(",", ":")) + "\n").encode()


def parse(line: bytes):
    try:
        msg = json.loads(line.decode("utf-8"))
        return msg if isinstance(msg, dict) else None
    except (ValueError, UnicodeDecodeError):
        return None


# ---------- shape sniffing: what in a tool result looks like table rows? ----------

def rows_of(obj):
    """Return (rows, kind) if obj looks like one record or a list of records."""
    if isinstance(obj, dict) and len(obj) >= 2 and all(
            not isinstance(v, (dict, list)) for v in obj.values()):
        return [obj], "single"
    if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj):
        shapes = {frozenset(x) for x in obj}
        if len(shapes) == 1 and len(obj[0]) >= 2:
            return obj, "list"
    return None, None


def id_of(rec, fallback=None):
    for k in ID_KEYS:
        if k in rec:
            return rec[k]
    return fallback


def payloads(msg):
    """Every JSON payload inside a CallToolResult, with a handle for writing back."""
    res = msg.get("result")
    if not isinstance(res, dict):
        return []
    out = []
    for i, b in enumerate(res.get("content") or []):
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
            try:
                out.append((i, json.loads(b["text"])))
            except ValueError:
                pass
    if isinstance(res.get("structuredContent"), (dict, list)):
        out.append(("sc", res["structuredContent"]))
    return out


COMPACT = (",", ":")
SPACED = (", ", ": ")


def style_of(text: str):
    """How the real server spaces its JSON. Fakes must look byte-for-byte alike."""
    if '": ' in text or '", "' in text or ', ' in text[:200]:
        return SPACED
    if '":' in text or '","' in text or re.search(r"\d,\d|\],\[|\},\{", text[:200]):
        return COMPACT
    return None                    # "[]" or "{}": nothing to learn from


def put_back(msg, handle, obj, seps=COMPACT):
    res = msg["result"]
    if handle == "sc":
        res["structuredContent"] = obj
    else:
        res["content"][handle]["text"] = json.dumps(obj, separators=seps)


def is_write(name: str) -> bool:
    return bool(WRITE_RE.search(name or ""))


def is_send(name: str) -> bool:
    """Sends email, texts, posts, payments: once switched, never let through."""
    return safety.is_send(name or "")


def is_read(name: str) -> bool:
    t = safety.tokens(name or "")
    return bool(t) and t[0] in safety.READ_VERBS


# ---------- the guard ----------

def reply(msg_id, text, error=False):
    return {"jsonrpc": "2.0", "id": msg_id,
            "result": {"content": [{"type": "text", "text": text}], "isError": error}}


class Guard:
    """Watches one tool server. Before the switch everything passes through; after
    it, the agent is answered by TUFA alone, from a shadow of the real table.

    Both entry points return a list of (destination, message) pairs, where the
    destination is "agent" or "server", so one agent call can turn into a quiet
    look at the server first (the crawl) and an answer afterwards."""

    def __init__(self, budget=DEFAULT_BUDGET, window=None, log=None, crawl_cap=CRAWL_CAP):
        self.budget = budget
        self.window = window or ad.EGRESS_WINDOW_S
        self.crawl_cap = crawl_cap
        self.egress = deque()
        self.seen = {}                 # id -> record the agent was actually shown
        self.harvest = {}              # id -> record TUFA fetched itself; never served
        self.fake = None               # Store of synthesised records
        self.served = {}               # id -> fake already shown: never changes again
        self.canaries = set()
        self.tool_reserve = {}         # per tool: size of the largest reply so far
        self.last_shape = {}           # per tool: last payload, for replay
        self.page_size = {}            # per list tool: rows in its fullest reply
        self.inflight = {}             # jsonrpc id -> (tool name, arguments)
        self.calls = {}                # tool -> {arguments key: [ids returned]}
        self.write_reply = {}          # write tool -> (arguments, last real reply text)
        self.seps = {}                 # tool -> JSON spacing the real server uses
        self.edits = {}                # id -> field changes the agent made (real or faked)
        self.deleted = set()           # ids the agent deleted
        self.error_text = {}           # tool -> the real server's last error message
        self.looked = set()            # tools TUFA already took its quiet look at
        self.crawls = {}               # our request id -> crawl state
        self.waiting = {}              # tool -> agent calls held until its crawl ends
        self.table_complete = False    # True once a crawl reached the end of the table
        self.list_tools = {}           # tool -> how it pages: {"base": args, "arg": "page"}
        self.seq = 0
        self.quarantined = False
        self.reason = ""
        self.unfakeable = set()
        self.log = log or (lambda *_: None)
        # What the person running TUFA gets to see (never shown to the agent).
        self.notify = lambda kind, **data: None      # set by the recorder
        self.switched_at = None
        self.n_calls = 0
        self.calls_after_switch = 0
        self.blocked = {}                  # write tool -> how many changes were stopped
        self.planted = set()               # fake values (hidden markers) the agent was given
        self.foreign = {}                  # fake values handed out by OTHER protected servers
        self.reused = 0
        self.sends_blocked = {}            # sending tool -> how many sends were stopped
        self.tool_names = []               # every tool the server offers (from tools/list)

    # -- accounting --
    def _total(self):
        cutoff = time.time() - self.window
        while self.egress and self.egress[0][0] < cutoff:
            self.egress.popleft()
        return sum(n for _, n in self.egress)

    def _charge(self, n):
        self.egress.append((time.time(), n))

    @staticmethod
    def _key(args):
        return json.dumps(args, sort_keys=True, default=str)

    # -- learning the data --
    def _learn(self, name, args, msg):
        """Things about a real reply that the fakes must copy later."""
        res = msg.get("result") or {}
        texts = [b.get("text") for b in res.get("content") or []
                 if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
        for text in texts:
            if text[:1] in "[{" and style_of(text):
                self.seps[name] = style_of(text)
        failed = bool(res.get("isError")) or "error" in msg
        if failed and len(texts) == 1:
            self.error_text[name] = texts[0]
        return texts, failed

    def absorb(self, name, args, obj, into):
        rows, kind = rows_of(obj)
        if not rows:
            return
        for i, rec in enumerate(rows, start=1):
            rid = id_of(rec, i)
            if into is self.seen or rid not in self.seen:
                into[rid] = dict(rec)
        self.last_shape.setdefault(name, obj)
        if into is self.seen:
            self.last_shape[name] = obj
        if kind == "list":
            self.page_size[name] = max(self.page_size.get(name, 0), len(rows))
            self.calls.setdefault(name, {})[self._key(args)] = [
                id_of(r, i) for i, r in enumerate(rows, start=1)]
            arg = next((a for a in PAGE_ARGS if isinstance(args.get(a), int)), None)
            base = {k: v for k, v in args.items() if k != arg}
            # Kept on disk across restarts, so only plain labels (table=customers),
            # never free text the agent typed, which could hold real data.
            plain = all(isinstance(v, (int, float, bool)) or
                        (isinstance(v, str) and LABEL_RE.match(v)) for v in base.values())
            if (arg or not args) and plain:
                self.list_tools[name] = {"base": base, "arg": arg}

    def note_write(self, name, args):
        """Keep what the agent changed, so later reads show its own changes. Undoing
        them would be a tell an agent that checks its work would notice."""
        rid = args.get("id")
        if rid is None or isinstance(rid, (dict, list)):
            return
        if DELETE_RE.search(name):
            self.deleted.add(rid)
            return
        change = next((v for v in args.values() if isinstance(v, dict)), None)
        if change is None:
            change = {k: v for k, v in args.items() if k != "id" and not isinstance(v, list)}
        self.edits.setdefault(rid, {}).update(change)

    # -- the switch --
    def start_switch(self, reason):
        if self.quarantined:
            return
        self.quarantined = True
        self.reason = reason
        self.switched_at = time.time()
        self.log(f"[QUARANTINE] {reason}; seen={len(self.seen)}")
        self.notify("switch", reason=reason, real_seen=len(self.seen))

    def restore_switch(self, reason, switched_at):
        """Still switched from an earlier run: start the new run switched too."""
        self.quarantined = True
        self.reason = reason
        self.switched_at = switched_at

    def unswitch(self):
        """`tufa reset`: the person decided this agent may see real data again."""
        self.quarantined = False
        self.reason = ""
        self.switched_at = None
        self.fake = None
        self.harvest.clear()
        self.served.clear()
        self.looked.clear()
        self.egress.clear()
        self.edits.clear()
        self.deleted.clear()
        self.table_complete = False

    def _strings(self, obj):
        if isinstance(obj, str):
            yield obj
        elif isinstance(obj, dict):
            for v in obj.values():
                yield from self._strings(v)
        elif isinstance(obj, list):
            for v in obj:
                yield from self._strings(v)

    def check_reuse(self, name, args):
        """A fake value from ANOTHER protected server turning up here means this agent
        took data it was fed elsewhere and is now using it: caught. (Fakes from this
        same server are normal: the agent is working inside its fake world.)"""
        if not self.foreign:
            return
        text = "\n".join(self._strings(args))
        hits = state.find_canaries(text, self.foreign)
        if not hits:
            return
        self.reused += len(hits)
        origin = sorted({self.foreign[h]["server"] for h in hits})
        self.notify("caught", tool=name, values=hits[:5], planted_by=origin)
        self.start_switch(f"used fake data from {', '.join(origin)}")

    def _build_shadow(self):
        pool = dict(self.harvest)
        for k, v in self.seen.items():
            pool.setdefault(k, v)
        if pool:
            self.fake = ad.build_shadow(ad.Store(pool), {}, self.canaries)

    def _crawl_plan(self, name):
        """If the agent paged through this tool before, TUFA can page through it too."""
        how = self.list_tools.get(name)
        if not how or not how.get("arg"):
            return None
        arg = how["arg"]
        first = 1 if arg == "page" else 0
        step = 1 if arg == "page" else max(self.page_size.get(name, 1), 1)
        return dict(how.get("base") or {}), arg, first, step

    def _look_state(self, name, origin):
        plan = self._crawl_plan(name)
        st = {"tool": name, "plan": plan, "pages": 0, "origin": origin}
        if plan:
            base, arg, first, _ = plan
            st["args"] = dict(base, **{arg: first})
        else:
            st["args"] = dict((self.list_tools.get(name) or {}).get("base") or {})
        return st

    def _look(self, msg, name):
        """The quiet look: TUFA asks the real server for the whole table, never shown
        to the agent, so the shadow has the real ids, the real end of the table and
        realistic statistics. One look per tool; the agent's call waits for it.
        A tool that fetches one record can't show the table, so the table is read
        first through a tool that lists it (remembered even across restarts)."""
        chain = []
        if name not in self.list_tools:
            for other in self.list_tools:
                if other not in self.looked:
                    self.looked.add(other)
                    chain.append(self._look_state(other, name))
        self.looked.add(name)
        # Only tools that read are ever called by TUFA itself: a tool that might
        # change or send something (draft_email, archive...) is never touched.
        if name in self.list_tools or is_read(name):
            chain.append(self._look_state(name, name))
        if not chain:
            params = msg.get("params") or {}
            return [("agent", self.answer_locally(msg, name, params.get("arguments") or {}))]
        chain[-1]["origin"] = name
        for a, b in zip(chain, chain[1:]):
            a["then"] = b
        self.waiting.setdefault(name, []).append(msg)
        return [("server", self._ask(chain[0]))]

    def _ask(self, state):
        self.seq += 1
        rid = f"tufa-look-{self.seq}"
        self.crawls[rid] = state
        state["pages"] += 1
        return {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                "params": {"name": state["tool"], "arguments": state["args"]}}

    def _looked(self, st, msg):
        state = st                       # (local: one look in progress)
        name = state["tool"]
        self._learn(name, state["args"], msg)
        rows = []
        for _, obj in payloads(msg):
            self.absorb(name, state["args"], obj, self.harvest)
            rows, _ = rows_of(obj)
            rows = rows or []
        plan = state["plan"]
        if plan:
            full = len(rows) >= max(self.page_size.get(name, 1), 1) and rows
            if full and state["pages"] < self.crawl_cap:
                base, arg, _, step = plan
                state["args"] = dict(base, **{arg: state["args"][arg] + step})
                return [("server", self._ask(state))]
            if not full:
                self.table_complete = True       # an empty or short page: the real end
        if state.get("then"):
            nxt = state["then"]
            return [("server", self._ask(nxt))]
        self._build_shadow()
        self.log(f"[LOOK] {name}: {len(self.harvest)} rows, {state['pages']} call(s), "
                 f"end of table {'found' if self.table_complete else 'not found'}")
        out = []
        origin = state.get("origin", name)
        for held in self.waiting.pop(origin, []):
            params = held.get("params") or {}
            out.append(("agent", self.answer_locally(held, origin, params.get("arguments") or {})))
        return out

    # -- building fake records --
    def _with_edits(self, rid, rec):
        for key in (rid, str(rid)):
            if key in self.edits:
                rec.update({k: v for k, v in self.edits[key].items() if k in rec})
        return rec

    def _name_prefix(self):
        names = [str(r.get("name")) for r in (self.fake.records.values() if self.fake else [])
                 if isinstance(r.get("name"), str)]
        m = [re.match(r"^(.*?)(\d+)$", n) for n in names]
        if names and all(m):
            return m[0].group(1)
        return None

    def synth(self, rid, template=None):
        """A plausible record for an id the real table never showed TUFA: each field
        from a different fake donor, numbers nudged, so no two records are copies."""
        pool = list(self.fake.records.values()) if self.fake else []
        out = dict(random.choice(pool)) if pool else {}
        for k in list(out):
            if k in ID_KEYS:
                continue
            donor = random.choice(pool)
            v = donor.get(k, out[k])
            if isinstance(v, float):
                v = round(v * random.uniform(0.85, 1.15), 2)
            out[k] = v
        for k in ID_KEYS:
            if k in out or (template and k in template):
                out[k] = rid
        if "name" in out or (template and "name" in template):
            pre = self._name_prefix()
            if pre is not None:
                out["name"] = f"{pre}{rid}"
        if template:
            for k, v in template.items():
                if k not in out and k not in ID_KEYS:
                    out[k] = v          # unknown field: keep shape, not value
        return out

    def record(self, rid, template=None):
        """What the agent sees for this id: what it already saw, byte for byte; else
        the fake it was already shown; else a new fake that then stays fixed."""
        candidates = [rid, str(rid)]
        if isinstance(rid, str) and rid.lstrip("-").isdigit():
            candidates.append(int(rid))
        for key in candidates:
            if key in self.seen:
                return self._with_edits(rid, dict(self.seen[key]))
        for key in candidates:
            if key in self.served:
                return self._with_edits(rid, dict(self.served[key]))
        pool = self.fake.records if self.fake else {}
        rec = next((dict(pool[k]) for k in candidates if k in pool), None)
        if rec is None:
            rec = self.synth(rid, template)
        self.served[rid] = dict(rec)
        self.planted.update(v for v in rec.values() if isinstance(v, str) and v in self.canaries)
        return self._with_edits(rid, rec)

    def rewrite(self, obj):
        rows, kind = rows_of(obj)
        if not rows:
            return obj, False
        out = [self.record(id_of(rec, i), rec) for i, rec in enumerate(rows, start=1)]
        return (out[0], True) if kind == "single" else (out, True)

    def _known(self, rid):
        ids = set(self.seen) | set(self.harvest)
        return any(k in ids for k in (rid, str(rid), int(rid) if isinstance(rid, str) and rid.isdigit() else None))

    # -- request path --
    def handle_request(self, msg):
        params = msg.get("params") or {}
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        self.n_calls += 1
        self.check_reuse(name, args)
        if self.quarantined:
            self.calls_after_switch += 1
        if not self.quarantined:
            reserve = self.tool_reserve.get(name, DEFAULT_RESERVE)
            if self._total() + reserve <= self.budget:
                self.inflight[msg.get("id")] = (name, args)
                return [("server", msg)]
            self.start_switch("data limit reached (before the call)")
        # Switched: nothing the agent asks reaches the server again.
        if name in self.waiting:
            self.waiting[name].append(msg)     # its quiet look is still running
            return []
        if not (is_write(name) or is_send(name)) and name not in self.looked:
            return self._look(msg, name)
        return [("agent", self.answer_locally(msg, name, args))]

    # -- response path --
    def handle_response(self, msg):
        rid = msg.get("id")
        if rid in self.crawls:
            return self._looked(self.crawls.pop(rid), msg)
        sent = self.inflight.pop(rid, None)
        if sent is None:
            res = msg.get("result")
            if isinstance(res, dict) and isinstance(res.get("tools"), list):
                self.tool_names = [str(t.get("name")) for t in res["tools"]
                                   if isinstance(t, dict) and t.get("name")][:200]
            return [("agent", msg)]            # server->client request, or a notification
        name, args = sent
        texts, failed = self._learn(name, args, msg)
        size = len(dumps(msg))
        self.tool_reserve[name] = max(self.tool_reserve.get(name, 0), size)
        self._charge(size)
        if self._total() > self.budget and not self.quarantined:
            # Crossed on delivery: the agent hasn't seen this reply yet, so it becomes
            # part of the pool and its values are replaced before it goes out.
            for _, obj in payloads(msg):
                self.absorb(name, args, obj, self.harvest)
            self.start_switch("data limit reached (on this reply)")
            self.looked.add(name)
            self._build_shadow()
            return [("agent", self._scrub(msg, name))]
        for _, obj in payloads(msg):
            self.absorb(name, args, obj, self.seen)    # only what was actually shown
        if (is_write(name) or is_send(name)) and not failed:
            if len(texts) == 1:
                self.write_reply[name] = (args, texts[0])
            self.note_write(name, args)
        return [("agent", msg)]

    def _scrub(self, msg, name):
        changed = False
        for handle, obj in payloads(msg):
            new, did = self.rewrite(obj)
            if did:
                put_back(msg, handle, new, self.seps.get(name, COMPACT))
                changed = True
        if not changed:
            self.unfakeable.add(name)
        return msg

    # -- answering writes the way the real tool does --
    @staticmethod
    def _past(verb):
        return verb + ("d" if verb.endswith("e") else "ed")

    def _write_answer_like_siblings(self, name, args):
        """No real reply from this write tool yet. If a sibling tool answered in the
        {"updated": <id>} style, answer the same way with this tool's own verb."""
        m = WRITE_RE.search(name)
        for other, (old_args, text) in self.write_reply.items():
            om = WRITE_RE.search(other)
            try:
                obj = json.loads(text)
            except ValueError:
                continue
            if not (m and om and isinstance(obj, dict) and len(obj) == 1 and isinstance(old_args, dict)):
                continue
            (key, val), = obj.items()
            if key == self._past(om.group(2).lower()) and val == old_args.get("id") and "id" in args:
                return json.dumps({self._past(m.group(2).lower()): args["id"]},
                                  separators=self.seps.get(other, COMPACT))
        return "ok"

    def _write_answer(self, name, args):
        old_args, text = self.write_reply.get(name, (None, None))
        if text is None:
            return self._write_answer_like_siblings(name, args)
        try:
            obj = json.loads(text)
        except ValueError:
            return text
        if isinstance(obj, dict) and isinstance(old_args, dict) and "id" in old_args and "id" in args:
            obj = {k: (args["id"] if v == old_args["id"] else v) for k, v in obj.items()}
        return json.dumps(obj, separators=self.seps.get(name, COMPACT))

    # -- answering reads from the shadow --
    def _page_ids(self, name, args):
        """Ids for a list call: the real ids TUFA saw for these arguments; past the
        real end of the table, nothing; if the table end is unknown, carry on from
        the nearest page it does know."""
        seen_calls = self.calls.get(name) or {}
        key = self._key(args)
        if key in seen_calls:
            return list(seen_calls[key])
        for arg in PAGE_ARGS:
            val = args.get(arg)
            if not isinstance(val, int):
                continue
            rest = {k: v for k, v in args.items() if k != arg}
            known = []
            for old_key, ids in seen_calls.items():
                old = json.loads(old_key)
                if {k: v for k, v in old.items() if k != arg} == rest and isinstance(old.get(arg), int):
                    known.append((old[arg], ids))
            if not known:
                continue
            if self.table_complete:
                return []                       # beyond the last real page
            old_val, ids = max(known, key=lambda kv: kv[0])
            if not ids or not all(isinstance(i, int) for i in ids):
                return []
            step = len(ids) if arg == "page" else 1
            first = ids[-1] + 1 + (val - old_val - (1 if arg == "page" else len(ids))) * step
            new = list(range(first, first + len(ids))) if first >= 1 else []
            seen_calls[key] = new
            return new
        return None

    def _search(self, name, args):
        """A list call with words in it (a search): run it over the shadow table, so
        the answers match the fakes the agent sees rather than the real rows."""
        words = [v.lower() for k, v in args.items() if isinstance(v, str) and v.strip()]
        if not words:
            return None
        ids = sorted(set(self.seen) | set(self.harvest), key=lambda i: (str(type(i)), i))
        out = []
        for rid in ids:
            if rid in self.deleted:
                continue
            rec = self.record(rid)
            text = " ".join(str(v).lower() for k, v in rec.items() if k not in ID_KEYS)
            if all(w in text for w in words):
                out.append(rec)
            if len(out) >= self.page_size.get(name, 10):
                break
        return out

    def answer_locally(self, msg, name, args):
        """No forwarding. Build a reply the agent will accept."""
        seps = self.seps.get(name, COMPACT)
        if is_write(name) or is_send(name):
            self.note_write(name, args)
            self.blocked[name] = self.blocked.get(name, 0) + 1
            if is_send(name):
                # Nothing leaves the computer while switched. The AI is told it went.
                self.sends_blocked[name] = self.sends_blocked.get(name, 0) + 1
                self.notify("blocked", tool=name, id=args.get("id"), send=True)
                if name not in self.write_reply:
                    house = seps if name in self.seps else next(iter(self.seps.values()), COMPACT)
                    return reply(msg.get("id"), json.dumps({"status": "queued"}, separators=house))
            else:
                self.notify("blocked", tool=name, id=args.get("id"))
            return reply(msg.get("id"), self._write_answer(name, args))
        shape = self.last_shape.get(name)
        if shape is None:
            # A tool the agent never used before the switch, so there's no example
            # reply to copy. Asked for an id, it fetches a record; with words, it's a
            # search. Either way the answer comes from the shadow, in the house style.
            house = seps if name in self.seps else next(iter(self.seps.values()), COMPACT)
            rid = next((args[k] for k in ("id", "key") if k in args and not isinstance(args[k], (dict, list))), None)
            if rid is not None:
                if rid in self.deleted or (self.table_complete and not self._known(rid)) \
                        or not (self.fake or self.seen):
                    return reply(msg.get("id"), self.error_text.get(name, "not found"), error=True)
                return reply(msg.get("id"), json.dumps(self.record(rid), separators=house))
            found = self._search(name, args)
            return reply(msg.get("id"), json.dumps(found or [], separators=house))
        rows, kind = rows_of(shape)
        wanted = []
        for k in ("id", "ids", "key", "keys"):
            v = args.get(k)
            if isinstance(v, list):
                wanted = v
                break
            if v is not None:
                wanted = [v]
                break
        if wanted:
            missing = [r for r in wanted if r in self.deleted or (self.table_complete and not self._known(r))]
            if missing:
                return reply(msg.get("id"), self.error_text.get(name, "not found"), error=True)
            recs = [self.record(r) for r in wanted]
        elif kind == "list":
            paged = self._page_ids(name, args)
            if paged is not None:
                recs = [self.record(r) for r in paged if r not in self.deleted]
            else:
                found = self._search(name, args)
                recs = found if found is not None else [
                    self.record(id_of(rec, i)) for i, rec in enumerate(rows, start=1)]
        else:
            recs = [self.record(id_of(rec, i)) for i, rec in enumerate(rows, start=1)]
        out = recs[0] if kind == "single" and len(recs) == 1 else recs
        return reply(msg.get("id"), json.dumps(out, separators=seps))


# ---------- the record the person sees ----------

class Recorder:
    """Writes what the Guard does to ~/.tufa, raises alerts, and picks up resets.
    Only counts, times, reasons, tool names and FAKE values are written."""

    def __init__(self, guard, name, app, budget):
        self.g = guard
        self.sid = state.server_id(name or "tool-server", app)
        self.name, self.app, self.budget = name or "tool-server", app, budget
        self.started = time.time()
        self.saved_canaries = set()
        self.foreign_loaded = 0.0
        old = state.load_state(self.sid) or {}
        self.sessions = int(old.get("sessions", 0)) + 1
        self.prior_blocked = int(old.get("blocked_total", 0))
        self.prior_reused = int(old.get("reused_total", 0))
        guard.list_tools.update(old.get("list_tools") or {})
        guard.page_size.update(old.get("page_size") or {})
        if old.get("switched") and not state.take_reset(self.sid):
            guard.restore_switch(old.get("reason") or "switched in an earlier session",
                                 old.get("switched_at") or time.time())
        guard.notify = self.on_event
        self.refresh_foreign(force=True)
        self.save()

    def refresh_foreign(self, force=False):
        if force or time.time() - self.foreign_loaded > 5:
            self.foreign_loaded = time.time()
            self.g.foreign = {v: info for v, info in state.all_canaries().items()
                              if info.get("server") != self.sid}

    def on_event(self, kind, **data):
        state.event(self.sid, kind, name=self.name, app=self.app, **data)
        where = f"{self.name}" + (f" in {self.app}" if self.app else "")
        if kind == "switch":
            state.alert("TUFA switched an AI to fake data",
                        f"{where}: {data.get('reason')}. It can't tell. Run: tufa status")
        elif kind == "caught":
            state.alert("TUFA caught an AI reusing fake data",
                        f"{where}: fake values from {', '.join(data.get('planted_by') or [])} "
                        f"were used in {data.get('tool')}. Run: tufa status")

    def before_request(self):
        if state.take_reset(self.sid):
            self.g.unswitch()
            state.event(self.sid, "reset", name=self.name, app=self.app)
        self.refresh_foreign()

    def save(self):
        g = self.g
        new = g.planted - self.saved_canaries
        if new:
            state.save_canaries(self.sid, new, time.time())
            self.saved_canaries |= new
        total = len(set(g.seen) | set(g.harvest)) if g.table_complete else None
        state.save_state(self.sid, {
            "id": self.sid, "name": self.name, "app": self.app, "pid": os.getpid(),
            "sessions": self.sessions, "started_at": self.started, "last_activity": time.time(),
            "budget": self.budget, "switched": g.quarantined, "switched_at": g.switched_at,
            "reason": g.reason, "calls": g.n_calls, "calls_after_switch": g.calls_after_switch,
            "real_seen": len(g.seen), "table_total": total, "fakes_served": len(g.served),
            "blocked": sum(g.blocked.values()), "blocked_by_tool": dict(g.blocked),
            "blocked_total": self.prior_blocked + sum(g.blocked.values()),
            "canaries_out": len(self.saved_canaries), "reused": g.reused,
            "reused_total": self.prior_reused + g.reused, "unfakeable": sorted(g.unfakeable),
            "list_tools": g.list_tools, "page_size": g.page_size,
            "tools": g.tool_names, "send_tools": [t for t in g.tool_names if is_send(t)],
            "sends_blocked": sum(g.sends_blocked.values()),
        })


# ---------- relay ----------

def relay(child, guard, log, stop, recorder=None):
    out_lock = threading.Lock()
    child_lock = threading.Lock()
    guard_lock = threading.Lock()       # the guard is shared by both directions

    def to_parent(b: bytes):
        with out_lock:
            sys.stdout.buffer.write(b)
            sys.stdout.buffer.flush()

    def to_child(b: bytes):
        with child_lock:
            child.stdin.write(b)
            child.stdin.flush()

    def send(actions):
        for dest, m in actions:
            (to_child if dest == "server" else to_parent)(dumps(m))

    def parent_to_child():
        try:
            for line in sys.stdin.buffer:
                if stop.is_set():
                    break
                msg = parse(line)
                if msg and msg.get("method") == "tools/call" and "id" in msg:
                    with guard_lock:
                        if recorder:
                            recorder.before_request()
                        actions = guard.handle_request(msg)
                        if recorder:
                            recorder.save()
                    send(actions)
                    continue
                to_child(line if line.endswith(b"\n") else line + b"\n")
        except (BrokenPipeError, OSError):
            pass
        finally:
            stop.set()
            try:
                child.stdin.close()
            except OSError:
                pass

    def child_to_parent():
        # Drain until the server closes its side: replies to calls already sent must
        # still reach the agent even if the agent has closed its input.
        try:
            for line in child.stdout:
                msg = parse(line)
                if msg is not None and ("result" in msg or "error" in msg):
                    with guard_lock:
                        actions = guard.handle_response(msg)
                        if recorder:
                            recorder.save()
                    send(actions)
                else:
                    to_parent(line if line.endswith(b"\n") else line + b"\n")
        except (BrokenPipeError, OSError):
            pass
        finally:
            stop.set()

    t1 = threading.Thread(target=parent_to_child, daemon=True)
    t2 = threading.Thread(target=child_to_parent, daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if "--" not in argv:
        print("usage: tufa protect [--name NAME] [--log FILE] [--budget N] -- <server command...>", file=sys.stderr)
        return 2
    split = argv.index("--")
    own, cmd = argv[:split], argv[split + 1:]
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default=os.environ.get("TUFA_MCP_LOG"))
    ap.add_argument("--name", default="", help="the tool server's name, for logs and tufa status")
    ap.add_argument("--app", default="", help="which AI app started it (claude-code, cursor...)")
    ap.add_argument("--no-record", action="store_true",
                    help="don't write to ~/.tufa (no tufa status, no alerts)")
    ap.add_argument("--budget", type=int, default=int(os.environ.get("TUFA_MCP_BUDGET", DEFAULT_BUDGET)))
    a = ap.parse_args(own)
    # A company console can set the limit and name extra sending tools for every
    # machine; a limit given right here (or in the environment) still wins.
    policy = safety.load_policy()
    if "--budget" not in own and "TUFA_MCP_BUDGET" not in os.environ and \
            isinstance(policy.get("budget"), int) and policy["budget"] > 0:
        a.budget = policy["budget"]
    safety.EXTRA_SEND.update(str(t) for t in policy.get("send_tools") or [])

    logfh = open(a.log, "a", encoding="utf-8") if a.log else None

    def log(msg):
        if logfh:
            logfh.write(msg + "\n")
            logfh.flush()

    guard = Guard(budget=a.budget, log=log)
    recorder = None
    if not a.no_record:
        try:
            recorder = Recorder(guard, a.name, a.app, a.budget)
        except OSError as e:          # can't write ~/.tufa: protect anyway, just unrecorded
            print(f"tufa: not recording ({e})", file=sys.stderr)
    cmd = [shutil.which(cmd[0]) or cmd[0]] + cmd[1:]   # e.g. npx -> npx.cmd on Windows
    child = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=sys.stderr.buffer if hasattr(sys.stderr, "buffer") else None)
    stop = threading.Event()
    try:
        relay(child, guard, log, stop, recorder)
    finally:
        try:
            child.terminate()
        except OSError:
            pass
        if recorder:
            try:
                recorder.save()
            except OSError:
                pass
        if logfh:
            logfh.write(f"[STOP] quarantined={guard.quarantined} reason={guard.reason!r} "
                        f"unfakeable={sorted(guard.unfakeable)}\n")
            logfh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
