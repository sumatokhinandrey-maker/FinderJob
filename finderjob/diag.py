"""Структурированная диагностика источников и запусков FinderJob.

Различает исходы обращения к источнику:
- ok          — успешный ответ с объявлениями;
- empty       — успешный ответ без ошибок, но объявлений нет;
- http_error  — сетевая ошибка, таймаут или HTTP-ошибка (не блокировка);
- blocked     — HTTP 403/429/451/999 или страница антибота/капчи;
- parse_error — неожиданный формат XML/JSON/HTML при успешном HTTP-ответе.

Только стандартная библиотека Python.
"""

from __future__ import annotations

import json
import re
import statistics
import time
import urllib.error
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo("Europe/Moscow")

STATUS_OK = "ok"
STATUS_EMPTY = "empty"
STATUS_HTTP_ERROR = "http_error"
STATUS_BLOCKED = "blocked"
STATUS_PARSE_ERROR = "parse_error"

_BLOCKED_HTTP_CODES = {403, 429, 451, 999}
_ERROR_SEVERITY = {
    STATUS_BLOCKED: 3,
    STATUS_PARSE_ERROR: 2,
    STATUS_HTTP_ERROR: 1,
}

# Признаки антибот-заглушки / WAF в HTML при HTTP 200 или 403.
_BLOCK_HTML_RE = re.compile(
    r"(cf-browser-verification|cdn-cgi/challenge-platform|just a moment|"
    r"ddos-guard|qrator|smartcaptcha|g-recaptcha|hcaptcha|captcha|"
    r"access denied|request blocked|cloudflare|enable javascript and cookies)",
    re.I,
)


@dataclass
class SourceDiag:
    source: str
    status: str = STATUS_EMPTY
    items: int = 0
    raw_items: int = 0
    requests_ok: int = 0
    requests_total: int = 0
    duration_sec: float = 0.0
    detail: str = ""
    sub_errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# Последние отчёты источников в рамках текущего процесса.
_LAST_REPORTS: dict[str, SourceDiag] = {}


def reset_source(key: str) -> None:
    _LAST_REPORTS.pop(key, None)


def record_source(
    key: str,
    *,
    status: str,
    items: int = 0,
    raw_items: int = 0,
    requests_ok: int = 0,
    requests_total: int = 0,
    detail: str = "",
    sub_errors: list[str] | None = None,
) -> SourceDiag:
    diag = SourceDiag(
        source=key,
        status=status,
        items=items,
        raw_items=raw_items,
        requests_ok=requests_ok,
        requests_total=requests_total,
        detail=detail,
        sub_errors=list(sub_errors or []),
    )
    _LAST_REPORTS[key] = diag
    return diag


def get_source(key: str) -> SourceDiag | None:
    return _LAST_REPORTS.get(key)


def classify_exception(exc: Exception) -> tuple[str, str]:
    """Определить категорию ошибки (blocked / http_error / parse_error) и краткое описание."""
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        reason = getattr(exc, "reason", "") or ""
        msg = f"HTTP {code}" + (f" {reason}" if reason else "")
        if code in _BLOCKED_HTTP_CODES:
            return STATUS_BLOCKED, msg
        return STATUS_HTTP_ERROR, msg
    if isinstance(exc, (ET.ParseError, json.JSONDecodeError)):
        return STATUS_PARSE_ERROR, f"{type(exc).__name__}: {exc}"
    if isinstance(exc, (urllib.error.URLError, TimeoutError, OSError)):
        return STATUS_HTTP_ERROR, f"{type(exc).__name__}: {exc}"
    return STATUS_PARSE_ERROR, f"{type(exc).__name__}: {exc}"


def detect_html_block(html: str) -> str | None:
    """Найти признаки антибот-страницы/капчи в HTML. None — страница похожа на обычную."""
    if not html:
        return None
    head = html[:20_000]
    m = _BLOCK_HTML_RE.search(head)
    if m:
        return f"anti-bot/WAF ({m.group(1)})"
    return None


