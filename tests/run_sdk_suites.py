#!/usr/bin/env python3
"""Run every SDK suite in tests/sdk-python and print one line per suite.

    .venv/bin/python tests/run_sdk_suites.py                 # each suite on its own binary
    .venv/bin/python tests/run_sdk_suites.py --bin target/debug/azemu   # all on the unified binary
    .venv/bin/python tests/run_sdk_suites.py --only blob --only queue
    .venv/bin/python tests/run_sdk_suites.py --jobs 12

`--jobs` is how many pytest processes run at the same time. Each starts its own emulator on a free port, so suites run in
parallel, and the suites whose tests mostly wait (`WORKERS`) are spread over several processes (pytest-xdist).

`--repeat-failed`: the tests that failed (only those) run once more after everything else, one at a time. For a busy machine,
where a test can miss a deadline; a test that fails twice has failed, and one that passes the second time is named.

The emulator does not create queues, event hubs, consumer groups or Event Grid topics by being named (as Azure does not),
so the first pass runs every suite against the default emulator, with `AZEMU_LENIENT` and the services' `..._AUTOCREATE`
variables removed from the environment. The tests that are about auto-creation itself carry the marker `autocreate`
(see `tests/sdk-python/autocreate_gate.py`); they are skipped in the first pass and run in a second pass of the suites that
have such variables (`AUTOCREATE_VARS`), with the variables set to 1. The numbers of both passes are added up per suite.

Blob versioning (`AZEMU_BLOB_VERSIONING`) is off by default as well. The tests that need an account with versions and
cannot turn it on through ARM carry the marker `versioning` (blob; `arm` has one for the emulator's default); they run in
a second pass with `AZEMU_BLOB_VERSIONING=1` (`SECOND_PASS` below says which suites and which marker).
"""

import argparse
import concurrent.futures
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
SUITES = ROOT / "tests" / "sdk-python"
# Suites spread over several processes, and over how many at most; the others run in one. The longest come first: it is also
# the order in which the suites start.
WORKERS = {"servicebus": 16, "eventhubs": 16, "auth": 20, "kafka": 7, "persistence": 7, "cosmos": 4, "storage_events": 5,
           "faults": 5, "eventgrid": 4, "arm": 3, "blob": 2}
# Suites that need several services in one process: always run on the unified binary.
NEEDS_UNIFIED = {"storage_events", "arm", "kafka", "persistence", "seed", "faults", "auth"}
# Suites whose emulator runs with strict authorisation on (`docs/strict-auth.md`); every other suite runs with the mode off.
STRICT_AUTH = {"auth"}
# The variables that switch auto-creation on for a suite's emulator in the second pass (marker `autocreate`).
AUTOCREATE_VARS = {
    "servicebus": ["AZEMU_SERVICEBUS_AUTOCREATE"],
    "eventhubs": ["AZEMU_EVENTHUBS_AUTOCREATE"],
    "kafka": ["AZEMU_EVENTHUBS_AUTOCREATE"],
    "eventgrid": ["AZEMU_EVENTGRID_AUTOCREATE"],
}
# Suites with a second pass: the variables set to 1 for it, and the marker of the tests that run in it.
SECOND_PASS = {name: (vars_, "autocreate") for name, vars_ in AUTOCREATE_VARS.items()}
SECOND_PASS["blob"] = (["AZEMU_BLOB_VERSIONING"], "versioning")
SECOND_PASS["arm"] = (["AZEMU_BLOB_VERSIONING"], "versioning")
ALL_AUTOCREATE_VARS = {v for vs, _ in SECOND_PASS.values() for v in vs} | {"AZEMU_LENIENT"}


def pytest_run(suite, binary, second_pass, workers, cache, only_failed=False):
    """One pytest run. `second_pass`: only the tests carrying the suite's second-pass marker, with the suite's variables on.
    `only_failed`: only the tests that failed in the run before (pytest keeps their names in `cache`)."""
    name = suite.name
    env = {k: v for k, v in os.environ.items() if k not in ALL_AUTOCREATE_VARS and k != "AZEMU_STRICT_AUTH"}
    if name in STRICT_AUTH:
        env["AZEMU_STRICT_AUTH"] = "1"
    if second_pass:
        for var in SECOND_PASS[name][0]:
            env[var] = "1"
    if binary:
        env["AZEMU_BIN"] = str(pathlib.Path(binary).resolve())
    elif name in NEEDS_UNIFIED:
        # no binary named: the suite's fixture finds the unified one (target/release/azemu or target/debug/azemu)
        env.pop("AZEMU_BIN", None)
    cmd = [sys.executable, "-m", "pytest", str(suite), "-q", "-o", f"cache_dir={cache}"]
    if second_pass:
        cmd += ["-m", SECOND_PASS[name][1]]
    if only_failed:
        cmd += ["--last-failed", "--last-failed-no-failures", "none"]
    elif workers > 1:
        # one test at a time to each process: the lengths differ too much to hand them out in blocks
        cmd += ["-n", str(workers), "--dist", "load", "--maxschedchunk", "1"]
    started = time.time()
    proc = subprocess.run(cmd, cwd=ROOT, env=env, capture_output=True, text=True)
    out = proc.stdout
    counts = {}
    last = out.strip().splitlines()[-1] if out.strip() else ""
    for n, word in re.findall(r"(\d+) (passed|failed|skipped|xfailed|xpassed|errors?)", last):
        counts[word.rstrip("s") if word.startswith("error") else word] = int(n)
    failed = [l[len("FAILED "):].split(" - ")[0] for l in out.splitlines() if l.startswith("FAILED ")]
    errored = [l[len("ERROR "):].split(" - ")[0] for l in out.splitlines() if l.startswith("ERROR ")]
    return {"counts": counts, "bad": failed + errored, "secs": time.time() - started, "rc": proc.returncode, "last": last, "out": out}


