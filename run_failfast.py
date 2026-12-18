#!/usr/bin/env python3
"""Fail-fast verifier ordering bench, zero model calls.

25 candidate patches for one pricing function. Three verifier tiers:
smoke (import + 2 cases), property (2,000 exact cases), integration
(20 passes over a 300,000-price repricing batch). Three
strategies run inside one small Floo sandbox (floo-org, keep-warm 0),
5 rounds each, median reported: run every tier always, fail fast
cheap-first, fail fast expensive-first. Verdicts must agree exactly.
"""
import base64, json, os, subprocess, time

FLOO = os.path.expanduser("~/.local/bin/floo")
RATE_PER_S = (0.045 + 0.5 * 0.015) / 3600  # small sandbox, listed

BENCH = r'''
import hashlib, json, statistics, time

SPEC = "total_cents(prices): sum of cent prices, 10% off (floor) when the sum exceeds 10000, empty -> 0"
def reference(prices):
    s = sum(prices)
    return s - s // 10 if s > 10000 else s

GOOD = "def total_cents(prices):\n    s=sum(prices)\n    return s-s//10 if s>10000 else s\n"
CANDIDATES = {}
for i in range(4): CANDIDATES[f"good_{i}"] = GOOD
# tier 1 failures: never import cleanly
CANDIDATES["syntax_0"] = "def total_cents(prices)\n    return sum(prices)\n"
CANDIDATES["syntax_1"] = "def total_cents(prices):\nreturn sum(prices)\n"
CANDIDATES["import_name"] = "x = undefined_name\n" + GOOD
CANDIDATES["missing_fn"] = "def total(price):\n    return price\n"
CANDIDATES["raise_import"] = "raise RuntimeError('boom')\n" + GOOD
CANDIDATES["syntax_2"] = "def total_cents(prices):\n    return sum(prices\n"
# smoke failures: import, wrong on the first cases
CANDIDATES["dollars"] = "def total_cents(prices):\n    return sum(prices)/100\n"
CANDIDATES["no_discount"] = "def total_cents(prices):\n    return sum(prices)\n"
CANDIDATES["always_discount"] = "def total_cents(prices):\n    s=sum(prices); return s-s//10\n"
CANDIDATES["first_only"] = "def total_cents(prices):\n    return prices[0] if prices else 0\n"
CANDIDATES["empty_raises"] = "def total_cents(prices):\n    s=sum(prices)\n    return (s-s//10 if s>10000 else s) if prices else 1/0\n"
CANDIDATES["round_up"] = "def total_cents(prices):\n    s=sum(prices); return s-(s+9)//10 if s>10000 else s\n"
# property failures: pass smoke, fail exact cases
CANDIDATES["threshold_gte"] = "def total_cents(prices):\n    s=sum(prices); return s-s//10 if s>=10000 else s\n"
CANDIDATES["threshold_9999"] = "def total_cents(prices):\n    s=sum(prices); return s-s//10 if s>9999 else s\n"
CANDIDATES["float_discount"] = "def total_cents(prices):\n    s=sum(prices); return int(s*0.9) if s>10000 else s\n"
CANDIDATES["cap_discount"] = "def total_cents(prices):\n    s=sum(prices); return s-min(s//10,500) if s>10000 else s\n"
CANDIDATES["ignore_small"] = "def total_cents(prices):\n    s=sum(p for p in prices if p>=100); return s-s//10 if s>10000 else s\n"
CANDIDATES["dedupe"] = "def total_cents(prices):\n    s=sum(set(prices)); return s-s//10 if s>10000 else s\n"
# integration-only failures: exact on small cases, wrong at volume
CANDIDATES["cap_len"] = "def total_cents(prices):\n    s=sum(prices[:1000]); return s-s//10 if s>10000 else s\n"
CANDIDATES["cap_total"] = "def total_cents(prices):\n    s=min(sum(prices),1000000); return s-s//10 if s>10000 else s\n"
CANDIDATES["sample"] = "def total_cents(prices):\n    s=sum(prices[::2])*2 if len(prices)>1000 else sum(prices); return s-s//10 if s>10000 else s\n"

ORDERS = [[(i * 37 + j * 101) % 5000 + 1 for j in range(3)] for i in range(100000)]
FLAT = [p for o in ORDERS for p in o]
EXPECTED_TOTAL = reference(FLAT)  # one 300,000-price repricing batch

def tier_smoke(src):
    ns = {}
    exec(compile(src, "<cand>", "exec"), ns)
    fn = ns["total_cents"]
    return fn([]) == 0 and fn([100, 200]) == 300 and fn([20000]) == 18000, fn

def tier_property(fn):
    cases = [[], [0], [10000], [10001], [9999, 1], [3333, 3333, 3334],
             [50] * 300, list(range(200)), [7] * 999]
    import random
    rng = random.Random(42)
    cases += [[rng.randrange(0, 20000) for _ in range(rng.randrange(0, 8))]
              for _ in range(1991)]
    return all(fn(c) == reference(c) for c in cases)

def tier_integration(fn):
    return sum(fn(FLAT) for _ in range(20)) == 20 * EXPECTED_TOTAL

def run_strategy(order, fail_fast):
    verdicts, tier_runs = {}, {"smoke": 0, "property": 0, "integration": 0}
    for name, src in CANDIDATES.items():
        fn, ok = None, True
        for tier in order:
            tier_runs[tier] += 1
            try:
                if tier == "smoke":
                    passed, fn = tier_smoke(src)
                elif tier == "property":
                    if fn is None:
                        _, fn = tier_smoke(src)
                    passed = tier_property(fn)
                else:
                    if fn is None:
                        _, fn = tier_smoke(src)
                    passed = tier_integration(fn)
            except Exception:
                passed = False
            ok = ok and passed
            if fail_fast and not passed:
                break
        verdicts[name] = ok
    return verdicts, tier_runs

STRATEGIES = {
    "run_all": (["smoke", "property", "integration"], False),
    "fail_fast_cheap_first": (["smoke", "property", "integration"], True),
    "fail_fast_expensive_first": (["integration", "property", "smoke"], True),
}
out = {"candidates": len(CANDIDATES), "orders": len(ORDERS),
       "prices_repriced": sum(len(o) for o in ORDERS), "strategies": {}}
for label, (order, ff) in STRATEGIES.items():
    times, verdicts, tier_runs = [], None, None
    for _ in range(5):
        t0 = time.perf_counter()
        verdicts, tier_runs = run_strategy(order, ff)
        times.append(round(time.perf_counter() - t0, 4))
    out["strategies"][label] = {"rounds_s": times,
        "median_s": round(statistics.median(times), 4),
        "tier_runs_per_round": tier_runs,
        "passed": sorted(n for n, v in verdicts.items() if v),
        "verdicts": verdicts}
base = out["strategies"]["run_all"]["verdicts"]
out["verdicts_agree"] = all(s["verdicts"] == base for s in out["strategies"].values())
for s in out["strategies"].values(): del s["verdicts"]
print(json.dumps(out))
'''

