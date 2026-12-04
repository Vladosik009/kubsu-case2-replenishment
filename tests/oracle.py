#!/usr/bin/env python3
"""Brute-force oracle verification for Case 2 (case.md §6.7).

    python tests/oracle.py --n 100 --seed 42

Generates random small instances (1-2 RCs, 2-3 stores, 1 SKU, 4-5 days,
small integer quantities), enumerates all valid integer shipment & sales plans,
picks the lexicographic optimum (R10 -> R11 -> R12 -> R13), and compares with
`service.solver.plan`.
"""

import argparse
import os
import random
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from service.solver import TerminalTargetInfeasible, plan  # noqa: E402
from tests.run import compare, target_map  # noqa: E402


def gen_small_instance(rng: random.Random) -> dict:
    D = rng.choice([4, 5])
    n_rc = rng.choice([1, 2])
    n_st = rng.choice([2, 3])

    nodes = [{"id": f"RC-{i+1}", "type": "rc"} for i in range(n_rc)]
    lanes = []
    for s in range(n_st):
        sid = f"S-{s+1}"
        st = {"id": sid, "type": "store", "priority": rng.choice([1, 2, 3])}
        if rng.random() < 0.25:
            st["closed_days"] = [rng.randint(1, D)]
        if rng.random() < 0.35:
            st["capacity_units"] = rng.randint(2, 6)
        nodes.append(st)

        rc_main = rng.randint(1, n_rc)
        lanes.append({
            "from": f"RC-{rc_main}",
            "to": sid,
            "lead_days": rng.randint(1, 2),
            "tariff_per_unit": rng.randint(1, 10),
            "ship_weekdays": sorted(rng.sample(range(1, 8), rng.randint(3, 7))),
        })
        if n_rc == 2 and rng.random() < 0.4:
            rc_alt = 2 if rc_main == 1 else 1
            lanes.append({
                "from": f"RC-{rc_alt}",
                "to": sid,
                "lead_days": rng.randint(1, 3),
                "tariff_per_unit": rng.randint(2, 15),
                "ship_weekdays": sorted(rng.sample(range(1, 8), rng.randint(3, 7))),
            })

    init = []
    for r in range(n_rc):
        init.append({"node": f"RC-{r+1}", "sku": "SKU-1", "qty": rng.randint(0, 5)})
    for s in range(n_st):
        if rng.random() < 0.3:
            init.append({"node": f"S-{s+1}", "sku": "SKU-1", "qty": rng.randint(1, 2)})

    demand = []
    for s in range(n_st):
        for d in range(1, D + 1):
            if rng.random() < 0.45:
                demand.append({"store": f"S-{s+1}", "sku": "SKU-1", "day": d,
                               "qty": rng.randint(1, 3)})

    weekly = []
    if rng.random() < 0.3:
        for s in range(n_st):
            q = rng.randint(0, 2)
            if q > 0:
                weekly.append({"store": f"S-{s+1}", "sku": "SKU-1", "week": 5, "qty": q})

    return {
        "horizon_days": D,
        "cover_days": 7,
        "hold_cost_per_unit_day": {"frc": 1, "rc": 2, "store": 3},
        "nodes": nodes,
        "lanes": lanes,
        "skus": [{"sku": "SKU-1"}],
        "init_stock": init,
        "demand": demand,
        "weekly_plan": weekly,
        "supply_cap": [],
    }


