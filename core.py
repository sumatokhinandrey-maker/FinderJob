"""Модель вакансии, фильтр под профиль, память о показанном и сборка дайджеста."""

from __future__ import annotations

import json
import os
import re
from html import unescape
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from finderjob import budget as budget_mod
from finderjob import geo, taxonomy

ROOT = Path(__file__).parent
MOSCOW = ZoneInfo("Europe/Moscow")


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
    # Тип занятости: штатная вакансия («fulltime»), проектный заказ («freelance»)
    # или оба формата («both» — когда источник помечает вакансию и в штат, и под проект).
    employment: str = "fulltime"
    # Внутренний подтип занятости:
    # fulltime | one_off | project | contract | part_time | hourly | retainer
    employment_kind: str | None = None
    # Структурированная оплата / бюджет проекта (не смешиваем с месячной ЗП).
    budget_min: int | None = None
    budget_max: int | None = None
    budget_currency: str = "RUB"
    budget_kind: str = "unknown"  # fixed | hourly | daily | monthly | negotiable | unknown
    # Категория / рубрика источника (помогает классифицировать фриланс-задачи).
    category: str = ""
    # Дедлайн приёма заявок (YYYY-MM-DD или ISO datetime), если источник его называет.
    expires_at: str | None = None
    # Точное время публикации в ISO UTC (если источник отдаёт время, для метрики возраста).
    published_ts: str | None = None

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
    "expired": "закрыт приём заявок",
    "grade": "грейд",
    "grade_unknown": "грейд не указан",
    "role": "не та роль",
    "source": "другая площадка",
    "stop": "стоп-слово",
    "format": "формат работы",
    "salary": "деньги",
    "budget": "бюджет",
}

# Биржи, которые по природе содержат только фриланс- и проектные заказы.
FREELANCE_ONLY_SOURCES = {"fl", "kwork", "workspace", "remotive"}

# Сигналы штатной полной занятости — защищают от ложных срабатываний на
# общие слова вроде «интересный проект» или «трудовой договор (contract)».
_STAFF_STRONG_RE = re.compile(
    r"(оформление\s+по\s+тк\b|официальное\s+трудоустройство\s+по\s+тк|"
    r"трудовой\s+договор\s+по\s+тк|полная\s+занятость\s*,?\s*5\s*/\s*2|"
    r"permanent\s+contract|full[\s-]?time\s+(?:contract|position|role|employment)|"
    r"employment\s+contract|бессрочн\w*\s+трудов\w*\s+договор)",
    re.I,
)

# Ложные упоминания «проект» / «contract» в штатных вакансиях:
# убираем их до проверки текстовых маркеров проектной занятости.
_FALSE_PROJECT_PHRASES_RE = re.compile(
    r"(проектн(?:ая|ой|ую|ые)\s+команд\w*|проектн(?:ый|ого|ому)\s+(?:менеджер|офис|подход|управлен)|"
    r"руководитель\s+проект\w*|менеджер\s+проект\w*|управление\s+проект\w*|"
    r"крупн\w*\s+проект\w*|интересн\w*\s+проект\w*|масштабн\w*\s+проект\w*|"
    r"новый\s+проект|работа\s+над\s+проект\w*|участие\s+в\s+проект\w*|"
    r"проект\s*:\s*nda|о\s+проекте\b|в\s+проекте\b|для\s+проекта\b|"
    r"permanent\s+contract|employment\s+contract|full[\s-]?time\s+contract)",
    re.I,
)

