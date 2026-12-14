"""Сбор вакансий с hh.ru через публичную RSS-ленту поиска.

Почему именно RSS. Анонимный доступ к api.hh.ru закрыт (403 при любых
заголовках), а приложение регистрируют только под сценарии работодателя —
поддержка API для соискателей прекращена 15 декабря 2025. RSS же отдаётся
без токена и без логина.

Оговорка, которую надо помнить: пункт 8.8 пользовательского соглашения hh
запрещает читать информацию с сайта программными средствами, и исключения
для RSS там нет. Решение подключать принято Андреем осознанно 27.08.2026.
Поэтому ходим предельно скромно: несколько запросов в сутки с паузами.

Формат работы в ленте не указан вовсе — как и у SuperJob, из-за чего тот
источник мы отвергли. Здесь обходим иначе: не вытаскиваем формат из данных,
а спрашиваем у hh отдельно удалёнку и отдельно гибрид. Тогда формат известен
точно, потому что мы сами его задали.
"""

from __future__ import annotations

import html as html_mod
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

import core
from core import Vacancy, replace
from finderjob import budget as budget_mod
from finderjob import diag

RSS = "https://hh.ru/search/vacancy/rss"
USER_AGENT = "JobResearchBot/0.1 (personal job digest; +https://github.com/)"

# hh отвечает 451 на частые запросы и отпускает через несколько секунд.
DELAY_SEC = 5
RETRIES = 2
AREA_RUSSIA = 113

# Площадки hh по странам. Русскоязычные вакансии живут не только в России:
# после релокации их много в Казахстане, Грузии и Армении, и лента отдаёт
# их так же. Проверено 15.10.2026 — по 20 записей на страну, с настоящими
# русскими заголовками. Список переопределяется в config.json → hh_areas.
AREAS = {
    113: "Россия",
    40: "Казахстан",
    28: "Грузия",
    97: "Армения",
}

# Что и в каком формате спрашиваем. Лента отдаёт 20 самых свежих на запрос
# и не листается, поэтому запросов немного и каждый узкий.
# Каждый запрос — свои 20 свежих, поэтому лишний запрос это лишние вакансии,
# а не лишние страницы одной выдачи. Пересечения снимает склейка дублей.
DEFAULT_ROUTES = [
    "продуктовый дизайнер",
    "ux/ui дизайнер",
    "веб-дизайнер",
    "дизайнер интерфейсов",
    "product designer",
    "ui дизайнер",
]
FORMATS = {"REMOTE": "remote", "HYBRID": "hybrid"}

_ITEM_RE = re.compile(r"<item>(.*?)</item>", re.S)
_TAG_RE = re.compile(r"<[^>]+>")

_COMPANY_RE = re.compile(r"Вакансия компании:\s*([^|]+)")
_CITY_RE = re.compile(r"Регион:\s*([^|]+)")
_SALARY_RE = re.compile(r"дохода:\s*([^|]+)")

GRADES = [
    (re.compile(r"\b(стажёр|стажер|intern)\b", re.I), "intern"),
    (re.compile(r"\b(junior|джуниор|младший)\b", re.I), "junior"),
    (re.compile(r"\b(middle|мидл)\b", re.I), "middle"),
    (re.compile(r"\b(senior|сеньор|старший)\b", re.I), "senior"),
    (re.compile(r"\b(lead|тимлид|руководитель|ведущий)\b", re.I), "lead"),
]


