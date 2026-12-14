"""Хранилище профилей — Upstash Redis по HTTP.

Redis выбран не ради скорости, а ради того, что к нему можно ходить обычным
HTTP-запросом. Значит, и вебхук на Vercel, и ежедневный прогон в GitHub Actions
читают одни и те же данные, не таща за собой ни одной зависимости.
"""

from __future__ import annotations

import json
import time
import os
import secrets
import urllib.error
import urllib.request

# Upstash через маркетплейс Vercel кладёт переменные под именами KV_*,
# при ручной установке — под UPSTASH_*. Принимаем оба.
def _clean_url(value: str | None) -> str | None:
    """Значение приезжает из секретов гитхаба и переменных Vercel, где легко
    оставить кавычки или потерять схему при копировании. Чиним молча —
    падать на этом посреди рассылки незачем."""
    if not value:
        return None
    value = value.strip().strip("\"'").rstrip("/")
    if not value:
        return None
    if not value.startswith(("http://", "https://")):
        value = "https://" + value
    return value


def _credentials() -> tuple[str | None, str]:
    """Читаем доступы в момент обращения, а не при импорте: локально .env
    подхватывается уже после того, как модуль загружен."""
    url = _clean_url(
        os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
    )
    token = (
        os.environ.get("KV_REST_API_TOKEN")
        or os.environ.get("UPSTASH_REDIS_REST_TOKEN")
        or ""
    ).strip().strip("\"'")
    return url, token

USERS_KEY = "finderjob:users"
POOL_KEY = "finderjob:pool"
SENT_KEY = "finderjob:sent"
DELIVERY_KEY = "finderjob:delivery"
USER_LOCK_KEY = "finderjob:lock:user"
DIAG_KEY = "finderjob:diag"


class StoreError(RuntimeError):
    pass


TIMEOUT_SEC = 10
TRIES = 3


def _command(*args: object) -> object:
    URL, TOKEN = _credentials()
    if not URL or not TOKEN:
        raise StoreError(
            "Нет доступа к хранилищу: задай KV_REST_API_URL и KV_REST_API_TOKEN"
        )
    if ".upstash.io" not in URL:
        # Самая частая поломка при настройке — адрес и токен вставлены
        # не в свои поля. Говорим об этом прямо, не показывая значений.
        raise StoreError(
            "KV_REST_API_URL не похож на адрес хранилища: ожидается что-то "
            "вида https://xxx.upstash.io. Проверь, не перепутаны ли местами "
            "адрес и токен."
        )
    payload = json.dumps([str(a) for a in args]).encode("utf-8")
    request = urllib.request.Request(
        URL,
        data=payload,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
        },
    )
    # Upstash отвечает не всегда с первого раза: рукопожатие TLS иногда висит
    # до таймаута. Без повторов одна такая заминка роняла рассылку целиком —
    # и не в начале, а на середине списка подписчиков. Все наши команды
    # Большинство команд идемпотентны. Для SET NX повтор может вернуть None
    # после успешной первой попытки; это безопасно — резервный запуск повторит.
    body = None
    for attempt in range(1, TRIES + 1):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SEC) as response:
                body = json.loads(response.read())
            break
        except urllib.error.HTTPError as exc:
            # 5xx — сторона хранилища, её стоит переспросить. 4xx это наша
            # ошибка (токен, синтаксис) — повторять бессмысленно.
            if exc.code >= 500 and attempt < TRIES:
                time.sleep(attempt)
                continue
            raise StoreError(
                f"Хранилище вернуло {exc.code}: {exc.read().decode('utf-8', 'replace')}"
            ) from exc
        except OSError as exc:
            # URLError, обрыв соединения и таймаут рукопожатия — все они OSError.
            if attempt < TRIES:
                time.sleep(attempt)
                continue
            raise StoreError(
                f"Хранилище не ответило за {TRIES} попытки: {exc}"
            ) from exc
    if "error" in body:
        raise StoreError(body["error"])
    return body.get("result")


def _key(chat_id: int | str) -> str:
    return f"finderjob:user:{chat_id}"


