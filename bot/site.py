"""Продажи через сайт.

Путь покупки: сайт присылает POST /api/checkout с идентификатором товара → сервер создаёт заказ и
платёж ЮKassa (сумма — только из каталога на сервере) → покупатель платит на странице ЮKassa →
ЮKassa возвращает его на сайт (страница заказа с секретным токеном) и присылает уведомление →
сервер перепроверяет платёж через API → покупатель скачивает гайды с водяным знаком номера заказа
и может привязать заказ к Telegram-боту, чтобы получать обновления.

Персональные данные на сайте не собираются: заказ определяется случайным токеном. Тот же набор
защит, что и у бота: платёж создаётся с ключом идемпотентности = номер заказа, засчитывается только
после проверки через API (статус, сумма, валюта, магазин, метаданные), перевод в «оплачен» атомарный.
"""
import asyncio
import contextlib
import html
import json
import logging
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from aiogram.types import BufferedInputFile
from aiohttp import web

from . import texts
from .products import Catalog, CatalogError
from .watermark import stamp_pdf
from .yookassa import CANCELED as YK_CANCELED
from .yookassa import PENDING as YK_PENDING
from .yookassa import SUCCEEDED as YK_SUCCEEDED
from .yookassa import WAITING as YK_WAITING
from .yookassa import Payment, YooKassaError

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS site_orders (
    order_id          TEXT PRIMARY KEY,
    token             TEXT NOT NULL UNIQUE,
    client_key        TEXT NOT NULL,
    product_id        TEXT NOT NULL,
    choice            TEXT NOT NULL DEFAULT '',
    items             TEXT NOT NULL,
    title             TEXT NOT NULL,
    amount            TEXT NOT NULL,
    status            TEXT NOT NULL,
    provider_id       TEXT UNIQUE,
    confirmation_url  TEXT,
    is_test           INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,
    paid_at           TEXT,
    checked_at        TEXT,
    consent_at        TEXT NOT NULL,
    tg_user_id        INTEGER,
    downloads         INTEGER NOT NULL DEFAULT 0,
    note              TEXT
);
CREATE INDEX IF NOT EXISTS idx_site_client ON site_orders(client_key, product_id, choice);
CREATE INDEX IF NOT EXISTS idx_site_status ON site_orders(status);
CREATE INDEX IF NOT EXISTS idx_site_tg ON site_orders(tg_user_id);
"""

PENDING, SUCCEEDED, CANCELED, REFUNDED, REVIEW = "pending", "succeeded", "canceled", "refunded", "review"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32}$")
CLIENT_KEY_RE = re.compile(r"^[A-Za-z0-9-]{16,64}$")
LATE_PAYMENT_HOURS = 72
MAX_DOWNLOADS_PER_FILE = 12  # скачиваний на каждый файл заказа: защита от публикации ссылки
CHECKOUT_LIMIT = (20, 600)   # заказов с одного адреса за 10 минут (с запасом для мобильных сетей с общим IP)
CACHE_TTL_HOURS = 72         # экземпляры с водяным знаком хранятся на диске трое суток
ALERT_EVERY_SEC = 3600       # одинаковые предупреждения администратору — не чаще раза в час
STATUS_LIMIT = (90, 60)      # запросов статуса с одного адреса в минуту
SYNC_EVERY_SEC = 4           # страница заказа спрашивает ЮKassa не чаще раза в столько секунд


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _amount(v) -> Decimal | None:
    try:
        return Decimal(str(v)).quantize(Decimal("0.01"))
    except Exception:
        return None


class RateLimiter:
    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self.hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        q = self.hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False
        q.append(now)
        if len(self.hits) > 10000:  # не даём словарю расти бесконечно
            for k in [k for k, v in self.hits.items() if not v][:5000]:
                self.hits.pop(k, None)
        return True


class SiteShop:
    def __init__(self, shop, catalog: Catalog, pay=None):
        self.shop = shop            # Shop бота: конфиг, база, бот, уведомления
        self.cfg = shop.cfg
        self.db = shop.db
        self.pay = pay or shop.pay  # ЮKassa: отдельный магазин сайта или магазин бота
        self.shop_id = self.cfg.site_shop_id
        self.catalog = catalog
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_sync: dict[str, float] = {}
        self._alerted: dict[str, float] = {}
        self.cache_dir = self.cfg.db_path.parent / "cache"

    async def _alert_once(self, key: str, text: str) -> None:
        """Предупреждение администратору без спама: одно и то же — не чаще раза в час."""
        now = time.monotonic()
        last = self._alerted.get(key)
        if last is not None and now - last < ALERT_EVERY_SEC:
            return
        self._alerted[key] = now
        await self.shop._notify_admins(text)

    def max_downloads(self, row) -> int:
        return MAX_DOWNLOADS_PER_FILE * max(1, len(self.items_of(row)))

    async def init(self) -> None:
        await self.db.conn.executescript(SCHEMA)

    def _lock(self, key: str) -> asyncio.Lock:
        if len(self._locks) > 5000:
            for k in [k for k, v in self._locks.items() if not v.locked()]:
                self._locks.pop(k, None)
        return self._locks.setdefault(key, asyncio.Lock())

    # ---------- база ----------
    async def get(self, order_id: str):
        return await self.db._one("SELECT * FROM site_orders WHERE order_id=?", (order_id,))

    async def by_token(self, token: str):
        if not TOKEN_RE.match(token or ""):
            return None
        return await self.db._one("SELECT * FROM site_orders WHERE token=?", (token,))

    async def by_provider(self, provider_id: str):
        return await self.db._one("SELECT * FROM site_orders WHERE provider_id=?", (provider_id,))

    async def _set_status(self, order_id: str, status: str, only_from: tuple[str, ...], note: str | None = None) -> bool:
        marks = ", ".join("?" * len(only_from))
        extra = ", paid_at=?" if status == SUCCEEDED else ""
        params = (status, note) + ((_iso(_now()),) if status == SUCCEEDED else ()) + (order_id, *only_from)
        return await self.db._write(
            f"UPDATE site_orders SET status=?, note=COALESCE(?, note){extra} WHERE order_id=? AND status IN ({marks})",
            params) > 0

    # ---------- оформление ----------
    async def checkout(self, product_id: str, choice: str | None, client_key: str) -> dict:
        """Создаёт заказ и платёж или возвращает уже созданный для этой вкладки покупателя.
        CatalogError — неверный товар; YooKassaError — ЮKassa недоступна (повтор безопасен)."""
        product, items = self.catalog.resolve(product_id, choice)
        missing = [i for i in items if not (p := self.catalog.path_of(i)) or not p.is_file()]
        if missing:
            log.error("Нет файлов для товара %s: %s", product_id, missing)
            await self._alert_once(f"nofile:{product_id}", texts.ADMIN_SITE_NO_FILE.format(product=html.escape(product.title)))
            raise CatalogError("Товар временно недоступен")
        choice = choice or "" if product.choose else ""
        async with self._lock(f"client:{client_key}"):
            row = await self.db._one(
                "SELECT * FROM site_orders WHERE client_key=? AND product_id=? AND choice=? "
                "ORDER BY created_at DESC LIMIT 1", (client_key, product_id, choice))
            if row is not None:
                reused = await self._reuse(row, product.price_str)
                if reused is not None:
                    return reused
            order_id = f"s{await self.db.next_inv_id()}"
            token = secrets.token_urlsafe(24)
            now = _iso(_now())
            await self.db._write(
                """INSERT INTO site_orders (order_id, token, client_key, product_id, choice, items, title, amount,
                       status, is_test, created_at, consent_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (order_id, token, client_key, product_id, choice, json.dumps(items), self._title(product, items),
                 product.price_str, PENDING, int(self.cfg.test_mode), now, now))
            log.info("Сайт: создан заказ %s (%s, %s ₽)", order_id, product_id, product.price)
            url = await self._create_remote(await self.get(order_id))
            return {"order": order_id, "token": token, "status": PENDING, "confirmation_url": url}

    def _title(self, product, items: list[str]) -> str:
        if product.choose:
            extra = [self.catalog.products[i].title for i in items if i not in product.items]
            if extra:
                return f"{product.title}: {', '.join(extra)}"[:200]
        return product.title

    async def _reuse(self, row, price: str) -> dict | None:
        """Повторное нажатие «Оплатить» в той же вкладке: тот же заказ, пока он не оплачен и не устарел."""
        base = {"order": row["order_id"], "token": row["token"]}
        if row["status"] == SUCCEEDED:
            return {**base, "status": SUCCEEDED, "confirmation_url": None}
        if row["status"] != PENDING or _amount(row["amount"]) != _amount(price) \
                or bool(row["is_test"]) != self.cfg.test_mode:
            return None
        age = _now() - datetime.fromisoformat(row["created_at"])
        if age > timedelta(minutes=self.cfg.payment_ttl_min):
            return None
        if not row["provider_id"]:
            try:
                url = await self._create_remote(row)
            except YooKassaError as e:
                if e.temporary:
                    raise
                return None
            return {**base, "status": PENDING, "confirmation_url": url}
        try:
            remote = await self.pay.get_payment(row["provider_id"])
        except YooKassaError:
            return {**base, "status": PENDING, "confirmation_url": row["confirmation_url"]}
        outcome = await self.apply(row, remote)
        if outcome in {"paid", "already"}:
            return {**base, "status": SUCCEEDED, "confirmation_url": None}
        if remote.status == YK_PENDING:
            return {**base, "status": PENDING, "confirmation_url": remote.confirmation_url or row["confirmation_url"]}
        return None

    async def _create_remote(self, row) -> str:
        try:
            payment = await self.pay.create_payment(
                order_id=row["order_id"], user_id=None, amount=row["amount"],
                description=f"{row['title']} (заказ {row['order_id']})",
                return_url=self.return_url(row["token"]), idempotence_key=row["order_id"],
                metadata={"source": "site", "product": row["product_id"]})
        except YooKassaError as e:
            if not e.temporary:
                await self._set_status(row["order_id"], CANCELED, (PENDING,), f"ЮKassa отказала: {e}"[:200])
                await self.shop._alert_create_error(e)
            raise
        if not payment.confirmation_url:
            raise YooKassaError("ЮKassa не вернула ссылку на оплату")
        await self.db._write("UPDATE site_orders SET provider_id=?, confirmation_url=? WHERE order_id=?",
                             (payment.id, payment.confirmation_url, row["order_id"]))
        return payment.confirmation_url

    def return_url(self, token: str) -> str:
        return f"{self.cfg.site_url}/order/?t={token}"

    # ---------- проверка платежа ----------
    def _verify(self, row, remote: Payment) -> str | None:
        if remote.id != row["provider_id"]:
            return f"ID платежа {remote.id} не совпадает с заказом"
        if remote.account_id and remote.account_id != self.shop_id:
            return f"платёж другого магазина ({remote.account_id})"
        if remote.currency != "RUB" or _amount(remote.amount) is None or _amount(remote.amount) != _amount(row["amount"]):
            return f"сумма {remote.amount} {remote.currency} вместо {row['amount']} RUB"
        if remote.metadata.get("order_id") != row["order_id"] or remote.metadata.get("source") != "site":
            return "метаданные платежа не совпадают с заказом"
        if remote.test and not self.cfg.test_mode:
            return "тестовый платёж в боевом режиме"
        return None

    async def apply(self, row, remote: Payment) -> str:
        """paid — оплата зафиксирована сейчас; already; pending; canceled; refunded; review."""
        oid = row["order_id"]
        async with self._lock(f"apply:{oid}"):
            row = await self.get(oid)
            await self.db._write("UPDATE site_orders SET checked_at=? WHERE order_id=?", (_iso(_now()), oid))
            if remote.status == YK_WAITING and row["status"] in (PENDING, CANCELED):
                reason = self._verify(row, remote)
                if reason:
                    return await self._review(row, remote, reason + " (платёж не подтверждён)")
                remote = await self.pay.capture(remote)
            if remote.status in (YK_PENDING, YK_WAITING):
                return "pending"
            if remote.status == YK_CANCELED:
                await self._set_status(oid, CANCELED, (PENDING,), remote.cancellation_reason or None)
                return "canceled"
            if remote.status != YK_SUCCEEDED or not remote.paid:
                return "pending"
            if remote.refunded >= (remote.amount or Decimal("0.01")):
                if await self._set_status(oid, REFUNDED, (PENDING, CANCELED, SUCCEEDED, REVIEW)):
                    await self.shop._notify_admins(texts.ADMIN_SITE_REFUNDED.format(
                        order=oid, title=html.escape(row["title"]), amount=row["amount"]))
                return "refunded"
            if row["status"] == SUCCEEDED:
                return "already"
            if row["status"] in (REVIEW, REFUNDED):
                return row["status"]
            reason = self._verify(row, remote)
            if reason:
                return await self._review(row, remote, reason)
            if not await self._set_status(oid, SUCCEEDED, (PENDING, CANCELED)):
                return "already"
        log.info("Сайт: заказ %s оплачен (платёж %s)", oid, remote.id)
        await self.shop._notify_admins(texts.ADMIN_SITE_SALE.format(
            order=oid, title=html.escape(row["title"]), amount=row["amount"],
            mode=" (тестовый платёж)" if row["is_test"] else "",
            receipt="" if row["is_test"] else texts.ADMIN_RECEIPT_REMINDER.format(
                amount=row["amount"], title=html.escape(row["title"]))))
        return "paid"

    async def _review(self, row, remote: Payment, reason: str) -> str:
        if await self._set_status(row["order_id"], REVIEW, (PENDING, CANCELED), reason[:200]):
            log.error("Сайт: заказ %s не прошёл проверку: %s", row["order_id"], reason)
            await self.shop._notify_admins(texts.ADMIN_SITE_REVIEW.format(
                order=row["order_id"], provider_id=remote.id, reason=html.escape(reason)))
        return "review"

    async def sync(self, row) -> None:
        """Спросить ЮKassa о незавершённом заказе (не чаще раза в SYNC_EVERY_SEC)."""
        if row["status"] not in (PENDING, CANCELED) or not row["provider_id"]:
            return
        now = time.monotonic()
        last = self._last_sync.get(row["order_id"])
        if last is not None and now - last < SYNC_EVERY_SEC:
            return
        self._last_sync[row["order_id"]] = now
        if len(self._last_sync) > 5000:
            self._last_sync.clear()
        remote = await self.pay.get_payment(row["provider_id"])
        await self.apply(row, remote)

    async def handle_notification(self, provider_id: str) -> str:
        row = await self.by_provider(provider_id)
        if row is None:
            return "ignored"
        remote = await self.pay.get_payment(provider_id)
        return await self.apply(row, remote)

    async def poll_once(self) -> None:
        """Заказы, по которым не пришло уведомление: свежие — каждый проход, старые — раз в 10 минут."""
        now = _now()
        rows = await self.db._all(
            "SELECT * FROM site_orders WHERE status IN (?, ?) AND provider_id IS NOT NULL AND created_at > ?",
            (PENDING, CANCELED, _iso(now - timedelta(hours=LATE_PAYMENT_HOURS))))
        for row in rows:
            created = datetime.fromisoformat(row["created_at"])
            checked = datetime.fromisoformat(row["checked_at"]) if row["checked_at"] else None
            fresh = now - created < timedelta(minutes=self.cfg.payment_ttl_min)
            if row["status"] == CANCELED and fresh:
                continue
            if not fresh and checked and now - checked < timedelta(minutes=10):
                continue
            try:
                await self.apply(row, await self.pay.get_payment(row["provider_id"]))
            except YooKassaError as e:
                log.warning("Сайт: проверка заказа %s отложена: %s", row["order_id"], e)
                return
            except Exception:
                log.exception("Сайт: ошибка проверки заказа %s", row["order_id"])
        removed = await asyncio.to_thread(self.clean_cache)
        if removed:
            log.info("Сайт: удалено старых экземпляров из кэша: %s", removed)
        # заказы, которые так и не оплатили за срок ссылки, закрываем
        await self.db._write(
            "UPDATE site_orders SET status=? WHERE status=? AND created_at < ?",
            (CANCELED, PENDING, _iso(now - timedelta(hours=LATE_PAYMENT_HOURS))))

    # ---------- выдача ----------
    def items_of(self, row) -> list[str]:
        try:
            return [str(x) for x in json.loads(row["items"])]
        except ValueError:
            return []

    def public_order(self, row) -> dict:
        data = {"order": row["order_id"], "status": row["status"], "title": row["title"],
                "amount": int(Decimal(row["amount"])), "linked": bool(row["tg_user_id"])}
        fresh = _now() - datetime.fromisoformat(row["created_at"]) < timedelta(minutes=self.cfg.payment_ttl_min)
        if row["status"] == PENDING and row["confirmation_url"] and fresh:
            data["pay_url"] = row["confirmation_url"]   # покупатель закрыл страницу оплаты — можно вернуться
        if row["status"] == SUCCEEDED:
            files = []
            for gid in self.items_of(row):
                p = self.catalog.products.get(gid)
                if p:
                    files.append({"id": gid, "title": p.title, "filename": p.filename,
                                  "url": f"{self.cfg.public_url}/api/orders/{row['token']}/files/{gid}"})
            data["files"] = files
            if self.shop.bot_username:
                data["bot_link"] = f"https://t.me/{self.shop.bot_username}?start=s_{row['token']}"
        return data

    async def stamped(self, row, guide_id: str) -> tuple[bytes, str]:
        """PDF с водяным знаком номера заказа. Готовый экземпляр кэшируется на диске.
        Одновременные скачивания одного файла ждут друг друга: водяной знак ставится один раз,
        а недописанный файл никогда не попадает в кэш."""
        async with self._lock(f"stamp:{row['order_id']}:{guide_id}"):
            return await self._stamped(row, guide_id)

    async def _stamped(self, row, guide_id: str) -> tuple[bytes, str]:
        src = self.catalog.path_of(guide_id)
        if src is None or not src.is_file():
            raise FileNotFoundError(guide_id)
        st = src.stat()
        cached = self.cache_dir / f"{row['order_id']}-{guide_id}-{st.st_size}-{int(st.st_mtime)}.pdf"
        if cached.is_file():
            return await asyncio.to_thread(cached.read_bytes), self.catalog.products[guide_id].filename
        text = texts.SITE_WATERMARK.format(order=row["order_id"],
                                           date=datetime.fromisoformat(row["paid_at"] or row["created_at"]).strftime("%d.%m.%Y"))
        if self.cfg.watermark:
            try:
                data = await asyncio.to_thread(stamp_pdf, src, text)
            except Exception as e:
                log.exception("Сайт: не удалось поставить водяной знак, отдаю файл без него")
                await self._alert_once("watermark", texts.ADMIN_WATERMARK_FAIL.format(error=html.escape(str(e)[:300])))
                return await asyncio.to_thread(src.read_bytes), self.catalog.products[guide_id].filename  # без кэша
        else:
            data = await asyncio.to_thread(src.read_bytes)
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            for old in self.cache_dir.glob(f"{row['order_id']}-{guide_id}-*.pdf"):
                old.unlink(missing_ok=True)
            tmp = cached.with_name(f"{cached.stem}.{secrets.token_hex(4)}.tmp")
            await asyncio.to_thread(tmp.write_bytes, data)
            tmp.replace(cached)
        except OSError as e:  # диск заполнен и т. п.: файл всё равно отдаём, просто без кэша
            log.error("Сайт: не удалось сохранить экземпляр в кэш: %s", e)
            await self._alert_once("cache", texts.ADMIN_SITE_CACHE_FAIL.format(error=html.escape(str(e)[:200])))
        return data, self.catalog.products[guide_id].filename

    def clean_cache(self) -> int:
        """Удаляет экземпляры старше CACHE_TTL_HOURS и брошенные временные файлы."""
        if not self.cache_dir.is_dir():
            return 0
        border = time.time() - CACHE_TTL_HOURS * 3600
        removed = 0
        for f in self.cache_dir.iterdir():
            try:
                if f.is_file() and f.stat().st_mtime < border:
                    f.unlink()
                    removed += 1
            except OSError:
                pass
        return removed

    async def link_telegram(self, token: str, user_id: int) -> str:
        """Привязка заказа к Telegram для обновлений и выдача файлов в бота.
        Возвращает: linked, already (тот же пользователь), other (заказ привязан к другому), unpaid, unknown."""
        row = await self.by_token(token)
        if row is None:
            return "unknown"
        if row["status"] == PENDING:
            with contextlib.suppress(YooKassaError):
                await self.sync(row)
            row = await self.get(row["order_id"])
        if row["status"] != SUCCEEDED:
            return "unpaid"
        async with self._lock(f"link:{row['order_id']}"):
            row = await self.get(row["order_id"])
            if row["tg_user_id"] and row["tg_user_id"] != user_id:
                return "other"
            already = row["tg_user_id"] == user_id
            if not already:
                await self.db._write("UPDATE site_orders SET tg_user_id=? WHERE order_id=? AND tg_user_id IS NULL",
                                     (user_id, row["order_id"]))
        await self.send_files(row, user_id)
        return "already" if already else "linked"

    async def send_files(self, row, user_id: int) -> None:
        if self.shop.library is not None:   # через библиотеку: повторные выдачи — по file_id Telegram
            for gid in self.items_of(row):
                await self.shop.library.send_guide(user_id, gid, dict(row))
            return
        for gid in self.items_of(row):
            data, filename = await self.stamped(row, gid)
            await self.shop.bot.send_document(user_id, BufferedInputFile(data, filename=filename),
                                              caption=self.catalog.products[gid].title)

    async def purchases_of(self, user_id: int) -> list:
        return await self.db._all("SELECT * FROM site_orders WHERE tg_user_id=? AND status=? ORDER BY paid_at",
                                  (user_id, SUCCEEDED))


