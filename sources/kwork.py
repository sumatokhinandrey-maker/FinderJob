"""Сбор активных проектов заказчиков с биржи Kwork (`kwork.ru/projects`).

Читаем только первую страницу выбранных категорий (`?c=<id>`, без `?page=`,
что не нарушает `kwork.ru/robots.txt`). В HTML страницы сразу встроен JSON
`window.stateData.wantsListData.pagination.data` со списком активных заказов
заказчиков (`isWantActive: true`) — это именно проекты, а не кворки исполнителей.

Преимущества:
- почти 100% заказов с точным рублёвым бюджетом (`priceLimit..possiblePriceLimit`);
- прямая ссылка `https://kwork.ru/projects/<id>`;
- контроль актуальности (`isWantActive` и дата истечения `date_expire`).
"""

from __future__ import annotations

import html as html_mod
import json
import re
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import core
from core import Vacancy
from finderjob import diag, freelance_roles

MOSCOW = ZoneInfo("Europe/Moscow")

BASE = "https://kwork.ru/projects"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
DELAY_SEC = 0.7

# Главные категории Kwork:
# 15=Дизайн, 11=Разработка и IT, 5=Тексты, 17=SEO и трафик,
# 45=Соцсети и маркетинг, 7=Аудио/видео, 83=Бизнес и жизнь
CATEGORY_NAMES = {
    "15": "Дизайн",
    "11": "Разработка и IT",
    "5": "Тексты и переводы",
    "17": "SEO и трафик",
    "45": "Соцсети и маркетинг",
    "7": "Аудио, видео, съемка",
    "83": "Бизнес и жизнь",
}
DEFAULT_ROUTES = ["15", "11", "5", "17", "45", "7", "83"]

_MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4,
    "мая": 5, "июня": 6, "июля": 7, "августа": 8,
    "сентября": 9, "октября": 10, "ноября": 11, "декабря": 12,
}
_RU_DATE_RE = re.compile(r"(\d{1,2})\s+([а-яё]+)", re.I)
_KWORK_TAG_RE = re.compile(r"\[:\d+\]")


def _fetch(url: str, timeout: int = 20, tries: int = 2) -> str:
    last: Exception | None = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read(1_500_000).decode("utf-8", "replace")
        except Exception as exc:
            last = exc
            if attempt < tries - 1:
                time.sleep(1.5)
    raise last if last else RuntimeError(f"не удалось получить {url}")


def _extract_state(html: str) -> dict:
    idx = html.find("window.stateData")
    if idx == -1:
        return {}
    start = html.find("{", idx)
    if start == -1:
        return {}
    try:
        data, _ = json.JSONDecoder().raw_decode(html, start)
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _parse_ru_date(raw: str | None) -> str:
    if not raw:
        return ""
    if re.match(r"^\d{4}-\d{2}-\d{2}", raw):
        return raw[:10]
    m = _RU_DATE_RE.search(raw)
    if not m:
        return ""
    day = int(m.group(1))
    month = _MONTHS.get(m.group(2).lower())
    if not month:
        return ""
    today = date.today()
    year = today.year
    try:
        candidate = date(year, month, day)
    except ValueError:
        return ""
    if (candidate - today).days > 45:
        candidate = date(year - 1, month, day)
    return candidate.isoformat()


def _parse_iso_datetime(raw: str | None) -> tuple[str, str | None]:
    """Вернуть (YYYY-MM-DD, ISO UTC timestamp или None) для строк Kwork."""
    if not raw:
        return "", None
    s = raw.strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:[T\s](\d{2}:\d{2}:\d{2}))?", s)
    if m:
        day = m.group(1)
        if m.group(2):
            try:
                dt = datetime.fromisoformat(f"{day}T{m.group(2)}").replace(tzinfo=MOSCOW)
                return day, dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                pass
        return day, None
    return _parse_ru_date(s), None


def _parse_expire(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?:[T\s](\d{2}:\d{2}:\d{2}))?", s)
    if m:
        return f"{m.group(1)}T{m.group(2)}" if m.group(2) else m.group(1)
    return _parse_ru_date(s) or None