def load_user(chat_id: int | str) -> dict | None:
    raw = _command("GET", _key(chat_id))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def save_user(user: dict) -> None:
    chat_id = user["chat_id"]
    _command("SET", _key(chat_id), json.dumps(user, ensure_ascii=False))
    _command("SADD", USERS_KEY, chat_id)


def forget_user(chat_id: int | str) -> None:
    """Отписка. Профиль стираем целиком — хранить настройки человека,
    который ушёл, незачем."""
    _command("DEL", _key(chat_id))
    _command("SREM", USERS_KEY, chat_id)


def save_pool(rows: list[dict], collected_at: str) -> None:
    """Последний собранный список вакансий. Нужен, чтобы бот мог показать
    подборку сразу после мастера: сам он обойти hirehi не успеет —
    это минуты, а у функции секунды."""
    _command(
        "SET",
        POOL_KEY,
        json.dumps({"collected_at": collected_at, "rows": rows}, ensure_ascii=False),
    )


def load_pool() -> tuple[list[dict], str | None]:
    raw = _command("GET", POOL_KEY)
    if not raw:
        return [], None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return [], None
    return data.get("rows") or [], data.get("collected_at")


def merge_pool(rows: list[dict], today: str) -> int:
    """Подмешать свежие записи в сегодняшний запас, не затирая утренний штатный пул.

    Если пул собран не сегодня — ничего не трогаем, чтобы не нарушить проверку
    collected_at == today в send_prepared(). Возвращает число добавленных записей.
    """
    if not rows:
        return 0
    existing, collected_at = load_pool()
    if not existing or collected_at != today:
        return 0
    by_id = {row.get("id"): row for row in existing if row.get("id")}
    added = 0
    for row in rows:
        rid = row.get("id")
        if not rid:
            continue
        if rid not in by_id:
            added += 1
        by_id[rid] = row
    save_pool(list(by_id.values()), today)
    return added


LINKEDIN_KEY = "finderjob:linkedin"


def merge_linkedin(rows: list[dict], keep_days: int = 10) -> int:
    """Копим вакансии LinkedIn между прогонами.

    Ходить туда во время рассылки нельзя: он отвечает на редкие запросы, а
    рассылка идёт сплошняком и ловит 429. Поэтому собираем отдельно и редко,
    складывая найденное в общий запас, — к рассылке он уже накоплен.

    Возвращаем, сколько записей оказалось новыми.
    """
    from datetime import date, timedelta

    old = {row.get("id"): row for row in load_linkedin()}
    before = len(old)
    for row in rows:
        if row.get("id"):
            old[row["id"]] = row

    edge = (date.today() - timedelta(days=keep_days)).isoformat()
    fresh = [row for row in old.values() if (row.get("posted_at") or "") >= edge]

    _command("SET", LINKEDIN_KEY, json.dumps(fresh, ensure_ascii=False),
             "EX", keep_days * 24 * 3600)
    return len(old) - before


def load_linkedin() -> list[dict]:
    raw = _command("GET", LINKEDIN_KEY)
    if not raw:
        return []
    try:
        rows = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return rows if isinstance(rows, list) else []


def save_digest(chat_id: int | str, pages: list[str]) -> None:
    """Страницы последнего дайджеста для кнопок «Далее» и «Назад»."""
    if len(pages) <= 1:
        return
    _command(
        "SET", f"finderjob:digest:{chat_id}",
        json.dumps(pages, ensure_ascii=False), "EX", 7 * 24 * 3600,
    )


def save_digest_for_message(chat_id: int | str, message_id: int | str | None,
                            pages: list[str]) -> None:
    """Привязать страницы к конкретному сообщению, чтобы дневные фриланс-выпуски
    не перезаписывали пагинацию утреннего дайджеста."""
    if not message_id or len(pages) <= 1:
        return
    _command(
        "SET", f"finderjob:digest:{chat_id}:{message_id}",
        json.dumps(pages, ensure_ascii=False), "EX", 7 * 24 * 3600,
    )


