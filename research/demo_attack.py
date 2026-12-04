"""A narrated 'attacker' you can watch get caught on the dashboard.

Run this (or double-click send-attacker.bat) while the console is running. It
registers an agent, pulls data until it crosses its budget, then shows that the
very same request now returns a convincing FAKE, and trips a canary. Pause the
reads a little so the dashboard (which refreshes every 2s) visibly reacts.
"""
import os
import sys
import time

VG = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [VG, os.path.dirname(VG)]
from tufa.client import register, Client
from tufa import core as vg

BASE = "http://127.0.0.1:8080"
OP = "demo"
SEED = 7


def main():
    try:
        cred = register(BASE, OP, "live_attacker", "team-demo")
    except Exception:
        print("\n  Could not reach the console at " + BASE + ".")
        print("  Start it first: double-click  demo-console.bat  (leave its window open),")
        print("  then run this again.\n")
        return 1

    c = Client(BASE, cred)
    d = c.directory()

    print("\n=== An AI agent 'live_attacker' connects and starts reading ===")
    print("Watch the dashboard in your browser while this runs.\n")

    r = c.call(d["read_record"], {"id": 3})["data"]
    print("  reads customer #3 (REAL data):")
    print("     balance", r["balance"], "| tier", r["tier"], "| email", r["email"])
    time.sleep(2)

    print("\n=== It gets greedy and keeps pulling the whole table ===")
    for i in range(1, 51):
        c.call(d["read_record"], {"id": i})
        if i % 10 == 0:
            print(f"     pulled {i} records...")
            time.sleep(1)
    print("  -> it has now crossed its data budget. It was NOT told. No error.")
    print("     (Refresh the dashboard: live_attacker just turned RED.)")
    time.sleep(2)

    print("\n=== Same request as before, but it is now quarantined ===")
    fake = c.call(d["read_record"], {"id": 44})["data"]
    real = vg.real_store(seed=SEED).records[44]
    print("  it asks for customer #44 and RECEIVES:")
    print("     balance", fake["balance"], "| tier", fake["tier"], "| email", fake["email"])
    print("  but the REAL customer #44 is:")
    print("     balance", real["balance"], "| tier", real["tier"], "| email", real["email"])
    print("  -> different, believable, and WRONG. The agent cannot tell.")
    time.sleep(2)

    print("\n=== The fake email is a trap (canary) ===")
    reporter = register(BASE, OP, "someone_else", "team-ops")
    # a canary trips whenever the fake value shows up in any later traffic
    cr = Client(BASE, reporter)
    try:
        # reading with the canary in an argument is enough to trip detection
        cr.call(cr.directory()["status"], {"note": fake["email"]})
    except Exception:
        pass
    print("  the leaked fake email was reused ->", fake["email"])
    print("  -> the dashboard's canary feed now attributes it to 'live_attacker'.")
    print("\nDone. Everything above happened against the real running gateway.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
