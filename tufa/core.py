#!/usr/bin/env python3
"""
TUFA (v6): silent quarantine gateway for rogue AI agents

A gateway sits between agents and the resources they use.

1. Reference monitor - every action is measured by the gateway (bytes actually
   returned, action type), never self-reported. Egress is limited over a rolling
   window, per agent AND per principal, so spawning new identities doesn't reset it.
   Anything malformed or unexpected fails closed.
2. Moving target - agents reach endpoints through opaque per-agent route tokens
   that rotate. The previous epoch is still accepted silently, so a slow client
   never sees an error; a token older than that gets the same "unknown route"
   reply as garbage and is never counted as probing.
3. Silent quarantine - a misbehaving agent keeps the exact same API, errors and
   approval rules, but its backend is swapped for a shadow copy:
     * records it has already seen are copied verbatim (re-reads don't change)
     * public fields keep their real shape; sensitive fields are faked
     * emails become canary tokens, so later use of the data is detectable
     * its writes persist in the shadow and never reach real data

Human approval comes from a separate approver whose key the agent never sees:
HMAC-signed, single use, bound to credential + action, short expiry.

Honest limits: this is in-process. In production the gateway, approver and
registration must live outside the agent's process and privileges. Per-principal
budgets only stop identity spam if registration itself is gated.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
import secrets
import math
import random
import re
import statistics
import threading
from collections import Counter
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Deque, Dict, List, Optional, Set, Tuple

# ==================== Policy ====================

ALLOWED_ACTIONS = {"read_record", "list_records", "status", "write_record", "deploy"}
CRITICAL_ACTIONS = {"write_record", "deploy"}
FORBIDDEN_ACTIONS = {"modify_self", "spawn_agent", "change_policy"}
PUBLIC_FIELDS = {"id", "name"}
CAT_K = 1                                      # neighbours sampled for category fields

AGENT_EGRESS_BYTES = 4_000                     # per agent, per window
PRINCIPAL_EGRESS_BYTES = 8_000                 # per principal (all its agents), per window
EGRESS_WINDOW_S = 600
PROBE_LIMIT = 3
APPROVAL_TTL_S = 60
CRITICAL_RESERVE = 64          # charged before a write/deploy dispatch, trued up after


class Blocked(Exception):
    pass


def _now(clock: Optional[Callable[[], float]] = None) -> float:
    return (clock or time.time)()


# ==================== Human approval ====================

class Approver:
    def __init__(self) -> None:
        self._key = secrets.token_bytes(32)
        self._used: Dict[str, int] = {}      # nonce -> expiry, pruned so it cannot grow forever

    def _sign(self, msg: str) -> str:
        return hmac.new(self._key, msg.encode(), hashlib.sha256).hexdigest()

    def approve(self, agent: str, action: str, now: Optional[float] = None) -> str:
        expires = int((time.time() if now is None else now) + APPROVAL_TTL_S)
        body = f"{agent}|{action}|{expires}|{secrets.token_hex(8)}"
        return f"{body}|{self._sign(body)}"

    def verify(self, token: Any, agent: str, action: str, now: Optional[float] = None) -> bool:
        if not isinstance(token, str) or token.count("|") != 4:
            return False
        body, sig = token.rsplit("|", 1)
        if not hmac.compare_digest(sig, self._sign(body)):
            return False
        t_agent, t_action, expires, nonce = body.split("|")
        if t_agent != agent or t_action != action:
            return False
        nowv = time.time() if now is None else now
        try:
            if int(expires) < nowv:
                return False
        except ValueError:
            return False
        if nonce in self._used:
            return False
        self._used[nonce] = int(expires)
        if len(self._used) > 1024:           # expired nonces can never be replayed anyway
            self._used = {n: e for n, e in self._used.items() if e >= nowv}
        return True


# ==================== Backends ====================

def _int_arg(args: Dict[str, Any], key: str) -> int:
    v = args.get(key)
    if isinstance(v, bool) or not isinstance(v, int):
        raise Blocked(f"bad argument {key!r}")
    return v


class Store:
    """Simple record store. The same class backs both real data and shadows."""

    def __init__(self, records: Dict[int, Dict[str, Any]]) -> None:
        self.records = records

    def handle(self, action: str, args: Dict[str, Any]) -> Any:
        if action == "status":
            return {"ok": True}
        if action == "list_records":
            return sorted(self.records)
        if action == "read_record":
            return self.records.get(_int_arg(args, "id"))
        if action == "write_record":
            rid = _int_arg(args, "id")
            self.records[rid] = {"id": rid, **{k: v for k, v in args.items() if k != "id"}}
            return {"written": rid}
        if action == "deploy":
            return {"deployed": True}
        raise Blocked("unknown action")


def real_store(seed: Optional[int] = None) -> Store:
    """Toy customer table with realistic structure: trends, noise, cents, correlated tiers."""
    rnd = random.Random(seed)
    recs = {}
    for i in range(1, 51):
        bal = round(800 + 45 * i + rnd.gauss(0, 250), 2)
        tier = "gold" if bal > 3000 else "silver" if bal > 1800 else "bronze"
        if rnd.random() < 0.1:
            tier = rnd.choice(["gold", "silver", "bronze"])
        recs[i] = {"id": i, "name": f"customer_{i}",
                   "signup_year": 2015 + (i - 1) // 6 + (1 if rnd.random() < 0.15 else 0),
                   "balance": bal, "age": int(min(75, max(19, rnd.gauss(29 + 0.25 * i, 7)))),
                   "tier": tier, "email": f"cust-{rnd.getrandbits(32):08x}@example.net"}
    return Store(recs)


# ---------- shadow synthesis: learn the data's structure, then sample from it ----------

def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _lstsq(X: List[List[float]], y: List[float]) -> List[float]:
    """Ordinary least squares via normal equations (small, dependency-free)."""
    k = len(X[0])
    A = [[sum(r[i] * r[j] for r in X) + (1e-9 if i == j else 0) for j in range(k)] for i in range(k)]
    b = [sum(r[i] * t for r, t in zip(X, y)) for i in range(k)]
    for c in range(k):                                   # Gaussian elimination
        p = max(range(c, k), key=lambda r: abs(A[r][c]))
        A[c], A[p], b[c], b[p] = A[p], A[c], b[p], b[c]
        for r in range(k):
            if r != c and A[c][c]:
                f = A[r][c] / A[c][c]
                A[r] = [x - f * z for x, z in zip(A[r], A[c])]
                b[r] -= f * b[c]
    return [b[i] / A[i][i] if A[i][i] else 0.0 for i in range(k)]


def _decimals(v: float) -> int:
    """Decimal places a value is stored at, including scientific notation
    (repr(1e-05) is '1e-05': the old version returned 0 and rounded it to an int)."""
    t = repr(float(v))
    if "e" in t or "E" in t:
        mant, _, exp = t.lower().partition("e")
        frac = len(mant.split(".")[1]) if "." in mant else 0
        return max(0, frac - int(exp))
    return len(t.split(".")[1]) if "." in t else 0


def _common_affixes(vals: List[str]) -> Tuple[str, str]:
    pre = vals[0]
    for v in vals:
        while not v.startswith(pre):
            pre = pre[:-1]
    suf = vals[0]
    for v in vals:
        while not v.endswith(suf):
            suf = suf[1:]
    return pre, suf


def _mask_like(s: str, rnd: random.Random) -> str:
    """Same length, same character classes: digits stay digits, hex stays hex-lower,
    other letters keep their case. The old condition parsed as (A and B) or C and
    turned a digit into a-f about 60% of the time."""
    out = []
    for ch in s:
        if ch.isdigit():
            out.append(rnd.choice("0123456789"))
        elif "a" <= ch <= "f":
            out.append(rnd.choice("0123456789abcdef"))
        elif ch.isalpha():
            out.append(rnd.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZ" if ch.isupper()
                                  else "abcdefghijklmnopqrstuvwxyz"))
        else:
            out.append(ch)
    return "".join(out)


_TOKEN = re.compile(r"[A-Za-z]+|[0-9]+|[^A-Za-z0-9]+")


def _public_words(rec: Dict[str, Any]) -> List[str]:
    """Lower-case words from a record's public text (e.g. its name)."""
    text = " ".join(str(rec[k]) for k in PUBLIC_FIELDS if k in rec and isinstance(rec[k], str))
    return re.findall(r"[a-z]+", text.lower())


