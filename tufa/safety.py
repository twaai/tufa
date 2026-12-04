"""Keeping fakes away from real people.

A fake customer's email or phone number is made to look real. If it used a public
provider (gmail.com, outlook.com...), it could belong to a stranger, and an AI that
stole it could end up emailing that person. So before any fake leaves TUFA:

  * emails go to a domain that can't reach a stranger: one you own
    (`tufa config email-domain yourdomain.com`), so anything sent there comes to
    you and proves the fake was taken; otherwise example.com / example.net /
    example.org, which are reserved and take no mail (RFC 2606, null MX)
  * phone numbers move into ranges set aside for fiction: UK 07700 900xxx,
    020 7946 0xxx, 01632 960xxx; North America 555-01xx. Other countries have no
    such range: their numbers get the 555-01xx pattern on the last digits, which
    is a best effort, not a guarantee.

Layout is kept (spaces, dashes, brackets, + prefix), so a fake still looks like the
real numbers around it. The trade-off: example.com addresses are less convincing
than real-looking ones. Owning a catch domain gives that realism back.

Also here: the small settings file (~/.tufa/config.json) and spotting tools that
can send things (email, texts, payments, posts), which TUFA never lets through
once an AI is switched.
"""
from __future__ import annotations

import json
import os
import random
import re
from typing import Any, Dict, Iterable, List, Optional, Set

