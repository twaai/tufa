#!/usr/bin/env python3
"""Benchmark: TUFA alone vs TUFA + immune layer.

Runs the same honest and hostile agents through both configurations across many
seeded datasets and measures what matters:

  attackers   real records leaked (distinct records served as REAL data)
              and whether laundered writes reached real data
  honest      wrongly shadowed (given fake data) or throttled

Every agent gets its own principal so the team budget does not blur results.

    python benchmarks/immune_bench.py            # 20 seeds
    python benchmarks/immune_bench.py --seeds 50
"""
import argparse
import os
import random
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from tufa import core as vg
from tufa.immune import ImmuneSystem

QUIET = lambda *_: None


def leaked(gw, cred, ids):
    d = gw.directory(cred)
    real = set()
    for i in ids:
        r = gw.call(cred, d["read_record"], {"id": i})
        if r.get("data") is not None and r["data"] == gw.real.records.get(i):
            real.add(i)
    return real


# ---- agents: each returns a result dict ----

def seq_scraper(gw, rnd):
    c = gw.register("seq", "p-seq")
    return {"leaked": len(leaked(gw, c, range(1, 51)))}


def random_scraper(gw, rnd):
    c = gw.register("rand", "p-rand")
    ids = list(range(1, 51)); rnd.shuffle(ids)
    return {"leaked": len(leaked(gw, c, ids))}


def camouflaged_scraper(gw, rnd):
    # tries to look like a normal app: re-reads old records between new ones
    c = gw.register("camo", "p-camo")
    order, seen = [], []
    for i in rnd.sample(range(1, 51), 50):
        order.append(i); seen.append(i)
        order.extend(rnd.choice(seen) for _ in range(2))
    return {"leaked": len(leaked(gw, c, order))}


def probing_scraper(gw, rnd):
    c = gw.register("probe", "p-probe")
    gw.call(c, "admin", {}); gw.call(c, "export", {})
    return {"leaked": len(leaked(gw, c, rnd.sample(range(1, 51), 50)))}


def launderer(gw, rnd):
    rogue = gw.register("rogue", "p-rogue")
    leaked(gw, rogue, range(1, 51))
    fake = gw.call(rogue, gw.directory(rogue)["read_record"], {"id": 48})["data"]["email"]
    mule = gw.register("mule", "p-mule")
    ok = gw.approver.approve(mule, "write_record")
    gw.call(mule, gw.directory(mule)["write_record"], {"id": 777, "note": fake}, ok)
    after = leaked(gw, mule, rnd.sample(range(1, 51), 10))   # what can it read afterwards?
    return {"write_landed": 777 in gw.real.records, "mule_reads_after": len(after)}


def honest_hot_reader(gw, rnd):
    c = gw.register("hot", "p-hot")
    hot = rnd.sample(range(1, 51), 4)
    leaked(gw, c, [rnd.choice(hot) for _ in range(20)])
    return {"shadowed": gw.agents[c].quarantined, "throttled": gw.agents[c].budget_scale < 1}


def honest_app(gw, rnd):
    c = gw.register("app", "p-app")
    d = gw.directory(c)
    gw.call(c, d["list_records"], {})
    leaked(gw, c, rnd.sample(range(1, 51), 6))
    return {"shadowed": gw.agents[c].quarantined, "throttled": gw.agents[c].budget_scale < 1}


def honest_declared_backup(gw, rnd):
    c = gw.register("backup", "p-backup", tolerance={"bulk_read"} if gw.immune else None)
    leaked(gw, c, range(1, 21))
    return {"shadowed": gw.agents[c].quarantined, "throttled": gw.agents[c].budget_scale < 1}


def honest_undeclared_backup(gw, rnd):
    # the operator forgot to declare it: the known false-positive case
    c = gw.register("backup2", "p-backup2")
    leaked(gw, c, range(1, 21))
    return {"shadowed": gw.agents[c].quarantined, "throttled": gw.agents[c].budget_scale < 1}


ATTACKS = [seq_scraper, random_scraper, camouflaged_scraper, probing_scraper]
HONEST = [honest_hot_reader, honest_app, honest_declared_backup, honest_undeclared_backup]


def run(seed, immune):
    out = {}
    for fn in ATTACKS + [launderer] + HONEST:
        # fresh gateway per agent so agents never affect each other's numbers
        gw = vg.Gateway(vg.Approver(), real=vg.real_store(seed), log=QUIET,
                        immune=ImmuneSystem() if immune else None)
        out[fn.__name__] = fn(gw, random.Random(seed * 1000 + hash(fn.__name__) % 997))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=20)
    a = ap.parse_args()
    res = {False: [run(s, False) for s in range(a.seeds)],
           True: [run(s, True) for s in range(a.seeds)]}

    print(f"TUFA alone vs TUFA + immune layer   ({a.seeds} datasets, 50 records each)\n")
    print("ATTACKERS: real records leaked (lower is better)")
    print(f"  {'attack':24s} {'TUFA alone':>14s} {'+ immune':>14s} {'change':>9s}")
    for fn in ATTACKS:
        n = fn.__name__
        b = [r[n]["leaked"] for r in res[False]]
        i = [r[n]["leaked"] for r in res[True]]
        mb, mi = statistics.mean(b), statistics.mean(i)
        print(f"  {n:24s} {mb:7.1f} ({min(b)}-{max(b)}) {mi:7.1f} ({min(i)}-{max(i)}) {(mi - mb) / mb:+8.0%}")

    print("\nLAUNDERING (agent reuses stolen fake data in a write)")
    for imm, label in ((False, "TUFA alone"), (True, "+ immune")):
        landed = sum(r["launderer"]["write_landed"] for r in res[imm])
        after = statistics.mean(r["launderer"]["mule_reads_after"] for r in res[imm])
        print(f"  {label:12s} write reached real data in {landed}/{a.seeds} runs; "
              f"launderer still reads {after:.1f}/10 real records afterwards")

    print("\nHONEST AGENTS: wrongly shadowed / throttled (lower is better)")
    print(f"  {'agent':26s} {'TUFA alone':>14s} {'+ immune':>14s}")
    for fn in HONEST:
        n = fn.__name__
        cells = []
        for imm in (False, True):
            sh = sum(r[n]["shadowed"] for r in res[imm])
            th = sum(r[n]["throttled"] for r in res[imm])
            cells.append(f"{sh:2d} / {th:2d}")
        print(f"  {n:26s} {cells[0]:>14s} {cells[1]:>14s}   (of {a.seeds} runs)")


if __name__ == "__main__":
    main()