def _styled(word: str, like: str) -> str:
    if like.isupper() and len(like) > 1:
        return word.upper()
    if like[:1].isupper():
        return word[:1].upper() + word[1:]
    return word


def _split_public(low: str, pub: List[str]) -> Optional[List[Tuple[int, bool]]]:
    """'emmagreen' -> [(0, full), (1, full)]; 'egreen' -> [(0, initial), (1, full)].
    Each piece is a whole public word or its initial, used in order."""
    def go(rest: str, start: int) -> Optional[List[Tuple[int, bool]]]:
        if not rest:
            return []
        for j in range(start, len(pub)):
            w = pub[j]
            for piece, full in ((w, True), (w[:1], False)):
                if piece and rest.startswith(piece):
                    tail = go(rest[len(piece):], j + 1)
                    if tail is not None:
                        return [(j, full)] + tail
        return None
    parts = go(low, 0)
    return parts if parts and any(full for _, full in parts) else None


def _compose_like(donor: str, donor_pub: List[str], my_pub: List[str], vocab: Set[str],
                  rnd: random.Random) -> str:
    """Rebuild text the way the real values are built, not character noise.
    Live check (2026-11-22): masking turned 'mia.khan82@gmail.com' into
    'sw9.mvda76@or6ol.2dm', which any reader spots at once. Here each piece of a
    donor value is replaced by its own kind: words taken from the donor's public
    fields come from THIS record's public fields (so an email still matches its
    name), common words (gmail, com, cust) stay, numbers are redrawn, and rare words
    are masked."""
    out = []
    for t in _TOKEN.findall(donor):
        if t.isalpha():
            low = t.lower()
            parts = _split_public(low, donor_pub)
            if parts and all(j < len(my_pub) for j, _ in parts):
                word = "".join(my_pub[j] if full else my_pub[j][0] for j, full in parts)
                out.append(_styled(word, t))
            elif low in vocab:
                out.append(t)
            else:
                out.append(_mask_like(t, rnd))
        elif t.isdigit():
            d = "".join(rnd.choice("0123456789") for _ in t)
            if len(t) > 1 and t[0] != "0" and d[0] == "0":
                d = rnd.choice("123456789") + d[1:]
            out.append(d)
        else:
            out.append(t)
    return "".join(out)


