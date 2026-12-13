"""Модель вакансии, фильтр под профиль, память о показанном и сборка дайджеста."""

from __future__ import annotations

import json
import os
import re
from html import unescape
from dataclasses import asdict, dataclass, replace
from datetime import date, timedelta
from pathlib import Path

from finderjob import geo, taxonomy

ROOT = Path(__file__).parent


@dataclass
class Vacancy:
    id: str
    source: str
    title: str
    company: str
    grade: str | None
    salary: int | None
    work_format: str  # remote | hybrid | office | unknown
    city: str | None
    country: str | None
    url: str
    posted_at: str
    experience_months: int | None
    description: str
    skills: str
    # Сайт работодателя, когда площадка его называет. У портала Skillbox
    # отклик требует резюме по их шаблону, и сайт компании — второй путь:
    # написать напрямую. Поле со значением по умолчанию, иначе записи,
    # сохранённые в запас прежней версией, не прочитаются обратно.
    company_url: str | None = None
    # Тип занятости: штатная вакансия («fulltime») или проектный заказ («freelance»).
    # По умолчанию «fulltime», чтобы старый запас читался без миграций и обычным
    # подписчикам никогда не попадали разовые заказы.
    employment: str = "fulltime"

    def haystack(self) -> str:
        """Всё текстовое одной строкой — по нему ищем стоп- и ключевые слова."""
        return " ".join(
            [self.title, self.company, self.description, self.skills]
        ).lower()


# --------------------------------------------------------------------------
# грейд из заголовка
# --------------------------------------------------------------------------

# Часть источников грейд отдельным полем не отдаёт вовсе — карьерные сайты
# компаний, например. Раньше такие вакансии считались «грейд неизвестен»
# и проходили любой фильтр насквозь: человеку, выбравшему стажировки,
# прилетал «Ведущий UX/UI-дизайнер». Заголовок про грейд почти всегда
# говорит прямо, поэтому вычитываем его оттуда.
TITLE_GRADES = [
    (re.compile(r"\b(intern|trainee|стажёр|стажер|стажир\w*)\b", re.I), "intern"),
    (re.compile(r"\b(junior|джуниор|джун|младший)\b", re.I), "junior"),
    (re.compile(r"\b(middle|мидл|миддл)\b", re.I), "middle"),
    (re.compile(r"\b(senior|сеньор|синьор|старший|страший)\b", re.I), "senior"),
    (re.compile(
        r"\b(lead|head|principal|staff|тимлид|ведущий|главный|руководитель|директор)\b",
        re.I,
    ), "lead"),
]


def grade_from_title(title: str) -> str | None:
    """Грейд, названный в заголовке. Ничего не нашли — None, и вакансия
    по-прежнему проходит фильтр: угадывать по описанию мы не беремся."""
    found = [name for pattern, name in TITLE_GRADES if pattern.search(title or "")]
    return ",".join(found) or None


def fill_grades(vacancies: list[Vacancy]) -> list[Vacancy]:
    """Грейд из заголовка. Он главнее поля источника, а не только затыкает
    пустоту.

    Замер 04.09.2026 по 449 вакансиям: поле и заголовок разошлись шесть раз,
    и все шесть — в пользу заголовка. «Staff Designer» у Сбера getmatch отдал
    как middle, «Ведущий дизайнер продукта» у VK — как senior; человек с
    фильтром «мидл» получал вакансии на лида. Обратное расхождение —
    когда поле точнее заголовка — не встретилось ни разу.

    Отдельно чинится случай «Middle+/Senior UX Designer»: источник пишет
    только middle, заголовок называет оба грейда, и сеньор такую вакансию
    не видел."""
    out = []
    for vacancy in vacancies:
        guess = grade_from_title(vacancy.title)
        if guess and guess != vacancy.grade:
            vacancy = replace(vacancy, grade=guess)
        out.append(vacancy)
    return out


# --------------------------------------------------------------------------
# фильтр
# --------------------------------------------------------------------------