def load_digest(chat_id: int | str, message_id: int | str | None = None) -> list[str]:
    raw = None
    if message_id is not None:
        raw = _command("GET", f"finderjob:digest:{chat_id}:{message_id}")
    if not raw:
        raw = _command("GET", f"finderjob:digest:{chat_id}")
    if not raw:
        return []
    try:
        pages = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return pages if isinstance(pages, list) else []


def mark_sent(day: str) -> None:
    """Отметка «за этот день рассылка состоялась». По ней догоняющие запуски
    понимают, что делать нечего, и выходят молча."""
    _command("SET", SENT_KEY, day)


def last_sent() -> str | None:
    """Дата последней состоявшейся рассылки (YYYY-MM-DD) или None."""
    value = _command("GET", SENT_KEY)
    return str(value) if value else None


def claim_delivery(chat_id: int | str, day: str) -> str | None:
    """Занять отправку одному человеку; повторный запуск пропустит его."""
    key = f"{DELIVERY_KEY}:{day}:{chat_id}"
    if _command("GET", key) == "sent":
        return None
    claim = secrets.token_hex(12)
    if _command("SET", key, claim, "EX", 180, "NX") != "OK":
        return None
    return claim


def delivery_sent(chat_id: int | str, day: str) -> bool:
    """Дайджест за указанный день уже принят Telegram."""
    return _command("GET", f"{DELIVERY_KEY}:{day}:{chat_id}") == "sent"


def finish_delivery(chat_id: int | str, day: str, claim: str,
                    sent: bool) -> None:
    key = f"{DELIVERY_KEY}:{day}:{chat_id}"
    # Снимаем только собственную блокировку: протухший запуск не должен
    # стереть новую. После успешной отправки отметка живёт три дня.
    if sent:
        _command("EVAL", """
            if redis.call('GET', KEYS[1]) == ARGV[1] then
                return redis.call('SET', KEYS[1], 'sent', 'EX', 259200)
            end
            return nil
        """, 1, key, claim)
    else:
        _command("EVAL", """
            if redis.call('GET', KEYS[1]) == ARGV[1] then
                return redis.call('DEL', KEYS[1])
            end
            return nil
        """, 1, key, claim)


def mark_delivery_sent(chat_id: int | str, day: str) -> None:
    _command("SET", f"{DELIVERY_KEY}:{day}:{chat_id}", "sent", "EX", 259200)


def acquire_user_lock(chat_id: int | str, ttl: int = 120) -> str | None:
    """Короткая блокировка на время обновления seen пользователя, чтобы
    параллельные запуски основного и фриланс-workflow не перетёрли историю."""
    token = secrets.token_hex(12)
    key = f"{USER_LOCK_KEY}:{chat_id}"
    if _command("SET", key, token, "EX", ttl, "NX") != "OK":
        return None
    return token


def release_user_lock(chat_id: int | str, token: str | None) -> None:
    if not token:
        return
    key = f"{USER_LOCK_KEY}:{chat_id}"
    _command("EVAL", """
        if redis.call('GET', KEYS[1]) == ARGV[1] then
            return redis.call('DEL', KEYS[1])
        end
        return nil
    """, 1, key, token)


def save_diag(kind: str, payload: dict) -> None:
    """Сохранить сводку последнего запуска (daily / freelance) на 14 дней."""
    try:
        _command(
            "SET",
            f"{DIAG_KEY}:{kind}",
            json.dumps(payload, ensure_ascii=False),
            "EX",
            14 * 24 * 3600,
        )
    except Exception:
        pass


def load_diag(kind: str) -> dict | None:
    try:
        raw = _command("GET", f"{DIAG_KEY}:{kind}")
    except Exception:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def all_users() -> list[dict]:
    ids = _command("SMEMBERS", USERS_KEY) or []
    if not ids:
        return []
    # Одна поездка к Redis вместо отдельного GET на каждого подписчика:
    # в 09:00 это заметно сокращает время до первого сообщения.
    raws = _command("MGET", *(_key(chat_id) for chat_id in ids)) or []
    users = []
    for raw in raws:
        if raw:
            try:
                users.append(json.loads(raw))
            except json.JSONDecodeError:
                pass
    return users