def summarize_batches(
    key: str,
    *,
    items: int,
    raw_items: int,
    ok_requests: int,
    total_requests: int,
    error_kinds: list[str],
    sub_errors: list[str],
) -> SourceDiag:
    """Собрать итоговый статус источника по результатам обхода нескольких маршрутов."""
    if items > 0:
        detail = (
            f"{ok_requests}/{total_requests} маршрутов ок"
            if sub_errors
            else ""
        )
        return record_source(
            key,
            status=STATUS_OK,
            items=items,
            raw_items=raw_items,
            requests_ok=ok_requests,
            requests_total=total_requests,
            detail=detail,
            sub_errors=sub_errors,
        )

    if error_kinds:
        worst = max(error_kinds, key=lambda k: _ERROR_SEVERITY.get(k, 0))
        detail = f"{len(sub_errors)}/{total_requests} с ошибкой; " + "; ".join(sub_errors[:3])
        return record_source(
            key,
            status=worst,
            items=0,
            raw_items=raw_items,
            requests_ok=ok_requests,
            requests_total=total_requests,
            detail=detail,
            sub_errors=sub_errors,
        )

    detail = f"0 свежих из {raw_items} сырых" if raw_items else "0 записей в ответе"
    return record_source(
        key,
        status=STATUS_EMPTY,
        items=0,
        raw_items=raw_items,
        requests_ok=ok_requests,
        requests_total=total_requests,
        detail=detail,
        sub_errors=[],
    )


def run_source(key: str, fn) -> tuple[list, SourceDiag]:
    """Выполнить сбор источника, замерить время и вернуть (items, SourceDiag)."""
    reset_source(key)
    started = time.monotonic()
    try:
        found = fn()
    except Exception as exc:
        elapsed = round(time.monotonic() - started, 2)
        status, detail = classify_exception(exc)
        diag = SourceDiag(
            source=key,
            status=status,
            items=0,
            duration_sec=elapsed,
            detail=detail,
            sub_errors=[detail],
        )
        _LAST_REPORTS[key] = diag
        return [], diag

    elapsed = round(time.monotonic() - started, 2)
    reported = get_source(key)
    if reported is not None:
        reported.duration_sec = elapsed
        reported.items = len(found)
        if len(found) > 0 and reported.status != STATUS_OK:
            reported.status = STATUS_OK
        return found, reported

    status = STATUS_OK if found else STATUS_EMPTY
    diag = SourceDiag(
        source=key,
        status=status,
        items=len(found),
        raw_items=len(found),
        requests_ok=1,
        requests_total=1,
        duration_sec=elapsed,
        detail="" if found else "0 записей",
    )
    _LAST_REPORTS[key] = diag
    return found, diag


def format_source_line(name: str, d: SourceDiag, note: str = "") -> str:
    suffix = f" ({note})" if note else ""
    base = f"  [{d.status}] {name}: {d.items} за {d.duration_sec:.1f}с{suffix}"
    if d.detail:
        base += f" — {d.detail}"
    elif d.sub_errors:
        base += f" — частичные ошибки ({len(d.sub_errors)}): {'; '.join(d.sub_errors[:2])}"
    return base


def _parse_iso_ts(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def delivery_age_stats(
    vacancies: list,
    now_utc: datetime | None = None,
) -> dict:
    """Возраст доставленных объявлений на момент отправки (в часах и днях)."""
    now = now_utc or datetime.now(timezone.utc)
    today_msk = now.astimezone(MOSCOW).date()
    hours: list[float] = []
    days: list[int] = []

    for v in vacancies:
        ts = _parse_iso_ts(getattr(v, "published_ts", None))
        if ts is not None:
            delta_h = max(0.0, (now - ts).total_seconds() / 3600.0)
            hours.append(round(delta_h, 2))
        posted = getattr(v, "posted_at", "") or ""
        if len(posted) >= 10:
            try:
                pdate = date.fromisoformat(posted[:10])
                days.append(max(0, (today_msk - pdate).days))
            except ValueError:
                pass

    out: dict[str, object] = {"count": len(vacancies)}
    if hours:
        out["hours_count"] = len(hours)
        out["hours_min"] = round(min(hours), 1)
        out["hours_median"] = round(statistics.median(hours), 1)
        out["hours_max"] = round(max(hours), 1)
    if days:
        out["days_min"] = min(days)
        out["days_median"] = round(statistics.median(days), 1)
        out["days_max"] = max(days)
        out["today_count"] = sum(1 for d in days if d == 0)
    return out


def format_age_stats(age: dict) -> str:
    if not age or not age.get("count"):
        return "нет доставленных"
    parts = []
    if "hours_median" in age:
        parts.append(
            f"{age['hours_min']}–{age['hours_max']} ч (медиана {age['hours_median']} ч, n={age['hours_count']})"
        )
    if "days_median" in age:
        parts.append(
            f"по дате {age['days_min']}–{age['days_max']} дн. (сегодня {age.get('today_count', 0)}/{age['count']})"
        )
    return "; ".join(parts) if parts else "дата не указана"