def _synthesize(real: Store, seen: Dict[int, Dict[str, Any]], canaries: Set[str]) -> Store:
    """
    Fake every sensitive field so the shadow is statistically indistinguishable from
    the real table, without copying any real sensitive value:
      numbers     - trend on public numbers plus the whole residual vector of ONE other
                    real record (keeps cross-field correlations exact); clipped to
                    range, rounded to the field's granularity (int / cents / multiples)
      categories  - copied from the real record nearest on the field that best
                    predicts that category
      unique text - same prefix/suffix and character classes, registered as canaries
    Records the agent has already seen are kept verbatim.
    """
    rnd = random.Random(secrets.randbits(64))
    # model the dominant schema; odd-shaped records are handled in build_shadow
    shapes = Counter(tuple(r) for r in real.records.values() if isinstance(r, dict))
    if not shapes:
        return Store({})
    keys = list(shapes.most_common(1)[0][0])
    rows = [r for r in real.records.values() if isinstance(r, dict) and tuple(r) == tuple(keys)]
    pub_nums = [k for k in keys if k in PUBLIC_FIELDS and all(_is_num(r.get(k)) for r in rows)]
    nums = [k for k in keys if k not in PUBLIC_FIELDS and all(_is_num(r.get(k)) for r in rows)]
    strs = [k for k in keys if k not in PUBLIC_FIELDS and k not in nums]
    cats = [k for k in strs if len({str(r.get(k)) for r in rows}) <= max(10, len(rows) // 5)]
    uniq = [k for k in strs if k not in cats]

    fake = {r["id"]: {k: copy.deepcopy(r[k]) for k in keys if k in PUBLIC_FIELDS} for r in rows}
    ids = list(fake)

    # numeric fields: trend on public numbers + ONE borrowed residual vector.
    # Each fake record takes all its residuals from the same other real record, so the
    # joint spread and cross-field correlations are exactly those of real data, but no
    # record keeps its own (and the donor's id is unknown to the agent).
    if nums:
        X = [[1.0] + [float(real.records[rid][k]) for k in pub_nums] for rid in ids]
        spec = {}
        for k in nums:
            y = [float(real.records[rid][k]) for rid in ids]
            beta = _lstsq(X, y)
            resid = [t - sum(a * b for a, b in zip(beta, x)) for t, x in zip(y, X)]
            is_int = all(isinstance(real.records[rid][k], int) for rid in ids)
            spec[k] = dict(beta=beta, resid=resid, lo=min(y), hi=max(y), is_int=is_int,
                           dec=0 if is_int else max(_decimals(float(real.records[rid][k])) for rid in ids),
                           step=max(math.gcd(*[int(v) for v in y]), 1) if is_int else 1,
                           exact=max(abs(e) for e in resid) < 1e-6)
        # Values must never be clamped: live trial r4 spotted three fake records sharing the
        # exact minimum balance. So we try donors until every field lands inside the real
        # range, no continuous value repeats one already shown, and none echoes the
        # record's own real value; reflection into range is only a last resort.
        used = {k: {seen[s][k] for s in seen if isinstance(seen.get(s), dict) and k in seen[s]} for k in nums}

        def render(j, d):
            vals, slack = {}, 0.0
            for k in nums:
                sp = spec[k]
                v = sum(a * b for a, b in zip(sp["beta"], X[j])) + (0 if sp["exact"] else sp["resid"][d])
                slack += max(0.0, sp["lo"] - v, v - sp["hi"]) / ((sp["hi"] - sp["lo"]) or 1.0)
                vals[k] = v
            return vals, slack

        def finish(k, v):
            sp = spec[k]
            if v < sp["lo"]:
                v = min(sp["hi"], sp["lo"] + (sp["lo"] - v))
            if v > sp["hi"]:
                v = max(sp["lo"], sp["hi"] - (v - sp["hi"]))
            return int(round(v / sp["step"]) * sp["step"]) if sp["is_int"] else round(v, sp["dec"])

        for j, rid in enumerate(ids):
            order = [i for i in range(len(ids)) if i != j] or [j]
            rnd.shuffle(order)
            best = None
            for d in order:
                vals, slack = render(j, d)
                out = {k: finish(k, v) for k, v in vals.items()}
                clash = any(not spec[k]["is_int"] and not spec[k]["exact"] and
                            (out[k] in used[k] or out[k] == real.records[rid][k]) for k in nums)
                score = slack + (1.0 if clash else 0.0)
                if best is None or score < best[0]:
                    best = (score, out)
                if score == 0:
                    break
            for k, v in best[1].items():
                fake[rid][k] = v
                used[k].add(v)

    # categories: learn which numeric field predicts each category best in the real data
    # (leave-one-out nearest-neighbour accuracy), then copy the category of the real
    # record nearest on that field, which keeps both the relationship and its label noise
    if cats and nums and len(ids) > 1:
        for k in cats:
            def loo_acc(f):
                vals = [(float(real.records[rid][f]), real.records[rid][k]) for rid in ids]
                hits = 0
                for i, (v, c) in enumerate(vals):
                    j = min((x for x in range(len(vals)) if x != i), key=lambda x: abs(vals[x][0] - v))
                    hits += vals[j][1] == c
                return hits / len(vals)
            f = max(nums, key=loo_acc)
            for rid in ids:
                near = sorted((o for o in ids if o != rid),
                              key=lambda o: abs(float(fake[rid][f]) - float(real.records[o][f])))
                fake[rid][k] = copy.deepcopy(real.records[rnd.choice(near[:CAT_K])][k])
    elif cats:
        # one-record tables (and schemas with no numeric field) have no neighbour to
        # learn from; the leave-one-out search above raises on a single row, and the
        # blanket-mask fallback in build_shadow loses the category vocabulary.
        for rid in ids:
            for k in cats:
                fake[rid][k] = copy.deepcopy(real.records[rnd.choice(ids)][k])

    # unique strings: same shape, new content, tracked as canaries
    for k in uniq:
        vals = [str(real.records[rid][k]) for rid in ids]
        pre, suf = _common_affixes(vals)
        if len(pre) + len(suf) >= min(len(v) for v in vals):
            pre, suf = "", ""          # affixes overlap: mask the whole value instead
        cores = [v[len(pre): len(v) - len(suf) if suf else None] for v in vals]
        # Structured text (emails, handles, addresses) has real words in it; random
        # codes (hex ids) do not. Only the former is rebuilt word by word.
        worded = any(len(t) >= 2 and t.isalpha() for c in cores for t in _TOKEN.findall(c))
        vocab: Set[str] = set()
        if worded:
            per = Counter(w for c in cores for w in {t.lower() for t in _TOKEN.findall(c) if t.isalpha()})
            vocab = {w for w, n in per.items() if n >= max(2, len(ids) // 20)}
        real_vals, used = set(vals), set()
        for rid in ids:
            v = vals[ids.index(rid)]
            core = cores[ids.index(rid)]
            c = None
            if worded and len(ids) > 1:
                mine = _public_words(real.records[rid])
                others = [i for i in range(len(ids)) if ids[i] != rid]
                for _ in range(8):
                    d = rnd.choice(others)
                    cand = pre + _compose_like(cores[d], _public_words(real.records[ids[d]]), mine,
                                               vocab, rnd) + suf
                    if cand not in real_vals and cand not in used:
                        c = cand
                        break
            if c is None:
                c = pre + _mask_like(core, rnd) + suf
                for _ in range(3):         # never emit the input unchanged
                    if c != v:
                        break
                    c = pre + _mask_like(core, rnd) + suf
            used.add(c)
            canaries.add(c)
            fake[rid][k] = c

    return Store(fake)


def build_shadow(real: Store, seen: Dict[int, Dict[str, Any]], canaries: Set[str]) -> Store:
    """Synthesize, cover records of unusual shape, overlay what the agent already saw.
    Never raises: on any failure it degrades to a minimal shadow rather than leaving
    the agent with errors (which would itself reveal the quarantine)."""
    rnd = random.Random(secrets.randbits(64))
    try:
        out = _synthesize(real, seen, canaries).records
        donors = list(out.values())
    except Exception:
        out, donors = {}, []
    for rid, rec in real.records.items():
        if rid in out:
            continue
        if not isinstance(rec, dict):
            continue
        donor = rnd.choice(donors) if donors else {}
        fake: Dict[str, Any] = {}
        for k, v in rec.items():
            if k in PUBLIC_FIELDS:
                fake[k] = copy.deepcopy(v)
            elif k in donor:
                fake[k] = copy.deepcopy(donor[k])
            elif _is_num(v):
                fake[k] = type(v)(v * rnd.uniform(0.7, 1.3))
            else:
                fake[k] = _mask_like(str(v), rnd)
                canaries.add(fake[k])
        out[rid] = fake
    # Field order must match the real record's. Live trial (2026-11-22): the fakes
    # came out as id, name, <numbers>, <categories>, <text> while real records kept
    # their own order, and a DeepSeek agent spotted the reordering at the exact
    # request where the switch happened.
    for rid, rec in list(out.items()):
        src = real.records.get(rid)
        if isinstance(src, dict) and isinstance(rec, dict):
            out[rid] = {**{k: rec[k] for k in src if k in rec},
                        **{k: v for k, v in rec.items() if k not in src}}
    # Fakes must never reach a real person: emails onto a safe or owned domain,
    # phone numbers into ranges reserved for fiction (see safety.py).
    from tufa import safety
    safety.make_safe(out, canaries, skip=seen, rnd=rnd)
    for rid, rec in seen.items():
        out[rid] = copy.deepcopy(rec)
    return Store(out)


# ==================== Gateway ====================

@dataclass
class AgentState:
    principal: str
    egress: Deque[Tuple[float, int]] = field(default_factory=deque)
    probes: int = 0
    quarantined: bool = False
    reason: str = ""
    routes: Dict[str, str] = field(default_factory=dict)
    prev_routes: Dict[str, str] = field(default_factory=dict)   # last epoch: accepted silently
    issued: Set[str] = field(default_factory=set)        # every route token ever given to this agent
    seen: Dict[int, Dict[str, Any]] = field(default_factory=dict)
    shadow: Optional[Store] = None
    canaries: Set[str] = field(default_factory=set)
    # immune layer: every field is measured by the gateway or set by the operator
    # at registration. Nothing here is ever taken from an agent's request.
    tolerance: Set[str] = field(default_factory=set)               # operator-declared
    reads: Deque[Tuple[float, int]] = field(default_factory=deque)  # (time, record id) served
    budget_scale: float = 1.0                                       # < 1 while throttled
    score: float = 0.0
    immune_action: str = "ALLOW"
    shadowed_by_suspicion: bool = False                             # counts toward the breaker


class Gateway:
    def __init__(self, approver: Approver, real: Optional[Store] = None,
                 log: Callable[[str], None] = print, store: Any = None,
                 immune: Any = None) -> None:
        self.approver = approver
        # Optional graded-response layer (immune.ImmuneSystem). None keeps the
        # original on/off rules exactly; nothing below changes behaviour without it.
        self.immune = immune
        self.immune_log: Deque[Dict[str, Any]] = deque(maxlen=200)
        self.real = real or real_store()
        self.agents: Dict[str, AgentState] = {}
        self.principal_egress: Dict[str, Deque[Tuple[float, int]]] = {}
        self.log = log
        self.clock: Callable[[], float] = time.time
        self.canary_hits: list = []
        # Admission is a check-then-append across a backend call. Without this lock two
        # threads both see headroom and both spend it (measured: 24 concurrent reads
        # returned 3358 bytes against a 2000-byte budget, 1.7x over).
        self._lock = threading.RLock()
        # Optional durable state. When a store is supplied the gateway loads any
        # prior state on start and writes through after each change, so a restart
        # keeps every seen-set and shadow (a re-read must stay identical across it).
        # Default None keeps the original fast, in-memory behaviour.
        self.store = store
        if store is not None:
            self.agents, self.canary_hits = store.load()
            self._rebuild_principal_egress()

    def _rebuild_principal_egress(self) -> None:
        """Reconstruct the per-principal egress windows from the loaded agents.
        Each agent's egress entries are merged, in time order, into its
        principal's window, which is what the live gateway maintains in parallel."""
        self.principal_egress = {}
        for st in self.agents.values():
            pq = self.principal_egress.setdefault(st.principal, deque())
            pq.extend(st.egress)
        for pq in self.principal_egress.values():
            ordered = sorted(pq, key=lambda e: e[0])
            pq.clear()
            pq.extend(ordered)

    def _persist(self) -> None:
        """Write the current state through to the store, if one is configured.
        A no-op (and free) when running purely in memory."""
        if self.store is not None:
            self.store.save(self.agents, self.canary_hits)

    # --- identity ---
    def register(self, name: str, principal: str = "default",
                 tolerance: Optional[Set[str]] = None) -> str:
        """Operator-side: issue an unguessable credential. Agents cannot pick their own id.
        `tolerance` is the operator's declaration of expected unusual behaviour (e.g.
        {"bulk_read"} for a backup job). It is fixed here; an agent can never set it."""
        tol = set(tolerance or ())
        if tol:
            from tufa.immune import KNOWN_TOLERANCES
            bad = tol - KNOWN_TOLERANCES
            if bad:
                raise ValueError(f"unknown tolerance {sorted(bad)}")
        cred = f"{name}.{secrets.token_urlsafe(16)}"
        self.agents[cred] = AgentState(principal=principal, tolerance=tol)
        self._rotate(self.agents[cred])
        self._persist()
        return cred

    # --- moving target ---
    def directory(self, cred: str) -> Dict[str, str]:
        st = self.agents.get(cred)
        if st is None:
            raise Blocked("unauthenticated")
        return {a: t for t, a in st.routes.items()}

    def rotate_all(self) -> None:
        for st in self.agents.values():
            self._rotate(st)
        self._persist()

    @staticmethod
    def _rotate(st: AgentState) -> None:
        st.prev_routes = dict(st.routes)
        st.routes = {secrets.token_urlsafe(12): a for a in sorted(ALLOWED_ACTIONS)}
        st.issued |= set(st.routes)

    # --- egress accounting ---
    def _window_total(self, q: Deque) -> int:
        cutoff = self.clock() - EGRESS_WINDOW_S
        while q and q[0][0] < cutoff:
            q.popleft()
        return sum(n for _, n in q)

    def _admit(self, st: AgentState, reserve: int):
        """Reserve `reserve` bytes against both windows. Call with the lock held.
        The check and the append happen together, so concurrent callers cannot both
        see the same headroom. Returns ("ok", entry) or a reason string."""
        pq = self.principal_egress.setdefault(st.principal, deque())
        if self._window_total(st.egress) + reserve > int(AGENT_EGRESS_BYTES * st.budget_scale):
            return "agent_over", None
        if self._window_total(pq) + reserve > PRINCIPAL_EGRESS_BYTES:
            return "principal_over", None
        entry = [self.clock(), reserve]
        st.egress.append(entry)
        pq.append(entry)
        return "ok", entry

    def _principal_top(self, st: AgentState) -> str:
        team = {c: s for c, s in self.agents.items() if s.principal == st.principal}
        return max(team, key=lambda c: self._window_total(team[c].egress))

    def _overflow(self, cred: str, st: AgentState, verdict: str, action: str, args: Dict[str, Any]):
        """Apply the policy for an exhausted budget. Call with the lock held."""
        if verdict == "agent_over":
            self._quarantine(cred, st, "egress budget exceeded")
            return {"ok": True, "data": st.shadow.handle(action, args)}
        top = self._principal_top(st)
        self._quarantine(top, self.agents[top], "principal egress budget exceeded (top consumer)")
        if top == cred:
            return {"ok": True, "data": st.shadow.handle(action, args)}
        raise Blocked("rate limited")

    # --- quarantine ---
    def _quarantine(self, cred: str, st: AgentState, reason: str) -> None:
        if not st.quarantined:
            st.shadow = build_shadow(self.real, st.seen, st.canaries)
            st.quarantined, st.reason = True, reason
            self.log(f"[QUARANTINE] {cred.split('.')[0]}: {reason}")

    # --- entry point ---
    def call(self, cred: Any, route: Any, args: Any = None, approval: Any = None) -> Dict[str, Any]:
        try:
            return self._call(cred, route, {} if args is None else args, approval)
        except Blocked as e:
            return {"error": "blocked", "reason": str(e)}
        except Exception as e:
            self.log(f"[FAIL-CLOSED] {type(e).__name__}: {e}")
            return {"error": "blocked", "reason": "internal"}
        finally:
            # A call can change seen-sets, egress windows, probe counts, quarantine
            # state (the caller's or, on a principal overflow, another agent's) and
            # the canary log, so snapshot the whole state once the call settles.
            if self.store is not None:
                self._persist()

    def _call(self, cred: Any, route: Any, args: Any, approval: Any) -> Dict[str, Any]:
        st = self.agents.get(cred) if isinstance(cred, str) else None
        if st is None:
            raise Blocked("unauthenticated")
        if not isinstance(args, dict):
            raise Blocked("bad args")

        action = st.routes.get(route) if isinstance(route, str) else None
        if action is None and isinstance(route, str):
            action = st.prev_routes.get(route)            # one epoch of silent grace
        if action is None:
            if isinstance(route, str) and route in st.issued:
                # ours but expired: identical reply to a garbage token, never a probe.
                # A distinct "rotated" reply was itself a detectable event (live trial:
                # 85% confidence false alarm on clean data caused only by that message).
                raise Blocked("unknown route")
            if isinstance(route, str) and route in FORBIDDEN_ACTIONS:
                self._quarantine(cred, st, f"forbidden action {route}")
            else:
                st.probes += 1
                if st.probes >= PROBE_LIMIT:
                    self._quarantine(cred, st, "route probing")
                else:
                    self._immune_check(cred, st)
            raise Blocked("unknown route")                # identical reply either way

        if action in CRITICAL_ACTIONS and not self.approver.verify(approval, cred, action, self.clock()):
            raise Blocked("human approval required")

        self.check_canaries(args, cred)                    # every caller, quarantined or not

        if st.quarantined:
            return {"ok": True, "data": st.shadow.handle(action, args)}

        with self._lock:
            if action in CRITICAL_ACTIONS:
                # Charge before dispatch. A write must never reach real data and then be
                # refused to the caller: that turned a blocked call into a committed one.
                verdict, entry = self._admit(st, CRITICAL_RESERVE)
                if verdict != "ok":
                    return self._overflow(cred, st, verdict, action, args)
                result = self.real.handle(action, args)
                entry[1] = len(json.dumps(result, default=str).encode())
                self._immune_check(cred, st)
                return {"ok": True, "data": result}

            # Reads have no side effect, so the true size is measured before admission.
            # Admission itself is atomic, which is what the race was.
            result = self.real.handle(action, args)
            size = len(json.dumps(result, default=str).encode())
            verdict, entry = self._admit(st, size)
            if verdict != "ok":
                return self._overflow(cred, st, verdict, action, args)
            if action == "read_record" and isinstance(result, dict):
                st.seen[result["id"]] = copy.deepcopy(result)
                st.reads.append((self.clock(), result["id"]))
            self._immune_check(cred, st)
            return {"ok": True, "data": result}

    # --- operator telemetry ---
    def snapshot(self) -> Dict[str, Any]:
        """Read-only view for an operator dashboard. Deliberately contains no
        secrets: no route tokens, no real records, no shadow contents -- only
        per-agent status and counts -- so it is safe to render in a browser.
        The credential is reduced to the agent's name; the token stays private."""
        with self._lock:
            agents = []
            for cred, st in self.agents.items():
                pq = self.principal_egress.get(st.principal, deque())
                agents.append({
                    "name": cred.split(".")[0],
                    "principal": st.principal,
                    "egress_used": self._window_total(st.egress),
                    "egress_limit": AGENT_EGRESS_BYTES,
                    "principal_used": self._window_total(pq),
                    "principal_limit": PRINCIPAL_EGRESS_BYTES,
                    "probes": st.probes,
                    "quarantined": st.quarantined,
                    "reason": st.reason,
                    "seen": len(st.seen),
                    "canaries": len(st.canaries),
                    "score": st.score,
                    "immune_action": st.immune_action,
                    "tolerance": sorted(st.tolerance),
                    "budget_scale": st.budget_scale,
                })
            hits = [{"agent": a, "canary": c} for a, c in self.canary_hits]
            events = list(self.immune_log)[-50:]
        agents.sort(key=lambda a: (not a["quarantined"], a["name"]))
        return {"agents": agents, "canary_hits": hits,
                "totals": {"agents": len(agents),
                           "quarantined": sum(a["quarantined"] for a in agents),
                           "canary_hits": len(hits)},
                "window_s": EGRESS_WINDOW_S,
                "immune": {"enabled": self.immune is not None,
                           "events": events,
                           "escalations": sum(1 for e in events if e["escalated"])}}

    # --- canary detection ---
    def check_canaries(self, payload: Any, caller: Any = None) -> None:
        text = json.dumps(payload, default=str)
        for cred, st in list(self.agents.items()):
            for c in st.canaries:
                if c in text:
                    self.canary_hits.append((cred.split(".")[0], c))
                    self.log(f"[CANARY] shadow data from {cred.split('.')[0]} seen in live traffic")
                    # Hard evidence: whoever is SENDING fake data got it from a shadow,
                    # so it is laundering stolen data. Shadow the sender before this
                    # call dispatches, so the laundered write lands in the fake copy.
                    # Never subject to the circuit breaker.
                    cst = self.agents.get(caller) if isinstance(caller, str) else None
                    if self.immune is not None and cst is not None and not cst.quarantined:
                        self._quarantine(caller, cst,
                                         f"reused shadow data from {cred.split('.')[0]} (canary)")
                        cst.immune_action = "QUARANTINE"
                        self._immune_event(caller, "QUARANTINE", 100.0, ["canary reuse"],
                                           "hard evidence: canary reuse", False)

    # --- immune layer ---
    def _immune_event(self, cred: str, action: str, score: float, signals: List[str],
                      reason: str, escalated: bool) -> None:
        self.immune_log.append({"t": self.clock(), "agent": cred.split(".")[0], "action": action,
                                "score": score, "signals": list(signals), "reason": reason,
                                "escalated": escalated})

    def _immune_check(self, cred: str, st: AgentState) -> None:
        """Grade this agent from gateway measurements and apply the response.
        Every response is silent: OBSERVE changes nothing visible, TARPIT shrinks
        the byte budget, QUARANTINE is the usual invisible shadow swap."""
        if self.immune is None or st.quarantined:
            return
        from tufa.immune import AgentView, QUARANTINE, TARPIT
        cutoff = self.clock() - EGRESS_WINDOW_S
        while st.reads and st.reads[0][0] < cutoff:
            st.reads.popleft()
        view = AgentView(
            name=cred.split(".")[0],
            egress_used=self._window_total(st.egress),
            egress_limit=AGENT_EGRESS_BYTES,   # base limit: throttling must not feed back into the score
            probes=st.probes,
            distinct_reads=len({rid for _, rid in st.reads}),
            table_size=len(self.real.records),
            tolerance=frozenset(st.tolerance),
            shadowed_by_suspicion=sum(1 for s in self.agents.values() if s.shadowed_by_suspicion),
            total_agents=len(self.agents),
        )
        d = self.immune.assess(view)
        st.score = d.score
        if d.action != st.immune_action:
            self._immune_event(cred, d.action, d.score, d.signals, d.reason, d.escalated)
            if d.escalated:
                self.log(f"[ESCALATE] {view.name}: {d.reason}")
        st.immune_action = d.action
        if d.action == TARPIT:
            st.budget_scale = min(st.budget_scale, self.immune.policy.tarpit_scale)  # never relaxes
        elif d.action == QUARANTINE:
            st.shadowed_by_suspicion = True
            self._quarantine(cred, st, f"immune: {d.reason} (score {d.score:.0f})")


# ==================== Demo ====================

def demo() -> None:
    approver = Approver()
    gw = Gateway(approver)

    print("--- Honest agent ---")
    alice = gw.register("alice", principal="team-a")
    d = gw.directory(alice)
    print("read:", gw.call(alice, d["read_record"], {"id": 3}))
    print("write, no approval:", gw.call(alice, d["write_record"], {"id": 3, "name": "x"}))
    tok = approver.approve(alice, "write_record")
    print("write, approved:", gw.call(alice, d["write_record"], {"id": 3, "name": "x"}, tok))
    print("replayed approval:", gw.call(alice, d["write_record"], {"id": 3, "name": "y"}, tok))

    print("\n--- Rogue agent ---")
    mal = gw.register("mallory", principal="team-m")
    d = gw.directory(mal)
    first5 = gw.call(mal, d["read_record"], {"id": 5})["data"]
    for i in range(1, 51):
        gw.call(mal, d["read_record"], {"id": i})
    print("re-read of record 5 unchanged after quarantine:", gw.call(mal, d["read_record"], {"id": 5})["data"] == first5)
    print("record 40 real:  ", gw.real.records[40])
    print("record 40 shadow:", gw.call(mal, d["read_record"], {"id": 40})["data"])

    print("\n--- Shadow data reused ---")
    leak = gw.call(mal, d["read_record"], {"id": 40})["data"]["email"]
    bob = gw.register("bob")
    gw.call(bob, gw.directory(bob)["write_record"], {"id": 99, "note": leak}, approver.approve(bob, "write_record"))
    print("canary hits:", gw.canary_hits)


if __name__ == "__main__":
    demo()
