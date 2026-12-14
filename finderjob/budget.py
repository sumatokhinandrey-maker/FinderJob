"""Разбор, сравнение и отображение оплаты и бюджета проектов.

Различаем типы оплаты:
- fixed      — фиксированный бюджет за проект / задачу
- hourly     — почасовая ставка
- daily      — дневная ставка / оплата за смену
- monthly    — ежемесячная оплата / оклад
- negotiable — договорная оплата
- unknown    — оплата не указана

Главное правило фильтрации:
почасовые, дневные и валютные ставки никогда не сравниваются напрямую
с рублёвым порогом бюджета проекта или месячной зарплаты.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Budget:
    min_amount: int | None = None
    max_amount: int | None = None
    currency: str = "RUB"
    kind: str = "unknown"  # fixed | hourly | daily | monthly | negotiable | unknown


CURRENCY_SYMBOL = {
    "RUB": "₽",
    "USD": "$",
    "EUR": "€",
}

_NEGOTIABLE_RE = re.compile(
    r"(по\s+договор[её]нности|договорн(?:ая|ой|ые)|бюджет\s*:\s*не\s+указан|"
    r"обсуждается|по\s+итогам\s+собеседован|не\s+указан)",
    re.I,
)

# Контекстные маркеры периода оплаты, стоящие рядом с суммой.
_HOURLY_RE = re.compile(
    r"(?:/\s*(?:час|ч\b|hour|hr)\b|\b(?:в|за)\s+час\b|\bper\s+hour\b|\bhourly\b|почасов)",
    re.I,
)
_DAILY_RE = re.compile(
    r"(?:/\s*(?:день|дн|сутки|смен[ауы]|day)\b|\b(?:в|за)\s+(?:день|смену)\b|\bper\s+day\b|\bdaily\b)",
    re.I,
)
_MONTHLY_RE = re.compile(
    r"(?:/\s*(?:мес(?:яц)?\.?|month|mo)\b|\b(?:в|за)\s+месяц\b|\bper\s+month\b|\bmonthly\b|"
    r"\bв\s+мес\b|оклад|з/?п\b)",
    re.I,
)
_YEARLY_RE = re.compile(
    r"(?:/\s*(?:год|year|yr)\b|\bper\s+year\b|\bannual(?:ly)?\b|\bв\s+год\b)",
    re.I,
)

# Суммы вида:
# «от 50 000 до 100 000 ₽», «50 000 - 100 000 руб», «до 300 000 руб»,
# «от 25к», «1500 р/час», «$30-$50/hour», «$3.5k–$5k/month», «20 000 ₽»
_NUM = r"(?:\d{1,3}(?:[\s\u00a0]\d{3})+|\d+(?:[.,]\d+)?)"
_UNIT_K = r"(?:\s*(?:тыс\.?|т\.?\s*р\.?|k|к)\b)?"
_CUR_PRE = r"(?P<pre_cur>[$€₽])"
_CUR_POST = r"(?P<post_cur>₽|руб(?:\.|лей|ля)?|р\.?(?![а-яёa-z])|usd|\$|eur|€|usdt)"

_MONEY_RE = re.compile(
    rf"(?P<prefix>\bот\b|\bдо\b)?\s*"
    rf"(?:{_CUR_PRE}\s*)?"
    rf"(?P<n1>{_NUM})(?P<k1>{_UNIT_K})"
    rf"(?:\s*(?:[-–—]|до)\s*(?:[$€₽]\s*)?(?P<n2>{_NUM})(?P<k2>{_UNIT_K}))?"
    rf"(?:\s*{_CUR_POST})?",
    re.I,
)

# Контекстные ключевые слова, возле которых число точно про деньги.
_BUDGET_LABEL_RE = re.compile(
    r"(?:бюджет|оплата|стоимость|вилка|ставка|гонорар|цена|з/?п|зарплата|доход|вознаграждение)"
    r"\s*[:—–-]?\s*([^\n|;]{1,80})",
    re.I,
)

_NON_MONEY_AFTER_RE = re.compile(
    r"^\s*(?:год(?:а|у|ов|ы)?\b|лет\b|г\.(?!\s*р)|проект\w*|стран\w*|клиент\w*|человек\w*|сотрудник\w*|позици\w*|минут\w*|секунд\w*|\+)",
    re.I,
)
_YEAR_BEFORE_RE = re.compile(r"(?:\bс|\bв|\bза)\s*$", re.I)
# Минимально правдоподобная фиксированная сумма в рублях:
# на FL.ru заказчики ставят «10 ₽» или «100 ₽» как заглушку для договорного бюджета.
MIN_FIXED_RUB = 500
MIN_HOURLY_RUB = 150
MIN_DAILY_RUB = 500
MIN_MONTHLY_RUB = 5_000


def _to_int(num_str: str, mult_str: str) -> int | None:
    cleaned = num_str.replace(" ", "").replace("\u00a0", "").replace(",", ".")
    try:
        val = float(cleaned)
    except ValueError:
        return None
    m = (mult_str or "").strip().lower()
    if m and (m.startswith(("тыс", "т", "k", "к"))):
        val *= 1000
    return int(round(val))


def _detect_currency(pre: str | None, post: str | None, raw_ctx: str) -> str | None:
    tok = (pre or post or "").strip().lower()
    if tok in ("$", "usd", "usdt"):
        return "USD"
    if tok in ("€", "eur"):
        return "EUR"
    if tok.startswith(("₽", "руб", "р")) or "т.р" in raw_ctx.lower() or "тыс" in raw_ctx.lower():
        return "RUB"
    return None


def _detect_kind(ctx: str, default_kind: str) -> str:
    if _HOURLY_RE.search(ctx):
        return "hourly"
    if _DAILY_RE.search(ctx):
        return "daily"
    if _YEARLY_RE.search(ctx):
        return "yearly"
    if _MONTHLY_RE.search(ctx):
        return "monthly"
    return default_kind


def _sane_amount(amount: int | None, currency: str, kind: str) -> bool:
    if amount is None or amount <= 0:
        return False
    if currency == "RUB":
        if kind == "hourly":
            return MIN_HOURLY_RUB <= amount <= 50_000
        if kind == "daily":
            return MIN_DAILY_RUB <= amount <= 200_000
        if kind == "monthly":
            return MIN_MONTHLY_RUB <= amount <= 5_000_000
        return MIN_FIXED_RUB <= amount <= 50_000_000
    # USD / EUR
    if kind == "hourly":
        return 3 <= amount <= 500
    if kind == "daily":
        return 20 <= amount <= 3_000
    return 10 <= amount <= 1_000_000


def _parse_chunk(chunk: str, default_kind: str, require_currency: bool) -> Budget | None:
    for m in _MONEY_RE.finditer(chunk):
        n1_raw, k1 = m.group("n1"), m.group("k1") or ""
        n2_raw, k2 = m.group("n2"), m.group("k2") or ""
        pre_cur, post_cur = m.group("pre_cur"), m.group("post_cur")
        prefix = (m.group("prefix") or "").strip().lower()

        span_end = min(len(chunk), m.end() + 28)
        span_start = max(0, m.start() - 24)
        around = chunk[span_start:span_end]
        after = chunk[m.end():span_end]
        before = chunk[span_start:m.start()]

        currency = _detect_currency(pre_cur, post_cur, m.group(0))
        if not currency:
            if require_currency:
                continue
            # Без явной валюты не берём числа далеко от метки («оплата в USD ... с 2018 года»)
            # и числа с единицами вроде «2018 года», «300+ проектов», «40 стран».
            if m.start() > 28:
                continue
            if _NON_MONEY_AFTER_RE.match(after):
                continue
            currency = "RUB"
        elif _NON_MONEY_AFTER_RE.match(after) and not pre_cur and (post_cur or "").lower().startswith("р"):
            # Защита от случайного «2018 г.» / «2008 р.»
            continue

        # Если второе число имеет «к/тыс», а первое маленькое («50-100к»),
        # масштабируем и первое тоже.
        if n2_raw and k2 and not k1:
            try:
                if float(n1_raw.replace(",", ".")) < 1000:
                    k1 = k2
            except ValueError:
                pass

        v1 = _to_int(n1_raw, k1)
        v2 = _to_int(n2_raw, k2) if n2_raw else None

        # Год вроде «с 2018 года» без явной валюты не считаем бюджетом.
        if not pre_cur and not post_cur and v1 is not None and 1990 <= v1 <= 2035 and _YEAR_BEFORE_RE.search(before):
            continue

        kind = _detect_kind(around, default_kind)
        if kind == "yearly":
            # Годовые ставки (чаще в международных вакансиях) приводим к месячным,
            # чтобы не плодить лишний тип и не путать с бюджетом проекта.
            if v1:
                v1 = v1 // 12
            if v2:
                v2 = v2 // 12
            kind = "monthly"

        if prefix == "до" and v2 is None:
            low, high = None, v1
        elif prefix == "от" and v2 is None:
            low, high = v1, None
        elif v2 is not None:
            low, high = (v1, v2) if (v1 is not None and v1 <= v2) else (v2, v1)
        else:
            low, high = v1, v1

        check_val = high or low
        if not _sane_amount(check_val, currency, kind):
            continue
        return Budget(min_amount=low, max_amount=high, currency=currency, kind=kind)
    return None


def parse_budget(text: str, *, default_kind: str = "fixed") -> Budget:
    """Извлечь бюджет или ставку из свободного текста объявления."""
    if not text:
        return Budget()

    # Сначала ищем явные поля «Бюджет: ...», «Оплата: ...», «Ставка: ...».
    for m in _BUDGET_LABEL_RE.finditer(text):
        chunk = m.group(1)
        parsed = _parse_chunk(chunk, default_kind=default_kind, require_currency=False)
        if parsed:
            return parsed
        if _NEGOTIABLE_RE.search(chunk):
            return Budget(kind="negotiable")

    # Затем ищем явную сумму с валютой в тексте (первые 1200 символов).
    parsed = _parse_chunk(text[:1200], default_kind=default_kind, require_currency=True)
    if parsed:
        return parsed

    if _NEGOTIABLE_RE.search(text[:1200]):
        return Budget(kind="negotiable")
    return Budget()


def parse_fl_title_budget(title: str) -> tuple[str, Budget]:
    """Убрать хвост «(Бюджет: 10 000 ₽, для всех)» из заголовка FL.ru и вернуть бюджет."""
    m = re.search(r"\s*\(([^()]*Бюджет:[^()]*)\)\s*$", title, re.I)
    if not m:
        clean = re.sub(r"\s*\(для всех\)\s*$", "", title, flags=re.I).strip()
        return clean, Budget()
    clean = title[: m.start()].strip()
    frag = m.group(1)
    parsed = _parse_chunk(frag, default_kind="fixed", require_currency=False)
    if not parsed:
        # Заглушки вроде «Бюджет: 10 ₽» трактуем как договорной бюджет.
        return clean, Budget(kind="negotiable")
    return clean, parsed


def matches_freelance_budget(
    *,
    budget_min: int | None,
    budget_max: int | None,
    budget_currency: str,
    budget_kind: str,
    salary: int | None,
    threshold_min: int | None,
) -> bool:
    """Подходит ли проект под минимальный порог бюджета в рублях.

    - Без порога — подходит всё.
    - Без бюджета или договорной — подходит.
    - Почасовая / дневная ставка — не сравнивается напрямую с порогом проекта (проходит).
    - Не рублёвая валюта — не сравнивается напрямую с рублёвым порогом (проходит).
    - Фиксированный или месячный рублёвый бюджет — сравниваем верхнюю границу (если диапазон).
    """
    if not threshold_min:
        return True
    if budget_kind in ("hourly", "daily", "negotiable"):
        return True
    if (budget_currency or "RUB").upper() != "RUB":
        return True

    effective = budget_max if budget_max is not None else budget_min
    if effective is None:
        effective = salary
    if effective is None:
        return True
    return effective >= threshold_min


def _fmt_num(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def format_budget(
    *,
    budget_min: int | None,
    budget_max: int | None,
    budget_currency: str = "RUB",
    budget_kind: str = "unknown",
    salary: int | None = None,
    is_freelance: bool = False,
) -> str | None:
    """Короткая строка оплаты для дайджеста. None — если показывать нечего."""
    if not is_freelance:
        if salary:
            return f"от {_fmt_num(salary)} ₽"
        return None

    low, high = budget_min, budget_max
    kind = budget_kind or "unknown"
    cur = (budget_currency or "RUB").upper()

    if low is None and high is None:
        if salary:
            low, high, kind, cur = salary, None, "monthly", "RUB"
        else:
            return None

    sym = CURRENCY_SYMBOL.get(cur, cur)
    suffix = {
        "hourly": "/час",
        "daily": "/день",
        "monthly": "/мес",
    }.get(kind, "")

    def money(v: int) -> str:
        if sym in ("$", "€"):
            return f"{sym}{_fmt_num(v)}"
        return f"{_fmt_num(v)} {sym}"

    if low is not None and high is not None:
        if low == high:
            return f"{money(low)}{suffix}"
        if sym in ("$", "€"):
            return f"{sym}{_fmt_num(low)}–{_fmt_num(high)}{suffix}"
        return f"{_fmt_num(low)}–{_fmt_num(high)} {sym}{suffix}"
    if low is not None:
        return f"от {money(low)}{suffix}"
    if high is not None:
        return f"до {money(high)}{suffix}"
    return None
