"""Отправка заранее собранного дайджеста из Redis."""

from __future__ import annotations

from datetime import datetime
import time
from zoneinfo import ZoneInfo

import core
from finderjob import profile as prof
from finderjob import diag, stats, store, tg

MOSCOW = ZoneInfo("Europe/Moscow")
NEWS_DAY = "2026-10-18"
NEWS_URL = "https://t.me/finderjobupdate"


def send_news_invitation(users: list[dict], day: str) -> None:
    """Разовое приглашение после дайджеста; повторный запуск его не дублирует."""
    if day != NEWS_DAY or not NEWS_URL:
        return
    text = (
        '<tg-emoji emoji-id="5206607081334906820">✔️</tg-emoji> '
        'Подпишись на новостной канал Finder Job, чтобы быть в курсе '
        'обновлений и новых функций.'
    )
    keyboard = [[{
        "text": "FinderJob",
        "url": NEWS_URL,
        "icon_custom_emoji_id": "5875465628285931233",
    }]]
    for user in users:
        chat_id = user["chat_id"]
        if not store.delivery_sent(chat_id, day):
            continue
        claim = store.claim_delivery(chat_id, f"{day}:news")
        if not claim:
            continue
        try:
            tg.send(chat_id, text, keyboard)
            store.finish_delivery(chat_id, f"{day}:news", claim, True)
        except Exception as exc:
            print(f"  ! приглашение не доставлено {chat_id}: {exc}")
            store.finish_delivery(chat_id, f"{day}:news", claim, False)


def moscow_day() -> str:
    return datetime.now(MOSCOW).date().isoformat()


# Рассылать можно только в дневном окне по Москве. Замок «раз в день» держится
# на дате по Москве, а она переворачивается в полночь — в 21:00 UTC. Поэтому
# запуск, опоздавший до ночи (у GitHub расписание плавает на часы), попадал
# уже в следующие московские сутки: 23:06 UTC 02.11 — это 02:06 МСК 03.11,
# для замка новый день, и бот слал завтрашний дайджест за семь часов до срока
# (02.11.2026 так и вышло — пришёл в 06:06 по Бангкоку). Окно это закрывает:
# штатная отправка в 09:00, догоняющие до 16:37, всё остальное — не время.
SEND_FROM_HOUR = 9
SEND_TO_HOUR = 20


def send_window_open() -> bool:
    return SEND_FROM_HOUR <= datetime.now(MOSCOW).hour < SEND_TO_HOUR


def send_window_note() -> str:
    now = datetime.now(MOSCOW)
    return (f"Сейчас {now:%H:%M} МСК — вне окна рассылки "
            f"({SEND_FROM_HOUR:02d}:00–{SEND_TO_HOUR:02d}:00), не отправляю.")


