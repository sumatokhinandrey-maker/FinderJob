"""Вакансии из публичных телеграм-каналов.

Читаем веб-ленту `t.me/s/<канал>` — она отдаётся обычным HTML без аккаунта,
ключей и Telegram API. Это тот же публичный предпросмотр, что открывается
у любого в браузере.

**Не всякий канал так читается.** Если владелец выключил предпросмотр,
страница отдаёт заглушку с нулём постов — такой канал доступен только
через авторизованный клиент, и мы его не берём (см. `_ALLOWED` ниже).

Пост — не структурированная вакансия, а свободный текст. Разбираем по
устоявшемуся в этих каналах порядку строк:

    #удаленно                          <- хештег с форматом или городом
    Principal Product Designer в 2ГИС  <- заголовок: роль и компания
    Ребята, привет! Есть интересная…    <- описание

Заголовком берём первую содержательную строку: по ней работает фильтр роли.
"""

from __future__ import annotations

import html as _html
import re
import time
import urllib.error
import urllib.request

import core
from core import Vacancy
from finderjob import budget as budget_mod
from finderjob import diag, freelance_roles

BASE = "https://t.me/s/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
DELAY_SEC = 0.5

# Каналы с открытым веб-предпросмотром. Проверено 09.09.2026:
# @designoffers даёт 20 постов, @designhunters — 17.
DEFAULT_ROUTES = ["designoffers", "designhunters"]
# Каналы, в которых публикуются исключительно заказы (без штатных вакансий).
# @freelancechoice смешивает [Свежая вакансия] и [Свежий проект], поэтому
# его посты классифицируются по тексту, а не безусловно.
FREELANCE_CHANNELS: set[str] = set()

_POST_RE = re.compile(
    r'data-post="([^"]+)".*?'
    r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>.*?'
    r'<time datetime="([^"]+)"',
    re.S,
)
_TAG_RE = re.compile(r"<[^>]+>")
_BR_RE = re.compile(r"<br\s*/?>", re.I)

# Пост может быть анонсом эфира, рекламой курса или статьёй. Вакансию узнаём
# по словам, которыми её объявляют: без этого в дайджест поедет всё подряд.
_JOB_RE = re.compile(
    r"\b(ищем|ищу|вакансия|вакансии|требуется|в команду|ищется|в поисках|в писках|"
    r"заказ|проект|фриланс\w*|подработк\w*|должность|"
    r"hiring|we are looking|открыта позиция)\b",
    re.I,
)

# Резюме соискателей, реклама папок/курсов и редакционные посты-не-вакансии.
_SKIP_POST_RE = re.compile(
    r"(#резюме|#ищуработу|#ищу_работу|#cv\b|\bищу работу\b|\bв поиске работы\b|"
    r"\bрассмотрю предложения\b|всё в одной папке|подборка каналов|"
    r"размещение вакансий в |\[свежий отч[её]т\]|\[свежий метод\]|"
    r"\[свежая открытка\]|\[свежее фото\]|новый пакет вакансий|"
    r"дайджест выходного дня|еженедельный дайджест|"
    r"внимание,\s*мошенники|вакансия[^\n]{0,60}фейк)",
    re.I,
)

# Служебные префиксы-бирки в начале постов (@freelancechoice, @zakaz_design и др.).
_BRACKET_TAG_RE = re.compile(
    r"^(?:\[(?:свежая вакансия|свежий проект|удал[её]нка|вакансия|проект|фриланс|заказ)\]\s*)+",
    re.I,
)
_LABEL_LINE_RE = re.compile(
    r"^[🌕🔥✨📌🚀⚡💬🗣\s]*(?:вакансия|объявление|заказ|проект|свежий проект|свежая вакансия)\s*[:!.]?$",
    re.I,
)

_REMOTE_RE = re.compile(r"#?удал[её]нк?\w*|#?remote|удал[её]нно", re.I)
_HYBRID_RE = re.compile(r"#?гибрид", re.I)
_OFFICE_RE = re.compile(r"#?офис", re.I)

# Первая строка часто состоит из одних хештегов и эмодзи — заголовком
# она не годится.
_ONLY_TAGS_RE = re.compile(r"^[\s#\w]*$")


def _fetch(url: str, timeout: int = 25) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read().decode("utf-8", "ignore")


def _lines(fragment: str) -> list[str]:
    text = _html.unescape(_TAG_RE.sub("", _BR_RE.sub("\n", fragment)))
    return [line.strip() for line in text.split("\n") if line.strip()]