_HOURLY_EMP_RE = re.compile(
    r"(почасов\w*\s+(?:оплат|работ|ставк|занятост)|оплата\s+за\s+час|"
    r"\d[\d\s]*\s*(?:₽|руб\.?|р\.?|\$|€)\s*/\s*(?:час|ч\b|hour|hr)\b|"
    r"hourly\s+(?:rate|contract|work))",
    re.I,
)
_PART_TIME_RE = re.compile(
    r"(\bpart[\s-]?time\b|\bпарт[\s-]?тайм\w*\b|частичн\w*\s+занятост\w*|"
    r"неполн\w*\s+(?:день|занятост\w*)|\bподработк\w*\b|#подработка|"
    r"совмещени\w*|2\s*[-–]\s*4\s*часа\s+в\s+день|10\s*[-–]\s*25\s*час\w*\s+в\s+недел)",
    re.I,
)
_RETAINER_RE = re.compile(
    r"(долгосрочн\w*\s+(?:сотрудничеств\w*|фриланс\w*|проектн\w*)|"
    r"регулярн\w*\s+(?:заказ\w*|задач\w*)|на\s+фриланс\w*\s+на\s+постоянн\w*|"
    r"постоянн\w*\s+сотрудничеств\w*\s+на\s+фриланс)",
    re.I,
)
_ONE_OFF_RE = re.compile(
    r"(разов(?:ый|ая|ую|ое|ые)\s+(?:заказ|проект|задач)|на\s+разов\w*\s+(?:задач|проект)|"
    r"\[свежий\s+проект\]|бюджет\s*(?:проекта|задачи)?\s*[:—–-]\s*\d|"
    r"^(?:нужно|требуется)\s+(?:сделать|разработать|нарисовать|отрисовать|сверстать|написать|настроить)\b)",
    re.I,
)
_CONTRACT_TITLE_RE = re.compile(
    r"(\bcontractor\b|\bb2b[\s-]+contract\b|\bfixed[\s-]?term\b|"
    r"\(\s*contract\s*\)|\bcontract\s*(?:/|,|\|)\s*(?:freelance|part[\s-]?time|remote)|"
    r"(?:freelance|part[\s-]?time)\s*(?:/|,|\|)\s*contract\b|"
    r"временн\w*\s+контракт|контракт\s+на\s+\d+\s*(?:мес|нед))",
    re.I,
)
_CONTRACT_BODY_RE = re.compile(
    r"(\bcontractor\b|\bb2b[\s-]+contract\b|\bfixed[\s-]?term\s+contract\b|"
    r"временн\w*\s+контракт|контракт\s+на\s+\d+\s*(?:мес|нед)|"
    r"(?:оформление|договор)\s+(?:по\s+)?гпх\b)",
    re.I,
)
_PROJECT_TITLE_RE = re.compile(
    r"(#фриланс|\bфриланс\w*\b|\bfreelance\w*\b|"
    r"проектн(?:ая|ой|ую)\s+(?:работ\w*|занятост\w*)|"
    r"\b(?:на|под)\s+проект\b|\(\s*(?:проект|аутсорс|подряд)\s*\)|"
    r"\bаутсорс\w*\b)",
    re.I,
)
_PROJECT_BODY_RE = re.compile(
    r"(#фриланс|#проект\b|\bфриланс\w*\b|\bfreelance\w*\b|"
    r"проектн(?:ая|ую|ой)\s+(?:работ\w*|занятост\w*)|"
    r"формат(?:\s+работы)?\s*:\s*[^\n.]{0,35}(?:проект|фриланс|парт[\s-]?тайм|подработк|аутсорс)|"
    r"занятость\s*:\s*[^\n.]{0,35}(?:проект|фриланс|частичн|парт[\s-]?тайм|разов)|"
    r"\b(?:на|под)\s+разовый\s+проект\b|\bна\s+проектную\s+работу\b)",
    re.I,
)


