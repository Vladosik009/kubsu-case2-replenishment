#!/usr/bin/env python3
"""Нагрузочный тест кейса 2: p50/p95/p99 и rps.

    python tests/load.py --base-url http://calc:8080 --profile a --concurrency 8 --duration 20

Профили и генератор — в data/generate.py. Мерить изнутри docker-сети:
на Windows проброс порта добавляет 40–50 мс.
"""

import argparse
import json
import os
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "data"))
from generate import build   # noqa: E402


def one_request(url, body, timeout, out):
    t0 = time.perf_counter()
    req = urllib.request.Request(url + "/v1/plan", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
            code = resp.status
    except urllib.error.HTTPError as exc:
        exc.read()
        code = exc.code
    except Exception:                                  # noqa: BLE001
        code = 0
    out.append(((time.perf_counter() - t0) * 1000.0, code))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--profile", choices=["a", "b", "c"], default="a")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--duration", type=float, default=20.0)
    ap.add_argument("--seed", type=int)
    ap.add_argument("--timeout", type=float, default=30.0)
    a = ap.parse_args()

    data = build(a.profile, a.seed)
    body = json.dumps(data).encode("utf-8")
    print(f"профиль {a.profile}: {len(data['nodes'])} узлов, {len(data['skus'])} SKU, "
          f"{len(body)} байт тела, потоков {a.concurrency}, {a.duration:.0f} с")

    results = []
    lock = threading.Lock()
    stop = time.time() + a.duration

    def worker():
        local = []
        while time.time() < stop:
            one_request(a.base_url, body, a.timeout, local)
        with lock:
            results.extend(local)

    threads = [threading.Thread(target=worker) for _ in range(a.concurrency)]
    t0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.time() - t0

    lat = sorted(x for x, _ in results)
    ok = sum(1 for _, c in results if 200 <= c < 300)
    if not lat:
        print("ни одного ответа")
        return 1

    def pct(p):
        if not lat:
            return 0.0
        i = min(len(lat) - 1, max(0, int(round(p / 100.0 * len(lat))) - 1))
        return lat[i]

    print(f"запросов: {len(results)}, успешных: {ok}, ошибок: {len(results) - ok}")
    print(f"rps: {len(results) / elapsed:.1f}")
    print(f"p50: {pct(50):.1f} мс, p95: {pct(95):.1f} мс, p99: {pct(99):.1f} мс, "
          f"max: {lat[-1]:.1f} мс")
    return 0


if __name__ == "__main__":
    sys.exit(main())
