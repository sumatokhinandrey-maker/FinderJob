"""Сбор digital-тендеров и крупных проектов с Workspace.ru через официальный RSS.

`https://workspace.ru/tenders/rss/` отдаёт 50 свежих открытых тендеров одним
XML-запросом (`robots.txt` не запрещает). В каждом элементе структурированно
указаны организатор, требуемая услуга, дата публикации, дедлайн приёма заявок
и бюджет (обычно от 100 000 до 3 000 000 ₽).
"""

from __future__ import annotations

import html as html_mod
import re
import time
import urllib.request
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from xml.etree import ElementTree as ET

import core
from core import Vacancy
from finderjob import budget as budget_mod
from finderjob import diag, freelance_roles

RSS = "https://workspace.ru/tenders/rss/"
USER_AGENT = "JobResearchBot/0.1 (personal job digest; +https://github.com/)"
DEFAULT_ROUTES = ["all"]

_TAG_RE = re.compile(r"<[^>]+>")
_ID_RE = re.compile(r"-(\d+)/?$")
_SERVICE_RE = re.compile(r"Требуем(?:ая|ые)\s+услуг[аи]\s*:\s*([^\n]+)", re.I)
_DEADLINE_RE = re.compile(r"Крайний\s+срок\s+приема\s+заявок\s*:\s*(\d{2}\.\d{2}\.\d{4})", re.I)
_BUDGET_RE = re.compile(r"Бюджет\s*:\s*([^\n]+)", re.I)
_ORG_RE = re.compile(r"Организатор\s*:\s*([^\n]+)", re.I)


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


def _clean_lines(raw: str | None) -> str:
    if not raw:
        return ""
    text = re.sub(r"<br\s*/?>|</p>|</div>|</li>", "\n", raw, flags=re.I)
    text = html_mod.unescape(_TAG_RE.sub(" ", text))
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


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


def _ru_dmy(raw: str | None) -> str | None:
    if not raw:
        return None
    try:
        return datetime.strptime(raw.strip(), "%d.%m.%Y").date().isoformat()
    except ValueError:
        return None


def parse_item(item: ET.Element) -> Vacancy | None:
    link = (item.findtext("link") or "").strip()
    title = html_mod.unescape((item.findtext("title") or "").strip()).rstrip(".")
    if not link or not title:
        return None

    desc_lines = _clean_lines(item.findtext("description"))
    service_m = _SERVICE_RE.search(desc_lines)
    service = service_m.group(1).strip() if service_m else ""
    deadline_m = _DEADLINE_RE.search(desc_lines)
    expires_at = _ru_dmy(deadline_m.group(1)) if deadline_m else None

    if freelance_roles.is_noise(title, desc_lines, service):
        return None

    budget_m = _BUDGET_RE.search(desc_lines)
    b = budget_mod.parse_budget(
        f"Бюджет: {budget_m.group(1)}" if budget_m else desc_lines,
        default_kind="fixed",
    )

    org_m = _ORG_RE.search(desc_lines)
    org = org_m.group(1).strip().lower() if org_m else ""
    company = "Workspace (юрлицо)" if "юридич" in org else "Workspace"

    m_id = _ID_RE.search(link)
    tid = m_id.group(1) if m_id else link.rstrip("/").rsplit("/", 1)[-1]
    emp, kind = core.classify_employment(title, desc_lines, source="workspace")
    posted, published_ts = _pub_date_and_ts(item.findtext("pubDate"))

    return Vacancy(
        id=f"workspace:{tid}",
        source="workspace",
        title=title,
        company=company,
        grade=None,
        salary=None,
        work_format="remote",
        city=None,
        country="RU",
        url=link,
        posted_at=posted,
        experience_months=None,
        description=desc_lines.replace("\n", " | ")[:2000],
        skills=service,
        employment=emp,
        employment_kind=kind,
        budget_min=b.min_amount,
        budget_max=b.max_amount,
        budget_currency=b.currency,
        budget_kind=b.kind,
        category=service,
        expires_at=expires_at,
        published_ts=published_ts,
    )


def collect(
    since: str,
    limit: int | None = None,
    routes: list[str] | None = None,
) -> list[Vacancy]:
    try:
        xml = _fetch(RSS)
    except Exception as exc:
        kind, detail = diag.classify_exception(exc)
        print(f"  ! workspace не отдал ленту [{kind}]: {detail}")
        diag.record_source("workspace", status=kind, requests_total=1, detail=detail, sub_errors=[detail])
        return []

    block = diag.detect_html_block(xml)
    if block and "<rss" not in xml[:500].lower() and "<item" not in xml[:4000].lower():
        print(f"  ! workspace заблокирован: {block}")
        diag.record_source("workspace", status=diag.STATUS_BLOCKED, requests_total=1, detail=block, sub_errors=[block])
        return []

    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        detail = f"ParseError: {exc}"
        print(f"  ! workspace ошибка XML: {exc}")
        diag.record_source("workspace", status=diag.STATUS_PARSE_ERROR, requests_total=1, detail=detail, sub_errors=[detail])
        return []

    items = root.findall(".//item")
    seen: set[str] = set()
    out: list[Vacancy] = []
    for item in items:
        v = parse_item(item)
        if not v or v.id in seen:
            continue
        if v.posted_at and v.posted_at < since:
            continue
        if not core.is_active(v):
            continue
        seen.add(v.id)
        out.append(v)

    out.sort(key=lambda v: v.posted_at, reverse=True)
    result = out[:limit] if limit else out
    diag.summarize_batches(
        "workspace",
        items=len(result),
        raw_items=len(items),
        ok_requests=1,
        total_requests=1,
        error_kinds=[],
        sub_errors=[],
    )
    return result