SAFE_DOMAINS = {"com": "example.com", "net": "example.net", "org": "example.org"}
EMAIL_RE = re.compile(r"([A-Za-z0-9._%+'-]+)@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
DOMAIN_RE = re.compile(r"^(?=.{3,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
PHONE_KEY_RE = re.compile(r"phone|tel|mobile|cell|fax|whatsapp|sms|contact_number|msisdn", re.I)
PHONE_RE = re.compile(r"^\+?[\d\s().\-]{7,22}$")


# ---------- settings ----------

def _home() -> str:
    return os.environ.get("TUFA_HOME") or os.path.join(os.path.expanduser("~"), ".tufa")


def config_path() -> str:
    return os.path.join(_home(), "config.json")


def load_config() -> Dict[str, Any]:
    try:
        with open(config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(data: Dict[str, Any]) -> None:
    os.makedirs(_home(), exist_ok=True)
    tmp = config_path() + f".tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, config_path())


def clean_domain(domain: str) -> Optional[str]:
    d = (domain or "").strip().lower().lstrip("@").rstrip(".")
    return d if DOMAIN_RE.match(d) else None


def load_policy() -> Dict[str, Any]:
    """Company policy (~/.tufa/policy.json), written by the TUFA Business agent when a
    machine is connected to a company console. Absent for people using TUFA alone."""
    try:
        with open(os.path.join(_home(), "policy.json"), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def email_domains() -> List[str]:
    """Where fake emails point: $TUFA_EMAIL_DOMAIN, else the company's catch domains,
    else the person's own (tufa config email-domain), else none (example.com).
    Several domains (comma-separated) look more natural: real customers use many
    providers, and fakes that all share one domain stand out."""
    raw = os.environ.get("TUFA_EMAIL_DOMAIN") or load_policy().get("email_domain")         or load_config().get("email_domain") or ""
    if isinstance(raw, list):
        raw = ",".join(str(x) for x in raw)
    out = []
    for part in str(raw).split(","):
        d = clean_domain(part)
        if d and d not in out:
            out.append(d)
    return out


def email_domain() -> Optional[str]:
    doms = email_domains()
    return ", ".join(doms) if doms else None


def describe() -> str:
    """One line for `tufa status`, `tufa wrap` and friends: how fakes are kept safe."""
    own = email_domain()
    if own:
        many = "s" if "," in own else ""
        return (f"Fake emails use your domain{many} {own}: anything sent to them comes to you. "
                "Fake phone numbers use ranges reserved for fiction.")
    return ("Fake emails use example.com addresses, which can never reach anyone, and fake phone "
            "numbers use ranges reserved for fiction. Safe, but a careful AI may find example.com "
            "less convincing; for full realism use a domain you own: tufa config email-domain <domain>")


# ---------- emails ----------

def safe_email(local: str, domain: str, own: Optional[List[str]]) -> str:
    if own:
        # the same real provider always maps to the same catch domain
        h = sum(domain.lower().encode()) * 2654435761 % (2 ** 32)
        return f"{local}@{own[h % len(own)]}"
    tld = domain.rsplit(".", 1)[-1].lower()
    return f"{local}@{SAFE_DOMAINS.get(tld, 'example.com')}"


def _is_safe_domain(domain: str, own: Optional[List[str]]) -> bool:
    d = domain.lower()
    if any(d == o or d.endswith("." + o) for o in own or []):
        return True
    return d in SAFE_DOMAINS.values() or d.endswith((".example", ".invalid", ".test", ".localhost")) \
        or any(d.endswith("." + s) for s in SAFE_DOMAINS.values())


def safe_text_emails(text: str, own: Optional[List[str]], used: Set[str]) -> str:
    def swap(m):
        local, domain = m.group(1), m.group(2)
        if _is_safe_domain(domain, own):
            return m.group(0)
        new = safe_email(local, domain, own)
        n = 2
        while new.lower() in used:            # two donors' addresses can meet on one domain
            new = safe_email(f"{local}{n}", domain, own)
            n += 1
        used.add(new.lower())
        return new
    return EMAIL_RE.sub(swap, text)


# ---------- phone numbers ----------

def _fiction_digits(d: str, rnd: random.Random) -> str:
    """Same number of digits, moved into a range reserved for fiction."""
    def r(n):
        return "".join(rnd.choice("0123456789") for _ in range(n))
    n = len(d)
    # UK (Ofcom's numbers for drama): mobiles 07700 900xxx, London 020 7946 0xxx,
    # big cities 01x1 496 0xxx (Newcastle 0191 498 0xxx), elsewhere 01632 960xxx
    if n == 12 and d.startswith("44") and d[2] in "127":
        return "44" + _fiction_digits("0" + d[2:], rnd)[1:]
    if n == 11 and d.startswith("07"):
        return "07700900" + r(3)
    if n == 11 and d.startswith("020"):
        return "02079460" + r(3)
    if n == 11 and d.startswith("0191"):
        return "01914980" + r(3)
    if n == 11 and d[:4] in UK_CITY_CODES:
        return d[:4] + "4960" + r(3)
    if n == 11 and d.startswith("01"):
        return "01632960" + r(3)
    # North America: (AAA) 555-01xx, area code kept
    if n == 10:
        return d[:3] + "55501" + r(2)
    if n == 11 and d.startswith("1"):
        return d[:4] + "55501" + r(2)
    # elsewhere: no official fiction range exists; best effort on the last 7 digits
    if n >= 8:
        return d[:-7] + "55501" + r(2)
    return d


UK_CITY_CODES = {"0113", "0114", "0115", "0116", "0117", "0118", "0121", "0131", "0141", "0151", "0161"}


def _is_fiction(d: str) -> bool:
    nat = "0" + d[2:] if d.startswith("44") and len(d) == 12 else d
    return (nat.startswith(("07700900", "02079460", "01632960", "01914980")) or
            (nat[:4] in UK_CITY_CODES and nat[4:8] == "4960") or d[-7:-2] == "55501")


def safe_phone(text: str, rnd: random.Random, used: Set[str]) -> str:
    digits = re.sub(r"\D", "", text)
    if len(digits) < 7 or _is_fiction(digits):
        return text
    for _ in range(40):                        # 100 numbers per range: avoid repeats
        new = _fiction_digits(digits, rnd)
        if new not in used:
            break
    used.add(new)
    it = iter(new)
    return "".join(next(it) if ch.isdigit() else ch for ch in text)


def looks_like_phone(key: str, value: str) -> bool:
    if not PHONE_RE.match(value) or len(re.sub(r"\D", "", value)) < 7:
        return False
    return bool(PHONE_KEY_RE.search(key or "")) or value.startswith("+")


# ---------- whole records ----------

def make_safe(records: Dict[Any, Any], canaries: Set[str], skip: Iterable[Any] = (),
              rnd: Optional[random.Random] = None) -> None:
    """Rewrite every email and phone number in these fake records, in place. Hidden
    markers (canaries) follow their values, so `tufa scan` still finds them."""
    rnd = rnd or random.Random()
    own = email_domains()
    skip = set(skip)
    used_emails: Set[str] = set()
    used_phones: Set[str] = set()

    def fix(key, v):
        if isinstance(v, str):
            new = v
            if "@" in new:
                new = safe_text_emails(new, own, used_emails)
            if looks_like_phone(key, new):
                new = safe_phone(new, rnd, used_phones)
            if new != v and v in canaries:
                canaries.discard(v)
                canaries.add(new)
            return new
        if isinstance(v, dict):
            return {k: fix(k, x) for k, x in v.items()}
        if isinstance(v, list):
            return [fix(key, x) for x in v]
        return v

    for rid in list(records):
        if rid in skip or not isinstance(records[rid], dict):
            continue
        records[rid] = {k: fix(k, v) for k, v in records[rid].items()}


# ---------- tools that send things ----------

EXTRA_SEND: Set[str] = set()      # more sending tools, named by company policy (set at start)
SEND_VERBS = {"send", "post", "publish", "notify", "dispatch", "forward", "reply", "invite",
              "tweet", "pay", "transfer", "charge", "refund", "payout", "wire", "dial",
              "broadcast", "share", "sms", "text", "email", "mail", "message", "whatsapp", "dm"}
READ_VERBS = {"get", "list", "read", "search", "fetch", "find", "query", "lookup", "count",
              "describe", "show", "view"}
NOT_SENDING = READ_VERBS | {"check", "preview", "draft", "validate"}   # change things, maybe; send, no
SENDING_SERVICES = ("mail", "smtp", "sendgrid", "mailgun", "postmark", "resend", "outlook",
                    "slack", "discord", "telegram", "whatsapp", "twilio", "sms", "stripe",
                    "paypal", "payment", "webhook", "zapier", "n8n", "teams", "twitter",
                    "linkedin", "bluesky", "mastodon", "messag", "notif")


def tokens(name: str):
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name or "")
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def is_send(name: str) -> bool:
    """A tool whose job is to send something out of the computer: email, texts,
    chat posts, payments. `list_messages` and `get_email` are reads, not sends."""
    if name in EXTRA_SEND:
        return True
    t = tokens(name)
    if not t or t[0] in NOT_SENDING:
        return False
    if any(w in SEND_VERBS for w in t):
        return True
    # create_payment, make_transfer, start_call, queue_message...
    return t[0] in MAKE_VERBS and any(w in SEND_NOUNS for w in t[1:])


MAKE_VERBS = {"create", "make", "issue", "start", "initiate", "queue", "schedule", "place", "submit"}
SEND_NOUNS = {"payment", "payments", "payout", "transfer", "refund", "charge", "message", "messages",
              "email", "emails", "sms", "call", "tweet", "notification", "invoice", "order"}


def server_may_send(name: str, entry: Dict[str, Any]) -> bool:
    """Guess from a tool server's name and command whether it can send things.
    Only a guess: `tufa status` shows the exact sending tools once TUFA has seen them."""
    text = " ".join([name or ""] + [str(entry.get("command") or "")] +
                    [str(a) for a in entry.get("args") or []] + [str(entry.get("url") or "")]).lower()
    return any(s in text for s in SENDING_SERVICES)
