#!/usr/bin/env python3
"""Лёгкий дневной сбор и доставка новых фриланс-проектов (beta).

Запускается по расписанию в 14:00 и 19:00 МСК отдельным GitHub Actions workflow
(09:00 остаётся за основным daily.yml).

Инварианты:
- Только beta-пользователи с режимом employment in ('freelance', 'both').
- Только быстрые проектные источники (fl, kwork, workspace, remotive, telegram,
  hh?employment=project) — без тяжёлого hirehi и корпоративных досок.
- Единая история доставки (user['seen'] + user['seen_fp']) и дедупликация
  с основным утренним дайджестом.
- Идемпотентность повторных и параллельных запусков (claim_delivery по слоту +
  user_lock на обновление seen).
- При отсутствии новых проектов пользователю ничего не отправляется.
- Сохраняются существующий компактный формат дайджеста, группировка и пагинация
  (привязана к message_id, не перетирает утренний дайджест).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT))

import core  # noqa: E402
from finderjob import daily, diag, stats, store, taxonomy  # noqa: E402
from finderjob import profile as prof  # noqa: E402
from sources import fl, hh, kwork, remotive, telegram, workspace  # noqa: E402

# Окна доставки по МСК для расписания: 14:00 (слот 14) и 19:00 (слот 19).
# Допускаем задержку cron GitHub Actions, но закрываем ночные часы.
ALLOWED_FROM_HOUR = 13
ALLOWED_TO_HOUR = 22

# Источники lightweight-прогона (быстрые проектные площадки).
LIGHTWEIGHT_SOURCES = (
    ("fl.ru", "fl", fl),
    ("kwork", "kwork", kwork),
    ("workspace", "workspace", workspace),
    ("remotive", "remotive", remotive),
    ("telegram", "telegram", telegram),
    ("hh (проекты)", "hh", hh),
)


def resolve_slot(raw_slot: str | None = None, now_msk: datetime | None = None) -> str:
    """Определить идентификатор слота ('14' или '19') по аргументу или часу МСК."""
    if raw_slot and raw_slot != "auto":
        return raw_slot
    now = now_msk or datetime.now(daily.MOSCOW)
    return "14" if now.hour < 17 else "19"


def window_open(now_msk: datetime | None = None) -> bool:
    now = now_msk or datetime.now(daily.MOSCOW)
    return ALLOWED_FROM_HOUR <= now.hour < ALLOWED_TO_HOUR


def freelance_filters_for(profile: dict) -> dict:
    """Проектные фильтры пользователя (в т.ч. для режима both в дневных слотах)."""
    return {
        "employment": ["freelance"],
        "grades": [],
        "roles": prof.roles_of(profile),
        "sources": profile.get("sources") or [],
        "salary_min": None,
        "salary_max": None,
        "freelance_budget_min": profile.get("freelance_budget_min"),
        "work_formats": {
            "remote": True,
            "hybrid": True,
            "office": True,
            "regions": [],
        },
    }


def collect_freelance(
    roles: list[str],
    config: dict,
    *,
    days: int | None = None,
    limit: int | None = None,
) -> tuple[list[core.Vacancy], list[diag.SourceDiag], dict[str, int]]:
    """Собрать проектные объявления с быстрых источников и вернуть (projects, diags, by_source_raw)."""
    routes = taxonomy.plan(roles)
    windows = config.get("lookback_days_by_source") or {}
    caps = config.get("max_pages_by_source") or {}
    default_days = days or 7
    since_default = (date.today() - timedelta(days=default_days)).isoformat()

    raw_projects: list[core.Vacancy] = []
    source_diags: list[diag.SourceDiag] = []
    collected_by_source: dict[str, int] = {}

    for name, key, source in LIGHTWEIGHT_SOURCES:
        plan = routes.get(key)
        if not plan:
            continue
        own = days or windows.get(key)
        start = (date.today() - timedelta(days=own)).isoformat() if own else since_default

        if key == "hh":
            found, sd = diag.run_source(
                key,
                lambda s=source, st=start, lim=limit or caps.get(key), pl=plan: (
                    s.collect(st, limit=lim, routes=[], freelance_routes=pl, fulltime=False)
                ),
            )
        else:
            found, sd = diag.run_source(
                key,
                lambda s=source, st=start, lim=limit or caps.get(key), pl=plan: (
                    s.collect(st, limit=lim, routes=pl)
                ),
            )

        # Из смешанных источников (telegram, hh) оставляем строго проектные и актуальные.
        projects = [
            v for v in found
            if (v.employment or "fulltime") in ("freelance", "both") and core.is_active(v)
        ]
        sd.items = len(projects)
        if len(projects) == 0 and sd.status == diag.STATUS_OK:
            sd.status = diag.STATUS_EMPTY
            sd.detail = f"0 проектных из {len(found)} записей"
        source_diags.append(sd)
        collected_by_source[key] = len(projects)
        note = f"окно {own}д" if own else ""
        print(diag.format_source_line(name, sd, note=note))
        raw_projects.extend(projects)

    deduped = core.dedupe(core.fill_grades(raw_projects))
    # Повторная проверка актуальности после склейки (на случай подтянутого expires_at).
    deduped = [v for v in deduped if core.is_active(v)]
    return deduped, source_diags, collected_by_source


def deliver_freelance(
    user: dict,
    projects: list[core.Vacancy],
    *,
    day: str,
    slot: str,
    cap: int = 0,
    dry_run: bool = False,
    metrics: dict | None = None,
) -> int:
    """Отфильтровать и доставить только новые фриланс-проекты одному beta-пользователю.

    При отсутствии новых объявлений ничего не отправляет и возвращает 0.
    """
    chat_id = user["chat_id"]
    if not core.is_beta(chat_id) or not prof.wants_freelance(user["profile"]):
        return 0

    slot_key = f"{day}:fl:{slot}"
    claim: str | None = None
    user_lock: str | None = None

    if not dry_run:
        claim = store.claim_delivery(chat_id, slot_key)
        if not claim:
            print(f"--- {user.get('username') or chat_id}: слот {slot_key} уже обработан или занят, пропуск")
            return 0
        user_lock = store.acquire_user_lock(chat_id)
        if not user_lock:
            store.finish_delivery(chat_id, slot_key, claim, False)
            print(f"--- {user.get('username') or chat_id}: профиль занят параллельной отправкой, пропуск")
            return 0

    try:
        current = (store.load_user(chat_id) or user) if not dry_run else user
        prof.migrate(current["profile"])
        rules = freelance_filters_for(current["profile"])
        passed, rejected = core.apply_filters(projects, rules)
        seen = current.get("seen") or {}
        seen_fp = current.get("seen_fp") or {}
        unseen = core.only_new(passed, seen, seen_fp)
        already_seen = len(passed) - len(unseen)

        fresh = list(unseen)
        tail = 0
        if cap and len(fresh) > cap:
            fresh.sort(key=lambda v: (v.published_ts or v.posted_at), reverse=True)
            fresh, tail = fresh[:cap], len(fresh) - cap

        reasons_with_seen = dict(rejected)
        if already_seen:
            reasons_with_seen["already_seen"] = already_seen

        label = current.get("username") or chat_id
        breakdown = ", ".join(
            f"{core.REASONS.get(k, 'уже доставлено' if k == 'already_seen' else k)} {v}"
            for k, v in sorted(reasons_with_seen.items())
        )
        print(f"\n--- {label} (слот {slot}): подошло {len(passed)}, новых {len(fresh)}")
        if breakdown:
            print(f"    отсеяно: {breakdown}")

        if metrics is not None:
            metrics["after_filter"] = metrics.get("after_filter", 0) + len(passed)
            metrics["already_seen"] = metrics.get("already_seen", 0) + already_seen
            rej_acc = metrics.setdefault("rejected", {})
            for k, v in reasons_with_seen.items():
                rej_acc[k] = rej_acc.get(k, 0) + v

        if not fresh:
            print("    новых проектов нет — сообщение не отправляю")
            if not dry_run and claim:
                store.finish_delivery(chat_id, slot_key, claim, False)
            return 0

        age = diag.delivery_age_stats(fresh)
        print(f"    возраст при доставке: {diag.format_age_stats(age)}")

        pages = core.build_pages(
            fresh,
            prof.roles_of(current["profile"]),
            beta=True,
            prefer_freelance=True,
        )
        if tail:
            pages[-1] += (
                f"\n\nЕщё {tail} " + core._plural(tail)
                + " — пришлю в следующие запуски, чтобы не заваливать одним сообщением."
            )
        digest = pages[0]
        print(core.to_plain(digest))

        if metrics is not None:
            metrics["delivered"] = metrics.get("delivered", 0) + len(fresh)
            metrics["delivered_users"] = metrics.get("delivered_users", 0) + 1
            metrics.setdefault("delivered_items", []).extend(fresh)

        if dry_run:
            return len(fresh)

        from finderjob import tg
        sent_ok = False
        msg_id = tg.send(chat_id, digest, core.digest_keyboard(0, len(pages), beta=True))
        sent_ok = True
        if claim:
            # Фиксируем доставку сразу после ответа Telegram: последующие сбои
            # сохранения пагинации или профиля не должны вызывать повторную отправку.
            store.finish_delivery(chat_id, slot_key, claim, True)
        if isinstance(msg_id, int):
            try:
                store.save_digest_for_message(chat_id, msg_id, pages)
            except Exception as exc:
                print(f"  ! не сохранены страницы пагинации {chat_id}:{msg_id}: {exc}")

        for vacancy in fresh:
            seen[vacancy.id] = day
            seen_fp[core.fingerprint_key(vacancy)] = day
        current["seen"] = core.trim_seen(seen)
        current["seen_fp"] = core.trim_seen(seen_fp)
        store.save_user(current)
        return len(fresh)
    except Exception:
        if not dry_run and claim and not locals().get("sent_ok"):
            try:
                store.finish_delivery(chat_id, slot_key, claim, False)
            except Exception as exc:
                print(f"  ! не удалось снять замок слота {slot_key}: {exc}")
        raise
    finally:
        if not dry_run and user_lock:
            try:
                store.release_user_lock(chat_id, user_lock)
            except Exception as exc:
                print(f"  ! не удалось снять user_lock {chat_id}: {exc}")


def build_quality_dump(projects: list[core.Vacancy]) -> dict:
    """Срез классификации по всем 7 направлениям для ручной оценки качества (без ПДн)."""
    all_roles = taxonomy.all_role_keys()
    by_dir: dict[str, list[str]] = {}
    for role in all_roles:
        by_dir.setdefault(role.partition(".")[0], []).append(role)

    accepted_by_dir: dict[str, list[dict]] = {d: [] for d in by_dir}
    rejected_all: list[dict] = []

    for v in projects:
        matched_any = False
        row = {
            "id": v.id,
            "source": v.source,
            "title": v.title,
            "company": v.company,
            "employment": v.employment,
            "employment_kind": v.employment_kind,
            "budget_min": v.budget_min,
            "budget_max": v.budget_max,
            "budget_currency": v.budget_currency,
            "budget_kind": v.budget_kind,
            "category": v.category,
            "posted_at": v.posted_at,
            "published_ts": v.published_ts,
            "expires_at": v.expires_at,
            "url": v.url,
            "description": v.description[:280],
        }
        for d, d_roles in by_dir.items():
            matched_role = taxonomy.match_vacancy(v, d_roles, for_freelance=True)
            if matched_role:
                matched_any = True
                accepted_by_dir[d].append({**row, "matched_role": matched_role})
        if not matched_any:
            rejected_all.append(row)

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_unique_projects": len(projects),
        "accepted_counts": {d: len(items) for d, items in accepted_by_dir.items()},
        "rejected_count": len(rejected_all),
        "accepted_by_direction": accepted_by_dir,
        "rejected": rejected_all,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Лёгкий дневной сбор фриланс-проектов (beta)")
    parser.add_argument("--slot", default="auto", choices=["auto", "14", "19"],
                        help="слот запуска МСК (14 или 19)")
    parser.add_argument("--dry-run", action="store_true",
                        help="собрать и показать результат без отправки и записи в Redis")
    parser.add_argument("--force-window", action="store_true",
                        help="игнорировать дневное окно МСК (для ручных запусков)")
    parser.add_argument("--all-roles", action="store_true",
                        help="собрать все 7 направлений (для аудита качества при --dry-run)")
    parser.add_argument("--days", type=int, help="переопределить окно сбора в днях")
    parser.add_argument("--limit", type=int, help="ограничить число записей на источник")
    parser.add_argument("--dump-json", type=str, help="сохранить срез качества в JSON-файл")
    args = parser.parse_args()

    from main import load_env
    load_env()

    started = time.monotonic()
    now_msk = datetime.now(daily.MOSCOW)
    today = now_msk.date().isoformat()
    slot = resolve_slot(args.slot, now_msk)

    print(f"=== Freelance sync (beta): {now_msk:%Y-%m-%d %H:%M} МСК, слот {slot}, dry_run={args.dry_run} ===")

    if not args.dry_run and not args.force_window and not window_open(now_msk):
        print(
            f"Сейчас {now_msk:%H:%M} МСК — вне дневного окна фриланса "
            f"({ALLOWED_FROM_HOUR:02d}:00–{ALLOWED_TO_HOUR:02d}:00), выхожу."
        )
        return 0

    config = json.loads((ROOT / "config.json").read_text("utf-8"))

    if args.all_roles and args.dry_run:
        beta_users: list[dict] = []
        wanted_roles = taxonomy.all_role_keys()
        print(f"Режим аудита всех направлений: ролей {len(wanted_roles)}")
    else:
        users = store.all_users()
        beta_users = [
            u for u in users
            if core.is_beta(u.get("chat_id")) and prof.wants_freelance(u["profile"])
        ]
        print(f"Всего подписчиков: {len(users)}; beta с фрилансом: {len(beta_users)}")
        if not beta_users:
            print("Нет beta-подписчиков с фриланс-режимом — источники не обходим.")
            return 0
        wanted_roles = sorted({
            role for u in beta_users for role in prof.roles_of(u["profile"])
        })
        if args.all_roles:
            wanted_roles = taxonomy.all_role_keys()

    projects, source_diags, collected_by_source = collect_freelance(
        wanted_roles, config, days=args.days, limit=args.limit
    )
    collected_total = sum(collected_by_source.values())
    unique_total = len(projects)

    source_errors = [
        f"{sd.source}:{sd.status}" + (f"({sd.detail})" if sd.detail else "")
        for sd in source_diags
        if sd.status not in (diag.STATUS_OK, diag.STATUS_EMPTY)
    ]

    print(
        f"\nСобрано фриланс-проектов: {collected_total} → уникальных: {unique_total} "
        f"(склеено: {collected_total - unique_total})"
    )
    if collected_by_source:
        src_str = ", ".join(f"{k}: {c}" for k, c in sorted(collected_by_source.items(), key=lambda x: -x[1]))
        print(f"По источникам: {src_str}")
    if source_errors:
        print(f"Ошибки источников ({len(source_errors)}): " + "; ".join(source_errors))

    if args.dump_json:
        dump = build_quality_dump(projects)
        dump["sources"] = [sd.to_dict() for sd in source_diags]
        Path(args.dump_json).write_text(
            json.dumps(dump, ensure_ascii=False, indent=2), "utf-8"
        )
        print(f"Срез качества сохранён в {args.dump_json}")

    if not args.dry_run and projects:
        try:
            added_pool = store.merge_pool(core.to_rows(projects), today)
            if added_pool:
                print(f"Подмешано в сегодняшний пул: +{added_pool}")
        except Exception as exc:
            print(f"  ! не удалось подмешать проекты в пул: {exc}")

    metrics: dict = {}
    for user in beta_users:
        try:
            deliver_freelance(
                user,
                projects,
                day=today,
                slot=slot,
                cap=config.get("max_per_digest", 0),
                dry_run=args.dry_run,
                metrics=metrics,
            )
        except Exception as exc:
            print(f"  ! не доставлено {user.get('chat_id')}: {exc}")

    elapsed = round(time.monotonic() - started, 1)
    delivered_items = metrics.get("delivered_items") or []
    age_stats = diag.delivery_age_stats(delivered_items)

    summary = {
        "slot": slot,
        "finished_at": datetime.now(daily.MOSCOW).strftime("%Y-%m-%d %H:%M МСК"),
        "duration_sec": elapsed,
        "collected_by_source": collected_by_source,
        "collected_total": collected_total,
        "unique_total": unique_total,
        "after_filter_total": metrics.get("after_filter", 0),
        "already_seen_total": metrics.get("already_seen", 0),
        "delivered_total": metrics.get("delivered", 0),
        "delivered_users": metrics.get("delivered_users", 0),
        "rejection_reasons": metrics.get("rejected") or {},
        "sources": [sd.to_dict() for sd in source_diags],
        "source_errors": source_errors,
        "delivery_age": age_stats,
    }

    print(
        f"\n=== Итог запуска ({elapsed}с) ===\n"
        f"  собрано: {collected_total} | уникальных: {unique_total} | "
        f"после фильтра: {summary['after_filter_total']} | "
        f"уже доставлено: {summary['already_seen_total']} | "
        f"доставлено: {summary['delivered_total']} (пользователям: {summary['delivered_users']})\n"
        f"  причины отсева: {summary['rejection_reasons']}\n"
        f"  возраст при доставке: {diag.format_age_stats(age_stats)}\n"
        f"  ошибки источников: {len(source_errors)}"
    )

    if not args.dry_run:
        stats.track("freelance_runs", 1, today)
        if summary["delivered_users"]:
            stats.track("freelance_digest_sent", summary["delivered_users"], today)
        if summary["delivered_total"]:
            stats.track("freelance_sent", summary["delivered_total"], today)
        store.save_diag("freelance", summary)
    else:
        print("dry-run: ничего не отправлено, Redis не изменён")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