def classify_employment(
    title: str,
    text: str = "",
    raw_type: object = None,
    *,
    source: str = "",
) -> tuple[str, str]:
    """Вернуть (employment, employment_kind):
    - employment: 'fulltime' | 'freelance'
    - employment_kind: 'fulltime' | 'one_off' | 'project' | 'contract' | 'part_time' | 'hourly' | 'retainer'
    """
    src = (source or "").lower()
    raw_title = (title or "").strip()
    raw_body = (text or "")[:900]
    clean_title = _FALSE_PROJECT_PHRASES_RE.sub(" ", raw_title)
    clean_body = _FALSE_PROJECT_PHRASES_RE.sub(" ", raw_body)

    # 1. Профильные фриланс-биржи всегда проектные; уточняем подтип.
    if src in ("fl", "kwork", "workspace"):
        if _HOURLY_EMP_RE.search(clean_title) or _HOURLY_EMP_RE.search(clean_body):
            return "freelance", "hourly"
        if _RETAINER_RE.search(clean_body):
            return "freelance", "retainer"
        if _PART_TIME_RE.search(clean_title):
            return "freelance", "part_time"
        return "freelance", ("project" if src == "workspace" else "one_off")

    # 2. Структурированное поле employmentType / employment_type из источника.
    raw_is_fulltime = False
    if raw_type:
        tokens = (
            [str(x).lower().strip() for x in raw_type]
            if isinstance(raw_type, (list, tuple, set))
            else [str(raw_type).lower().strip()]
        )
        joined = " ".join(tokens)
        if any(k in joined for k in ("part_time", "part-time", "part time", "частичн", "неполн")):
            return "freelance", "part_time"
        if any(k in joined for k in ("contractor", "contract", "temporary", "b2b")):
            return "freelance", "contract"
        if any(k in joined for k in ("freelance", "per_project", "фриланс", "разов")):
            return "freelance", "one_off"
        if any(k in joined for k in ("project", "проект")):
            return "freelance", "project"
        if any(k in joined for k in ("full_time", "full-time", "full time", "полная")):
            raw_is_fulltime = True

    # 3. Сильные сигналы прямо в заголовке (перекрывают даже default full_time).
    if _HOURLY_EMP_RE.search(clean_title):
        return "freelance", "hourly"
    if _PART_TIME_RE.search(clean_title):
        return "freelance", "part_time"
    if _CONTRACT_TITLE_RE.search(clean_title):
        return "freelance", "contract"
    if _ONE_OFF_RE.search(clean_title):
        return "freelance", "one_off"
    if _PROJECT_TITLE_RE.search(clean_title):
        if _HOURLY_EMP_RE.search(clean_body):
            return "freelance", "hourly"
        if _RETAINER_RE.search(clean_body):
            return "freelance", "retainer"
        if _PART_TIME_RE.search(clean_body):
            return "freelance", "part_time"
        if _ONE_OFF_RE.search(clean_body):
            return "freelance", "one_off"
        return "freelance", "project"

    # 4. Если источник/текст явно говорит про штат по ТК 5/2 без явного заголовка —
    # не считаем фрилансом из-за случайных фраз в тексте.
    if raw_is_fulltime or _STAFF_STRONG_RE.search(raw_body):
        return "fulltime", "fulltime"

    # 5. Текстовые сигналы в описании (после вырезания ложных фраз про «проектную команду»).
    if _HOURLY_EMP_RE.search(clean_body):
        return "freelance", "hourly"
    if _PART_TIME_RE.search(clean_body):
        return "freelance", "part_time"
    if _RETAINER_RE.search(clean_body):
        return "freelance", "retainer"
    if _ONE_OFF_RE.search(clean_body):
        return "freelance", "one_off"
    if _CONTRACT_BODY_RE.search(clean_body):
        return "freelance", "contract"
    if _PROJECT_BODY_RE.search(clean_body):
        return "freelance", "project"

    return "fulltime", "fulltime"


def detect_employment(title: str, text: str = "", raw_type: object = None, *, source: str = "") -> str:
    """Обратно совместимая обёртка: возвращает 'fulltime' или 'freelance'."""
    return classify_employment(title, text, raw_type, source=source)[0]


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


def is_active(vacancy: Vacancy, now_utc: datetime | None = None) -> bool:
    """Актуально ли объявление на момент проверки (по expires_at, если указано)."""
    exp = (vacancy.expires_at or "").strip()
    if not exp:
        return True
    now = now_utc or datetime.now(timezone.utc)
    now_msk = now.astimezone(MOSCOW)
    if len(exp) == 10:
        return exp >= now_msk.date().isoformat()
    norm = exp.replace(" ", "T")
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError:
        return exp[:10] >= now_msk.date().isoformat()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=MOSCOW)
    return dt.astimezone(timezone.utc) >= now