# Причины отсева. В сообщение не идут — человеку они не нужны;
# остаются в логах рассылки, чтобы было видно, как работают фильтры.
REASONS = {
    "employment": "тип занятости",
    "grade": "грейд",
    "grade_unknown": "грейд не указан",
    "role": "не та роль",
    "source": "другая площадка",
    "stop": "стоп-слово",
    "format": "формат работы",
    "salary": "деньги",
}

_FREELANCE_TITLE_RE = re.compile(
    r"(#фриланс|#подработка|\bфриланс\w*|\bfreelance\w*|"
    r"проектн(?:ая|ой)\s+(?:работ\w*|занятост\w*)|"
    r"\bподработк\w*|\bcontract(?:or)?\b)",
    re.I,
)
_FREELANCE_BODY_RE = re.compile(
    r"(#фриланс|#подработка|"
    r"проектн(?:ая|ую|ой)\s+(?:работ\w*|занятост\w*)|"
    r"разов(?:ый|ая|ую|ое)\s+(?:заказ|проект)|"
    r"формат(?:\s+работы)?\s*:\s*[^\n.]{0,25}(?:проект|фриланс))",
    re.I,
)
_FREELANCE_TYPES = {"project", "contractor", "temporary", "freelance", "per_project"}


def detect_employment(title: str, text: str = "", raw_type: object = None) -> str:
    """Штат («fulltime») или фриланс/проект («freelance») по полям источника и тексту."""
    if raw_type:
        tokens = (
            [str(x).lower() for x in raw_type]
            if isinstance(raw_type, (list, tuple, set))
            else [str(raw_type).lower()]
        )
        if any(tok in _FREELANCE_TYPES or "проект" in tok or "фриланс" in tok for tok in tokens):
            return "freelance"
    if _FREELANCE_TITLE_RE.search(title or "") or _FREELANCE_BODY_RE.search((text or "")[:600]):
        return "freelance"
    return "fulltime"


# Грейды «входа в профессию»: для них действует обратное правило про
# неизвестный грейд — см. check().
ENTRY_GRADES = {"intern", "junior"}


# Карьерные сайты компаний: отклик идёт напрямую работодателю, без посредников
# и регистраций, поэтому при склейке дублей они выигрывают у всех.
COMPANY_SITES = {"yandex", "magnit", "mts", "tbank", "rwb", "vk", "sberdevices",
                 "x5", "tochka", "alfa", "ats"}

# Кириллица в заголовке — простой и честный признак русскоязычной вакансии.
# Угадывать язык по описанию не беремся: у половины вакансий описание
# английское, а заголовок русский, и наоборот.
CYRILLIC_RE = re.compile(r"[а-яё]", re.I)

# Площадки, которые приходят только тем, кто выбрал их сам. Обычная площадка
# при пустом списке источников считается подходящей, но портал Skillbox
# рассматривает отклик лишь с резюме по их шаблону, а LinkedIn отдаёт
# зарубежный местный найм на английском — без явного согласия это шум.
OPT_IN_SOURCES = {"friendwork", "linkedin"}

# Верхний предел для LinkedIn в одной рассылке даже у тех, кто включил его сам:
# запас копится за 14 дней и иначе вытесняет свежие прямые вакансии из лимита дня.
LINKEDIN_PER_DIGEST = 8

# Новая функциональность бота раскатывается сначала только на аккаунт Андрея.
BETA_CHAT_IDS = {"341911274"}


def is_beta(chat_id: int | str | None) -> bool:
    """Доступна ли пользователю новая функциональность бота (аккаунт Андрея)."""
    if chat_id is None:
        return False
    admin = os.environ.get("ADMIN_CHAT_ID")
    allowed = BETA_CHAT_IDS | ({str(admin)} if admin else set())
    return str(chat_id) in allowed


def _place_allowed(vacancy: Vacancy, rules: dict) -> bool:
    """Регион подходит? Для выбранной удалёнки без известного места не угадываем."""
    regions = rules.get("regions") or []
    if not regions:
        return True

    if not vacancy.city:
        return vacancy.work_format != "remote"

    where = geo.where(vacancy.city)
    if where is None:
        # Удалёнку с неизвестным местом нельзя назвать зарубежной.
        return vacancy.work_format != "remote"
    return where in regions


