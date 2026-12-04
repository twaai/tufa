"""TUFA's own record of what happened: the part only the person running it sees.

The AI being watched can't tell when TUFA switches it to fake data. TUFA always
can, and this module is where it writes that down, so `tufa status` can show it
and the person gets an alert.

Everything lives under one folder, ~/.tufa (or $TUFA_HOME):

    state/<server>.json       the current picture for one protected tool server
    state/<server>.reset      asks a running TUFA to give that server real data again
    canaries/<server>.json    the fake values (hidden markers) it handed out
    events.jsonl              a running history of switches, blocked changes, catches
    tests/                    results of `tufa test`

No real data is ever written here: only counts, times, reasons, tool names, ids
and the FAKE values. So these files are safe to read and need no encryption.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, Iterable, List, Optional, Set


def home() -> str:
    return os.environ.get("TUFA_HOME") or os.path.join(os.path.expanduser("~"), ".tufa")


def _dir(*parts: str) -> str:
    path = os.path.join(home(), *parts)
    os.makedirs(path, exist_ok=True)
    return path


def server_id(name: str, app: str = "") -> str:
    """A file-safe id for one tool server in one app."""
    raw = f"{app}__{name}" if app else name
    return re.sub(r"[^A-Za-z0-9._-]", "_", raw) or "server"


def _write_json(path: str, data: Any) -> None:
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)
    os.replace(tmp, path)


def _read_json(path: str, default: Any = None) -> Any:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


# ---------- per-server state ----------

def state_path(sid: str) -> str:
    return os.path.join(_dir("state"), f"{sid}.json")


def save_state(sid: str, data: Dict[str, Any]) -> None:
    _write_json(state_path(sid), data)


def load_state(sid: str) -> Optional[Dict[str, Any]]:
    return _read_json(state_path(sid))


def all_states() -> List[Dict[str, Any]]:
    folder = _dir("state")
    out = []
    for f in sorted(os.listdir(folder)):
        if f.endswith(".json"):
            data = _read_json(os.path.join(folder, f))
            if isinstance(data, dict):
                data.setdefault("id", f[:-5])
                out.append(data)
    return out


def find_state(name: str) -> List[Dict[str, Any]]:
    """States matching a server name, an app__name id, or a unique prefix."""
    states = all_states()
    exact = [s for s in states if name in (s.get("id"), s.get("name"))]
    return exact or [s for s in states if str(s.get("id", "")).startswith(name)]


def request_reset(sid: str) -> None:
    with open(os.path.join(_dir("state"), f"{sid}.reset"), "w", encoding="utf-8") as fh:
        fh.write(str(time.time()))


def take_reset(sid: str) -> bool:
    """True once, if someone ran `tufa reset` for this server."""
    path = os.path.join(_dir("state"), f"{sid}.reset")
    if not os.path.exists(path):
        return False
    try:
        os.remove(path)
    except OSError:
        pass
    return True


def forget(sid: str) -> None:
    for path in (state_path(sid), os.path.join(_dir("canaries"), f"{sid}.json"),
                 os.path.join(_dir("state"), f"{sid}.reset")):
        try:
            os.remove(path)
        except OSError:
            pass


# ---------- hidden markers (canaries) ----------

def save_canaries(sid: str, values: Iterable[str], planted_at: float) -> None:
    path = os.path.join(_dir("canaries"), f"{sid}.json")
    old = _read_json(path, {}) or {}
    for v in values:
        old.setdefault(v, planted_at)
    _write_json(path, old)


def all_canaries() -> Dict[str, Dict[str, Any]]:
    """Every fake value handed out by any protected server: value -> who and when."""
    folder = _dir("canaries")
    out: Dict[str, Dict[str, Any]] = {}
    for f in os.listdir(folder):
        if not f.endswith(".json"):
            continue
        data = _read_json(os.path.join(folder, f), {}) or {}
        for value, when in data.items():
            out.setdefault(value, {"server": f[:-5], "planted_at": when})
    return out


def find_canaries(text: str, canaries: Dict[str, Any]) -> List[str]:
    return [c for c in canaries if len(c) >= 6 and c in text]


# ---------- history ----------

def event(sid: str, kind: str, **data: Any) -> Dict[str, Any]:
    rec = {"t": time.time(), "server": sid, "kind": kind, **data}
    with open(os.path.join(_dir(), "events.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return rec


def events(sid: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    path = os.path.join(_dir(), "events.jsonl")
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if sid is None or rec.get("server") == sid:
                out.append(rec)
    return out[-limit:]


# ---------- alerts ----------

def alert(title: str, text: str) -> None:
    """Tell the person, without ever blocking the AI's tool call. Turn off with
    TUFA_ALERTS=off. Pop-ups use what each system already has; nothing to install."""
    if os.environ.get("TUFA_ALERTS", "").lower() in ("off", "0", "no", "false"):
        return
    try:
        if sys.platform.startswith("win"):
            script = ("Add-Type -AssemblyName System.Windows.Forms;"
                      "$n=New-Object System.Windows.Forms.NotifyIcon;"
                      "$n.Icon=[System.Drawing.SystemIcons]::Warning;$n.Visible=$true;"
                      "$n.ShowBalloonTip(15000,$env:TUFA_ALERT_TITLE,$env:TUFA_ALERT_TEXT,'Warning');"
                      "Start-Sleep -Seconds 16;$n.Dispose()")
            # Title and text travel as environment variables, never inside the script.
            subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
                              "-Command", script],
                             env=dict(os.environ, TUFA_ALERT_TITLE=title, TUFA_ALERT_TEXT=text),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        elif sys.platform == "darwin":
            subprocess.Popen(["osascript", "-e", "on run argv", "-e",
                              "display notification (item 2 of argv) with title (item 1 of argv)",
                              "-e", "end run", title, text],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif shutil.which("notify-send"):
            subprocess.Popen(["notify-send", "--urgency=critical", title, text],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        pass                    # an alert must never break the tool server


def process_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform.startswith("win"):
        import ctypes
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
        k32.CloseHandle(handle)
        return bool(ok) and code.value == 259               # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