def _fetch(url: str, timeout: int = 25) -> str:
    last: Exception | None = None
    for attempt in range(RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            last = exc
            # 451 — «слишком часто», отпускает через несколько секунд.
            if exc.code != 451 or attempt == RETRIES:
                raise
            time.sleep(DELAY_SEC * (attempt + 2))
        except Exception as exc:
            last = exc
            if attempt == RETRIES:
                raise
            time.sleep(DELAY_SEC)
    raise last if last else RuntimeError(f"не удалось получить {url}")


def _tag(item: str, name: str) -> str:
    match = re.search(rf"<{name}>(.*?)</{name}>", item, re.S)
    return html_mod.unescape(match.group(1)).strip() if match else ""


def _salary(text: str) -> int | None:
    """«от 150 000 до 200 000 ₽» → 150000. «не указан» → None."""
    if not text or "не указан" in text:
        return None
    numbers = re.findall(r"\d[\d\s ]*", text)
    if not numbers:
        return None
    try:
        return int(numbers[0].replace(" ", "").replace(" ", ""))
    except ValueError:
        return None


def _grade(title: str) -> str | None:
    found = [name for pattern, name in GRADES if pattern.search(title)]
    return ",".join(found) or None


def parse_item(item: str, work_format: str, employment: str = "fulltime") -> Vacancy | None:
    link = _tag(item, "link")
    if not link:
        return None
    description = html_mod.unescape(_TAG_RE.sub(" | ", _tag(item, "description")))
    title = _tag(item, "title")

    def field(pattern):
        match = pattern.search(description)
        return match.group(1).strip() if match else None

    raw_pub = _tag(item, "pubDate").strip()
    published = raw_pub[:10]
    try:
        datetime.strptime(published, "%Y-%m-%d")
    except ValueError:
        published = ""
    published_ts = raw_pub if len(raw_pub) >= 19 and published else None

    raw_salary = field(_SALARY_RE) or ""
    sal_num = _salary(raw_salary)
    parsed_b = (
        budget_mod.parse_budget(f"Оплата: {raw_salary}", default_kind="monthly")
        if raw_salary
        else budget_mod.Budget()
    )
    if employment == "freelance":
        emp, emp_kind = "freelance", "project"
        # Уточняем, если в тексте явно почасовая или парт-тайм
        _, detected_kind = core.classify_employment(title, description, source="hh")
        if detected_kind in ("hourly", "part_time", "contract", "one_off", "retainer"):
            emp_kind = detected_kind
    else:
        emp, emp_kind = core.classify_employment(title, description, source="hh")

    return Vacancy(
        id=f"hh:{link.rsplit('/', 1)[-1]}",
        source="hh",
        title=title,
        company=field(_COMPANY_RE) or "",
        grade=_grade(title),
        salary=sal_num,
        work_format=work_format,
        city=field(_CITY_RE),
        country=None,
        url=link,
        posted_at=published,
        experience_months=None,
        description=description,
        skills="",
        employment=emp,
        employment_kind=emp_kind,
        budget_min=parsed_b.min_amount,
        budget_max=parsed_b.max_amount,
        budget_currency=parsed_b.currency,
        budget_kind=parsed_b.kind,
        published_ts=published_ts,
    )


def collect(since: str, limit: int | None = None,
            routes: list[str] | None = None,
            areas: list[int] | None = None,
            freelance_routes: list[str] | None = None,
            fulltime: bool = True) -> list[Vacancy]:
    """Лента отдаёт 20 свежих на запрос и не листается, поэтому since здесь
    не работает — новизну определяет память о показанном.

    areas — страны: каждая отдаёт свои 20 свежих, то есть лишняя страна это
    лишние вакансии, а не лишние страницы одной выдачи.
    """
    by_id: dict[str, Vacancy] = {}
    order: list[str] = []
    queries = routes or DEFAULT_ROUTES
    places = areas or [AREA_RUSSIA]
    requests = []
    if fulltime:
        requests.extend(
            (q, {"work_format": code}, fmt, area, "fulltime")
            for area in places
            for q in queries
            for code, fmt in FORMATS.items()
        )
    for q in list(dict.fromkeys(freelance_routes or [])):
        requests.append((q, {"employment": "project"}, "remote", AREA_RUSSIA, "freelance"))

    raw_items = 0
    ok_requests = 0
    error_kinds: list[str] = []
    sub_errors: list[str] = []

    for index, (query, extra_param, work_format, area, employment) in enumerate(requests):
        params = urllib.parse.urlencode(
            {"text": query, "area": area, **extra_param}
        )
        try:
            body = _fetch(f"{RSS}?{params}")
        except Exception as exc:
            place = AREAS.get(area, area)
            kind, detail = diag.classify_exception(exc)
            error_kinds.append(kind)
            sub_errors.append(f"{query} ({employment}): {kind} ({detail})")
            print(f"  ! hh не отдал «{query}» ({work_format}, {place}) [{kind}]: {detail}")
            continue

        if "<rss" not in body[:600].lower() and "<item>" not in body[:4000].lower():
            block = diag.detect_html_block(body)
            if block:
                error_kinds.append(diag.STATUS_BLOCKED)
                sub_errors.append(f"{query}: blocked ({block})")
                print(f"  ! hh «{query}» заблокирован: {block}")
                continue
            error_kinds.append(diag.STATUS_PARSE_ERROR)
            sub_errors.append(f"{query}: parse_error (не RSS-ответ)")
            print(f"  ! hh «{query}» вернул не RSS")
            continue

        ok_requests += 1
        items = _ITEM_RE.findall(body)
        raw_items += len(items)
        for item in items:
            vacancy = parse_item(item, work_format, employment=employment)
            if not vacancy:
                continue
            if not fulltime and since and vacancy.posted_at and vacancy.posted_at < since:
                continue
            prev = by_id.get(vacancy.id)
            if prev is None:
                by_id[vacancy.id] = vacancy
                order.append(vacancy.id)
            elif prev.employment != vacancy.employment and prev.employment != "both":
                # Одна вакансия на hh.ru пришла и по work_format=REMOTE/HYBRID,
                # и по employment=project — сохраняем оба режима, не теряя её для фриланса.
                fl_kind = (
                    vacancy.employment_kind
                    if vacancy.employment == "freelance"
                    else prev.employment_kind
                ) or "project"
                by_id[vacancy.id] = replace(prev, employment="both", employment_kind=fl_kind)

        if index < len(requests) - 1:
            time.sleep(DELAY_SEC)

    vacancies = [by_id[vid] for vid in order]
    result = vacancies[:limit] if limit else vacancies
    diag.summarize_batches(
        "hh",
        items=len(result),
        raw_items=raw_items,
        ok_requests=ok_requests,
        total_requests=len(requests),
        error_kinds=error_kinds,
        sub_errors=sub_errors,
    )
    return result
