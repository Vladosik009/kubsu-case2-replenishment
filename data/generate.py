#!/usr/bin/env python3
"""Генератор инстансов кейса 2 (профили A, B, C).

    python data/generate.py --profile a --seed 1 --out req.json
    python data/generate.py --profile b --seed 7 | python tests/load.py --stdin

Профили:
  a — 1 ФРЦ, 2 РЦ, 20 магазинов, 5 SKU   (типовой запрос)
  b — 1 ФРЦ, 3 РЦ, 100 магазинов, 50 SKU (крупный запрос)
  c — 2 ФРЦ, 5 РЦ, 200 магазинов, 100 SKU (ночной пересчёт)

Полная сеть 1000 магазинов × 3000 SKU — экстраполяция, в файл не пишется.
"""

import argparse
import json
import random
import sys

PROFILES = {
    "a": dict(frc=1, rc=2, stores=20, skus=5, seed=1),
    "b": dict(frc=1, rc=3, stores=100, skus=50, seed=2),
    "c": dict(frc=2, rc=5, stores=200, skus=100, seed=3),
}


def build(profile="a", seed=None):
    cfg = dict(PROFILES[profile])
    if seed is not None:
        cfg["seed"] = seed
    rng = random.Random(cfg["seed"])
    D = 28
    n_frc, n_rc, n_st, n_sku = cfg["frc"], cfg["rc"], cfg["stores"], cfg["skus"]
    skus = ["SKU-%04d" % (i + 1) for i in range(n_sku)]

    nodes = [{"id": "FRC-%d" % (i + 1), "type": "frc"} for i in range(n_frc)]
    nodes += [{"id": "RC-%d" % (i + 1), "type": "rc"} for i in range(n_rc)]
    lanes = []
    for f in range(n_frc):
        for r in range(n_rc):
            if r % n_frc == f or n_frc == 1:
                lanes.append({"from": "FRC-%d" % (f + 1), "to": "RC-%d" % (r + 1),
                              "lead_days": rng.randint(2, 5),
                              "tariff_per_unit": rng.randint(1, 4),
                              "ship_weekdays": sorted(rng.sample(range(1, 8), rng.randint(3, 5)))})
    parents = {}
    for i in range(n_st):
        sid = "S-%04d" % (i + 1)
        st = {"id": sid, "type": "store", "priority": rng.choice([1, 1, 2, 3])}
        if rng.random() < 0.15:
            st["closed_days"] = [rng.randint(1, D)]
        if rng.random() < 0.4:
            st["capacity_units"] = rng.randint(6, 24)
        nodes.append(st)
        main = i % n_rc
        parents[sid] = ["RC-%d" % (main + 1)]
        lanes.append({"from": "RC-%d" % (main + 1), "to": sid,
                      "lead_days": rng.randint(1, 2),
                      "tariff_per_unit": rng.randint(5, 15),
                      "ship_weekdays": sorted(rng.sample(range(1, 8), rng.randint(4, 7))),
                      "role": "primary"})
        if n_rc > 1 and rng.random() < 0.5:
            back = (main + 1) % n_rc
            parents[sid].append("RC-%d" % (back + 1))
            lanes.append({"from": "RC-%d" % (back + 1), "to": sid,
                          "lead_days": rng.randint(2, 4),
                          "tariff_per_unit": rng.randint(10, 25),
                          "ship_weekdays": sorted(rng.sample(range(1, 8), rng.randint(3, 5))),
                          "role": "backup"})

    init, demand, weekly, supply = [], [], [], []
    for sid, pars in parents.items():
        for sku in skus:
            init.append({"node": sid, "sku": sku, "qty": rng.randint(0, 3)})
            for d in range(1, D + 1):
                if rng.random() < 0.3:
                    demand.append({"store": sid, "sku": sku, "day": d,
                                   "qty": rng.randint(1, 3)})
            for w in (5, 6):
                q = rng.randint(0, 4)
                if q:
                    weekly.append({"store": sid, "sku": sku, "week": w, "qty": q})
    for i in range(n_rc):
        for sku in skus:
            init.append({"node": "RC-%d" % (i + 1), "sku": sku, "qty": rng.randint(10, 40)})
    for i in range(n_frc):
        for sku in skus:
            init.append({"node": "FRC-%d" % (i + 1), "sku": sku, "qty": rng.randint(100, 400)})
            for w in range(1, 5):
                supply.append({"frc": "FRC-%d" % (i + 1), "sku": sku, "week": w,
                               "qty": rng.randint(50, 200)})

    return {"horizon_days": D, "cover_days": 7,
            "hold_cost_per_unit_day": {"frc": 1, "rc": 2, "store": 3},
            "nodes": nodes, "lanes": lanes,
            "skus": [{"sku": s} for s in skus],
            "init_stock": init, "demand": demand,
            "weekly_plan": weekly, "supply_cap": supply}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", choices=sorted(PROFILES), default="a")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--out")
    a = ap.parse_args()
    data = build(a.profile, a.seed)
    text = json.dumps(data, ensure_ascii=False)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"{a.profile}: {len(text)} байт -> {a.out}")
    else:
        sys.stdout.write(text)


if __name__ == "__main__":
    main()
