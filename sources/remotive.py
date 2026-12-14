"""Международные контрактные и фриланс-проекты из публичного API Remotive.

`https://remotive.com/api/remote-jobs` — официальный открытый JSON API без
токенов. Забираем строго `job_type in ('contract', 'freelance', 'part_time')`,
чтобы не тащить англоязычный штат.
"""

from __future__ import annotations

import html as html_mod
import json
import re
import time
import urllib.request

import core
from core import Vacancy
from finderjob import budget as budget_mod
from finderjob import diag

API = "https://remotive.com/api/remote-jobs"
USER_AGENT = "JobResearchBot/0.1 (personal job digest; +https://github.com/)"
DEFAULT_ROUTES = ["all"]

_FREELANCE_JOB_TYPES = {"contract", "freelance", "part_time"}
_TAG_RE = re.compile(r"<[^>]+>")


def _fetch(url: str, timeout: int = 20, tries: int = 2) -> dict:
    last: Exception | None = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:
            last = exc
            if attempt < tries - 1:
                time.sleep(1.5)
    raise last if last else RuntimeError(f"не удалось получить {url}")


def parse_job(job: dict) -> Vacancy | None:
    jt = str(job.get("job_type") or "").strip().lower()
    if jt not in _FREELANCE_JOB_TYPES:
        return None

    job_id = job.get("id")
    title = html_mod.unescape(str(job.get("title") or "")).strip()
    url = str(job.get("url") or "").strip()
    if not job_id or not title or not url:
        return None

    desc = " ".join(
        html_mod.unescape(_TAG_RE.sub(" ", str(job.get("description") or ""))).split()
    )
    sal_text = str(job.get("salary") or "").strip()
    b = budget_mod.parse_budget(sal_text, default_kind="fixed") if sal_text else budget_mod.Budget()
    emp, kind = core.classify_employment(title, desc, raw_type=jt, source="remotive")
    tags = ", ".join(str(t) for t in (job.get("tags") or [])[:10])

    raw_pub = str(job.get("publication_date") or "").strip()
    published_ts = (raw_pub[:19] + "Z") if len(raw_pub) >= 19 else None

    return Vacancy(
        id=f"remotive:{job_id}",
        source="remotive",
        title=title,
        company=html_mod.unescape(str(job.get("company_name") or "Remotive")).strip(),
        grade=None,
        salary=None,
        work_format="remote",
        city=str(job.get("candidate_required_location") or "").strip() or None,
        country=None,
        url=url,
        posted_at=raw_pub[:10],
        experience_months=None,
        description=desc[:2000],
        skills=tags,
        employment=emp,
        employment_kind=kind,
        budget_min=b.min_amount,
        budget_max=b.max_amount,
        budget_currency=b.currency,
        budget_kind=b.kind,
        category=str(job.get("category") or "").strip(),
        published_ts=published_ts,
    )


def collect(
    since: str,
    limit: int | None = None,
    routes: list[str] | None = None,
) -> list[Vacancy]:
    try:
        data = _fetch(API)
    except Exception as exc:
        kind, detail = diag.classify_exception(exc)
        print(f"  ! remotive не отдал вакансии [{kind}]: {detail}")
        diag.record_source("remotive", status=kind, requests_total=1, detail=detail, sub_errors=[detail])
        return []

    if not isinstance(data, dict) or "jobs" not in data:
        detail = "неожиданный JSON без ключа jobs"
        print(f"  ! remotive ошибка формата: {detail}")
        diag.record_source("remotive", status=diag.STATUS_PARSE_ERROR, requests_total=1, detail=detail, sub_errors=[detail])
        return []

    raw_jobs = data.get("jobs") or []
    out: list[Vacancy] = []
    seen: set[str] = set()
    for job in raw_jobs:
        v = parse_job(job)
        if not v or v.id in seen:
            continue
        if v.posted_at and v.posted_at < since:
            continue
        seen.add(v.id)
        out.append(v)

    out.sort(key=lambda v: v.posted_at, reverse=True)
    result = out[:limit] if limit else out
    diag.summarize_batches(
        "remotive",
        items=len(result),
        raw_items=len(raw_jobs),
        ok_requests=1,
        total_requests=1,
        error_kinds=[],
        sub_errors=[],
    )
    return result