def check(vacancy: Vacancy, profile: dict) -> str | None:
    """None — вакансия подходит. Иначе код причины отсева."""
    allowed_emp = profile.get("employment") or ["fulltime"]
    if (vacancy.employment or "fulltime") not in allowed_emp:
        return "employment"

    is_freelance = vacancy.employment == "freelance"

    # У geekjob вакансия может быть сразу на несколько грейдов
    # («Миддл • Сеньор»), поэтому храним их через запятую и сверяем пересечение.
    # У разовых заказов и проектов корпоративных грейдов не бывает — их не режем.
    grades = profile.get("grades") or []
    if grades and not is_freelance:
        if vacancy.grade:
            if not set(vacancy.grade.split(",")) & set(grades):
                return "grade"

    # Роль ищем по заголовку, а не по всему тексту: описание рекрутёра,
    # фронтендера или геймдев-программиста тоже упоминает «UI»/«UX»/
    # «интерфейс» мимоходом, и по haystack такая вакансия ложно проходила.
    #
    # У каждой профессии свои правила (roles.json), поэтому «графический
    # дизайн» больше не глобальное стоп-слово, а признак другой роли:
    # кто выбрал графдизайн — тот его и получит.
    roles = profile.get("roles") or []
    if roles and not taxonomy.match(vacancy.title, roles):
        return "role"

    # Пустой список площадок значит «подходят все». Обход при этом остаётся
    # общим: вакансии собираются один раз на всех подписчиков, а выбор
    # источника — это то, что человек готов видеть у себя в подборке.
    sources = profile.get("sources") or []
    if vacancy.source in OPT_IN_SOURCES and vacancy.source not in sources:
        return "source"
    if sources:
        # Карьерные сайты выбираются одной кнопкой «Сайты компаний»,
        # а в вакансии стоит конкретная площадка: yandex, vk, mts.
        allowed = set(sources)
        if "companies" in allowed:
            allowed |= COMPANY_SITES
        if vacancy.source not in allowed:
            return "source"

    formats = profile.get("work_formats", {})
    if not is_freelance:
        if vacancy.work_format == "remote":
            if not formats.get("remote", True) or not _place_allowed(vacancy, formats):
                return "format"
        if vacancy.work_format in ("hybrid", "office"):
            if not formats.get(vacancy.work_format, True):
                return "format"
            if not _place_allowed(vacancy, formats):
                return "format"
        if vacancy.work_format == "unknown" and formats.get("remote", True) and not (
            formats.get("hybrid", True) or formats.get("office", True)
        ):
            return "format"

    # Вилку указывает примерно каждая десятая вакансия. У остальных
    # salary is None, и они проходят — иначе отсечётся почти всё.
    if vacancy.salary is not None:
        minimum = profile.get("salary_min")
        maximum = profile.get("salary_max")
        if minimum and vacancy.salary < minimum:
            return "salary"
        if maximum and vacancy.salary > maximum:
            return "salary"


    # Общее правило «грейд не назван — вакансия проходит» верно для мидлов
    # и сеньоров: безымянная масса как раз их уровня. Для входа в профессию
    # оно переворачивается и топит человека. Замер 28.08.2026 по профилю
    # «только стажёр»: проходило 17 вакансий, из них 16 без грейда и с вилками
    # под мидла, и лишь одна настоящая стажировка. Распознать уровень нечем:
    # опыт у безгрейдовых не указан ни разу (0 из 121), вилка есть у трети.
    #
    # Проверка стоит последней нарочно: так в счётчик «скрыто» попадают
    # только те вакансии, которые прошли всё остальное. Стой она первой,
    # человеку показали бы число вчетверо больше — вместе с теми, что
    # всё равно отсеялись бы по роли.
    if not is_freelance and grades and not vacancy.grade and set(grades) <= ENTRY_GRADES:
        return "grade_unknown"

    return None


def apply_filters(
    vacancies: list[Vacancy], profile: dict
) -> tuple[list[Vacancy], dict[str, int]]:
    passed, rejected = [], {}
    for vacancy in vacancies:
        reason = check(vacancy, profile)
        if reason is None:
            passed.append(vacancy)
        else:
            rejected[reason] = rejected.get(reason, 0) + 1
    return passed, rejected