def deliver(user: dict, vacancies: list, cap: int = 0,
            dry_run: bool = False, claim: str | None = None,
            track: bool = True,
            metrics: dict | None = None) -> int:
    """Применить текущий профиль и отправить одному подписчику."""
    prof.migrate(user["profile"])
    passed, rejected = core.apply_filters(vacancies, prof.to_filters(user["profile"]))
    seen = user.get("seen") or {}
    seen_fp = user.get("seen_fp") or {}
    unseen = core.only_new(passed, seen, seen_fp)
    already_seen = len(passed) - len(unseen)
    fresh = core.cap_source(unseen)
    tail = 0
    if cap and len(fresh) > cap:
        fresh.sort(key=lambda v: v.posted_at, reverse=True)
        fresh, tail = fresh[:cap], len(fresh) - cap

    beta = core.is_beta(user.get("chat_id"))
    prefer_fl = prof.is_freelance_only(user["profile"])
    pages = core.build_pages(
        fresh, prof.roles_of(user["profile"]), beta=beta, prefer_freelance=prefer_fl
    )
    if tail:
        pages[-1] += (
            f"\n\nЕщё {tail} " + core._plural(tail)
            + " — пришлю в следующие дни, чтобы не заваливать одним сообщением."
        )
    digest = pages[0]
    label = user.get("username") or user["chat_id"]
    reasons_with_seen = dict(rejected)
    if already_seen:
        reasons_with_seen["already_seen"] = already_seen
    breakdown = ", ".join(
        f"{core.REASONS.get(k, 'уже доставлено' if k == 'already_seen' else k)} {v}"
        for k, v in sorted(reasons_with_seen.items())
    )
    fl_fresh = sum(1 for v in fresh if v.employment in ("freelance", "both"))
    age = diag.delivery_age_stats(fresh)
    extra_fl = f" (из них фриланс/проект: {fl_fresh})" if prof.wants_freelance(user["profile"]) else ""
    print(f"\n--- {label}: подошло {len(passed)}, из них новых {len(fresh)}{extra_fl}")
    if breakdown:
        print(f"    отсеяно: {breakdown}")
    if fresh:
        print(f"    возраст при доставке: {diag.format_age_stats(age)}")
    print(core.to_plain(digest))
    if metrics is not None:
        metrics["passed"] = metrics.get("passed", 0) + len(passed)
        metrics["already_seen"] = metrics.get("already_seen", 0) + already_seen
        metrics["delivered"] = metrics.get("delivered", 0) + len(fresh)
        metrics["freelance_delivered"] = metrics.get("freelance_delivered", 0) + fl_fresh
        rej_acc = metrics.setdefault("rejected", {})
        for k, v in reasons_with_seen.items():
            rej_acc[k] = rej_acc.get(k, 0) + v
        metrics.setdefault("delivered_items", []).extend(fresh)
    if dry_run:
        return len(fresh)

    store.save_digest(user["chat_id"], pages)
    msg_id = tg.send(user["chat_id"], digest, core.digest_keyboard(0, len(pages), beta=beta))
    if claim:
        # Ставим отметку сразу после ответа Telegram: ошибки пагинации, статистики
        # или сохранения seen не должны превращаться в повторное сообщение.
        store.finish_delivery(user["chat_id"], moscow_day(), claim, True)
    if beta and isinstance(msg_id, int):
        try:
            store.save_digest_for_message(user["chat_id"], msg_id, pages)
        except Exception as exc:
            print(f"  ! не сохранены страницы пагинации {user['chat_id']}:{msg_id}: {exc}")
    if track:
        stats.track("digest_sent")
        stats.track("vacancies_sent", len(fresh))
        if fl_fresh:
            stats.track("freelance_sent", fl_fresh)

    today = moscow_day()
    for vacancy in fresh:
        seen[vacancy.id] = today
        if core._uses_fp_dedupe(vacancy):
            seen_fp[core.fingerprint_key(vacancy)] = today
    user["seen"] = core.trim_seen(seen)
    if seen_fp:
        user["seen_fp"] = core.trim_seen(seen_fp)
    store.save_user(user)
    return len(fresh)


def send_prepared() -> tuple[int, int]:
    """Отправить только сегодняшний запас; старый запас не рассылать."""
    started = time.monotonic()
    if not send_window_open():
        print(send_window_note())
        return 0, 0
    today = moscow_day()
    rows, collected_at = store.load_pool()
    if collected_at != today or not rows:
        raise RuntimeError(f"Нет подготовленных вакансий за {today}")
    vacancies = core.fill_grades(core.from_rows(rows))
    users = store.all_users()
    import json
    from pathlib import Path
    config = json.loads((Path(__file__).parent.parent / "config.json").read_text("utf-8"))
    sent_users = sent_vacancies = 0
    for user in users:
        chat_id = user["chat_id"]
        claim = store.claim_delivery(chat_id, today)
        if not claim:
            continue
        user_lock = store.acquire_user_lock(chat_id)
        if not user_lock:
            store.finish_delivery(chat_id, today, claim, False)
            print(f"  ! профиль {chat_id} занят параллельной отправкой — повторим позже")
            continue
        try:
            current_user = store.load_user(chat_id) or user
            count = deliver(current_user, vacancies, config.get("max_per_digest", 0),
                            claim=claim, track=False)
        except Exception as exc:
            print(f"  ! не доставлено {chat_id}: {exc}")
            # finish_delivery(False) через Lua-скрипт снимет замок только если
            # deliver() ещё не успел перевести его в 'sent'.
            try:
                store.finish_delivery(chat_id, today, claim, False)
            except Exception as lock_exc:
                print(f"  ! не удалось снять замок {chat_id}: {lock_exc}")
            continue
        finally:
            try:
                store.release_user_lock(chat_id, user_lock)
            except Exception as lock_exc:
                print(f"  ! не удалось снять user_lock {chat_id}: {lock_exc}")
        sent_users += 1
        sent_vacancies += count
    if sent_users:
        stats.track("digest_sent", sent_users, today)
        stats.track("vacancies_sent", sent_vacancies, today)
    store.mark_sent(today)
    send_news_invitation(users, today)
    elapsed = round(time.monotonic() - started, 1)
    print(f"Отправлено подписчикам: {sent_users}; вакансий: {sent_vacancies} (за {elapsed}с)")
    return sent_users, sent_vacancies
