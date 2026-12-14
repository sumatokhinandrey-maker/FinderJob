#!/usr/bin/env python3
"""Проверка источников с того адреса, где живёт рассылка.

Нужна там, где источник смотрит не на наш код, а на наш адрес: Kwork,
finder.work, LinkedIn могут вести себя иначе на дата-центре GitHub Actions,
чем с домашней машины. Сетью здесь всё и ограничивается — ни хранилища,
ни отправки.

Запуск:
    python3 probe_sources.py                 проверка LinkedIn (legacy)
    python3 probe_sources.py --freelance     проверка всех фриланс-источников + finder.work 403
    python3 probe_sources.py --finder        детальная диагностика finder.work HTTP 403
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def print_runner_ip() -> None:
    print("=== откуда смотрим ===", flush=True)
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=15) as resp:
            print("адрес раннера:", resp.read().decode().strip(), flush=True)
    except Exception as exc:
        print("адрес узнать не вышло:", exc, flush=True)


def probe_finder_403() -> None:
    """Детальная диагностика HTTP 403 на api.finder.work с раннера."""
    print("\n=== диагностика finder.work ===", flush=True)
    probes = [
        ("API с браузерным UA + Origin/Referer", "https://api.finder.work/api/v1/vacancies/?search=designer&limit=5&offset=0", {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "Origin": "https://finder.work",
            "Referer": "https://finder.work/",
        }),
        ("API с sec-fetch заголовками", "https://api.finder.work/api/v1/vacancies/?search=designer&limit=5&offset=0", {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            "Origin": "https://finder.work",
            "Referer": "https://finder.work/vacancies",
            "Sec-Fetch-Site": "same-site",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }),
        ("API без Origin/Referer", "https://api.finder.work/api/v1/vacancies/?search=designer&limit=5&offset=0", {
            "User-Agent": UA,
            "Accept": "application/json",
        }),
        ("Главная finder.work (HTML)", "https://finder.work/", {
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        }),
        ("robots.txt api.finder.work", "https://api.finder.work/robots.txt", {
            "User-Agent": UA,
        }),
    ]
    for label, url, headers in probes:
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = resp.read(2000).decode("utf-8", "replace")
                srv = resp.headers.get("Server", "")
                cf = resp.headers.get("CF-Ray", "") or resp.headers.get("X-Cache", "")
                print(
                    f"  [OK {resp.status}] {label} | Server={srv!r} | extra={cf!r} | "
                    f"len={len(body)} | head={body[:120]!r}",
                    flush=True,
                )
        except urllib.error.HTTPError as exc:
            body = exc.read(1500).decode("utf-8", "replace")
            interesting_headers = {
                k: v for k, v in exc.headers.items()
                if k.lower() in (
                    "server", "cf-ray", "cf-mitigated", "x-cdn", "x-sucuri-id",
                    "x-ddos-protection", "content-type", "www-authenticate", "via",
                )
            }
            print(
                f"  [HTTP {exc.code}] {label} | headers={interesting_headers} | "
                f"body={body[:180]!r}",
                flush=True,
            )
        except Exception as exc:
            print(f"  [ERR] {label} | {type(exc).__name__}: {exc}", flush=True)
        time.sleep(0.5)


def probe_freelance_sources() -> int:
    """Проверить все новые фриланс-источники (и особенно Kwork) с классификацией статусов."""
    from finderjob import diag
    from sources import fl, hh, kwork, remotive, telegram, workspace

    since = (date.today() - timedelta(days=7)).isoformat()
    print(f"\n=== проверка фриланс-источников (since={since}) ===", flush=True)

    checks = [
        ("fl.ru", "fl", lambda: fl.collect(since, routes=fl.DEFAULT_ROUTES)),
        ("kwork", "kwork", lambda: kwork.collect(since, routes=kwork.DEFAULT_ROUTES)),
        ("workspace", "workspace", lambda: workspace.collect(
            (date.today() - timedelta(days=14)).isoformat(), routes=["all"]
        )),
        ("remotive", "remotive", lambda: remotive.collect(
            (date.today() - timedelta(days=14)).isoformat(), routes=["all"]
        )),
        ("telegram (фриланс-каналы)", "telegram", lambda: telegram.collect(
            since,
            routes=[
                "zakaz_design", "freelancechoice", "textodromo",
                "vdhl_good", "product_jobs", "designoffers", "design_vacancy",
            ],
        )),
        ("hh (employment=project)", "hh", lambda: hh.collect(
            since,
            routes=[],
            freelance_routes=["продуктовый дизайнер", "веб-дизайнер", "python разработчик"],
            fulltime=False,
        )),
    ]

    summary = []
    for name, key, fn in checks:
        found, sd = diag.run_source(key, fn)
        fl_count = sum(1 for v in found if (v.employment or "fulltime") in ("freelance", "both"))
        print(
            diag.format_source_line(name, sd, note=f"проектных: {fl_count}"),
            flush=True,
        )
        for v in found[:3]:
            print(
                f"     {v.posted_at} | {v.employment}/{v.employment_kind} | "
                f"budget={v.budget_min}-{v.budget_max} {v.budget_currency} ({v.budget_kind}) | "
                f"{v.title[:52]}",
                flush=True,
            )
        summary.append(sd.to_dict())

    print("\n=== сводка JSON ===", flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return 0


def linkedin(attempt: int) -> str:
    params = urllib.parse.urlencode({
        "keywords": "product designer",
        "location": "Worldwide",
        "f_TPR": "r604800",
        "start": "0",
    })
    url = ("https://www.linkedin.com/jobs-guest/jobs/api/"
           "seeMoreJobPostings/search?" + params)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=25) as resp:
        html = resp.read().decode("utf-8", "replace")
    cards = len(re.findall(r"base-search-card__title", html))
    return f"HTTP {resp.status}, карточек {cards} (попытка {attempt})"


def probe_linkedin() -> int:
    print("\n=== LinkedIn: настоящий сбор нашим источником ===", flush=True)
    try:
        from sources import linkedin as source

        started = time.time()
        found = source.collect(
            (date.today() - timedelta(days=7)).isoformat(),
            routes=["product designer", "web designer", "product analyst"],
        )
        print(f"   собрано {len(found)} за {time.time() - started:.0f} с", flush=True)
        for vacancy in found[:5]:
            print(f"     {vacancy.posted_at} | {vacancy.title[:38]} | {vacancy.company[:20]}",
                  flush=True)
    except Exception as exc:
        print(f"   источник упал: {type(exc).__name__}: {exc}", flush=True)

    print("\n=== LinkedIn: голый запрос ===", flush=True)
    for attempt in range(1, 4):
        try:
            print("  ", linkedin(attempt), flush=True)
            return 0
        except urllib.error.HTTPError as exc:
            print(f"   HTTP {exc.code} — {exc.reason} (попытка {attempt})", flush=True)
            if exc.code not in (429, 999):
                return 1
        except Exception as exc:
            print(f"   {type(exc).__name__}: {exc} (попытка {attempt})", flush=True)
        if attempt < 3:
            pause = 20 * attempt
            print(f"   жду {pause} с", flush=True)
            time.sleep(pause)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Диагностика источников с раннера")
    parser.add_argument("--freelance", action="store_true",
                        help="проверить фриланс-источники и finder.work")
    parser.add_argument("--finder", action="store_true",
                        help="проверить только finder.work HTTP 403")
    args = parser.parse_args()

    print_runner_ip()
    if args.finder:
        probe_finder_403()
        return 0
    if args.freelance:
        rc = probe_freelance_sources()
        probe_finder_403()
        return rc
    return probe_linkedin()


if __name__ == "__main__":
    sys.exit(main())