def _check_branch(vacancy: Vacancy, profile: dict, *, as_freelance: bool) -> str | None:
    """Проверить вакансию по правилам одной ветки: штатной или проектной."""
    if not is_active(vacancy):
        return "expired"

    grades = profile.get("grades") or []
    if grades and not as_freelance:
        if vacancy.grade:
            if not set(vacancy.grade.split(",")) & set(grades):
                return "grade"

    roles = profile.get("roles") or []
    if roles and not taxonomy.match_vacancy(vacancy, roles, for_freelance=as_freelance):
        return "role"

    sources = profile.get("sources") or []
    if vacancy.source in OPT_IN_SOURCES and vacancy.source not in sources:
        return "source"
    if sources:
        allowed = set(sources)
        if "companies" in allowed:
            allowed |= COMPANY_SITES
        if vacancy.source not in allowed:
            return "source"

    if as_freelance:
        if not budget_mod.matches_freelance_budget(
            budget_min=vacancy.budget_min,
            budget_max=vacancy.budget_max,
            budget_currency=vacancy.budget_currency,
            budget_kind=vacancy.budget_kind,
            salary=vacancy.salary,
            threshold_min=profile.get("freelance_budget_min"),
        ):
            return "budget"
        return None

    formats = profile.get("work_formats", {})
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

    # Для штата сравниваем только сопоставимые месячные суммы (почасовые/дневные
    # и не-рублёвые ставки не режем рублёвым порогом оклада).
    if (
        vacancy.salary is not None
        and vacancy.budget_kind in ("unknown", "monthly")
        and (vacancy.budget_currency or "RUB").upper() == "RUB"
    ):
        minimum = profile.get("salary_min")
        maximum = profile.get("salary_max")
        if minimum and vacancy.salary < minimum:
            return "salary"
        if maximum and vacancy.salary > maximum:
            return "salary"

    if grades and not vacancy.grade and set(grades) <= ENTRY_GRADES:
        return "grade_unknown"

    return None


def check(vacancy: Vacancy, profile: dict) -> str | None:
    """None — вакансия подходит. Иначе код причины отсева."""
    allowed_emp = profile.get("employment") or ["fulltime"]
    emp = vacancy.employment or "fulltime"

    if emp == "both":
        can_ft = "fulltime" in allowed_emp
        can_fl = "freelance" in allowed_emp
        if not (can_ft or can_fl):
            return "employment"
        if can_ft and can_fl:
            reason_ft = _check_branch(vacancy, profile, as_freelance=False)
            if reason_ft is None:
                return None
            return _check_branch(vacancy, profile, as_freelance=True)
        return _check_branch(vacancy, profile, as_freelance=can_fl)

    if emp not in allowed_emp:
        return "employment"

    return _check_branch(vacancy, profile, as_freelance=(emp == "freelance"))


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

    Для кросс-постов в Telegram, где вместо компании стоит @канал, и для
    бирж без имени компании (FL.ru / Kwork / Workspace) опираемся на
    нормализованный заголовок и начало описания — так один и тот же заказ,
    продублированный в @designoffers и @design_vacancy или на FL.ru и Kwork,
    склеится в одну запись.
    """
    def flatten(text: str) -> str:
        text = (text or "").lower().replace("ё", "е")
        text = _UXUI_RE.sub(" uxui ", text)
        text = _NOISE_RE.sub(" ", text)
        return re.sub(r"[^a-zа-я0-9]", "", text)

    flat_title = flatten(vacancy.title)
    if vacancy.source == "telegram" and (vacancy.company or "").startswith("@"):
        snippet = flatten(re.sub(r"#\S+", "", (vacancy.description or "")[:140]))[:48]
        return ("tg", flat_title[:64], snippet)
    if vacancy.source in FREELANCE_ONLY_SOURCES:
        return ("fl", flat_title[:72], "")
    return flatten(vacancy.company), flat_title, flatten(vacancy.city or "")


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
    "fl": 1,
    "kwork": 1,
    "workspace": 1,
    "remotive": 1,
}


def _richness(vacancy: Vacancy) -> int:
    return (
        sum(
            1
            for field in (
                vacancy.salary,
                vacancy.budget_min,
                vacancy.budget_max,
                vacancy.grade,
                vacancy.city,
            )
            if field is not None
        )
        + (1 if vacancy.work_format != "unknown" else 0)
        + (1 if vacancy.category else 0)
    )


def dedupe(vacancies: list[Vacancy]) -> list[Vacancy]:
    """Одна вакансия часто висит сразу на нескольких площадках.

    Берём данные оттуда, где их больше, а ссылку — оттуда, откуда человек
    сможет откликнуться. Если дубли имеют разный статус занятости (fulltime
    и freelance), сохраняем employment='both', чтобы ни одна ветка не теряла
    подходящую вакансию.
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
                best = replace(best, url=reachable.url, source=reachable.source)
            emps = {v.employment or "fulltime" for v in items}
            if "both" in emps or ("fulltime" in emps and "freelance" in emps):
                fl_kind = next(
                    (v.employment_kind for v in items if v.employment_kind and v.employment_kind != "fulltime"),
                    best.employment_kind or "project",
                )
                best = replace(best, employment="both", employment_kind=fl_kind)
            if best.budget_min is None and best.budget_max is None:
                with_budget = next(
                    (v for v in items if v.budget_min is not None or v.budget_max is not None),
                    None,
                )
                if with_budget:
                    best = replace(
                        best,
                        budget_min=with_budget.budget_min,
                        budget_max=with_budget.budget_max,
                        budget_currency=with_budget.budget_currency,
                        budget_kind=with_budget.budget_kind,
                    )
            if not best.published_ts:
                with_ts = next((v.published_ts for v in items if v.published_ts), None)
                if with_ts:
                    best = replace(best, published_ts=with_ts)
            if not best.expires_at:
                with_exp = next((v.expires_at for v in items if v.expires_at), None)
                if with_exp:
                    best = replace(best, expires_at=with_exp)
        merged.append(best)
    return merged


