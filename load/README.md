# Отчёт по нагрузке

Положите сюда результаты прогонов: `profile-a.json` с p50/p95/p99 и rps.

Как мерить (изнутри docker-сети, не с хоста):

```bash
docker compose --profile load run --rm load
```

Свои параметры:

```bash
docker compose --profile load run --rm load \
  python tests/load.py --base-url http://calc:8080 --profile b --concurrency 8 --duration 20
```