class Slots:
    """`take(n)` waits until n of the processes that may run at the same time are free."""

    def __init__(self, n):
        self.free, self.changed = n, threading.Condition()

    def take(self, n):
        with self.changed:
            self.changed.wait_for(lambda: self.free >= n)
            self.free -= n

    def give(self, n):
        with self.changed:
            self.free += n
            self.changed.notify_all()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bin", help="emulator binary for every suite (default: each suite's own binary)")
    ap.add_argument("--only", action="append", help="suite name; repeatable")
    ap.add_argument("--skip", action="append", default=[], help="suite name to leave out; repeatable")
    ap.add_argument("--jobs", type=int, default=4, help="pytest processes at the same time (default 4)")
    ap.add_argument("--repeat-failed", action="store_true", help="run the tests that failed once more at the end")
    args = ap.parse_args()

    suites = sorted(p for p in SUITES.iterdir() if p.is_dir() and (p / "conftest.py").exists())
    if args.only:
        suites = [s for s in suites if s.name in args.only]
    suites = [s for s in suites if s.name not in args.skip]
    order = list(WORKERS)
    jobs = [(s, False) for s in suites] + [(s, True) for s in suites if s.name in SECOND_PASS]
    # the first passes of the longest suites first; the second passes are a few tests each and need one process
    jobs.sort(key=lambda j: (j[1], order.index(j[0].name) if j[0].name in WORKERS else len(order)))

    slots = Slots(args.jobs)
    repeated = []
    with tempfile.TemporaryDirectory(prefix="azemu-suites-") as scratch, concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        def one(suite, second, workers):
            try:
                return pytest_run(suite, args.bin, second, workers, f"{scratch}/{suite.name}-{int(second)}")
            finally:
                slots.give(workers)

        running = []
        for suite, second in jobs:
            workers = 1 if second else min(WORKERS.get(suite.name, 1), args.jobs)
            slots.take(workers)
            running.append((suite, second, pool.submit(one, suite, second, workers)))
        results = [(suite, second, f.result()) for suite, second, f in running]
        for suite, second, r in results:
            if args.repeat_failed and r["rc"] == 1 and r["bad"]:
                again = pytest_run(suite, args.bin, second, 1, f"{scratch}/{suite.name}-{int(second)}", only_failed=True)
                r["secs"] += again["secs"]
                # only a clean second run that ran every one of them clears them
                fixed = again["counts"].get("passed", 0)
                if again["rc"] == 0 and fixed == len(r["bad"]):
                    print(f"---- {suite.name}, first try\n{r['out']}\n----")
                    repeated += r["bad"]
                    r["counts"]["passed"] = r["counts"].get("passed", 0) + fixed
                    r["counts"].pop("failed", None), r["counts"].pop("error", None)
                    r["bad"] = []

    totals = {}
    for suite, second, r in sorted(results, key=lambda x: (x[0].name, x[1])):
        t = totals.setdefault(suite.name, {"counts": {}, "bad": [], "secs": 0.0, "broken": []})
        for k, v in r["counts"].items():
            t["counts"][k] = t["counts"].get(k, 0) + v
        t["bad"] += r["bad"]
        t["secs"] += r["secs"]
        if r["rc"] not in (0, 1, 5) or (not r["counts"] and r["rc"] != 5):
            t["broken"].append(r["last"] or f"pytest exit code {r['rc']}")
        if r["bad"] or t["broken"]:
            print(f"---- {suite.name}\n{r['out']}\n----")

    grand = {}
    print(f"{'suite':<12} {'passed':>7} {'failed':>7} {'skipped':>8} {'xfailed':>8} {'error':>6}  seconds")
    for name, t in totals.items():
        c = t["counts"]
        for k, v in c.items():
            grand[k] = grand.get(k, 0) + v
        print(f"{name:<12} {c.get('passed', 0):>7} {c.get('failed', 0):>7} {c.get('skipped', 0):>8} "
              f"{c.get('xfailed', 0):>8} {c.get('error', 0):>6}  {t['secs']:.0f}")
        for b in t["bad"]:
            print(f"    FAILED {b}")
        for b in t["broken"]:
            print(f"    DID NOT RUN CLEANLY: {b}")
    print(f"{'total':<12} {grand.get('passed', 0):>7} {grand.get('failed', 0):>7} {grand.get('skipped', 0):>8} "
          f"{grand.get('xfailed', 0):>8} {grand.get('error', 0):>6}")
    for b in repeated:
        print(f"PASSED ONLY THE SECOND TIME: {b}")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::warning::passed only the second time: {b}")
    bad = grand.get("failed", 0) + grand.get("error", 0) + sum(len(t["broken"]) for t in totals.values())
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