def _to_int(value: object) -> int | None:
    if value in (None, "", 0, "0", "0.00"):
        return None
    try:
        n = int(round(float(value)))
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def parse_want(want: dict, cat_label: str = "") -> Vacancy | None:
    if not want.get("isWantActive", True) or want.get("isWantArchive"):
        return None
    want_id = want.get("id")
    title = html_mod.unescape(str(want.get("name") or "")).strip()
    if not want_id or not title:
        return None

    desc_raw = html_mod.unescape(str(want.get("description") or ""))
    desc = " ".join(_KWORK_TAG_RE.sub(" ", desc_raw).split())
    if freelance_roles.is_noise(title, desc, cat_label):
        return None

    low = _to_int(want.get("priceLimit"))
    high = _to_int(want.get("possiblePriceLimit"))
    if low and high and low > high:
        low, high = high, low
    if low is None and high is not None:
        low = high
    elif high is None and low is not None:
        high = low

    dates = want.get("wantDates") or {}
    posted, published_ts = _parse_iso_datetime(str(want.get("date_active") or ""))
    if not posted:
        posted, published_ts = _parse_iso_datetime(str(dates.get("dateActive") or ""))
    if not posted:
        posted, published_ts = date.today().isoformat(), None
    expires = (
        _parse_expire(str(want.get("date_expire") or ""))
        or _parse_expire(str(dates.get("dateExpire") or ""))
        or None
    )

    emp, kind = core.classify_employment(title, desc, source="kwork")
    budget_kind = "fixed" if (low or high) else "unknown"

    return Vacancy(
        id=f"kwork:{want_id}",
        source="kwork",
        title=title,
        company="Kwork",
        grade=None,
        salary=None,
        work_format="remote",
        city=None,
        country="RU",
        url=f"https://kwork.ru/projects/{want_id}",
        posted_at=posted,
        experience_months=None,
        description=desc[:2000],
        skills="",
        employment=emp,
        employment_kind=kind,
        budget_min=low,
        budget_max=high,
        budget_currency="RUB",
        budget_kind=budget_kind,
        category=cat_label,
        expires_at=expires,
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
        url = f"{BASE}?c={cat_id}" if cat_id != "all" else BASE
        try:
            html = _fetch(url)
        except Exception as exc:
            kind, detail = diag.classify_exception(exc)
            error_kinds.append(kind)
            sub_errors.append(f"c={cat_id}: {kind} ({detail})")
            print(f"  ! kwork c={cat_id} не открылся [{kind}]: {detail}")
            continue

        state = _extract_state(html)
        if not state or "wantsListData" not in state:
            block = diag.detect_html_block(html)
            if block:
                error_kinds.append(diag.STATUS_BLOCKED)
                sub_errors.append(f"c={cat_id}: blocked ({block})")
                print(f"  ! kwork c={cat_id} заблокирован: {block}")
            else:
                error_kinds.append(diag.STATUS_PARSE_ERROR)
                sub_errors.append(f"c={cat_id}: parse_error (нет window.stateData.wantsListData)")
                print(f"  ! kwork c={cat_id} ошибка парсинга: нет window.stateData.wantsListData")
            continue

        ok_requests += 1
        wants = (
            (state.get("wantsListData") or {}).get("pagination") or {}
        ).get("data") or []
        raw_items += len(wants)
        cat_label = CATEGORY_NAMES.get(cat_id, "")

        for want in wants:
            v = parse_want(want, cat_label=cat_label)
            if not v or v.id in seen:
                continue
            if v.posted_at and v.posted_at < since:
                continue
            if not core.is_active(v):
                continue
            seen.add(v.id)
            out.append(v)

        if idx < len(categories) - 1:
            time.sleep(DELAY_SEC)

    out.sort(key=lambda v: v.posted_at, reverse=True)
    result = out[:limit] if limit else out
    diag.summarize_batches(
        "kwork",
        items=len(result),
        raw_items=raw_items,
        ok_requests=ok_requests,
        total_requests=len(categories),
        error_kinds=error_kinds,
        sub_errors=sub_errors,
    )
    return result