# --------------------------------------------------------------------------
# память
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# склейка источников
# --------------------------------------------------------------------------

# Грейд в заголовке пишут по-разному, а вакансия одна и та же.
_NOISE_RE = re.compile(
    r"\b(junior|middle|senior|lead|джуниор|мидл|синьор|ведущий|старший|младший)\b",
    re.I,
)


# UX/UI и UI/UX — одно и то же, но для машины разные строки. Пока не свели
# к общему виду, дубли между источниками не склеивались вовсе.
_UXUI_RE = re.compile(r"\bu[ix]\s*[/\-]?\s*u[ix]\b", re.I)


def _fingerprint(vacancy: Vacancy) -> tuple:
    """Отпечаток вакансии: компания, роль и город.

    Город в ключе нужен, чтобы не склеить три разные вакансии одного
    работодателя в Москве, Питере и Краснодаре — это разные места работы,
    а не дубли.
    """
    def flatten(text: str) -> str:
        text = (text or "").lower().replace("ё", "е")
        text = _UXUI_RE.sub(" uxui ", text)
        text = _NOISE_RE.sub(" ", text)
        return re.sub(r"[^a-zа-я0-9]", "", text)

    return flatten(vacancy.company), flatten(vacancy.title), flatten(vacancy.city or "")


# Куда человек может откликнуться сразу, а где упрётся в стену. На hirehi
# отклик закрыт регистрацией и лимитом ради подписки, поэтому при равных
# данных ведём на другую площадку.
OPENNESS = {
    # Сайт самой компании — лучшее, куда можно привести: отклик напрямую.
    **{key: 0 for key in ("yandex", "magnit", "mts", "tbank", "rwb", "vk",
                          "sberdevices", "x5", "tochka", "alfa", "ats")},
    "hh": 1,
    "habr": 1,
    "careerspace": 1,
    "getmatch": 1,
    "designer": 1,
    "finder": 1,
    "linkedin": 1,
    "friendwork": 1,
    "hirehi": 2,
    "telegram": 1,
}


def _richness(vacancy: Vacancy) -> int:
    return sum(
        1
        for field in (vacancy.salary, vacancy.grade, vacancy.city)
        if field is not None
    ) + (1 if vacancy.work_format != "unknown" else 0)


def dedupe(vacancies: list[Vacancy]) -> list[Vacancy]:
    """Одна вакансия часто висит сразу на нескольких площадках.

    Берём данные оттуда, где их больше, а ссылку — оттуда, откуда человек
    сможет откликнуться. Это разные площадки чаще, чем кажется: hirehi
    подробнее всех, но прячет отклик за регистрацией.
    """
    groups: dict[tuple, list[Vacancy]] = {}
    order: list[tuple] = []
    for vacancy in vacancies:
        key = _fingerprint(vacancy)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(vacancy)

    merged = []
    for key in order:
        items = groups[key]
        best = max(items, key=_richness)
        if len(items) > 1:
            reachable = min(items, key=lambda v: OPENNESS.get(v.source, 1))
            if OPENNESS.get(reachable.source, 1) < OPENNESS.get(best.source, 1):
                # Данные оставляем, ссылку и источник берём у открытой площадки.
                best = replace(best, url=reachable.url, source=reachable.source)
        merged.append(best)
    return merged


def trim_seen(seen: dict, keep_days: int = 90) -> dict:
    """Подчищаем старое, чтобы память пользователя не росла вечно.
    Полгода спустя вакансия всё равно закрыта — показать её повторно не страшно."""
    cutoff = (date.today() - timedelta(days=keep_days)).isoformat()
    return {k: v for k, v in seen.items() if v >= cutoff}


def only_new(vacancies: list[Vacancy], seen: dict) -> list[Vacancy]:
    return [v for v in vacancies if v.id not in seen]


def cap_source(
    vacancies: list[Vacancy],
    source: str = "linkedin",
    limit: int = LINKEDIN_PER_DIGEST,
) -> list[Vacancy]:
    """Ограничить долю шумного источника в одной подборке.

    Отложенные вакансии не попадают в seen — если они ещё актуальны,
    спокойно дойдут в следующие дни, не забивая весь дайджест разом.
    """
    if limit <= 0:
        return vacancies
    ordered = sorted(
        (v for v in vacancies if v.source == source),
        key=lambda v: v.posted_at,
        reverse=True,
    )
    if len(ordered) <= limit:
        return vacancies
    keep = {v.id for v in ordered[:limit]}
    return [v for v in vacancies if v.source != source or v.id in keep]