def trim_seen(seen: dict, keep_days: int = 90) -> dict:
    """Подчищаем старое, чтобы память пользователя не росла вечно.
    Полгода спустя вакансия всё равно закрыта — показать её повторно не страшно."""
    cutoff = (date.today() - timedelta(days=keep_days)).isoformat()
    return {k: v for k, v in seen.items() if v >= cutoff}


def fingerprint_key(vacancy: Vacancy) -> str:
    """Стабильный строковый ключ отпечатка для единой дедупликации между запусками."""
    return "|".join(str(part) for part in _fingerprint(vacancy))


def _uses_fp_dedupe(vacancy: Vacancy) -> bool:
    return (
        vacancy.source == "telegram"
        or vacancy.source in FREELANCE_ONLY_SOURCES
        or (vacancy.employment or "fulltime") in ("freelance", "both")
    )


def only_new(
    vacancies: list[Vacancy],
    seen: dict,
    seen_fp: dict | None = None,
) -> list[Vacancy]:
    out = []
    for v in vacancies:
        if v.id in seen:
            continue
        if seen_fp and _uses_fp_dedupe(v) and fingerprint_key(v) in seen_fp:
            continue
        out.append(v)
    return out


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
    "fl": "FL.ru",
    "kwork": "Kwork",
    "workspace": "Workspace",
    "remotive": "Remotive",
}

EMPLOYMENT_KIND_LABEL = {
    "one_off": "фриланс / проект",
    "project": "фриланс / проект",
    "contract": "контракт",
    "part_time": "парт-тайм",
    "hourly": "почасовая",
    "retainer": "фриланс / проект",
}


