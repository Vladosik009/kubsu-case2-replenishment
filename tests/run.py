#!/usr/bin/env python3
"""Чекер открытых тестов кейса 2.

    python tests/run.py --base-url http://127.0.0.1:8099
    python tests/run.py --base-url http://127.0.0.1:8099 --tests tests/open --only 03

Зачёт по тесту: 1,0 — всё сошлось; 0,5 — заполненность и продажи сошлись,
а стоимость/дни отгрузок/терминальный запас/коды причин нет; 0 — иначе.
Сверяется то, что определено правилами: маршрут и день каждой отгрузки не
единственны (case.md §6.8), поэтому построчная матрица отгрузок не сравнивается.
"""

import argparse
import glob
import json
import os
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def post(url, payload, timeout):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url + "/v1/plan", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8"))
        except Exception:                              # noqa: BLE001
            body = None
        return exc.code, body


def plan_map(request):
    plan = {}
    for r in request.get("demand", []):
        key = (r["store"], r["sku"])
        plan[key] = plan.get(key, 0) + int(r["qty"])
    return plan


def priority_map(request):
    return {n["id"]: int(n.get("priority", 1)) for n in request.get("nodes", [])
            if n.get("type") == "store"}


def target_map(request):
    """Цели R8: ceil(cover × (нед.5 + нед.6) / 14), сумма по поддереву.

    Цель есть у каждого узла: у магазина — своя, у РЦ и ФРЦ — сумма по всем
    магазинам, которые от него питаются. Поэтому дерево обходится вниз,
    от узла к получателям.
    """
    nodes = {n["id"]: n for n in request.get("nodes", [])}
    children = {}
    for ln in request.get("lanes", []):
        children.setdefault(ln["from"], []).append(ln["to"])

    def stores_below(nid, seen=None):
        seen = set() if seen is None else seen
        if nid in seen:
            return []
        seen.add(nid)
        if nodes[nid]["type"] == "store":
            return [nid]
        out = []
        for child in children.get(nid, []):
            out.extend(stores_below(child, seen))
        return out

    weekly = {}
    for r in request.get("weekly_plan", []):
        key = (r["store"], r["sku"], int(r["week"]))
        weekly[key] = weekly.get(key, 0) + int(r["qty"])
    cover = int(request.get("cover_days", 7))
    skus = [s["sku"] for s in request.get("skus", [])]
    targets = {}
    for nid in nodes:
        for sku in skus:
            total = sum(weekly.get((s, sku, 5), 0) + weekly.get((s, sku, 6), 0)
                        for s in stores_below(nid))
            if total > 0:
                targets[(nid, sku)] = -((-cover * total) // 14)
    return targets


def sales_stats(request, ans):
    """То, что действительно определено правилами: суммы и вес по приоритетам.

    Привязка «кто из равных магазинов получил лишнюю единицу» не определена:
    при равных приоритетах и стоимости допустимы несколько оптимумов.
    """
    plan = plan_map(request)
    prio = priority_map(request)
    rows = {}
    for r in ans.get("store_sales", []):
        rows[(r.get("store"), r.get("sku"))] = (r.get("plan"), r.get("sold"),
                                                r.get("unmet"))
    needed = {k for k, v in plan.items() if v > 0}
    if set(rows) != needed:
        return None
    total, weighted = {}, {}
    for (store, sku), (p, sold, unmet) in rows.items():
        if p != plan[(store, sku)] or sold + unmet != p or not (0 <= sold <= p):
            return None
        total[sku] = total.get(sku, 0) + sold
        weighted[sku] = weighted.get(sku, 0) + prio.get(store, 1) * sold
    return total, weighted


def day_sum(ans):
    return sum(int(r["day"]) * int(r["units"]) for r in ans.get("shipments", []))


def _wday(day):
    return (day - 1) % 7 + 1


def validate_plan(request, ans):
    """Допустимость ответа по R2–R8. Возвращает текст ошибки или None.

    Проверяются плечи и направления, календарь, приход, закрытые дни, баланс
    «не отгрузить больше, чем есть», цели R8, ёмкость магазина на конец
    горизонта, продажи и транспорт (пересчитывается по тарифам).

    Хранение пересчитать нельзя: в ответе нет продаж по дням, а от них зависит
    остаток на конец дня. Поэтому `holding_kopecks` сверяется с эталоном, а не
    выводится из ответа.
    """
    if not isinstance(ans, dict):
        return "ответ не объект"
    nodes = {n["id"]: n for n in request.get("nodes", [])}
    skus = {s["sku"] for s in request.get("skus", [])}
    D = int(request.get("horizon_days", 28))
    lanes = {}
    for ln in request.get("lanes", []):
        lanes[(ln["from"], ln["to"])] = ln
    init, demand, supply = {}, {}, {}
    for r in request.get("init_stock", []):
        key = (r["node"], r["sku"])
        init[key] = init.get(key, 0) + int(r["qty"])
    for r in request.get("demand", []):
        key = (r["store"], r["sku"])
        demand[key] = demand.get(key, 0) + int(r["qty"])
    for r in request.get("supply_cap", []):
        key = (r["frc"], r["sku"], int(r["week"]))
        supply[key] = supply.get(key, 0) + int(r["qty"])

    shipped_out, shipped_in = {}, {}
    transport = 0
    for row in ans.get("shipments", []):
        u, v, sku = row.get("from"), row.get("to"), row.get("sku")
        units, day = row.get("units"), row.get("day")
        if (u, v) not in lanes:
            return "отгрузка по неизвестному плечу %s→%s" % (u, v)
        if not ((nodes[u]["type"] == "frc" and nodes[v]["type"] == "rc") or
                (nodes[u]["type"] == "rc" and nodes[v]["type"] == "store")):
            return "недопустимое направление %s→%s" % (u, v)
        if sku not in skus:
            return "отгрузка неизвестного SKU"
        if not isinstance(units, int) or units <= 0:
            return "отгрузка с неположительным количеством"
        if not isinstance(day, int) or not (1 <= day <= D):
            return "день отгрузки вне горизонта"
        ln = lanes[(u, v)]
        days = set(int(x) for x in ln.get("ship_weekdays", [1, 2, 3, 4, 5, 6, 7]))
        if _wday(day) not in days:
            return "отгрузка в нерабочий день плеча"
        lead = int(ln["lead_days"])
        if day + lead > D:
            return "приход за горизонтом"
        if day + lead in set(int(x) for x in nodes[v].get("closed_days", [])):
            return "приход в закрытый день"
        transport += units * int(ln["tariff_per_unit"])
        shipped_out[(u, sku)] = shipped_out.get((u, sku), 0) + units
        shipped_in[(v, sku)] = shipped_in.get((v, sku), 0) + units

    cost = ans.get("cost") or {}
    if cost.get("transport_kopecks") != transport:
        return "транспорт не совпадает с отгрузками"

    for (node, sku), units in shipped_out.items():
        available = init.get((node, sku), 0) + shipped_in.get((node, sku), 0)
        if nodes[node]["type"] == "frc":
            available += sum(q for (f, k, w), q in supply.items()
                             if f == node and k == sku)
        if units > available:
            return "отгружено больше, чем есть на %s" % node

    targets = target_map(request)
    term = {}
    for r in ans.get("terminal_stock", []):
        node, sku, qty = r.get("node"), r.get("sku"), r.get("qty")
        if node not in nodes or sku not in skus:
            return "терминальный остаток на неизвестном узле"
        if not isinstance(qty, int) or qty < 0:
            return "отрицательный терминальный остаток"
        cap = nodes[node].get("capacity_units")
        if nodes[node]["type"] == "store" and cap is not None and qty > int(cap):
            return "терминальный остаток больше ёмкости магазина"
        term[(node, sku)] = term.get((node, sku), 0) + qty
    for (node, sku), need in targets.items():
        if term.get((node, sku), 0) < need:
            return "терминальный запас ниже цели на %s" % node

    plan_pairs = {k for k, v in demand.items() if v > 0}
    rows = {}
    for r in ans.get("store_sales", []):
        rows[(r.get("store"), r.get("sku"))] = r
    if set(rows) != plan_pairs:
        return "продажи не по всем парам с планом"
    for (store, sku), row in rows.items():
        sold, unmet, p = row.get("sold"), row.get("unmet"), row.get("plan")
        if not (isinstance(sold, int) and isinstance(unmet, int) and isinstance(p, int)):
            return "нечисловые продажи"
        if p != demand[(store, sku)] or sold + unmet != p or not (0 <= sold <= p):
            return "продажи не согласованы с планом"
        available = init.get((store, sku), 0) + shipped_in.get((store, sku), 0)
        if sold + term.get((store, sku), 0) > available:
            return "продано и оставлено больше, чем есть в магазине"
    return None


REASON_CODES = {"LEAD_TIME", "NO_UPSTREAM_STOCK", "STORE_CAPACITY", "CLOSED_DAY",
                "SHIP_CALENDAR", "TERMINAL_TARGET", "FAIRNESS_SHORTFALL"}


def reasons_check(ans):
    """Коды причин: из списка и ровно у пар с недопоставкой (case.md §9)."""
    short = {(r.get("store"), r.get("sku")) for r in ans.get("store_sales", [])
             if r.get("unmet", 0) > 0}
    given = [(r.get("store"), r.get("sku"), r.get("code"))
             for r in ans.get("reasons", [])]
    pairs = {(store, sku) for store, sku, _ in given}
    if pairs != short:
        return False, "коды причин не совпадают с недопоставками"
    if any(code not in REASON_CODES for _, _, code in given):
        return False, "код причины не из списка"
    return True, None


def compare(request, expected, got):
    """Сверка того, что определено правилами (case.md §6.8, §9).

    Маршрут и день каждой отгрузки не единственны: при равной стоимости и
    равных приоритетах допустимы разные оптимальные планы. Поэтому сверяются
    заполненность, суммы продаж и вес по приоритетам, стоимость, сумма
    «день × штук» и выполнение целей R8, а не построчная матрица отгрузок.
    """
    if expected.get("error") is not None:
        return 1.0, None
    problem = validate_plan(request, got)
    if problem:
        return 0.0, "план недопустим: " + problem
    if expected.get("fairness_permille") != got.get("fairness_permille"):
        return 0.0, "разошлась заполненность"
    if sales_stats(request, expected) != sales_stats(request, got):
        return 0.0, "разошлись продажи"
    if sales_stats(request, got) is None:
        return 0.0, "продажи не согласованы с планом"
    diffs = []
    if expected.get("cost") != got.get("cost"):
        diffs.append("стоимость")
    if day_sum(expected) != day_sum(got):
        diffs.append("сумма дней отгрузок")
    targets = target_map(request)
    term = {(r.get("node"), r.get("sku")): r.get("qty", 0)
            for r in got.get("terminal_stock", [])}
    if any(term.get(k, 0) < v for k, v in targets.items() if v > 0):
        diffs.append("терминальный запас ниже цели")
    ok_reasons, why = reasons_check(got)
    if not ok_reasons:
        diffs.append("коды причин (%s)" % why)
    if diffs:
        return 0.5, "не сошлись: " + ", ".join(diffs)
    return 1.0, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--tests", default=os.path.join(ROOT, "tests", "open"))
    ap.add_argument("--only", action="append", default=[])
    ap.add_argument("--timeout", type=float, default=20.0)
    a = ap.parse_args()

    files = sorted(glob.glob(os.path.join(a.tests, "*.json")))
    if a.only:
        files = [f for f in files if any(o in os.path.basename(f) for o in a.only)]
    if not files:
        print("нет файлов тестов в", a.tests)
        return 2

    total = 0.0
    bad = []
    for path in files:
        with open(path, encoding="utf-8") as fh:
            test = json.load(fh)
        name = test.get("name") or os.path.basename(path)
        exp = test["expected"]
        try:
            status, got = post(a.base_url, test["request"], a.timeout)
        except Exception as exc:                       # noqa: BLE001
            print(f"{name}: связь не работает ({exc})")
            bad.append(name)
            continue
        if "error" in exp:
            ok = 400 <= status < 500
            mark = 1.0 if ok else 0.0
            note = "" if ok else f"ожидался 4xx, получен {status}"
        else:
            if status != 200 or not isinstance(got, dict):
                mark, note = 0.0, f"статус {status}"
            else:
                mark, note = compare(test["request"], exp, got)
        total += mark
        tail = "" if not note else f"  [{note}]"
        print(f"{name}: {mark:.1f}{tail}")
        if mark < 1.0:
            bad.append(name)

    print(f"\nИтог: {total:.1f} из {len(files)}")
    if bad:
        print("Не полностью прошли:", ", ".join(bad))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
