"""HTTP-сервис кейса 2 «Пополнение сети складов».

Запуск: python -m service.main (из корня репозитория).
"""

from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from service.solver import TerminalTargetInfeasible, plan

PORT = int(os.environ.get("PORT", "8080"))
WORKERS = int(os.environ.get("WORKERS", str(min(8, os.cpu_count() or 4))))
_UI_PATH = os.path.join(os.path.dirname(__file__), "ui.html")

_POOL: ProcessPoolExecutor | None = None
_POOL_LOCK = threading.Lock()


def _init_worker():
    # Pre-import solver and C++ backends in worker
    import service.solver  # noqa: F401


def _get_pool() -> ProcessPoolExecutor:
    global _POOL
    if _POOL is None:
        with _POOL_LOCK:
            if _POOL is None:
                _POOL = ProcessPoolExecutor(
                    max_workers=WORKERS,
                    initializer=_init_worker,
                )
    return _POOL

_IDEMPOTENCY_LOCK = threading.Lock()
_IDEMPOTENCY_CACHE: OrderedDict[str, tuple[int, dict]] = OrderedDict()
_IDEMPOTENCY_MAX = 1024

_METRICS_LOCK = threading.Lock()
_METRICS = {
    "requests_total": 0,
    "requests_200": 0,
    "requests_400": 0,
    "requests_422": 0,
    "requests_500": 0,
    "last_solve_ms": 0,
}


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def validate(data):
    """Полная проверка входа по R16. Возвращает список ошибок или None."""
    if not isinstance(data, dict):
        return [{"field": "$", "message": "body must be a JSON object"}]

    D = data.get("horizon_days", 28)
    if not _is_int(D) or not (1 <= D <= 28):
        return [{"field": "horizon_days", "message": "must be integer in 1..28"}]

    cover = data.get("cover_days", 7)
    if not _is_int(cover) or cover < 0:
        return [{"field": "cover_days", "message": "must be integer >= 0"}]

    hc = data.get("hold_cost_per_unit_day")
    if hc is not None:
        if not isinstance(hc, dict):
            return [{"field": "hold_cost_per_unit_day", "message": "must be object"}]
        for lvl in ("frc", "rc", "store"):
            if lvl in hc and (not _is_int(hc[lvl]) or hc[lvl] < 0):
                return [{"field": f"hold_cost_per_unit_day.{lvl}", "message": "must be integer >= 0"}]

    nodes_raw = data.get("nodes")
    if not isinstance(nodes_raw, list):
        return [{"field": "nodes", "message": "must be a list"}]

    nodes = {}
    for idx, n in enumerate(nodes_raw):
        if not isinstance(n, dict) or not isinstance(n.get("id"), str) or not n["id"]:
            return [{"field": f"nodes[{idx}].id", "message": "must be non-empty string"}]
        nid = n["id"]
        if nid in nodes:
            return [{"field": f"nodes[{idx}].id", "message": f"duplicate node id '{nid}'"}]
        ntype = n.get("type")
        if ntype not in ("frc", "rc", "store"):
            return [{"field": f"nodes[{idx}].type", "message": "must be frc, rc, or store"}]
        if ntype == "store":
            prio = n.get("priority", 1)
            if not _is_int(prio) or prio not in (1, 2, 3):
                return [{"field": f"nodes[{idx}].priority", "message": "must be 1, 2, or 3"}]
            if "capacity_units" in n and n["capacity_units"] is not None:
                if not _is_int(n["capacity_units"]) or n["capacity_units"] < 0:
                    return [{"field": f"nodes[{idx}].capacity_units", "message": "must be integer >= 0"}]
            if "closed_days" in n and n["closed_days"] is not None:
                if not isinstance(n["closed_days"], list):
                    return [{"field": f"nodes[{idx}].closed_days", "message": "must be list"}]
                for cd in n["closed_days"]:
                    if not _is_int(cd) or not (1 <= cd <= D):
                        return [{"field": f"nodes[{idx}].closed_days", "message": f"day must be in 1..{D}"}]
        nodes[nid] = n

    lanes_raw = data.get("lanes", [])
    if not isinstance(lanes_raw, list):
        return [{"field": "lanes", "message": "must be a list"}]
    seen_lanes = set()
    for idx, ln in enumerate(lanes_raw):
        if not isinstance(ln, dict):
            return [{"field": f"lanes[{idx}]", "message": "must be object"}]
        u = ln.get("from")
        v = ln.get("to")
        if u not in nodes:
            return [{"field": f"lanes[{idx}].from", "message": "unknown node"}]
        if v not in nodes:
            return [{"field": f"lanes[{idx}].to", "message": "unknown node"}]
        ut, vt = nodes[u]["type"], nodes[v]["type"]
        if ut == "store":
            return [{"field": f"lanes[{idx}].from", "message": "shipment from store is forbidden"}]
        if not ((ut == "frc" and vt == "rc") or (ut == "rc" and vt == "store")):
            return [{"field": f"lanes[{idx}]", "message": f"invalid lane direction {ut}->{vt}"}]
        if (u, v) in seen_lanes:
            return [{"field": f"lanes[{idx}]", "message": f"duplicate lane {u}->{v}"}]
        seen_lanes.add((u, v))
        lead = ln.get("lead_days")
        if not _is_int(lead) or lead < 1:
            return [{"field": f"lanes[{idx}].lead_days", "message": "must be integer >= 1"}]
        tariff = ln.get("tariff_per_unit")
        if not _is_int(tariff) or tariff < 0:
            return [{"field": f"lanes[{idx}].tariff_per_unit", "message": "must be integer >= 0"}]
        if "ship_weekdays" in ln and ln["ship_weekdays"] is not None:
            if not isinstance(ln["ship_weekdays"], list):
                return [{"field": f"lanes[{idx}].ship_weekdays", "message": "must be list"}]
            for wd in ln["ship_weekdays"]:
                if not _is_int(wd) or not (1 <= wd <= 7):
                    return [{"field": f"lanes[{idx}].ship_weekdays", "message": "weekday must be in 1..7"}]

    skus_raw = data.get("skus", [])
    if not isinstance(skus_raw, list):
        return [{"field": "skus", "message": "must be a list"}]
    skus = set()
    for idx, s in enumerate(skus_raw):
        if not isinstance(s, dict) or not isinstance(s.get("sku"), str) or not s["sku"]:
            return [{"field": f"skus[{idx}].sku", "message": "must be non-empty string"}]
        skus.add(s["sku"])

    for idx, r in enumerate(data.get("init_stock", [])):
        if not isinstance(r, dict):
            return [{"field": f"init_stock[{idx}]", "message": "must be object"}]
        if r.get("node") not in nodes:
            return [{"field": f"init_stock[{idx}].node", "message": "unknown node"}]
        if r.get("sku") not in skus:
            return [{"field": f"init_stock[{idx}].sku", "message": "unknown sku"}]
        if not _is_int(r.get("qty")) or r["qty"] < 0:
            return [{"field": f"init_stock[{idx}].qty", "message": "must be integer >= 0"}]

    for idx, r in enumerate(data.get("demand", [])):
        if not isinstance(r, dict):
            return [{"field": f"demand[{idx}]", "message": "must be object"}]
        st = r.get("store")
        if st not in nodes or nodes[st].get("type") != "store":
            return [{"field": f"demand[{idx}].store", "message": "unknown store"}]
        if r.get("sku") not in skus:
            return [{"field": f"demand[{idx}].sku", "message": "unknown sku"}]
        if not _is_int(r.get("day")) or not (1 <= r["day"] <= D):
            return [{"field": f"demand[{idx}].day", "message": f"day must be in 1..{D}"}]
        if not _is_int(r.get("qty")) or r["qty"] < 0:
            return [{"field": f"demand[{idx}].qty", "message": "must be integer >= 0"}]

    for idx, r in enumerate(data.get("weekly_plan", [])):
        if not isinstance(r, dict):
            return [{"field": f"weekly_plan[{idx}]", "message": "must be object"}]
        st = r.get("store")
        if st not in nodes or nodes[st].get("type") != "store":
            return [{"field": f"weekly_plan[{idx}].store", "message": "unknown store"}]
        if r.get("sku") not in skus:
            return [{"field": f"weekly_plan[{idx}].sku", "message": "unknown sku"}]
        if not _is_int(r.get("week")) or not (1 <= r["week"] <= 26):
            return [{"field": f"weekly_plan[{idx}].week", "message": "week must be in 1..26"}]
        if not _is_int(r.get("qty")) or r["qty"] < 0:
            return [{"field": f"weekly_plan[{idx}].qty", "message": "must be integer >= 0"}]

    for idx, r in enumerate(data.get("supply_cap", [])):
        if not isinstance(r, dict):
            return [{"field": f"supply_cap[{idx}]", "message": "must be object"}]
        frc = r.get("frc")
        if frc not in nodes or nodes[frc].get("type") != "frc":
            return [{"field": f"supply_cap[{idx}].frc", "message": "must be an frc node"}]
        if r.get("sku") not in skus:
            return [{"field": f"supply_cap[{idx}].sku", "message": "unknown sku"}]
        if not _is_int(r.get("week")) or not (1 <= r["week"] <= 26):
            return [{"field": f"supply_cap[{idx}].week", "message": "week must be in 1..26"}]
        if not _is_int(r.get("qty")) or r["qty"] < 0:
            return [{"field": f"supply_cap[{idx}].qty", "message": "must be integer >= 0"}]

    return None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code: int, payload: dict):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            with open(_UI_PATH, "rb") as fh:
                body = fh.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/healthz" or self.path == "/health":
            return self._send(200, {"status": "ok"})
        if self.path == "/metrics":
            with _METRICS_LOCK:
                snap = dict(_METRICS)
            return self._send(200, snap)
        return self._send(404, {"error": {"code": "NOT_FOUND"}})

    def do_POST(self):
        if self.path != "/v1/plan":
            return self._send(404, {"error": {"code": "NOT_FOUND"}})

        idem_key = self.headers.get("Idempotency-Key")
        if idem_key:
            with _IDEMPOTENCY_LOCK:
                if idem_key in _IDEMPOTENCY_CACHE:
                    _IDEMPOTENCY_CACHE.move_to_end(idem_key)
                    code, payload = _IDEMPOTENCY_CACHE[idem_key]
                    return self._send(code, payload)

        try:
            n = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:                              # noqa: BLE001
            with _METRICS_LOCK:
                _METRICS["requests_total"] += 1
                _METRICS["requests_400"] += 1
            return self._send(400, {"error": {"code": "VALIDATION_ERROR",
                                              "details": [{"field": "$", "message": "invalid JSON"}]}})

        errs = validate(data)
        if errs:
            with _METRICS_LOCK:
                _METRICS["requests_total"] += 1
                _METRICS["requests_400"] += 1
            return self._send(400, {"error": {"code": "VALIDATION_ERROR",
                                              "details": errs}})

        t0 = time.perf_counter()
        try:
            if len(data.get("skus", [])) >= 2:
                result = _get_pool().submit(plan, data).result()
            else:
                result = plan(data)
            status, payload = 200, result
        except TerminalTargetInfeasible as exc:
            status, payload = 422, {
                "error": {
                    "code": "TERMINAL_TARGET_INFEASIBLE",
                    "message": str(exc),
                }
            }
        except Exception as exc:                       # noqa: BLE001
            with _METRICS_LOCK:
                _METRICS["requests_total"] += 1
                _METRICS["requests_500"] += 1
            return self._send(500, {"error": {"code": "INTERNAL_ERROR", "message": str(exc)}})

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        with _METRICS_LOCK:
            _METRICS["requests_total"] += 1
            _METRICS["last_solve_ms"] = elapsed_ms
            if status == 200:
                _METRICS["requests_200"] += 1
            else:
                _METRICS["requests_422"] += 1

        if idem_key:
            with _IDEMPOTENCY_LOCK:
                _IDEMPOTENCY_CACHE[idem_key] = (status, payload)
                _IDEMPOTENCY_CACHE.move_to_end(idem_key)
                if len(_IDEMPOTENCY_CACHE) > _IDEMPOTENCY_MAX:
                    _IDEMPOTENCY_CACHE.popitem(last=False)

        return self._send(status, payload)

    def _method_not_allowed(self):
        return self._send(405, {"error": {"code": "METHOD_NOT_ALLOWED"}})

    def do_PUT(self):
        return self._method_not_allowed()

    def do_DELETE(self):
        return self._method_not_allowed()

    def do_PATCH(self):
        return self._method_not_allowed()


def main():
    # Pre-warm worker pool before accepting requests
    pool = _get_pool()
    list(pool.map(int, ["0"] * WORKERS))
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