# Слова, по которым узнаём строку с названием роли. Первая строка поста
# бывает болтовнёй («опять вакансия... не устали?»), поэтому берём не её,
# а первую строку, где роль действительно названа.
_ROLE_RE = re.compile(
    r"(дизайн\w*|designer|разработчик|developer|engineer|инженер|аналитик|analyst|"
    r"копирайт\w*|редактор|маркетолог|менеджер|manager|тестировщик|qa|"
    r"рекрутер|recruiter|сорсер|sourcer|\bhr\b|бухгалтер|финанс\w*|account|"
    r"sales|продаж|иллюстратор|artist|research\w*|исследовател\w*|видеомонтаж\w*)",
    re.I,
)


def _pin_card(lines: list[str]) -> tuple[str, str | None, str | None] | None:
    """Короткая карточка формата @ux_jobs: «Роль / Компания / 📍Место»."""
    head = lines[:5]
    pin_idx = next((i for i, line in enumerate(head) if line.startswith("📍")), -1)
    if pin_idx < 1:
        return None
    title = head[0].lstrip("#•—–-✨🚀🔥💚🎮 ").strip()
    if len(title) < 4 or title.startswith("#") or not _ROLE_RE.search(title):
        return None
    company = None
    if pin_idx >= 2 and not head[1].startswith(("#", "📍", "http")):
        cand = head[1].strip()
        if 1 < len(cand) <= 40:
            company = cand
    raw_place = head[pin_idx].lstrip("📍 ").strip()
    city = None
    if raw_place and not (_REMOTE_RE.search(raw_place) or _HYBRID_RE.search(raw_place)):
        city = raw_place.split(",")[0].strip() or None
    return title, company, city

def _clean_candidate(line: str) -> str:
    cleaned = _BRACKET_TAG_RE.sub("", line).strip()
    cleaned = cleaned.lstrip("[#•—–-✨🚀🔥💚🎮🌕📌💬⚡ ").rstrip("]").strip()
    return cleaned


def _title_of(lines: list[str]) -> str | None:
    """Название вакансии или задачи из поста.

    Пропускаем служебные строки-бирки («🌕 ВАКАНСИЯ», «[Свежий проект]»)
    и чистые хештеги, чтобы заголовком становилась суть роли или задачи.
    """
    candidates: list[str] = []
    for raw in lines[:8]:
        if _LABEL_LINE_RE.match(raw.strip()):
            continue
        c = _clean_candidate(raw)
        if len(c) >= 6 and not c.startswith("#"):
            candidates.append(c)
    if not candidates:
        return None

    line = next((c for c in candidates if _ROLE_RE.search(c)), candidates[0])
    line = re.sub(
        r"^(?:а\s+ещ[её]\s+сейчас\s+|а\s+под\s+вечер\s*[-—–]?\s*|(?:объявление|вакансия)\s+[-—–:]?\s*)?"
        r"(ищем|ищу|ищется|требуется|нужен|нужна|открыта вакансия|вакансия)\s+",
        "",
        line,
        flags=re.I,
    )
    line = line.replace("#", "").strip()

    if len(line) > 76:
        words = line.split()
        at = next((i for i, w in enumerate(words) if _ROLE_RE.search(w)), 0)
        window = words[max(0, at - 4):at + 6]
        line = " ".join(window)
        if max(0, at - 4) > 0:
            line = "…" + line
    return line.strip(" .,;—–-[]") or None


# «Yope ищет Product Designer», «Principal Designer в 2ГИС» — имя компании
# в постах стоит либо перед глаголом, либо после предлога «в».
_CO_BEFORE_RE = re.compile(r"^([A-ZА-ЯЁ][\w&.\- ]{1,24}?)\s+(?:ищет|ищут|в поиске)\b")
_CO_AFTER_RE = re.compile(r"\bв\s+([A-ZА-ЯЁ][\w&.\-]{2,24}(?:\s[A-ZА-ЯЁ][\w&.\-]{2,24})?)\s*$")


# Оборот «Сейчас мы в поиске» ловится тем же правилом, что и «Yope ищет»,
# поэтому служебные начала отсеиваем отдельно.
_NOT_A_COMPANY = {
    "сейчас мы", "мы", "сегодня мы", "команда", "привет", "друзья",
    "коллеги", "срочно", "новая", "горячая", "наша команда",
}


