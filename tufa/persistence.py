#!/usr/bin/env python3
"""Durable state for the TUFA gateway.

The gateway keeps everything in memory: which agents it has seen, their egress
windows, whether each is quarantined, the exact records each agent was already
shown (the ``seen`` set), and the synthetic ``shadow`` built at quarantine time.
A restart that lost any of this would break the core promise -- a re-read of a
record the agent saw before quarantine must stay byte-for-byte identical, so the
``seen`` set and the ``shadow`` have to outlive the process.

This module is an *optional* add-on. ``Gateway`` works exactly as before when no
store is passed; only when one is supplied does it load prior state on start and
write through on every change. Standard library only (``sqlite3``), so it keeps
the project's no-dependency promise.

What is and is not persisted, on purpose:
  * persisted: agents (credential, principal, egress window, probe count,
    quarantine flag/reason, route tokens, issued-token set, seen set, shadow
    records, canaries) and the canary-hit log.
  * NOT persisted: the Approver's HMAC key. Outstanding human approvals expire in
    seconds; letting a restart invalidate them fails safe (no approval survives a
    restart) and keeps a signing secret out of the state file.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any, Dict, List, Tuple

from tufa import core as vg

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (cred TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta   (key  TEXT PRIMARY KEY, data TEXT NOT NULL);
"""


def _int_keys(d: Dict[str, Any]) -> Dict[int, Any]:
    """JSON object keys are always strings; record ids are ints. Convert back,
    leaving any genuinely non-integer key untouched rather than crashing."""
    out: Dict[Any, Any] = {}
    for k, v in d.items():
        try:
            out[int(k)] = v
        except (TypeError, ValueError):
            out[k] = v
    return out


def agent_to_json(st: "vg.AgentState") -> str:
    """Serialise one AgentState to a JSON string. Sets become sorted lists,
    deques become lists, the shadow Store becomes its records dict (or null)."""
    return json.dumps({
        "principal": st.principal,
        "egress": [list(e) for e in st.egress],
        "probes": st.probes,
        "quarantined": st.quarantined,
        "reason": st.reason,
        "routes": st.routes,
        "prev_routes": st.prev_routes,
        "issued": sorted(st.issued),
        "seen": {str(k): v for k, v in st.seen.items()},
        "shadow": (None if st.shadow is None
                   else {str(k): v for k, v in st.shadow.records.items()}),
        "canaries": sorted(st.canaries),
        # immune layer (absent in older state files; loaded with safe defaults)
        "tolerance": sorted(st.tolerance),
        "reads": [list(r) for r in st.reads],
        "budget_scale": st.budget_scale,
        "score": st.score,
        "immune_action": st.immune_action,
        "shadowed_by_suspicion": st.shadowed_by_suspicion,
    }, default=str)


def agent_from_json(text: str) -> "vg.AgentState":
    """Rebuild an AgentState from the JSON written by :func:`agent_to_json`."""
    d = json.loads(text)
    st = vg.AgentState(principal=d["principal"])
    # egress entries are mutable [timestamp, bytes] lists by design (the gateway
    # trues them up in place during a call); keep them as lists, not tuples.
    st.egress.extend([list(e) for e in d.get("egress", [])])
    st.probes = int(d.get("probes", 0))
    st.quarantined = bool(d.get("quarantined", False))
    st.reason = d.get("reason", "")
    st.routes = dict(d.get("routes", {}))
    st.prev_routes = dict(d.get("prev_routes", {}))
    st.issued = set(d.get("issued", []))
    st.seen = _int_keys(d.get("seen", {}))
    shadow = d.get("shadow")
    st.shadow = None if shadow is None else vg.Store(_int_keys(shadow))
    st.canaries = set(d.get("canaries", []))
    st.tolerance = set(d.get("tolerance", []))
    st.reads.extend((float(t), int(i)) for t, i in d.get("reads", []))
    st.budget_scale = float(d.get("budget_scale", 1.0))
    st.score = float(d.get("score", 0.0))
    st.immune_action = d.get("immune_action", "ALLOW")
    st.shadowed_by_suspicion = bool(d.get("shadowed_by_suspicion", False))
    return st


class SqliteStore:
    """A thread-safe SQLite-backed snapshot of gateway state.

    The gateway runs under a threading HTTP server, so every connection use is
    guarded by a lock and the connection is opened with ``check_same_thread`` off.
    Writes are whole-state snapshots inside a single transaction: the agent count
    in this prototype is small, and a snapshot can never leave a half-written set
    of agents on disk the way per-field updates could.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")   # durable + concurrent reads
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def load(self) -> Tuple[Dict[str, "vg.AgentState"], List[list]]:
        """Return (agents, canary_hits) rebuilt from disk; empties if the file is new."""
        with self._lock:
            rows = self._conn.execute("SELECT cred, data FROM agents").fetchall()
            meta = self._conn.execute(
                "SELECT data FROM meta WHERE key='canary_hits'").fetchone()
        agents = {cred: agent_from_json(data) for cred, data in rows}
        canary_hits = json.loads(meta[0]) if meta else []
        return agents, canary_hits

    def save(self, agents: Dict[str, "vg.AgentState"], canary_hits: List[list]) -> None:
        """Replace the on-disk snapshot with the current state, atomically."""
        agent_rows = [(cred, agent_to_json(st)) for cred, st in agents.items()]
        hits = json.dumps(canary_hits, default=str)
        with self._lock:
            self._conn.execute("BEGIN")
            self._conn.execute("DELETE FROM agents")
            self._conn.executemany(
                "INSERT INTO agents (cred, data) VALUES (?, ?)", agent_rows)
            self._conn.execute(
                "INSERT OR REPLACE INTO meta (key, data) VALUES ('canary_hits', ?)",
                (hits,))
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