# ---------- HTTP API для сайта ----------
def add_routes(app: web.Application, site: SiteShop, client_ip) -> None:
    checkout_limit = RateLimiter(*CHECKOUT_LIMIT)
    status_limit = RateLimiter(*STATUS_LIMIT)
    origins = set(site.cfg.site_origins)

    def cors(request: web.Request, resp: web.StreamResponse) -> web.StreamResponse:
        origin = request.headers.get("Origin", "")
        if origin in origins:
            resp.headers["Access-Control-Allow-Origin"] = origin
            resp.headers["Vary"] = "Origin"
            resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
            resp.headers["Access-Control-Max-Age"] = "600"
        return resp

    def error(request, status: int, code: str, message: str) -> web.Response:
        return cors(request, web.json_response({"error": code, "message": message}, status=status))

    def ok(request, data) -> web.Response:
        resp = web.json_response(data)
        resp.headers["Cache-Control"] = "no-store"
        return cors(request, resp)

    async def preflight(request: web.Request) -> web.Response:
        return cors(request, web.Response(status=204))

    async def products(request: web.Request) -> web.Response:
        return ok(request, {"products": site.catalog.public(),
                            "payments": site.cfg.site_payments_enabled and site.cfg.site_checkout})

    async def checkout(request: web.Request) -> web.Response:
        if not site.cfg.site_payments_enabled or not site.cfg.site_checkout \
                or (site.cfg.test_mode and not site.cfg.site_test_open):
            return error(request, 503, "payments_disabled", "Оплата на сайте скоро заработает. Попробуйте позже.")
        if not checkout_limit.allow(client_ip(request)):
            return error(request, 429, "too_many", "Слишком много попыток. Подождите несколько минут.")
        try:
            body = await request.json()
        except (ValueError, UnicodeDecodeError):
            return error(request, 400, "bad_json", "Некорректный запрос")
        if not isinstance(body, dict):
            return error(request, 400, "bad_json", "Некорректный запрос")
        product_id = str(body.get("product", ""))[:40]
        choice = body.get("choice")
        choice = str(choice)[:40] if choice else None
        client_key = str(body.get("client_key", ""))
        if not CLIENT_KEY_RE.match(client_key):
            return error(request, 400, "bad_key", "Обновите страницу и попробуйте снова")
        if body.get("consent") is not True:
            return error(request, 400, "consent", "Нужно согласие с офертой")
        try:
            result = await site.checkout(product_id, choice, client_key)
        except CatalogError as e:
            return error(request, 400, "product", str(e))
        except YooKassaError as e:
            log.warning("Сайт: не удалось создать платёж: %s", e)
            return error(request, 502, "provider", "Платёжная система не ответила. Попробуйте ещё раз через минуту.")
        return ok(request, result)

    async def order(request: web.Request) -> web.Response:
        if not status_limit.allow(client_ip(request)):
            return error(request, 429, "too_many", "Слишком много запросов")
        row = await site.by_token(request.match_info["token"])
        if row is None:
            return error(request, 404, "not_found", "Заказ не найден")
        if row["status"] in (PENDING, CANCELED) and site.cfg.site_payments_enabled:
            try:
                await site.sync(row)
            except YooKassaError as e:
                log.warning("Сайт: статус заказа %s не обновлён: %s", row["order_id"], e)
            row = await site.get(row["order_id"])
        return ok(request, site.public_order(row))

    async def download(request: web.Request) -> web.StreamResponse:
        if not status_limit.allow(client_ip(request)):
            return error(request, 429, "too_many", "Слишком много запросов")
        row = await site.by_token(request.match_info["token"])
        gid = request.match_info["guide"]
        if row is None or row["status"] != SUCCEEDED or gid not in site.items_of(row):
            return error(request, 404, "not_found", "Файл не найден")
        if row["downloads"] >= site.max_downloads(row):
            return error(request, 429, "limit", "Лимит скачиваний исчерпан — напишите в поддержку")
        try:
            data, filename = await site.stamped(row, gid)
        except FileNotFoundError:
            await site._alert_once(f"nofile:{gid}", texts.ADMIN_SITE_NO_FILE.format(product=html.escape(gid)))
            return error(request, 503, "file", "Файл временно недоступен — мы уже знаем и исправляем")
        await site.db._write("UPDATE site_orders SET downloads=downloads+1 WHERE order_id=?", (row["order_id"],))
        from urllib.parse import quote
        resp = web.Response(body=data, content_type="application/pdf")
        resp.headers["Content-Disposition"] = f"attachment; filename=\"guide.pdf\"; filename*=UTF-8''{quote(filename)}"
        resp.headers["Cache-Control"] = "private, no-store"
        return cors(request, resp)

    app.router.add_route("OPTIONS", "/api/{tail:.*}", preflight)
    app.router.add_get("/api/products", products)
    app.router.add_post("/api/checkout", checkout)
    app.router.add_get("/api/orders/{token}", order)
    app.router.add_get("/api/orders/{token}/files/{guide}", download)


def load_catalog(cfg) -> Catalog:
    return Catalog.load(cfg.products_file, cfg.products_dir)



