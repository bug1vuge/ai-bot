"""Бот как кабинет покупателя сайта: библиотека, бесплатные главы, согласие на рассылку,
обновления гайдов, рекламные рассылки и поддержка — через настоящий Dispatcher aiogram."""
import datetime as dt
import json
import secrets
import shutil

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import CopyMessage, SendDocument, SendMessage
from aiogram.types import CallbackQuery, Chat, Document, Message, MessageId, Update, User

from bot import texts
from bot.db import Database
from bot.handlers import router
from bot.library import Library
from bot.products import Catalog
from bot.service import Shop
from bot.site import SiteShop
from bot.yookassa import YooKassa
from tests.test_shop import make_cfg
from tests.test_site import write_catalog

ADMIN = 999
SITE = "https://site.example.ru"


class Session(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.blocked: set[int] = set()

    async def make_request(self, bot, method, timeout=None):
        chat_id = getattr(method, "chat_id", None)
        if chat_id in self.blocked:
            raise TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")
        self.calls.append(method)
        n = len(self.calls)
        chat = Chat(id=chat_id or 1, type="private")
        if isinstance(method, SendMessage):
            return Message(message_id=1000 + n, date=dt.datetime.now(), chat=chat, text=method.text)
        if isinstance(method, SendDocument):
            return Message(message_id=1000 + n, date=dt.datetime.now(), chat=chat,
                           document=Document(file_id=f"FILE{n}", file_unique_id=f"U{n}"))
        if isinstance(method, CopyMessage):
            return MessageId(message_id=1000 + n)
        return True

    async def stream_content(self, *a, **kw):
        yield b""

    async def close(self):
        pass

    def to(self, chat_id, kind=None):
        return [c for c in self.calls if getattr(c, "chat_id", None) == chat_id and (kind is None or isinstance(c, kind))]

    def texts(self, chat_id):
        return [c.text for c in self.to(chat_id, SendMessage)]


@pytest.fixture
async def env(tmp_path, sample_pdf, yk):
    cfg = make_cfg(tmp_path, sample_pdf, yk.url)
    cfg.site_url = SITE
    cfg.admin_ids = [ADMIN]
    cfg.products_file, cfg.products_dir = write_catalog(tmp_path, sample_pdf)
    cfg.free_dir = tmp_path / "free"
    cfg.free_dir.mkdir()
    for gid in ("main", "smm"):
        shutil.copy(sample_pdf, cfg.free_dir / f"{gid}.pdf")
    db = Database(cfg.db_path)
    await db.connect()
    session = Session()
    bot = Bot("123456:" + "A" * 35, session=session)
    pay = YooKassa(cfg.shop_id, cfg.secret_key, cfg.api_url, timeout=1, backoff=0.01)
    shop = Shop(cfg, db, pay, bot)
    shop.bot_username = "guide_bot"
    shop.site = SiteShop(shop, Catalog.load(cfg.products_file, cfg.products_dir))
    await shop.site.init()
    shop.library = Library(shop)
    await shop.library.init()
    dp = Dispatcher()
    dp.include_router(router)
    dp["shop"] = shop
    yield dp, bot, shop, session
    router._parent_router = None
    await shop.wait_background()
    await pay.close()
    await db.close()


_ids = iter(range(1, 10_000))


def user(uid):
    return User(id=uid, is_bot=False, first_name=f"U{uid}", username=f"u{uid}")


def msg(uid, text, reply_to=None):
    n = next(_ids)
    chat = Chat(id=uid, type="private")
    reply = Message(message_id=reply_to, date=dt.datetime.now(), chat=chat, text="x") if reply_to else None
    return Update(update_id=n, message=Message(message_id=500 + n, date=dt.datetime.now(), chat=chat,
                                               from_user=user(uid), text=text, reply_to_message=reply))


def cb(uid, data, markup=None):
    n = next(_ids)
    m = Message(message_id=1, date=dt.datetime.now(), chat=Chat(id=uid, type="private"), text="x", reply_markup=markup)
    return Update(update_id=n, callback_query=CallbackQuery(id=str(n), from_user=user(uid), chat_instance="c",
                                                            message=m, data=data))


async def add_order(shop, items, tg=None, product="builder"):
    oid = f"s{await shop.db.next_inv_id()}"
    token = secrets.token_urlsafe(24)
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    await shop.db._write(
        """INSERT INTO site_orders (order_id, token, client_key, product_id, items, title, amount, status,
               created_at, paid_at, consent_at, tg_user_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (oid, token, "k" * 20, product, json.dumps(items), "Заказ", "100.00", "succeeded", now, now, now, tg))
    return oid, token


def buttons(call):
    return [b for row in call.reply_markup.inline_keyboard for b in row]


async def test_new_user_sees_cabinet_without_buy_button(env):
    dp, bot, shop, s = env
    await dp.feed_update(bot, msg(1, "/start"))
    home = s.to(1, SendMessage)[-1]
    assert "Купить гайды можно на сайте" in home.text
    labels = [b.text for b in buttons(home)]
    assert texts.BTN_CATALOG in labels and texts.BTN_FREE in labels
    assert not any("Купить" in t for t in labels)
    assert next(b for b in buttons(home) if b.text == texts.BTN_CATALOG).url == SITE


async def test_site_order_is_linked_and_kept_in_library(env):
    dp, bot, shop, s = env
    _, token = await add_order(shop, ["sites", "bots"])
    await dp.feed_update(bot, msg(1, f"/start s_{token}"))
    assert len(s.to(1, SendDocument)) == 2                     # оба гайда набора
    assert texts.NEWS_ASK in s.texts(1)                        # согласие спрашиваем один раз

    await dp.feed_update(bot, msg(1, "/my"))
    lib = s.to(1, SendMessage)[-1]
    assert [b.callback_data for b in buttons(lib)][:3] == ["g:sites", "g:bots", "g:*"]

    await dp.feed_update(bot, cb(1, "g:bots"))
    last = s.to(1, SendDocument)[-1]
    assert isinstance(last.document, str)                      # повтор — по file_id, без пересборки PDF

    await dp.feed_update(bot, cb(1, "g:bots"))                 # двойное нажатие
    assert len(s.to(1, SendDocument)) == 3


async def test_bot_purchase_and_site_purchase_are_merged(env):
    dp, bot, shop, s = env
    await shop.db.upsert_user(2, "u2", "U2", None)
    await shop.db.add_payment("1-2", 2, "990.00", "succeeded", None)   # купил раньше в самом боте
    await add_order(shop, ["smm"], tg=2, product="smm")
    assert list(await shop.library.owned(2)) == ["main", "smm"]
    await dp.feed_update(bot, cb(2, "g:*"))
    assert len(s.to(2, SendDocument)) == 2
    assert await shop.library.owners("main") == [2]


async def test_foreign_guide_is_not_sent(env):
    dp, bot, shop, s = env
    await add_order(shop, ["smm"], tg=3, product="smm")
    await dp.feed_update(bot, cb(3, "g:main"))
    assert not s.to(3, SendDocument)


async def test_free_chapter_by_link_and_from_menu(env):
    dp, bot, shop, s = env
    await dp.feed_update(bot, msg(4, "/start f_smm"))
    doc = s.to(4, SendDocument)[-1]
    assert "Первая глава" in doc.caption and buttons(doc)[0].url == f"{SITE}/guides/smm/"
    assert (await shop.db.get_user(4))["source"] == "free-smm"
    await dp.feed_update(bot, msg(4, "/start f_hr"))           # главы нет — показываем список
    assert texts.FREE_UNKNOWN in s.texts(4)
    assert [b.callback_data for b in buttons(s.to(4, SendMessage)[-1])][:2] == ["fr:main", "fr:smm"]
    await dp.feed_update(bot, cb(4, "fr:main"))
    assert len(s.to(4, SendDocument)) == 2


async def test_promo_goes_only_to_subscribers_with_unsubscribe(env):
    dp, bot, shop, s = env
    for uid in (5, 6, 7):
        await dp.feed_update(bot, msg(uid, "/start"))
    await dp.feed_update(bot, cb(5, "news:1"))
    await dp.feed_update(bot, cb(6, "news:1"))
    await dp.feed_update(bot, cb(7, "news:0"))
    s.blocked.add(6)

    await dp.feed_update(bot, msg(ADMIN, "/start"))
    await dp.feed_update(bot, msg(ADMIN, "/broadcast", reply_to=77))
    draft = s.to(ADMIN, SendMessage)[-1]
    assert "<b>2</b>" in draft.text
    go = buttons(draft)[0].callback_data
    await dp.feed_update(bot, cb(ADMIN, go))
    while await shop.library.broadcast_step():
        pass
    copies = [c for c in s.calls if isinstance(c, CopyMessage)]
    assert [c.chat_id for c in copies] == [5]
    assert copies[0].from_chat_id == ADMIN and copies[0].message_id == 77
    assert buttons(copies[0])[-1].callback_data == "news:0"
    assert (await shop.db.get_user(6))["blocked"] == 1
    assert "Доставлено: 1" in s.texts(ADMIN)[-1] and "Заблокировали бота: 1" in s.texts(ADMIN)[-1]

    await dp.feed_update(bot, cb(ADMIN, go))                   # повторное нажатие не шлёт второй раз
    assert texts.ADMIN_BROADCAST_GONE in s.texts(ADMIN)


async def test_guide_update_reaches_all_owners_once(env):
    dp, bot, shop, s = env
    await shop.db.upsert_user(8, "u8", "U8", None)
    await shop.db.add_payment("1-8", 8, "990.00", "succeeded", None)
    await add_order(shop, ["main", "smm"], tg=9, product="start")
    await add_order(shop, ["smm"], tg=10, product="smm")
    await dp.feed_update(bot, msg(ADMIN, "/update main Добавили главу про агентов"))
    draft = s.to(ADMIN, SendMessage)[-1]
    assert "<b>2</b>" in draft.text
    await dp.feed_update(bot, cb(ADMIN, buttons(draft)[0].callback_data))
    while await shop.library.broadcast_step():
        pass
    for uid in (8, 9):
        assert any("Добавили главу про агентов" in t for t in s.texts(uid))
        assert len(s.to(uid, SendDocument)) == 1
    assert not s.to(10)


async def test_update_needs_known_guide(env):
    dp, bot, shop, s = env
    await dp.feed_update(bot, msg(ADMIN, "/update nope"))
    assert "/update id_гайда" in s.texts(ADMIN)[-1]
    await dp.feed_update(bot, msg(11, "/update main"))         # не администратор
    assert not any("получат" in t for t in s.texts(11))


async def test_support_roundtrip(env):
    dp, bot, shop, s = env
    await dp.feed_update(bot, msg(12, "/start"))
    await dp.feed_update(bot, cb(12, "support"))
    assert texts.SUPPORT_ASK in s.texts(12)
    await dp.feed_update(bot, msg(12, "Не скачивается файл"))
    assert texts.SUPPORT_SENT in s.texts(12)
    header = next(c for c in s.to(ADMIN, SendMessage) if "Вопрос в поддержку" in c.text)
    assert "ID <code>12</code>" in header.text
    copy = s.to(ADMIN, CopyMessage)[-1]
    assert copy.from_chat_id == 12

    head_id = 1000 + s.calls.index(header) + 1
    await dp.feed_update(bot, msg(ADMIN, "Пришлите номер заказа", reply_to=head_id))
    assert texts.SUPPORT_ANSWER_HEAD in s.texts(12)
    assert s.to(12, CopyMessage)[-1].from_chat_id == ADMIN
    assert texts.SUPPORT_REPLIED in s.texts(ADMIN)


async def test_free_text_asks_before_sending_to_support(env):
    dp, bot, shop, s = env
    await dp.feed_update(bot, msg(13, "привет"))
    ask = s.to(13, SendMessage)[-1]
    assert ask.text == texts.SUPPORT_CONFIRM
    assert not s.to(ADMIN)
    await dp.feed_update(bot, cb(13, buttons(ask)[0].callback_data))
    assert s.to(ADMIN, CopyMessage)


async def test_broadcast_survives_restart_and_cancel(env):
    dp, bot, shop, s = env
    for uid in (14, 15):
        await shop.db.upsert_user(uid, None, None, None)
        await shop.library.set_news(uid, True)
    bid, count = await shop.library.draft("promo", ADMIN, src_chat=ADMIN, src_msg=5)
    assert count == 2 and await shop.library.start_broadcast(bid) == 2
    await shop.library.broadcast_step(batch=1)
    fresh = Library(shop)                                      # бот перезапустился
    await fresh.init()
    while await fresh.broadcast_step():
        pass
    assert sorted(c.chat_id for c in s.calls if isinstance(c, CopyMessage)) == [14, 15]

    bid, _ = await shop.library.draft("promo", ADMIN, src_chat=ADMIN, src_msg=6)
    await shop.library.start_broadcast(bid)
    assert await shop.library.cancel_broadcast(bid)
    while await shop.library.broadcast_step():
        pass
    assert len([c for c in s.calls if isinstance(c, CopyMessage)]) == 2