# --------------------------------------------------------------------------
# дайджест
# --------------------------------------------------------------------------

MONTHS = (
    "января февраля марта апреля мая июня июля"
    " августа сентября октября ноября декабря"
).split()

# Как подписываем источник в ссылке. Длинный адрес в дайджесте занимает
# строку и ничего не сообщает — короткая подпись говорит то же самое.
# Подпись ссылки — имя площадки, куда человек попадёт.
SOURCE_LABEL = {
    "hirehi": "hirehi",
    "habr": "habr",
    "careerspace": "careerspace",
    "hh": "hh.ru",
    "getmatch": "getmatch",
    "designer": "designer.ru",
    "finder": "finder",
    "linkedin": "LinkedIn",
    "friendwork": "Skillbox",
    "yandex": "Yandex",
    "vk": "VK",
    "tbank": "Т-Банк",
    "mts": "МТС",
    "magnit": "Магнит",
    "x5": "X5 Tech",
    "tochka": "Точка",
    "alfa": "Альфа-Банк",
    "ats": "сайт компании",
    "rwb": "RWB",
    "sberdevices": "SberDevices",
    "telegram": "Telegram",
}


FORMAT_LABEL = {
    "remote": "удалёнка",
    "hybrid": "гибрид",
    "office": "офис",
    "unknown": "формат не указан",
}


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _line(vacancy: Vacancy) -> str:
    facts = [vacancy.company]

    if vacancy.employment == "freelance":
        place = "фриланс / проект"
        if vacancy.work_format in ("hybrid", "office") and vacancy.city:
            place = f"{place} ({vacancy.city})"
    else:
        place = FORMAT_LABEL.get(vacancy.work_format, vacancy.work_format)
        if vacancy.work_format in ("hybrid", "office") and vacancy.city:
            place = f"{place} {vacancy.city}"
    facts.append(place)

    if vacancy.salary:
        facts.append(f"от {vacancy.salary:,} ₽".replace(",", " "))
    if vacancy.grade:
        facts.append(vacancy.grade.replace(",", ", "))

    label = SOURCE_LABEL.get(vacancy.source, vacancy.source)
    link = f'<a href="{_escape(vacancy.url)}">{label} ↗</a>'
    if vacancy.company_url:
        link += f' · <a href="{_escape(vacancy.company_url)}">сайт ↗</a>'
    line = _escape(" · ".join(f for f in facts if f))
    return f"▸ <b>{_escape(vacancy.title)}</b>\n   {line} · {link}"


def _grouped(vacancies: list[Vacancy], roles: list[str]) -> str:
    """Вакансии по профессиям, в порядке, в каком человек их выбирал.

    Когда ролей несколько, сплошной список читается как каша: фронтенд
    вперемешку с графдизайном. Заголовок группы отвечает на вопрос
    «почему эта вакансия здесь».
    """
    groups: dict[str, list[Vacancy]] = {}
    for vacancy in vacancies:
        key = taxonomy.match(vacancy.title, roles) or "other"
        groups.setdefault(key, []).append(vacancy)

    if len(groups) < 2:
        return ""          # одна группа — разбивать не на что

    blocks = []
    for key in list(roles) + ["other"]:
        items = groups.get(key)
        if not items:
            continue
        title = taxonomy.label(key) if key != "other" else "Прочее"
        blocks.append(f"<b>{title}</b>\n\n" + "\n\n".join(_line(v) for v in items))
    return "\n\n".join(blocks)


LEGACY_PER_PAGE = 10
PER_PAGE = 8
PAGE_BUTTONS = 8