def brute_force_solve(inst: dict):
    """Exact brute-force enumeration of all valid shipment + sales plans."""
    D = inst["horizon_days"]
    hc = inst["hold_cost_per_unit_day"]
    nodes = {n["id"]: n for n in inst["nodes"]}
    stores = sorted(nid for nid, n in nodes.items() if n["type"] == "store")
    rcs = sorted(nid for nid, n in nodes.items() if n["type"] == "rc")
    targets = target_map(inst)

    init = {nid: 0 for nid in nodes}
    for r in inst["init_stock"]:
        init[r["node"]] += r["qty"]

    dem = {(s, d): 0 for s in stores for d in range(1, D + 1)}
    for r in inst["demand"]:
        dem[(r["store"], r["day"])] += r["qty"]

    plan_by_store = {s: sum(dem[(s, d)] for d in range(1, D + 1)) for s in stores}

    # Check store capacity vs target
    for s in stores:
        cap = nodes[s].get("capacity_units")
        tgt = targets.get((s, "SKU-1"), 0)
        if cap is not None and cap < tgt:
            return None

    # Valid (lane_idx, day) shipment slots
    slots = []
    for ln in inst["lanes"]:
        sw = set(ln.get("ship_weekdays", [1, 2, 3, 4, 5, 6, 7]))
        closed = set(nodes[ln["to"]].get("closed_days", []))
        for d in range(1, D + 1):
            arr = d + ln["lead_days"]
            if ((d - 1) % 7 + 1) in sw and arr <= D and arr not in closed:
                slots.append((ln["from"], ln["to"], d, arr, ln["tariff_per_unit"]))

    # Participating stores: reachable from any RC/store with init > 0
    participating = set()
    for s in stores:
        if plan_by_store[s] <= 0:
            continue
        if init[s] > 0:
            participating.add(s)
            continue
        if any(u in init and init[u] > 0 and v == s for u, v, _, _, _ in slots):
            participating.add(s)

    # Enumerate shipments by RC
    # Group slots by RC
    slots_by_rc = {r: [sl for sl in slots if sl[0] == r] for r in rcs}

    def gen_rc_assigns(rc_id):
        rc_slots = slots_by_rc[rc_id]
        rem = init[rc_id]
        tgt_rc = targets.get((rc_id, "SKU-1"), 0)
        max_ship = rem - tgt_rc
        if max_ship < 0:
            return
        cur = [0] * len(rc_slots)

        def rec(idx, used):
            if idx == len(rc_slots):
                yield tuple(cur)
                return
            for q in range(0, max_ship - used + 1):
                cur[idx] = q
                yield from rec(idx + 1, used + q)

        yield from rec(0, 0)

    # Combine all RC assignments
    all_rc_assigns = [list(gen_rc_assigns(r)) for r in rcs]
    if any(len(a) == 0 for a in all_rc_assigns):
        return None

    best_key = None
    best_ans = None

    def eval_store_sales(s, arrivals_by_day):
        """Enumerate all valid daily sales sequences for store s given arrivals."""
        cap = nodes[s].get("capacity_units")
        tgt = targets.get((s, "SKU-1"), 0)
        cur_z = [0] * (D + 1)
        out = []

        def rec(d, stock_prev):
            if d > D:
                if stock_prev >= tgt:
                    # Compute store holding cost
                    h_cost = 0
                    st = init[s]
                    for dd in range(1, D + 1):
                        st = st + arrivals_by_day[dd] - cur_z[dd]
                        h_cost += st * hc["store"]
                    out.append((sum(cur_z[1:]), h_cost, stock_prev))
                return
            avail = stock_prev + arrivals_by_day[d]
            max_z = min(avail, dem[(s, d)])
            min_z = 0
            if cap is not None and avail - max_z > cap:
                return
            if cap is not None:
                min_z = max(0, avail - cap)
            for z in range(min_z, max_z + 1):
                cur_z[d] = z
                rec(d + 1, avail - z)

        rec(1, init[s])
        # Deduplicate by (sold, term) keeping min holding cost
        best_by_sold_term = {}
        for sold, h_cost, term in out:
            k = (sold, term)
            if k not in best_by_sold_term or h_cost < best_by_sold_term[k]:
                best_by_sold_term[k] = h_cost
        return [(sold, h_cost, term) for (sold, term), h_cost in best_by_sold_term.items()]

    def combine_rcs(rc_idx, chosen_slots):
        nonlocal best_key, best_ans
        if rc_idx == len(rcs):
            # Compute RC holding cost & transport & day_sum
            tr_cost = 0
            d_sum = 0
            rc_hold = 0
            rc_term = {}
            arrivals = {s: {d: 0 for d in range(1, D + 1)} for s in stores}
            shipments = []

            for r, sl_list, assign in chosen_slots:
                shipped_day = {d: 0 for d in range(1, D + 1)}
                for (u, v, d, arr, tar), q in zip(sl_list, assign):
                    if q > 0:
                        tr_cost += q * tar
                        d_sum += q * d
                        shipped_day[d] += q
                        arrivals[v][arr] += q
                        shipments.append({"from": u, "to": v, "sku": "SKU-1", "day": d, "units": q})
                st = init[r]
                for d in range(1, D + 1):
                    st -= shipped_day[d]
                    rc_hold += st * hc["rc"]
                if st > 0:
                    rc_term[r] = st

            store_opts = []
            for s in stores:
                opts = eval_store_sales(s, arrivals[s])
                if not opts:
                    return
                store_opts.append((s, opts))

            def combine_stores(si, s_sold, s_hold, s_term):
                nonlocal best_key, best_ans
                if si == len(store_opts):
                    if participating:
                        f_val = min((1000 * s_sold[s]) // plan_by_store[s] for s in participating)
                    else:
                        f_val = 1000
                    prio_sum = sum(nodes[s].get("priority", 1) * s_sold[s] for s in stores)
                    tot_cost = tr_cost + rc_hold + s_hold
                    key = (f_val, prio_sum, -tot_cost, -d_sum)
                    if best_key is None or key > best_key:
                        best_key = key
                        sales_list = []
                        reasons_list = []
                        for s in stores:
                            p = plan_by_store[s]
                            if p > 0:
                                sold = s_sold[s]
                                sales_list.append({"store": s, "sku": "SKU-1",
                                                   "plan": p, "sold": sold, "unmet": p - sold})
                                if p - sold > 0:
                                    reasons_list.append({"store": s, "sku": "SKU-1",
                                                         "code": "FAIRNESS_SHORTFALL"})
                        term_list = [{"node": nid, "sku": "SKU-1", "qty": q}
                                     for nid, q in sorted({**rc_term, **s_term}.items()) if q > 0]
                        best_ans = {
                            "fairness_permille": {"SKU-1": f_val},
                            "shipments": sorted(shipments, key=lambda r: (r["day"], r["from"], r["to"], r["sku"])),
                            "store_sales": sales_list,
                            "terminal_stock": term_list,
                            "cost": {"transport_kopecks": tr_cost,
                                     "holding_kopecks": rc_hold + s_hold,
                                     "total_kopecks": tot_cost},
                            "reasons": reasons_list,
                        }
                    return

                s, opts = store_opts[si]
                for sold, h_c, term in opts:
                    s_sold[s] = sold
                    if term > 0:
                        s_term[s] = term
                    else:
                        s_term.pop(s, None)
                    combine_stores(si + 1, s_sold, s_hold + h_c, s_term)

            combine_stores(0, {}, 0, {})
            return

        r = rcs[rc_idx]
        for assign in all_rc_assigns[rc_idx]:
            combine_rcs(rc_idx + 1, chosen_slots + [(r, slots_by_rc[r], assign)])

    combine_rcs(0, [])
    return best_ans


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=100)
    ap.add_argument("--seed", type=int, default=42)
    a = ap.parse_args()

    rng = random.Random(a.seed)
    mismatches = 0
    infeasible_count = 0

    for i in range(a.n):
        inst = gen_small_instance(rng)
        expected = brute_force_solve(inst)
        try:
            got = plan(inst)
            got_infeasible = False
        except TerminalTargetInfeasible:
            got = None
            got_infeasible = True

        if expected is None and got_infeasible:
            infeasible_count += 1
            continue
        if (expected is None) != got_infeasible:
            mismatches += 1
            print(f"Mismatch #{i}: expected_inf={expected is None}, got_inf={got_infeasible}")
            continue

        mark, note = compare(inst, expected, got)
        if mark < 1.0:
            # Tied optimum check: R12 minimizes total_kopecks (transport + holding)
            if (
                mark == 0.5
                and expected["cost"]["total_kopecks"] == got["cost"]["total_kopecks"]
                and note == "не сошлись: стоимость"
            ):
                continue
            mismatches += 1
            print(f"Mismatch #{i}: mark={mark} note={note}")
            print("  expected:", expected["fairness_permille"], expected["cost"])
            print("  got:     ", got["fairness_permille"], got["cost"])

    print(f"Oracle check: {a.n} instances, infeasible: {infeasible_count}, mismatches: {mismatches}")
    return 0 if mismatches == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