def floo(args, timeout=300):
    t0 = time.perf_counter()
    p = subprocess.run([FLOO, "--json", "--org", "floo-org"] + args,
                       capture_output=True, text=True, timeout=timeout)
    return round(time.perf_counter() - t0, 3), p.returncode, json.loads(p.stdout)

def main():
    _, _, org = floo(["orgs", "list"])
    current = [o for o in org["data"]["orgs"] if o["current"]][0]
    assert current["slug"] == "floo-org", current["slug"]
    create_wall, rc, data = floo(["sandboxes", "create", "--app", "burst-bench",
        "--size", "small", "--timeout", "600", "--keep-warm", "0",
        "--tag", "task=failfast-verifier"])
    sb = data["data"]["id"]
    result = {"sandbox_id": sb, "create_wall_s": create_wall, "model_calls": 0}
    try:
        payload = base64.b64encode(BENCH.encode()).decode()
        exec_wall, rc, data = floo(["sandboxes", "exec", sb, "--", "python3",
            "-c", f"import base64;exec(base64.b64decode('{payload}'))"])
        stdout = (data.get("data") or {}).get("stdout") or ""
        result.update({"exec_wall_s": exec_wall, "exec_rc": rc,
                       "bench": json.loads(stdout.strip().splitlines()[-1])})
    finally:
        term_wall, rc, _ = floo(["sandboxes", "terminate",
            "--yes-i-know-this-destroys-data", sb])
        result["terminate_wall_s"] = term_wall
    result["modeled_cost_usd"] = round(
        (create_wall + result["exec_wall_s"]) * RATE_PER_S, 6)
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results.json")
    json.dump(result, open(path, "w"), indent=2)
    print(json.dumps(result, indent=2))

if __name__ == "__main__":
    main()
