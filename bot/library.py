"""Бот как личный кабинет покупателя сайта.

Сайт — витрина и оплата. Бот — всё, что после покупки:
  • библиотека: все купленные гайды (с сайта и купленные раньше в боте) в одном месте, файл по кнопке;
  • обновления: администратор выкладывает новую версию PDF и командой /update рассылает её владельцам;
  • новости и скидки: только тем, кто сам согласился (ст. 18 закона «О рекламе»), с отпиской в каждом письме;
  • поддержка: вопрос пользователя уходит администраторам, ответ реплаем возвращается пользователю;
  • бесплатные главы: /start f_<гайд> — глава в чат и ссылка на полную версию.

Рассылки хранятся в базе и переживают перезапуск: каждое письмо отправляется один раз.
"""
import asyncio
import contextlib
import html
import json
import logging
import time
from datetime import datetime, timedelta, timezone

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import BufferedInputFile, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from . import texts

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS tg_files (
    user_id   INTEGER NOT NULL,
    guide_id  TEXT NOT NULL,
    version   TEXT NOT NULL,
    file_id   TEXT NOT NULL,
    PRIMARY KEY (user_id, guide_id)
);
CREATE TABLE IF NOT EXISTS support_map (
    admin_id  INTEGER NOT NULL,
    msg_id    INTEGER NOT NULL,
    user_id   INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (admin_id, msg_id)
);
CREATE TABLE IF NOT EXISTS broadcasts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,           -- update | promo
    guide_id   TEXT,
    note       TEXT,
    src_chat   INTEGER,
    src_msg    INTEGER,
    admin_id   INTEGER NOT NULL,
    state      TEXT NOT NULL,           -- draft | running | done | canceled
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS broadcast_queue (
    bid      INTEGER NOT NULL,
    user_id  INTEGER NOT NULL,
    state    INTEGER NOT NULL DEFAULT 0, -- 0 ждёт, 1 отправлено, 2 бот заблокирован, 3 ошибка
    PRIMARY KEY (bid, user_id)
);
"""
USER_COLUMNS = {"news": "INTEGER", "blocked": "INTEGER NOT NULL DEFAULT 0"}

WAIT, SENT, BLOCKED, FAILED = 0, 1, 2, 3
SEND_RATE = 20              # сообщений в секунду при рассылке (лимит Telegram — около 30)
SUPPORT_WINDOW_SEC = 1800   # после «Поддержка» или ответа администратора сообщения уходят в поддержку
GET_COOLDOWN_SEC = 5        # повторная выдача одного файла не чаще


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _bad_file_id(e: Exception) -> bool:
    t = str(e).lower()
    return "file" in t and ("wrong" in t or "invalid" in t or "identifier" in t)


class Library:
    def __init__(self, shop):
        self.shop = shop
        self.cfg = shop.cfg
        self.db = shop.db
        self.site = shop.site           # продажи на сайте: каталог, экземпляры с водяным знаком
        self.catalog = shop.site.catalog
        self._support: dict[int, float] = {}
        self._last_get: dict[tuple[int, str], float] = {}
        self._free_ids: dict[str, tuple[str, str]] = {}
        self._wake = asyncio.Event()

    async def init(self) -> None:
        await self.db.conn.executescript(SCHEMA)
        async with self.db.conn.execute("PRAGMA table_info(users)") as cur:
            have = {r["name"] for r in await cur.fetchall()}
        for name, ddl in USER_COLUMNS.items():
            if name not in have:
                await self.db.conn.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")

    # ---------- что есть у пользователя ----------
    async def owned(self, user_id: int) -> dict[str, dict]:
        """Гайд → заказ, по которому он куплен (для водяного знака). Порядок — как в каталоге."""
        found: dict[str, dict] = {}
        if "main" in self.catalog.products:
            # гайд, купленный раньше прямо в боте (или выданный администратором)
            row = await self.db._one(
                "SELECT payment_id, paid_at, created_at FROM payments WHERE user_id=? AND status='succeeded' "
                "ORDER BY paid_at LIMIT 1", (user_id,))
            if row:
                found["main"] = {"order_id": row["payment_id"], "paid_at": row["paid_at"], "created_at": row["created_at"]}
        for row in await self.site.purchases_of(user_id):
            for gid in self.site.items_of(row):
                found.setdefault(gid, dict(row))
        order = [g.id for g in self.catalog.guides()]
        return {gid: found[gid] for gid in order if gid in found}

    async def owners(self, guide_id: str) -> list[int]:
        users: set[int] = set()
        if guide_id == "main":
            users |= {r[0] for r in await self.db._all(
                "SELECT DISTINCT user_id FROM payments WHERE status='succeeded'")}
        for row in await self.db._all(
                "SELECT tg_user_id, items FROM site_orders WHERE status='succeeded' AND tg_user_id IS NOT NULL "
                "AND items LIKE ?", (f'%"{guide_id}"%',)):
            with contextlib.suppress(ValueError):
                if guide_id in json.loads(row["items"]):
                    users.add(row["tg_user_id"])
        return sorted(users)

    def title(self, guide_id: str) -> str:
        p = self.catalog.products.get(guide_id)
        return p.title if p else guide_id

    # ---------- выдача ----------
    def _version(self, guide_id: str) -> str:
        st = self.catalog.path_of(guide_id).stat()
        return f"{st.st_size}-{int(st.st_mtime)}-{int(self.cfg.watermark)}"

    def cooldown(self, user_id: int, guide_id: str) -> bool:
        """True — этот файл только что отправляли, повтор пропускаем (двойное нажатие)."""
        now = time.monotonic()
        key = (user_id, guide_id)
        if now - self._last_get.get(key, -GET_COOLDOWN_SEC) < GET_COOLDOWN_SEC:
            return True
        self._last_get[key] = now
        if len(self._last_get) > 20_000:
            self._last_get = {k: v for k, v in self._last_get.items() if now - v < GET_COOLDOWN_SEC}
        return False

    async def send_guide(self, user_id: int, guide_id: str, order: dict, caption: str | None = None) -> None:
        """Экземпляр гайда с водяным знаком заказа. Повторно — по file_id Telegram, без пересборки."""
        caption = caption or self.title(guide_id)
        version = self._version(guide_id)
        row = await self.db._one("SELECT file_id FROM tg_files WHERE user_id=? AND guide_id=? AND version=?",
                                 (user_id, guide_id, version))
        if row:
            try:
                await self.shop.bot.send_document(user_id, row["file_id"], caption=caption)
                return
            except TelegramBadRequest as e:
                if not _bad_file_id(e):
                    raise
                log.warning("Сохранённый файл %s для %s устарел: %s", guide_id, user_id, e)
        data, filename = await self.site.stamped(order, guide_id)
        msg = await self.shop.bot.send_document(user_id, BufferedInputFile(data, filename=filename), caption=caption)
        file_id = getattr(getattr(msg, "document", None), "file_id", None)
        if file_id:
            await self.db._write(
                "INSERT INTO tg_files (user_id, guide_id, version, file_id) VALUES (?,?,?,?) "
                "ON CONFLICT(user_id, guide_id) DO UPDATE SET version=excluded.version, file_id=excluded.file_id",
                (user_id, guide_id, version, file_id))

    # ---------- бесплатные главы ----------
    def free_path(self, guide_id: str):
        p = self.catalog.products.get(guide_id)
        if p is None or p.kind != "guide" or not p.active:
            return None
        path = self.cfg.free_dir / f"{guide_id}.pdf"
        return path if path.is_file() else None

    def free_guides(self) -> list:
        return [g for g in self.catalog.guides() if g.active and self.free_path(g.id)]

    async def send_free(self, user_id: int, guide_id: str) -> bool:
        path = self.free_path(guide_id)
        if path is None:
            return False
        title = self.title(guide_id)
        st = path.stat()
        version = f"{st.st_size}-{int(st.st_mtime)}"
        kb = self.buy_kb(guide_id)
        cached = self._free_ids.get(guide_id)
        if cached and cached[0] == version:
            try:
                await self.shop.bot.send_document(user_id, cached[1], caption=texts.FREE_CAPTION.format(title=html.escape(title)),
                                                  reply_markup=kb)
                return True
            except TelegramBadRequest as e:
                if not _bad_file_id(e):
                    raise
        msg = await self.shop.bot.send_document(
            user_id, FSInputFile(path, filename=f"{title} — первая глава.pdf"),
            caption=texts.FREE_CAPTION.format(title=html.escape(title)), reply_markup=kb)
        file_id = getattr(getattr(msg, "document", None), "file_id", None)
        if file_id:
            self._free_ids[guide_id] = (version, file_id)
        return True

    def guide_url(self, guide_id: str) -> str:
        return f"{self.cfg.site_url}/guides/{guide_id}/"

    def buy_kb(self, guide_id: str) -> InlineKeyboardMarkup | None:
        if not self.cfg.site_url:
            return None
        return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text=texts.BTN_FULL_VERSION, url=self.guide_url(guide_id))]])

    # ---------- новости и скидки ----------
    async def news_state(self, user_id: int) -> int | None:
        row = await self.db._one("SELECT news FROM users WHERE user_id=?", (user_id,))
        return row["news"] if row else None

    async def set_news(self, user_id: int, on: bool) -> None:
        await self.db._write("UPDATE users SET news=? WHERE user_id=?", (int(on), user_id))

    async def mark_alive(self, user_id: int) -> None:
        """Пользователь снова пишет боту — значит, он его не блокирует."""
        await self.db._write("UPDATE users SET blocked=0 WHERE user_id=? AND blocked<>0", (user_id,))

    # ---------- поддержка ----------
    def open_support(self, user_id: int, seconds: int = SUPPORT_WINDOW_SEC) -> None:
        self._support[user_id] = time.monotonic() + seconds
        if len(self._support) > 10_000:
            now = time.monotonic()
            self._support = {k: v for k, v in self._support.items() if v > now}

    def close_support(self, user_id: int) -> None:
        self._support.pop(user_id, None)

    def in_support(self, user_id: int) -> bool:
        return self._support.get(user_id, 0) > time.monotonic()

    async def to_support(self, user, chat_id: int, message_id: int) -> bool:
        """Копия сообщения пользователя каждому администратору. False — администраторов нет."""
        if not self.cfg.admin_ids:
            return False
        owned = await self.owned(user.id)
        who = f"@{user.username}" if user.username else (user.first_name or "без имени")
        header = texts.SUPPORT_TO_ADMIN.format(
            who=html.escape(who), user_id=user.id,
            owned=html.escape(", ".join(self.title(g) for g in owned) or "нет покупок"))
        delivered = False
        for admin in self.cfg.admin_ids:
            try:
                head = await self.shop.bot.send_message(admin, header)
                copy = await self.shop.bot.copy_message(admin, chat_id, message_id, reply_to_message_id=head.message_id)
            except Exception as e:
                log.warning("Поддержка: не удалось переслать администратору %s: %s", admin, e)
                continue
            delivered = True
            for mid in (head.message_id, getattr(copy, "message_id", None)):
                if mid:
                    await self.db._write(
                        "INSERT OR REPLACE INTO support_map (admin_id, msg_id, user_id, created_at) VALUES (?,?,?,?)",
                        (admin, mid, user.id, _iso(_now())))
        return delivered

    async def support_user_for(self, admin_id: int, msg_id: int) -> int | None:
        row = await self.db._one("SELECT user_id FROM support_map WHERE admin_id=? AND msg_id=?", (admin_id, msg_id))
        return row["user_id"] if row else None

    async def answer_user(self, user_id: int, admin_chat: int, message_id: int) -> None:
        await self.shop.bot.send_message(user_id, texts.SUPPORT_ANSWER_HEAD)
        await self.shop.bot.copy_message(user_id, admin_chat, message_id)
        self.open_support(user_id)   # ответ пользователя тоже уйдёт в поддержку

    # ---------- рассылки ----------
    async def audience(self, kind: str, guide_id: str | None) -> list[int]:
        if kind == "update":
            users = await self.owners(guide_id)
            blocked = {r[0] for r in await self.db._all("SELECT user_id FROM users WHERE blocked=1")}
            return [u for u in users if u not in blocked]
        return [r[0] for r in await self.db._all("SELECT user_id FROM users WHERE news=1 AND blocked=0 ORDER BY user_id")]

    async def draft(self, kind: str, admin_id: int, *, guide_id: str | None = None, note: str = "",
                    src_chat: int | None = None, src_msg: int | None = None) -> tuple[int, int]:
        """Черновик рассылки: (номер, сколько получателей). Отправка — после подтверждения."""
        async with self.db.transaction() as conn:
            cur = await conn.execute(
                "INSERT INTO broadcasts (kind, guide_id, note, src_chat, src_msg, admin_id, state, created_at) "
                "VALUES (?,?,?,?,?,?, 'draft', ?)", (kind, guide_id, note, src_chat, src_msg, admin_id, _iso(_now())))
            bid = cur.lastrowid
        return bid, len(await self.audience(kind, guide_id))

    async def start_broadcast(self, bid: int) -> int | None:
        """Подтверждение: фиксируем список получателей. None — рассылки нет или она уже запущена."""
        row = await self.db._one("SELECT * FROM broadcasts WHERE id=?", (bid,))
        if row is None or row["state"] != "draft":
            return None
        users = await self.audience(row["kind"], row["guide_id"])
        async with self.db.transaction() as conn:
            cur = await conn.execute("UPDATE broadcasts SET state='running' WHERE id=? AND state='draft'", (bid,))
            if cur.rowcount != 1:
                return None
            await conn.executemany("INSERT OR IGNORE INTO broadcast_queue (bid, user_id) VALUES (?, ?)",
                                   [(bid, u) for u in users])
        self._wake.set()
        return len(users)

    async def cancel_broadcast(self, bid: int) -> bool:
        return await self.db._write(
            "UPDATE broadcasts SET state='canceled' WHERE id=? AND state IN ('draft', 'running')", (bid,)) == 1

    async def run_broadcasts(self) -> None:
        """Фоновая отправка. Каждое письмо отмечается в базе — после перезапуска рассылка продолжается."""
        last_cleanup = 0.0
        while True:
            if time.monotonic() - last_cleanup > 6 * 3600:
                last_cleanup = time.monotonic()
                with contextlib.suppress(Exception):
                    await self.cleanup()
            try:
                busy = await self.broadcast_step()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Рассылка: ошибка, повтор через минуту")
                busy = False
                await asyncio.sleep(60)
            if not busy:
                self._wake.clear()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=30)

    async def broadcast_step(self, batch: int = 50) -> bool:
        """Одна порция писем. True — есть что отправлять дальше."""
        row = await self.db._one("SELECT * FROM broadcasts WHERE state='running' ORDER BY id LIMIT 1")
        if row is None:
            return False
        users = [r[0] for r in await self.db._all(
            "SELECT user_id FROM broadcast_queue WHERE bid=? AND state=? LIMIT ?", (row["id"], WAIT, batch))]
        if not users:
            await self._finish(row)
            return True
        for user_id in users:
            if (await self.db._one("SELECT state FROM broadcasts WHERE id=?", (row["id"],)))["state"] != "running":
                return True   # отменили посреди рассылки
            state = await self._deliver_one(row, user_id)
            await self.db._write("UPDATE broadcast_queue SET state=? WHERE bid=? AND user_id=?", (state, row["id"], user_id))
            await asyncio.sleep(1 / SEND_RATE)
        return True

    async def _deliver_one(self, row, user_id: int) -> int:
        for _ in range(3):
            try:
                if row["kind"] == "update":
                    order = (await self.owned(user_id)).get(row["guide_id"])
                    if order is None:
                        return FAILED
                    title = html.escape(self.title(row["guide_id"]))
                    note = f"\n\n{html.escape(row['note'])}" if row["note"] else ""
                    await self.shop.bot.send_message(user_id, texts.UPDATE_NOTE.format(title=title, note=note))
                    await self.send_guide(user_id, row["guide_id"], order, caption=texts.UPDATE_CAPTION.format(title=title))
                else:
                    if await self.news_state(user_id) != 1:
                        return FAILED   # отписался после подтверждения рассылки
                    await self.shop.bot.copy_message(user_id, row["src_chat"], row["src_msg"], reply_markup=self.promo_kb())
                return SENT
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except TelegramForbiddenError:
                await self.db._write("UPDATE users SET blocked=1 WHERE user_id=?", (user_id,))
                return BLOCKED
            except Exception as e:
                log.warning("Рассылка %s: не доставлено %s: %s", row["id"], user_id, e)
                return FAILED
        return FAILED

    def promo_kb(self) -> InlineKeyboardMarkup:
        rows = []
        if self.cfg.site_url:
            rows.append([InlineKeyboardButton(text=texts.BTN_SITE, url=self.cfg.site_url)])
        rows.append([InlineKeyboardButton(text=texts.BTN_NEWS_STOP, callback_data="news:0")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def _finish(self, row) -> None:
        if await self.db._write("UPDATE broadcasts SET state='done' WHERE id=? AND state='running'", (row["id"],)) != 1:
            return
        counts = {s: 0 for s in (SENT, BLOCKED, FAILED)}
        for r in await self.db._all("SELECT state, COUNT(*) FROM broadcast_queue WHERE bid=? GROUP BY state", (row["id"],)):
            counts[r[0]] = r[1]
        with contextlib.suppress(Exception):
            await self.shop.bot.send_message(row["admin_id"], texts.ADMIN_BROADCAST_DONE.format(
                bid=row["id"], sent=counts[SENT], blocked=counts[BLOCKED], failed=counts[FAILED]))

    async def stats(self) -> dict:
        one = lambda sql: self.db._one(sql)  # noqa: E731
        return {
            "news": (await one("SELECT COUNT(*) FROM users WHERE news=1 AND blocked=0"))[0],
            "blocked": (await one("SELECT COUNT(*) FROM users WHERE blocked=1"))[0],
            "linked": (await one("SELECT COUNT(DISTINCT tg_user_id) FROM site_orders WHERE tg_user_id IS NOT NULL"))[0],
            "site_sales": (await one("SELECT COUNT(*) FROM site_orders WHERE status='succeeded' AND is_test=0"))[0],
            "site_revenue": (await one("SELECT COALESCE(SUM(CAST(amount AS REAL)),0) FROM site_orders "
                                       "WHERE status='succeeded' AND is_test=0"))[0],
        }

    async def cleanup(self) -> None:
        """Старые связи «сообщение администратора → пользователь» не нужны дольше месяца."""
        await self.db._write("DELETE FROM support_map WHERE created_at<?", (_iso(_now() - timedelta(days=30)),))
