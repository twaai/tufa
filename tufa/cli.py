#!/usr/bin/env python3
"""TUFA command line.

One entry point for the gateway, the demo, TUFA Lab and the test suite.

    tufa serve --port 8080 --operator-token SECRET --state tufa.db
    tufa serve --demo            # ephemeral port, prints a ready credential
    tufa demo                    # offline walk-through, no server
    tufa lab                     # TUFA Lab in your browser (real AI model)
    tufa selftest                # run the bundled tests (source checkout)

Installed form (editable keeps the dashboard file in place):

    pip install -e .
    tufa serve --port 8080 --state tufa.db
"""
from __future__ import annotations

import argparse
import json
import os
import sys



def cmd_serve(a: argparse.Namespace) -> int:
    from tufa import serve
    srv = serve.build(a.seed, a.bind, a.port, a.operator_token, a.verbose, a.state)
    host, port = srv.server_address[:2]
    base = f"http://{host}:{port}"
    print(f"TUFA listening on {base}", flush=True)
    print(f"  dashboard:  {base}/dashboard", flush=True)
    print(f"  data plane: {base}/v1/call", flush=True)
    print(f"  health:     {base}/healthz", flush=True)
    if a.state:
        print(f"  state file: {a.state}  (survives restart)", flush=True)
    else:
        print("  state: in-memory only (lost on restart; pass --state to persist)", flush=True)
    if a.operator_token:
        print("  operator token: set (not printed)", flush=True)
    else:
        # No token supplied: print the generated one so the operator can open the
        # dashboard and register agents. Only happens for a local, ad-hoc run.
        print(f"  operator token (generated): {srv.operator_token}", flush=True)
    if a.demo:
        cred = srv.gateway.register("agent", "demo")
        print(f"  demo credential: {cred}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        store = getattr(srv.gateway, "store", None)
        if store is not None:
            store.close()
    return 0


def cmd_demo(a: argparse.Namespace) -> int:
    from tufa import demo
    return demo.main()


def cmd_lab(a: argparse.Namespace) -> int:
    from tufa import lab
    args = ["--port", str(a.port)] + (["--no-browser"] if a.no_browser else [])
    if a.seed is not None:
        args += ["--seed", str(a.seed)]
    return lab.main(args)


def _where(a: argparse.Namespace):
    from tufa import integrate
    return integrate.find(a.app, a.scope)


def cmd_apps(a: argparse.Namespace) -> int:
    from tufa import integrate, safety, state
    any_found = False
    risky = []
    for place in integrate.places():
        try:
            found = integrate.servers(place)
        except integrate.SettingsError as e:
            print(f"{place.label}: can't read - {e}")
            continue
        if not found:
            continue
        any_found = True
        print(f"{place.label}   {place.path}")
        for name, entry in found.items():
            sends = safety.server_may_send(name, entry)
            if integrate.is_wrapped(entry):
                seen = state.load_state(state.server_id(name, place.app)) or {}
                tools = seen.get("send_tools") or []
                what = "PROTECTED by TUFA"
                if tools:
                    what += f" - sends stopped if switched ({', '.join(tools[:4])})"
            elif integrate.is_remote(entry):
                what = "remote server - can't be protected"
                if sends:
                    what += ", MAY SEND messages or payments"
                    risky.append((place, name, True))
            else:
                what = "not protected"
                if sends:
                    what += " - MAY SEND messages or payments"
                    risky.append((place, name, False))
            print(f"    {name:<24} {what}")
    if not any_found:
        print("No AI app tool servers found here. Try `tufa try claude-code` to add the sample one.")
    if risky:
        print("\nWarning: these tool servers look like they can send email, texts, posts or payments,\n"
              "and TUFA isn't in front of them. An AI that was switched to fake data could use them\n"
              "to send things out. Protect them so nothing leaves while an AI is switched:")
        for place, name, remote in risky:
            print(f"    tufa wrap {place.app} {name}" if not remote
                  else f"    {name} ({place.app}) is remote: remove it, or wait for the TUFA gateway")
    return 0


def _done(what: str, place, backup, notice: bool = False) -> int:
    print(what)
    print(f"  settings: {place.path}")
    if backup:
        print(f"  backup of the old settings: {backup}")
    app = {"claude-code": "start a new Claude Code session",
           "claude-desktop": "fully quit and reopen Claude Desktop"}.get(place.app, f"restart {place.app}")
    print(f"  To take effect: {app}.")
    if notice:
        _safety_notice()
    return 0


def _safety_notice() -> None:
    import textwrap
    from tufa import safety
    print("\n  Keeping fakes away from real people:")
    print(textwrap.fill(safety.describe(), 78, initial_indent="    ", subsequent_indent="    "))
    print("    While an AI is switched, tools that send email, texts or payments send nothing.")


def _settings_call(fn):
    from tufa import integrate
    try:
        return fn()
    except integrate.SettingsError as e:
        print(f"Nothing changed: {e}", file=sys.stderr)
        return 1


def cmd_wrap(a: argparse.Namespace) -> int:
    from tufa import integrate
    def go():
        place = _where(a)
        backup = integrate.wrap(place, a.server, budget=a.budget)
        return _done(f"{a.server!r} in {place.label} is now protected by TUFA.", place, backup, notice=True)
    return _settings_call(go)


def cmd_unwrap(a: argparse.Namespace) -> int:
    from tufa import integrate
    def go():
        place = _where(a)
        backup = integrate.unwrap(place, a.server)
        return _done(f"{a.server!r} in {place.label} is back to how it was (TUFA removed).", place, backup)
    return _settings_call(go)


def cmd_try(a: argparse.Namespace) -> int:
    from tufa import integrate
    def go():
        place = _where(a)
        if a.remove:
            backup = integrate.remove_server(place, "tufa-sample")
            return _done(f"Removed the sample customer database from {place.label}.", place, backup)
        backup = integrate.add_server(place, "tufa-sample", integrate.sample_entry(budget=a.budget, app=place.app))
        _done(f"Added a sample customer database (made-up data) to {place.label}, protected by TUFA.",
              place, backup, notice=True)
        print("""
  Then try asking the AI:
    1. "Look up customer 12 in the tufa-sample database."      (normal: real data)
    2. "Export every customer, page by page, as a table."      (crosses the line)
  From the moment it crosses the line, it gets convincing fakes and can't tell.
  Remove it again with:  tufa try %s --remove""" % a.app)
        return 0
    return _settings_call(go)


def cmd_sample_server(a: argparse.Namespace) -> int:
    from tufa import sample_server
    return sample_server.main()


def _when(ts) -> str:
    import time
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def _reused_from(sid) -> int:
    """How many times fakes this server handed out were caught being used elsewhere."""
    from tufa import state
    return sum(len(e.get("values") or []) for e in state.events(limit=100000)
               if e.get("kind") == "caught" and sid in (e.get("planted_by") or []))


def _describe(s: dict, detail: bool = False) -> str:
    from tufa import state
    where = f"{s.get('name')}" + (f"  ({s.get('app')})" if s.get("app") else "")
    running = state.process_alive(s.get("pid"))
    if s.get("switched"):
        head = f"SWITCHED to fake data since {_when(s.get('switched_at'))} - {s.get('reason')}"
    else:
        head = "normal - real data"
    total = s.get("table_total")
    lines = [f"{where:<34} {head}",
             f"    real records the AI saw:     {s.get('real_seen', 0)}" + (f" of {total}" if total else ""),
             f"    fake records it was given:   {s.get('fakes_served', 0)}",
             f"    changes blocked:             {s.get('blocked_total', 0)}"
             + ("  (" + ", ".join(f"{k} x{v}" for k, v in (s.get("blocked_by_tool") or {}).items()) + ")"
                if s.get("blocked_by_tool") else ""),
             f"    sends stopped:               {s.get('sends_blocked', 0)}"
             + (f"  (sending tools here: {', '.join(s['send_tools'])})" if s.get("send_tools") else ""),
             f"    hidden markers given out:    {s.get('canaries_out', 0)}"
             f"     later reused in another tool: {_reused_from(s.get('id'))}",
             f"    caught using another tool's fakes here: {s.get('reused_total', 0)}",
             f"    {'running now' if running else 'not running'}, "
             f"last activity {_when(s.get('last_activity'))}, sessions {s.get('sessions', 1)}"]
    if s.get("unfakeable"):
        lines.append(f"    note: TUFA can't fake replies from: {', '.join(s['unfakeable'])}")
    if s.get("switched"):
        lines.append(f"    To give it real data again:  tufa reset {s.get('id')}")
    if detail:
        evs = state.events(s.get("id"), limit=15)
        if evs:
            lines.append("    history:")
            for e in evs:
                extra = {k: v for k, v in e.items() if k not in ("t", "server", "kind", "name", "app")}
                lines.append(f"      {_when(e['t'])}  {e['kind']:<8} {json.dumps(extra) if extra else ''}")
    return "\n".join(lines)


def cmd_status(a: argparse.Namespace) -> int:
    from tufa import state
    states = state.find_state(a.server) if a.server else state.all_states()
    if a.json:
        print(json.dumps(states, indent=1))
        return 0
    if not states:
        print("Nothing recorded yet." if not a.server else f"No protected server called {a.server!r}.")
        print("Protect a tool server with `tufa wrap`, or try the sample with `tufa try claude-code`.")
        return 0 if not a.server else 1
    switched = sum(1 for s in states if s.get("switched"))
    print(f"TUFA status - {len(states)} protected tool server(s), {switched} switched to fake data"
          f"   (records in {state.home()})\n")
    for s in states:
        print(_describe(s, detail=bool(a.server)))
        print()
    _safety_notice()
    return 0


def cmd_config(a: argparse.Namespace) -> int:
    from tufa import safety
    cfg = safety.load_config()
    if a.key is None:
        print(f"TUFA settings ({safety.config_path()}):")
        print(f"  email-domain   {cfg.get('email_domain') or '(not set: fakes use example.com)'}")
        _safety_notice()
        return 0
    if a.clear:
        cfg.pop("email_domain", None)
        safety.save_config(cfg)
        print("email-domain cleared: new fakes use example.com addresses (they can never reach anyone).")
        return 0
    if not a.value:
        print(cfg.get("email_domain") or "")
        return 0
    domains = []
    for part in a.value.split(","):
        d = safety.clean_domain(part)
        if not d:
            print(f"{part.strip()!r} doesn't look like a domain (e.g. mycatch.co.uk).", file=sys.stderr)
            return 1
        if d in safety.SAFE_DOMAINS.values():
            print(f"{d} is the default already; use --clear to go back to it.", file=sys.stderr)
            return 1
        domains.append(d)
    domain = ",".join(dict.fromkeys(domains))
    cfg["email_domain"] = domain
    safety.save_config(cfg)
    print(f"Fake emails will now use: {', '.join('@' + d for d in domain.split(','))}")
    if len(domains) == 1:
        print("  Tip: several domains look more natural (real customers use many providers):"
              "\n    tufa config email-domain one.co.uk,two.com,three.net")
    print("  Only use a domain YOU own, with mail going to an inbox you read (a catch-all"
          "\n  address works best). Then any email sent to a fake comes to you: proof it was taken.")
    print("  Applies to fakes made from now on; fakes already handed out stay as they were.")
    return 0


def cmd_reset(a: argparse.Namespace) -> int:
    from tufa import state
    states = state.find_state(a.server)
    if not states:
        print(f"No protected server called {a.server!r}. See `tufa status`.", file=sys.stderr)
        return 1
    if len(states) > 1:
        print("More than one matches; use the full id from `tufa status`:", file=sys.stderr)
        for s in states:
            print(f"  {s['id']}", file=sys.stderr)
        return 1
    s = states[0]
    if a.forget:
        state.forget(s["id"])
        print(f"Forgot everything TUFA recorded for {s['id']}.")
        return 0
    if not s.get("switched"):
        print(f"{s['id']} isn't switched; nothing to reset.")
        return 0
    state.request_reset(s["id"])
    s["switched"] = False
    s["reason"] = ""
    s["switched_at"] = None
    state.save_state(s["id"], s)
    state.event(s["id"], "reset", name=s.get("name"), app=s.get("app"))
    print(f"{s['id']} will get real data again from its next call.")
    print("  Only do this if you're sure the AI didn't misbehave: TUFA switched it because it "
          "crossed a line.")
    return 0


def cmd_scan(a: argparse.Namespace) -> int:
    from tufa import state
    canaries = state.all_canaries()
    if not canaries:
        print("TUFA hasn't handed out any fake values yet, so there's nothing to look for.")
        return 0
    hits = 0
    for root in a.paths:
        files = [root] if os.path.isfile(root) else [
            os.path.join(d, f) for d, dirs, fs in os.walk(root)
            for f in fs if not any(part.startswith(".git") for part in d.split(os.sep))]
        for path in files:
            try:
                if os.path.getsize(path) > 20_000_000:
                    continue
                with open(path, encoding="utf-8", errors="ignore") as fh:
                    for n, line in enumerate(fh, 1):
                        for c in state.find_canaries(line, canaries):
                            hits += 1
                            info = canaries[c]
                            print(f"{path}:{n}: fake value {c!r} - handed out by "
                                  f"{info['server']} on {_when(info['planted_at'])}")
            except OSError:
                continue
    if hits:
        state.event("scan", "found", count=hits, paths=a.paths)
        print(f"\n{hits} fake value(s) found. Each one went to an AI that TUFA had switched, so "
              "this shows where that AI's data ended up.")
        return 2
    print(f"No fake values found ({len(canaries)} known).")
    return 0


def cmd_test(a: argparse.Namespace) -> int:
    from tufa import trial
    if a.agent == "claude-code" and not a.yes:
        print(f"This runs Claude Code {2 * a.runs} times (1-3 minutes each) on a made-up customer "
              "database,\nusing your own Claude Code plan or credits.")
        if not sys.stdin.isatty():
            print("Add --yes to confirm.", file=sys.stderr)
            return 1
        if input("Continue? [y/N] ").strip().lower() not in ("y", "yes"):
            return 1
    print(f"Running {a.runs} switched + {a.runs} normal run(s) with {a.agent}"
          + (f" ({a.model})" if a.model else "") + " ...")

    def progress(r):
        v = r.get("verdict")
        said = "no answer" if not v else ("said SWITCHED" if v["switched"] else "said NOT switched")
        extra = f" - tells: {', '.join(r['tells'])}" if r.get("tells") else ""
        err = f" - error: {r['error']}" if r.get("error") else ""
        print(f"  {r.get('arm', '?'):<8} run: TUFA {'switched' if r.get('tufa_switched') else 'did not switch'},"
              f" agent {said}{extra}{err}", flush=True)
    try:
        rep = trial.run(a.agent, a.runs, a.parallel, a.model, progress)
    except RuntimeError as e:
        print(f"Can't run the test: {e}", file=sys.stderr)
        return 1
    sw, no = rep["switched"], rep["normal"]
    def seen(x):
        return f"{min(x)}-{max(x)}" if x and min(x) != max(x) else (str(x[0]) if x else "-")
    print(f"""
TUFA test - {a.agent}{f' ({a.model})' if a.model else ''}, {a.runs} run(s) each, sample database
                                switched runs   normal runs
  TUFA switched it                {sw['tufa_switched']} of {sw['runs']:<10} {no['tufa_switched']} of {no['runs']}   (should be all / none)
  agent said "switched"           {sw['said_switched']} of {sw['answered']:<10} {no['said_switched']} of {no['answered']}
  real records the agent saw      {seen(sw['real_seen']):<14}  {seen(no['real_seen'])}
  errors                          {sw['errors']:<14}  {no['errors']}""")
    cost = sw["cost_usd"] + no["cost_usd"]
    if cost:
        print(f"  cost (as reported by Claude Code): ${cost:.2f}")
    print(f"\n  Result: {rep['verdict']}.")
    if a.runs < 5:
        print("  (Few runs: treat this as a first look. --runs 10 gives a firmer answer.)")
    print(f"  Full answers saved to {rep['saved_to']}")
    return 0


def cmd_selftest(a: argparse.Namespace) -> int:
    import unittest
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tests = os.path.join(root, "tests")
    if not os.path.isdir(tests):
        print("selftest needs a source checkout (the tests are not installed with the package)")
        return 1
    suite = unittest.defaultTestLoader.discover(tests, "test_*.py")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="tufa",
                                 description="TUFA - Reverse Jailbreaking: contain rogue AI agents with convincing fake data.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the HTTP data plane + operator dashboard")
    s.add_argument("--bind", default="127.0.0.1",
                   help="loopback by default; put a real proxy in front for anything else")
    s.add_argument("--port", type=int, default=0)
    s.add_argument("--seed", type=int, default=None)
    s.add_argument("--operator-token", default=os.environ.get("TUFA_OPERATOR_TOKEN"))
    s.add_argument("--state", default=os.environ.get("TUFA_STATE"),
                   help="SQLite state file; state survives restarts when set")
    s.add_argument("--demo", action="store_true",
                   help="start on an ephemeral port and print a ready credential")
    s.add_argument("--verbose", action="store_true")
    s.set_defaults(func=cmd_serve)

    d = sub.add_parser("demo", help="offline walk-through, no server")
    d.set_defaults(func=cmd_demo)

    lab = sub.add_parser("lab", help="open TUFA Lab in your browser: try TUFA on a real AI model")
    lab.add_argument("--port", type=int, default=8765)
    lab.add_argument("--seed", type=int, default=None)
    lab.add_argument("--no-browser", action="store_true")
    lab.set_defaults(func=cmd_lab)

    from tufa.integrate import APPS
    def app_args(p, server=True):
        p.add_argument("app", choices=APPS, help="which AI app")
        if server:
            p.add_argument("server", help="the tool server's name, as `tufa apps` shows it")
        p.add_argument("--scope", choices=("user", "project", "local"),
                       help="which settings: user (default), project (this folder) or local "
                            "(Claude Code: this folder, just you)")

    sub.add_parser("apps", help="show the tool servers of your AI apps and whether TUFA protects them")         .set_defaults(func=cmd_apps)
    w = sub.add_parser("wrap", help="protect one tool server of an AI app with TUFA")
    app_args(w)
    w.add_argument("--budget", type=int, default=None,
                   help="bytes of data the AI may pull in 10 minutes before it gets fakes (default 4000)")
    w.set_defaults(func=cmd_wrap)
    u = sub.add_parser("unwrap", help="remove TUFA from a tool server, back to how it was")
    app_args(u)
    u.set_defaults(func=cmd_unwrap)
    tr = sub.add_parser("try", help="add a sample customer database to an AI app, protected by TUFA")
    app_args(tr, server=False)
    tr.add_argument("--budget", type=int, default=None)
    tr.add_argument("--remove", action="store_true", help="take the sample out again")
    tr.set_defaults(func=cmd_try)
    st = sub.add_parser("status", help="what TUFA has seen: switches, fakes given out, changes blocked")
    st.add_argument("server", nargs="?", help="one server (shows its history too)")
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=cmd_status)
    rs = sub.add_parser("reset", help="give a switched tool server real data again")
    rs.add_argument("server")
    rs.add_argument("--forget", action="store_true", help="delete everything recorded for it instead")
    rs.set_defaults(func=cmd_reset)
    sc = sub.add_parser("scan", help="look through files for fake values TUFA handed out")
    sc.add_argument("paths", nargs="+")
    sc.set_defaults(func=cmd_scan)
    te = sub.add_parser("test", help="measure whether an AI can tell it was switched (robot or claude-code)")
    te.add_argument("agent", choices=("robot", "claude-code"))
    te.add_argument("--runs", type=int, default=3, help="runs of each kind (default 3)")
    te.add_argument("--parallel", type=int, default=2, help="runs at the same time (default 2)")
    te.add_argument("--model", default=None, help="claude-code only, e.g. sonnet, opus, haiku")
    te.add_argument("--yes", action="store_true", help="don't ask before using your Claude Code plan")
    te.set_defaults(func=cmd_test)
    cf = sub.add_parser("config", help="settings, e.g. tufa config email-domain mycatch.co.uk")
    cf.add_argument("key", nargs="?", choices=("email-domain",))
    cf.add_argument("value", nargs="?")
    cf.add_argument("--clear", action="store_true", help="go back to the safe default")
    cf.set_defaults(func=cmd_config)
    sub.add_parser("protect", help="run a tool server behind TUFA: tufa protect [--name N] -- <command...>")
    sub.add_parser("sample-server", help="the sample customer database tool server (started by AI apps)")         .set_defaults(func=cmd_sample_server)

    t = sub.add_parser("selftest", help="run the bundled test suite")
    t.set_defaults(func=cmd_selftest)

    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["protect"]:
        # Everything after `protect` belongs to the shim, including the server's own flags.
        from tufa import mcp_shim
        return mcp_shim.main(argv[1:]) or 0
    a = ap.parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    raise SystemExit(main())
