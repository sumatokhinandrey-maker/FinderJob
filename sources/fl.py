"""Сбор фриланс-заказов с FL.ru через официальные категорийные RSS-ленты.

`https://www.fl.ru/rss/all.xml?category=<id>` отдаёт до 60 свежих проектов
в каждой рубрике без авторизации и антибота. `robots.txt` `/rss/` не закрывает.

В ленте сразу есть:
- заголовок с бюджетом вида «… (Бюджет: 10 000 ₽)»;
- прямая ссылка на проект (`https://www.fl.ru/projects/<id>/...`);
- точная категория (`Сайты / Тильда`, `Дизайн / Презентации` и т.д.);
- дата публикации в `pubDate` и описание задачи.
"""

from __future__ import annotations

import html as html_mod
import re
import time
import urllib.error
import urllib.request
from datetime import timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

import core
from core import Vacancy
from finderjob import budget as budget_mod
from finderjob import diag, freelance_roles

BASE = "https://www.fl.ru/rss/all.xml"
USER_AGENT = "JobResearchBot/0.1 (personal job digest; +https://github.com/)"
DELAY_SEC = 0.5
DEFAULT_ROUTES = ["2", "3", "5", "6", "8", "12", "13"]

_ID_RE = re.compile(r"/projects/(\d+)/")
_TAG_RE = re.compile(r"<[^>]+>")


def _fetch(url: str, timeout: int = 20, tries: int = 2) -> str:
    last: Exception | None = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as exc:
            last = exc
            if attempt < tries - 1:
                time.sleep(1.5)
    raise last if last else RuntimeError(f"не удалось получить {url}")


def _clean(text: str | None) -> str:
    if not text:
        return ""
    plain = html_mod.unescape(_TAG_RE.sub(" ", text))
    return " ".join(plain.split())


def _pub_date_and_ts(raw: str | None) -> tuple[str, str | None]:
    if not raw:
        return "", None
    try:
        dt = parsedate_to_datetime(raw.strip())
    except (TypeError, ValueError):
        return "", None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    utc = dt.astimezone(timezone.utc)
    return utc.date().isoformat(), utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_item(item: ET.Element) -> Vacancy | None:
    link = (item.findtext("link") or "").strip()
    raw_title = _clean(item.findtext("title"))
    if not link or not raw_title:
        return None

    title, b = budget_mod.parse_fl_title_budget(raw_title)
    if not title:
        return None

    desc = _clean(item.findtext("description"))
    category = _clean(item.findtext("category"))
    if freelance_roles.is_noise(title, desc, category):
        return None

    # Если в заголовке бюджета не было, пробуем найти его в описании.
    if b.kind == "unknown":
        b = budget_mod.parse_budget(desc, default_kind="fixed")

    m_id = _ID_RE.search(link)
    proj_id = m_id.group(1) if m_id else link.rsplit("/", 1)[-1]
    emp, kind = core.classify_employment(title, desc, source="fl")
    posted, published_ts = _pub_date_and_ts(item.findtext("pubDate"))

    return Vacancy(
        id=f"fl:{proj_id}",
        source="fl",
        title=title,
        company="FL.ru",
        grade=None,
        salary=None,
        work_format="remote",
        city=None,
        country="RU",
        url=link,
        posted_at=posted,
        experience_months=None,
        description=desc[:2000],
        skills="",
        employment=emp,
        employment_kind=kind,
        budget_min=b.min_amount,
        budget_max=b.max_amount,
        budget_currency=b.currency,
        budget_kind=b.kind,
        category=category,
        published_ts=published_ts,
    )


def collect(
    since: str,
    limit: int | None = None,
    routes: list[str] | None = None,
) -> list[Vacancy]:
    categories = list(dict.fromkeys(str(r) for r in (routes or DEFAULT_ROUTES)))
    seen: set[str] = set()
    out: list[Vacancy] = []
    raw_items = 0
    ok_requests = 0
    error_kinds: list[str] = []
    sub_errors: list[str] = []

    for idx, cat_id in enumerate(categories):
        url = f"{BASE}?category={cat_id}" if cat_id != "all" else BASE
        try:
            xml = _fetch(url)
        except Exception as exc:
            kind, detail = diag.classify_exception(exc)
            error_kinds.append(kind)
            sub_errors.append(f"cat={cat_id}: {kind} ({detail})")
            print(f"  ! fl.ru category={cat_id} не отдала ленту [{kind}]: {detail}")
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 403 and ok_requests == 0:
                # Устойчивый IP-блок DDoS-Guard — не тратим ~15с на остальные категории.
                break
            continue

        block = diag.detect_html_block(xml)
        if block and "<rss" not in xml[:500].lower() and "<item" not in xml[:4000].lower():
            error_kinds.append(diag.STATUS_BLOCKED)
            sub_errors.append(f"cat={cat_id}: blocked ({block})")
            print(f"  ! fl.ru category={cat_id} заблокирована: {block}")
            continue

        try:
            root = ET.fromstring(xml)
        except ET.ParseError as exc:
            error_kinds.append(diag.STATUS_PARSE_ERROR)
            sub_errors.append(f"cat={cat_id}: parse_error ({exc})")
            print(f"  ! fl.ru category={cat_id} ошибка XML: {exc}")
            continue

        ok_requests += 1
        items = root.findall(".//item")
        raw_items += len(items)
        for item in items:
            v = parse_item(item)
            if not v or v.id in seen:
                continue
            if v.posted_at and v.posted_at < since:
                continue
            seen.add(v.id)
            out.append(v)

        if idx < len(categories) - 1:
            time.sleep(DELAY_SEC)

    out.sort(key=lambda v: v.posted_at, reverse=True)
    result = out[:limit] if limit else out
    diag.summarize_batches(
        "fl",
        items=len(result),
        raw_items=raw_items,
        ok_requests=ok_requests,
        total_requests=len(categories),
        error_kinds=error_kinds,
        sub_errors=sub_errors,
    )
    return result