def build_pages(vacancies: list[Vacancy], roles: list[str] | None = None,
                per_page: int | None = None, *, beta: bool = False) -> list[str]:
    """Дайджест страницами по per_page вакансий.

    Для beta-аккаунта Андрея: до 8 вакансий на странице, счётчик в кнопке.
    Для остальных подписчиков сохраняется прежний формат (10 на странице).
    """
    if not vacancies:
        return [build_digest(vacancies, roles)]

    size = per_page if per_page is not None else (PER_PAGE if beta else LEGACY_PER_PAGE)
    chunks = [
        vacancies[start:start + size]
        for start in range(0, len(vacancies), size)
    ]
    total = len(vacancies)
    pages = [
        build_digest(chunk, roles, total=total)
        for chunk in chunks
    ]
    if not beta and len(pages) > 1:
        pages = [
            f"{text}\n\nСтр. {index + 1}/{len(pages)}"
            for index, text in enumerate(pages)
        ]
    return pages


def digest_keyboard(index: int, pages: int, *, beta: bool = False) -> list[list[dict]]:
    """Навигация по страницам подборки (для beta — с кликабельными номерами страниц)."""
    if pages <= 1:
        return []

    if not beta:
        row = []
        if index > 0:
            row.append({"text": "← Назад", "callback_data": f"dg:{index - 1}"})
        if index < pages - 1:
            row.append({"text": "Далее →", "callback_data": f"dg:{index + 1}"})
        return [row] if row else []

    window = min(pages, PAGE_BUTTONS)
    start = max(0, min(index - window // 2, pages - window))
    numbers = [
        {
            "text": str(page + 1),
            "callback_data": "dg:here" if page == index else f"dg:{page}",
        }
        for page in range(start, start + window)
    ]

    controls = []
    if index > 0:
        controls.append({"text": "❮", "callback_data": f"dg:{index - 1}"})
    controls.append({"text": f"{index + 1} / {pages}", "callback_data": "dg:here"})
    if index < pages - 1:
        controls.append({"text": "❯", "callback_data": f"dg:{index + 1}"})

    return [numbers, controls]


def build_digest(vacancies: list[Vacancy], roles: list[str] | None = None,
                 total: int | None = None) -> str:
    """roles — профессии человека: если их больше одной, подборка разбивается
    на группы по профессиям."""
    today = date.today()
    header = f"<b>Дайджест {today.day} {MONTHS[today.month - 1]}</b>"

    if not vacancies:
        return header + "\nСегодня ничего нового по твоим фильтрам."

    counted = total if total is not None else len(vacancies)
    header += f" · {counted} " + _plural(counted)
    # Заголовки групп нужны, только когда групп правда несколько: над
    # единственной пачкой заголовок — лишний шум.
    body = ""
    if roles and len(roles) > 1:
        body = _grouped(vacancies, roles)
    if not body:
        body = "\n\n".join(_line(v) for v in vacancies)
    return header + "\n\n" + body


def _plural(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "новая"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return "новые"
    return "новых"


_TAG_RE = re.compile(r"</?[a-z]+(?:\s[^>]*)?>")


def to_plain(digest: str) -> str:
    """Дайджест как его увидит человек в телеграме — без тегов и без сущностей.
    Нужно для --dry-run: иначе в консоли мелькает «&amp;» и непонятно, баг это
    или нормальное экранирование."""
    return unescape(_TAG_RE.sub("", digest))


# Описание вакансии режем: по нему ищутся ключевые и стоп-слова, но целиком
# оно весит килобайты, а в хранилище летит одним HTTP-запросом на весь список.
DESCRIPTION_LIMIT = 1200


def to_rows(vacancies: list[Vacancy]) -> list[dict]:
    rows = []
    for vacancy in vacancies:
        row = asdict(vacancy)
        row["description"] = row["description"][:DESCRIPTION_LIMIT]
        rows.append(row)
    return rows


def from_rows(rows: list[dict]) -> list[Vacancy]:
    fields = {f for f in Vacancy.__dataclass_fields__}
    out = []
    for row in rows:
        item = Vacancy(**{k: v for k, v in row.items() if k in fields})
        if "employment" not in row:
            item = replace(item, employment=detect_employment(item.title, item.description))
        out.append(item)
    return out


def to_json(vacancies: list[Vacancy]) -> str:
    return json.dumps([asdict(v) for v in vacancies], ensure_ascii=False, indent=2)