FORMAT_LABEL = {
    "remote": "удалёнка",
    "hybrid": "гибрид",
    "office": "офис",
    "unknown": "формат не указан",
}


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _line(vacancy: Vacancy, *, prefer_freelance: bool = False) -> str:
    facts = [vacancy.company]

    show_freelance = vacancy.employment == "freelance" or (
        vacancy.employment == "both" and prefer_freelance
    )
    if show_freelance:
        place = EMPLOYMENT_KIND_LABEL.get(vacancy.employment_kind or "", "фриланс / проект")
        if vacancy.work_format in ("hybrid", "office") and vacancy.city:
            place = f"{place} ({vacancy.city})"
    else:
        place = FORMAT_LABEL.get(vacancy.work_format, vacancy.work_format)
        if vacancy.work_format in ("hybrid", "office") and vacancy.city:
            place = f"{place} {vacancy.city}"
    facts.append(place)

    pay = budget_mod.format_budget(
        budget_min=vacancy.budget_min,
        budget_max=vacancy.budget_max,
        budget_currency=vacancy.budget_currency,
        budget_kind=vacancy.budget_kind,
        salary=vacancy.salary,
        is_freelance=show_freelance,
    )
    if pay:
        facts.append(pay)
    if vacancy.grade and not show_freelance:
        facts.append(vacancy.grade.replace(",", ", "))
    elif vacancy.grade and vacancy.source not in FREELANCE_ONLY_SOURCES:
        facts.append(vacancy.grade.replace(",", ", "))

    label = SOURCE_LABEL.get(vacancy.source, vacancy.source)
    link = f'<a href="{_escape(vacancy.url)}">{label} ↗</a>'
    if vacancy.company_url:
        link += f' · <a href="{_escape(vacancy.company_url)}">сайт ↗</a>'
    line = _escape(" · ".join(f for f in facts if f))
    return f"▸ <b>{_escape(vacancy.title)}</b>\n   {line} · {link}"


def _grouped(vacancies: list[Vacancy], roles: list[str], *, prefer_freelance: bool = False) -> str:
    """Вакансии по профессиям, в порядке, в каком человек их выбирал.

    Когда ролей несколько, сплошной список читается как каша: фронтенд
    вперемешку с графдизайном. Заголовок группы отвечает на вопрос
    «почему эта вакансия здесь».
    """
    groups: dict[str, list[Vacancy]] = {}
    for vacancy in vacancies:
        as_fl = vacancy.employment == "freelance" or (
            vacancy.employment == "both" and prefer_freelance
        )
        key = taxonomy.match_vacancy(vacancy, roles, for_freelance=as_fl) or "other"
        groups.setdefault(key, []).append(vacancy)

    if len(groups) < 2:
        return ""          # одна группа — разбивать не на что

    blocks = []
    for key in list(roles) + ["other"]:
        items = groups.get(key)
        if not items:
            continue
        title = taxonomy.label(key) if key != "other" else "Прочее"
        blocks.append(
            f"<b>{title}</b>\n\n"
            + "\n\n".join(_line(v, prefer_freelance=prefer_freelance) for v in items)
        )
    return "\n\n".join(blocks)


LEGACY_PER_PAGE = 10
PER_PAGE = 8
PAGE_BUTTONS = 8


def build_pages(vacancies: list[Vacancy], roles: list[str] | None = None,
                per_page: int | None = None, *, beta: bool = False,
                prefer_freelance: bool = False) -> list[str]:
    """Дайджест страницами по per_page вакансий.

    Для beta-аккаунта Андрея: до 8 вакансий на странице, счётчик в кнопке.
    Для остальных подписчиков сохраняется прежний формат (10 на странице).
    """
    if not vacancies:
        return [build_digest(vacancies, roles, prefer_freelance=prefer_freelance)]

    size = per_page if per_page is not None else (PER_PAGE if beta else LEGACY_PER_PAGE)
    chunks = [
        vacancies[start:start + size]
        for start in range(0, len(vacancies), size)
    ]
    total = len(vacancies)
    pages = [
        build_digest(chunk, roles, total=total, prefer_freelance=prefer_freelance)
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
                 total: int | None = None, *, prefer_freelance: bool = False) -> str:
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
        body = _grouped(vacancies, roles, prefer_freelance=prefer_freelance)
    if not body:
        body = "\n\n".join(_line(v, prefer_freelance=prefer_freelance) for v in vacancies)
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
            emp, kind = classify_employment(item.title, item.description, source=item.source)
            item = replace(item, employment=emp, employment_kind=kind)
        elif "employment_kind" not in row:
            _, kind = classify_employment(item.title, item.description, source=item.source)
            item = replace(item, employment_kind=kind)
        out.append(item)
    return out


def to_json(vacancies: list[Vacancy]) -> str:
    return json.dumps([asdict(v) for v in vacancies], ensure_ascii=False, indent=2)
