"""Put TUFA in front of the MCP tool servers of the AI apps people already use.

Every one of these apps starts a local ("stdio") tool server from a command in
a JSON settings file. Protecting a server means rewriting its entry so the app
starts TUFA instead, and TUFA starts the real server behind it:

    before:  {"command": "npx", "args": ["my-db-server"]}
    after:   {"command": "<python>", "args": ["-m", "tufa.mcp_shim", "--name", "db",
              "--", "npx", "my-db-server"]}

Everything else in the entry (env, cwd, type...) and in the file is left as it
was, so `unwrap` restores the original exactly. A timestamped backup of the
whole file is written before every change, and the new file replaces the old
one in a single step, so a crash can never leave a half-written settings file.

Remote servers (an http/sse "url" instead of a "command") can't be wrapped
this way: TUFA has no process to sit in front of.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

SHIM = ["-m", "tufa.mcp_shim"]


@dataclass
class Place:
    """One settings file (or one section of one) that lists tool servers."""
    app: str            # claude-code, claude-desktop, cursor, vscode, windsurf
    scope: str          # user, project, local
    path: str
    key: str = "mcpServers"          # VS Code calls it "servers"
    project: Optional[str] = None    # Claude Code "local" scope: projects[<dir>]

    @property
    def label(self) -> str:
        return f"{self.app} ({self.scope})"


APPS = ("claude-code", "claude-desktop", "cursor", "vscode", "windsurf")


def places(home: Optional[str] = None, appdata: Optional[str] = None,
           cwd: Optional[str] = None, platform: Optional[str] = None) -> List[Place]:
    """Every settings location TUFA knows about, whether or not it exists yet."""
    home = home or os.path.expanduser("~")
    cwd = os.path.abspath(cwd or os.getcwd())
    platform = platform or sys.platform
    if platform.startswith("win"):
        appdata = appdata or os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
        desktop = os.path.join(appdata, "Claude", "claude_desktop_config.json")
        vscode = os.path.join(appdata, "Code", "User", "mcp.json")
    elif platform == "darwin":
        support = os.path.join(home, "Library", "Application Support")
        desktop = os.path.join(support, "Claude", "claude_desktop_config.json")
        vscode = os.path.join(support, "Code", "User", "mcp.json")
    else:
        config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
        desktop = os.path.join(config, "Claude", "claude_desktop_config.json")
        vscode = os.path.join(config, "Code", "User", "mcp.json")
    claude_json = os.path.join(home, ".claude.json")
    return [
        Place("claude-code", "user", claude_json),
        Place("claude-code", "local", claude_json, project=cwd),
        Place("claude-code", "project", os.path.join(cwd, ".mcp.json")),
        Place("claude-desktop", "user", desktop),
        Place("cursor", "user", os.path.join(home, ".cursor", "mcp.json")),
        Place("cursor", "project", os.path.join(cwd, ".cursor", "mcp.json")),
        Place("vscode", "user", vscode, key="servers"),
        Place("vscode", "project", os.path.join(cwd, ".vscode", "mcp.json"), key="servers"),
        Place("windsurf", "user", os.path.join(home, ".codeium", "windsurf", "mcp_config.json")),
    ]


class SettingsError(Exception):
    pass


def _load(path: str) -> Dict[str, Any]:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        raise SettingsError(f"{path} isn't plain JSON (it may contain comments), so TUFA "
                            "won't touch it. Edit it by hand: see `tufa wrap --help`.")
    if not isinstance(data, dict):
        raise SettingsError(f"{path} doesn't hold a JSON object; not touching it.")
    return data


def _section(data: Dict[str, Any], place: Place, create: bool = False) -> Optional[Dict[str, Any]]:
    holder = data
    if place.project is not None:
        projects = data.get("projects")
        if not isinstance(projects, dict):
            if not create:
                return None
            projects = data["projects"] = {}
        holder = projects.get(place.project)
        if not isinstance(holder, dict):
            if not create:
                return None
            holder = projects[place.project] = {}
    servers = holder.get(place.key)
    if not isinstance(servers, dict):
        if not create:
            return None
        servers = holder[place.key] = {}
    return servers


def servers(place: Place) -> Dict[str, Dict[str, Any]]:
    return dict(_section(_load(place.path), place) or {})


def is_wrapped(entry: Dict[str, Any]) -> bool:
    args = entry.get("args") or []
    return isinstance(args, list) and args[:2] == SHIM and "--" in args


def is_remote(entry: Dict[str, Any]) -> bool:
    return "command" not in entry and ("url" in entry or entry.get("type") in ("http", "sse"))


def wrapped(name: str, entry: Dict[str, Any], python: str, budget: Optional[int] = None,
            app: Optional[str] = None) -> Dict[str, Any]:
    own = ["--name", name] + (["--app", app] if app else []) + (["--budget", str(budget)] if budget else [])
    out = dict(entry)
    out["command"] = python
    out["args"] = SHIM + own + ["--", entry["command"]] + list(entry.get("args") or [])
    return out


def unwrapped(entry: Dict[str, Any]) -> Dict[str, Any]:
    args = list(entry["args"])
    rest = args[args.index("--") + 1:]
    out = dict(entry)
    out["command"] = rest[0]
    if len(rest) > 1:
        out["args"] = rest[1:]
    else:
        out.pop("args", None)
    return out


def _save(path: str, data: Dict[str, Any]) -> Optional[str]:
    """Back up the current file (if any), then replace it in one step."""
    backup = None
    if os.path.exists(path):
        backup = f"{path}.tufa-backup-{time.strftime('%Y%m%d-%H%M%S')}"
        n = 1
        while os.path.exists(backup):
            n += 1
            backup = f"{path}.tufa-backup-{time.strftime('%Y%m%d-%H%M%S')}-{n}"
        shutil.copy2(path, backup)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tufa-tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    return backup


def _change(place: Place, name: str, fn, create: bool = False) -> Optional[str]:
    # Read right before writing: apps such as Claude Code rewrite their own file
    # often, so the window in which a change of theirs could be lost stays tiny.
    data = _load(place.path)
    section = _section(data, place, create=create)
    if section is None or (name not in section and not create):
        raise SettingsError(f"No tool server called {name!r} in {place.label}: {place.path}")
    section[name] = fn(section.get(name))
    return _save(place.path, data)


def wrap(place: Place, name: str, python: Optional[str] = None, budget: Optional[int] = None) -> Optional[str]:
    def fn(entry):
        if is_remote(entry):
            raise SettingsError(f"{name!r} is a remote (url) server; TUFA can only protect local "
                                "servers that the app starts with a command.")
        if is_wrapped(entry):
            raise SettingsError(f"{name!r} is already protected by TUFA.")
        if not isinstance(entry.get("command"), str):
            raise SettingsError(f"{name!r} has no command to wrap.")
        return wrapped(name, entry, python or sys.executable, budget, place.app)
    return _change(place, name, fn)


def unwrap(place: Place, name: str) -> Optional[str]:
    def fn(entry):
        if not is_wrapped(entry):
            raise SettingsError(f"{name!r} isn't protected by TUFA; nothing to undo.")
        return unwrapped(entry)
    return _change(place, name, fn)


def add_server(place: Place, name: str, entry: Dict[str, Any]) -> Optional[str]:
    def fn(existing):
        if existing is not None:
            raise SettingsError(f"{place.label} already has a tool server called {name!r}.")
        return entry
    return _change(place, name, fn, create=True)


def remove_server(place: Place, name: str) -> Optional[str]:
    data = _load(place.path)
    section = _section(data, place)
    if not section or name not in section:
        raise SettingsError(f"No tool server called {name!r} in {place.label}.")
    del section[name]
    return _save(place.path, data)


def sample_entry(python: Optional[str] = None, budget: Optional[int] = None,
                 app: Optional[str] = None) -> Dict[str, Any]:
    """The built-in sample customer database, already behind TUFA."""
    return wrapped("tufa-sample", {"command": python or sys.executable,
                                   "args": ["-m", "tufa.sample_server"]},
                   python or sys.executable, budget, app)


def find(app: str, scope: Optional[str], **where) -> Place:
    options = [p for p in places(**where) if p.app == app]
    if not options:
        raise SettingsError(f"Unknown app {app!r}. Choose from: {', '.join(APPS)}")
    if scope:
        for p in options:
            if p.scope == scope:
                return p
        raise SettingsError(f"{app} has no {scope!r} settings. Choose from: "
                            f"{', '.join(p.scope for p in options)}")
    return options[0]