def _company_of(title: str, channel: str) -> str:
    """Компания из заголовка, если её видно. Иначе — имя канала: честнее,
    чем выдумывать, и в дайджесте сразу понятно, откуда вакансия."""
    for pattern in (_CO_BEFORE_RE, _CO_AFTER_RE):
        found = pattern.search(title)
        if found:
            name = found.group(1).strip()
            if name.lower() not in _NOT_A_COMPANY and len(name) > 1:
                return name
    return f"@{channel}"


def _format_of(text: str) -> str:
    if _REMOTE_RE.search(text):
        return "remote"
    if _HYBRID_RE.search(text):
        return "hybrid"
    if _OFFICE_RE.search(text):
        return "office"
    return "unknown"


def collect(since: str, limit: int | None = None,
            routes: list[str] | None = None) -> list[Vacancy]:
    """Посты-вакансии из каналов, опубликованные начиная с даты since."""
    out: list[Vacancy] = []
    seen_posts: set[str] = set()
    channels = list(dict.fromkeys(routes or DEFAULT_ROUTES))
    raw_items = 0
    ok_requests = 0
    error_kinds: list[str] = []
    sub_errors: list[str] = []
    for channel in channels:
        try:
            page = _fetch(BASE + channel)
        except Exception as exc:
            kind, detail = diag.classify_exception(exc)
            error_kinds.append(kind)
            sub_errors.append(f"@{channel}: {kind} ({detail})")
            print(f"  ! канал @{channel} не открылся [{kind}]: {detail}")
            continue

        found = _POST_RE.findall(page)
        if not found:
            block = diag.detect_html_block(page)
            if block:
                error_kinds.append(diag.STATUS_BLOCKED)
                sub_errors.append(f"@{channel}: blocked ({block})")
                print(f"  ! канал @{channel} заблокирован: {block}")
            else:
                # Владелец выключил веб-предпросмотр или изменилась разметка.
                error_kinds.append(diag.STATUS_PARSE_ERROR)
                sub_errors.append(f"@{channel}: parse_error (нет публичного предпросмотра)")
                print(f"  ! у @{channel} нет публичного предпросмотра")
            continue

        ok_requests += 1
        raw_items += len(found)
        for post_id, fragment, posted in found:
            if post_id in seen_posts or posted[:10] < since:
                continue
            lines = _lines(fragment)
            if not lines:
                continue
            full = " ".join(lines)
            if _SKIP_POST_RE.search(full):
                continue          # резюме соискателя или реклама папок/размещения
            card = _pin_card(lines)
            if card:
                title, card_company, city = card
                company = card_company or _company_of(title, channel)
            else:
                if not _JOB_RE.search(full):
                    continue      # анонс, реклама курса или статья
                title = _title_of(lines)
                if not title:
                    continue
                company = _company_of(title, channel)
                city = None
            seen_posts.add(post_id)
            if channel in FREELANCE_CHANNELS:
                employment, emp_kind = "freelance", "one_off"
            else:
                employment, emp_kind = core.classify_employment(
                    title, full, source="telegram"
                )
            if employment == "freelance" and freelance_roles.is_noise(title, full):
                continue
            default_bkind = "fixed" if employment == "freelance" else "monthly"
            parsed_b = budget_mod.parse_budget(full, default_kind=default_bkind)
            sal_val = (
                parsed_b.min_amount
                if (employment == "fulltime" and parsed_b.currency == "RUB" and parsed_b.kind == "monthly")
                else None
            )
            out.append(Vacancy(
                id=f"telegram:{post_id}",
                source="telegram",
                title=title,
                company=company,
                grade=None,
                salary=sal_val,
                work_format=_format_of(full),
                city=city,
                country=None,
                url=f"https://t.me/{post_id}",
                posted_at=posted[:10],
                experience_months=None,
                description=full[:2000],
                skills="",
                employment=employment,
                employment_kind=emp_kind,
                budget_min=parsed_b.min_amount,
                budget_max=parsed_b.max_amount,
                budget_currency=parsed_b.currency,
                budget_kind=parsed_b.kind,
                published_ts=posted.strip() if len(posted) >= 19 else None,
            ))
        time.sleep(DELAY_SEC)
    result = out[:limit] if limit else out
    diag.summarize_batches(
        "telegram",
        items=len(result),
        raw_items=raw_items,
        ok_requests=ok_requests,
        total_requests=len(channels),
        error_kinds=error_kinds,
        sub_errors=sub_errors,
    )
    return result
