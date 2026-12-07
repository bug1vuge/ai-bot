"""Продажи через сайт: API /api/*, оплата через поддельную ЮKassa, выдача файлов и привязка к боту."""
import asyncio
import io
import json
import shutil

import pytest
from aiohttp.test_utils import TestClient, TestServer
from pypdf import PdfReader

from bot.db import Database
from bot.products import Catalog, CatalogError
from bot.service import Shop
from bot.site import CACHE_TTL_HOURS, MAX_DOWNLOADS_PER_FILE, SiteShop
from bot.web import make_app
from bot.yookassa import YooKassa
from tests.test_shop import FakeBot, make_cfg

SITE = "https://site.example.ru"
YK_IP = {"X-Forwarded-For": "185.71.76.5"}
KEY = "0123456789abcdef-key"


def write_catalog(tmp_path, sample_pdf):
    files = tmp_path / "products"
    files.mkdir()
    for gid in ("main", "smm", "hr", "sites", "bots"):
        shutil.copy(sample_pdf, files / f"{gid}.pdf")
    products = [
        {"id": "main", "title": "ИИ без тёмного леса", "price": 990, "file": "main.pdf", "filename": "Гайд.pdf"},
        {"id": "smm", "title": "ИИ для SMM", "price": 690, "file": "smm.pdf", "group": "niche"},
        {"id": "hr", "title": "ИИ для HR", "price": 690, "file": "hr.pdf", "group": "niche"},
        {"id": "sites", "title": "Сайты", "price": 1490, "file": "sites.pdf"},
        {"id": "bots", "title": "Боты", "price": 1490, "file": "bots.pdf"},
        {"id": "start", "title": "Старт", "price": 1290, "kind": "bundle", "items": ["main"], "choose": "niche"},
        {"id": "builder", "title": "Создатель", "price": 2290, "kind": "bundle", "items": ["sites", "bots"]},
    ]
    path = tmp_path / "products.json"
    path.write_text(json.dumps({"products": products}, ensure_ascii=False), encoding="utf-8")
    return path, files


@pytest.fixture
async def env(tmp_path, sample_pdf, yk):
    cfg = make_cfg(tmp_path, sample_pdf, yk.url)
    cfg.site_url = SITE
    cfg.site_origins = [SITE]
    cfg.site_checkout = True
    cfg.products_file, cfg.products_dir = write_catalog(tmp_path, sample_pdf)
    db = Database(cfg.db_path)
    await db.connect()
    pay = YooKassa(cfg.shop_id, cfg.secret_key, cfg.api_url, timeout=1, backoff=0.01)
    shop = Shop(cfg, db, pay, FakeBot())
    shop.bot_username = "guide_bot"
    shop.site = SiteShop(shop, Catalog.load(cfg.products_file, cfg.products_dir))
    await shop.site.init()
    client = TestClient(TestServer(make_app(shop)))
    await client.start_server()
    yield shop, client, yk
    await client.close()
    await pay.close()
    await db.close()


async def checkout(client, product="main", choice=None, key=KEY, consent=True):
    body = {"product": product, "client_key": key, "consent": consent}
    if choice:
        body["choice"] = choice
    return await client.post("/api/checkout", json=body, headers={"Origin": SITE})


async def pay_and_notify(client, yk, order_id, **changes):
    p = yk.by_order(order_id)
    yk.pay(p["id"], **changes)
    r = await client.post("/pay/notify", headers=YK_IP, json={
        "type": "notification", "event": "payment.succeeded", "object": {"id": p["id"]}})
    assert r.status == 200


def admin(shop):
    return [t for chat, t in shop.bot.messages if chat == 999]


async def test_checkout_uses_server_price_and_site_return(env):
    shop, client, yk = env
    r = await checkout(client, "builder")
    assert r.status == 200 and r.headers["Access-Control-Allow-Origin"] == SITE
    data = await r.json()
    _, _, body = yk.calls[-1]
    assert body["amount"] == {"value": "2290.00", "currency": "RUB"}
    assert body["confirmation"]["return_url"] == f"{SITE}/order/?t={data['token']}"
    assert body["metadata"] == {"order_id": data["order"], "source": "site", "product": "builder"}
    assert "user_id" not in body["metadata"]
    assert data["confirmation_url"] == yk.by_order(data["order"])["confirmation"]["confirmation_url"]


async def test_price_from_browser_is_ignored(env):
    shop, client, yk = env
    r = await client.post("/api/checkout", json={"product": "main", "client_key": KEY, "consent": True,
                                                 "price": 1, "amount": "1.00"})
    assert r.status == 200
    assert yk.calls[-1][2]["amount"]["value"] == "990.00"


@pytest.mark.parametrize("body,code", [
    ({"product": "nope", "client_key": KEY, "consent": True}, "product"),
    ({"product": "main", "client_key": "x", "consent": True}, "bad_key"),
    ({"product": "main", "client_key": KEY, "consent": False}, "consent"),
    ({"product": "main", "client_key": KEY}, "consent"),
    ({"product": "start", "client_key": KEY, "consent": True}, "product"),             # не выбрана методичка
    ({"product": "start", "client_key": KEY, "consent": True, "choice": "sites"}, "product"),  # не из группы
    ({"product": "start", "client_key": KEY, "consent": True, "choice": "builder"}, "product"),
])
async def test_bad_checkout_requests(env, body, code):
    shop, client, yk = env
    r = await client.post("/api/checkout", json=body)
    assert r.status == 400 and (await r.json())["error"] == code
    assert yk.created == 0


async def test_not_json_and_unknown_origin(env):
    shop, client, yk = env
    r = await client.post("/api/checkout", data=b"not json", headers={"Origin": "https://evil.example"})
    assert r.status == 400 and "Access-Control-Allow-Origin" not in r.headers
    r = await client.options("/api/checkout", headers={"Origin": SITE, "Access-Control-Request-Method": "POST"})
    assert r.status == 204 and r.headers["Access-Control-Allow-Origin"] == SITE


async def test_double_click_one_order_and_payment(env):
    shop, client, yk = env
    results = await asyncio.gather(*[checkout(client) for _ in range(5)])
    data = [await r.json() for r in results]
    assert len({d["order"] for d in data}) == 1 and yk.created == 1


async def test_new_tab_key_new_order(env):
    shop, client, yk = env
    a = await (await checkout(client, key=KEY)).json()
    b = await (await checkout(client, key=KEY + "-2")).json()
    assert a["order"] != b["order"] and a["token"] != b["token"] and yk.created == 2


async def test_bundle_with_choice(env):
    shop, client, yk = env
    data = await (await checkout(client, "start", choice="hr")).json()
    row = await shop.site.get(data["order"])
    assert json.loads(row["items"]) == ["main", "hr"] and "ИИ для HR" in row["title"]
    assert yk.calls[-1][2]["amount"]["value"] == "1290.00"


async def test_full_purchase_download_and_bot_link(env):
    shop, client, yk = env
    data = await (await checkout(client, "start", choice="smm")).json()
    r = await client.get(f"/api/orders/{data['token']}")
    assert (await r.json())["status"] == "pending"
    await pay_and_notify(client, yk, data["order"])
    info = await (await client.get(f"/api/orders/{data['token']}", headers={"Origin": SITE})).json()
    assert info["status"] == "succeeded" and [f["id"] for f in info["files"]] == ["main", "smm"]
    assert info["bot_link"] == f"https://t.me/guide_bot?start=s_{data['token']}"
    assert any("Продажа на сайте" in t and "1290.00" in t and "Мой налог" in t for t in admin(shop))
    # скачивание: PDF с водяным знаком номера заказа
    r = await client.get(f"/api/orders/{data['token']}/files/smm")
    assert r.status == 200 and r.content_type == "application/pdf"
    pdf = PdfReader(io.BytesIO(await r.read()))
    assert data["order"] in pdf.pages[0].extract_text()
    assert "filename*=UTF-8''" in r.headers["Content-Disposition"]
    # чужой гайд по этому заказу не скачать
    assert (await client.get(f"/api/orders/{data['token']}/files/hr")).status == 404
    # привязка к Telegram и выдача в бота
    assert await shop.site.link_telegram(data["token"], 555) == "linked"
    assert len([d for chat, d in shop.bot.documents if chat == 555]) == 2
    assert await shop.site.link_telegram(data["token"], 555) == "already"
    assert await shop.site.link_telegram(data["token"], 777) == "other"
    assert (await (await client.get(f"/api/orders/{data['token']}")).json())["linked"] is True


async def test_unpaid_order_gives_no_files(env):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    assert (await client.get(f"/api/orders/{data['token']}/files/main")).status == 404
    assert await shop.site.link_telegram(data["token"], 555) == "unpaid"
    assert shop.bot.documents == []


async def test_return_before_notification_is_confirmed_by_api(env):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    yk.pay(yk.by_order(data["order"])["id"])        # уведомление ещё не пришло
    info = await (await client.get(f"/api/orders/{data['token']}")).json()
    assert info["status"] == "succeeded"


async def test_forged_notification_does_not_pay(env):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    pid = yk.by_order(data["order"])["id"]
    # чужой адрес
    r = await client.post("/pay/notify", headers={"X-Forwarded-For": "1.2.3.4"}, json={
        "type": "notification", "event": "payment.succeeded", "object": {"id": pid, "status": "succeeded"}})
    assert r.status == 403
    # адрес ЮKassa, но платёж на самом деле не оплачен
    r = await client.post("/pay/notify", headers=YK_IP, json={
        "type": "notification", "event": "payment.succeeded", "object": {"id": pid, "status": "succeeded", "paid": True}})
    assert r.status == 200
    assert (await shop.site.get(data["order"]))["status"] == "pending"


@pytest.mark.parametrize("changes,reason", [
    ({"amount": {"value": "1.00", "currency": "RUB"}}, "сумма"),
    ({"recipient": {"account_id": "999999"}}, "другого магазина"),
    ({"metadata": {"order_id": "s1", "source": "site"}}, "метаданные"),
    ({"test": True}, "тестовый"),
])
async def test_tampered_payment_goes_to_review(env, changes, reason):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    await pay_and_notify(client, yk, data["order"], **changes)
    row = await shop.site.get(data["order"])
    assert row["status"] == "review" and reason in row["note"]
    assert (await client.get(f"/api/orders/{data['token']}/files/main")).status == 404
    assert any("не прошёл проверку" in t and data["order"] in t for t in admin(shop))


async def test_repeated_notification_counts_once(env):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    await pay_and_notify(client, yk, data["order"])
    await pay_and_notify(client, yk, data["order"])
    assert sum("Продажа на сайте" in t for t in admin(shop)) == 1


async def test_refund_closes_downloads(env):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    await pay_and_notify(client, yk, data["order"])
    pid = yk.by_order(data["order"])["id"]
    yk.refund_all(pid)
    r = await client.post("/pay/notify", headers=YK_IP, json={
        "type": "notification", "event": "refund.succeeded", "object": {"payment_id": pid}})
    assert r.status == 200
    assert (await shop.site.get(data["order"]))["status"] == "refunded"
    assert (await client.get(f"/api/orders/{data['token']}/files/main")).status == 404


async def test_paid_order_is_returned_instead_of_new_payment(env):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    await pay_and_notify(client, yk, data["order"])
    again = await (await checkout(client)).json()
    assert again["order"] == data["order"] and again["status"] == "succeeded" and again["confirmation_url"] is None
    assert yk.created == 1


async def test_canceled_payment_gives_new_order(env):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    yk.cancel(yk.by_order(data["order"])["id"])
    again = await (await checkout(client)).json()
    assert again["order"] != data["order"] and yk.created == 2


async def test_poller_finds_payment_without_notification(env):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    yk.pay(yk.by_order(data["order"])["id"])
    await shop.site.poll_once()
    assert (await shop.site.get(data["order"]))["status"] == "succeeded"


async def test_download_limit(env, monkeypatch):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    await pay_and_notify(client, yk, data["order"])
    await shop.db._write("UPDATE site_orders SET downloads=? WHERE order_id=?", (MAX_DOWNLOADS_PER_FILE, data["order"]))
    assert (await client.get(f"/api/orders/{data['token']}/files/main")).status == 429


async def test_missing_file_blocks_sale_and_alerts(env):
    shop, client, yk = env
    (shop.cfg.products_dir / "bots.pdf").unlink()
    r = await checkout(client, "builder")
    assert r.status == 400 and yk.created == 0
    assert any("нет файла" in t for t in admin(shop))


async def test_unknown_token_and_bad_token(env):
    shop, client, yk = env
    assert (await client.get("/api/orders/" + "A" * 32)).status == 404
    assert (await client.get("/api/orders/../../etc")).status == 404


async def test_test_mode_closes_site_checkout(env):
    shop, client, yk = env
    shop.cfg.test_mode = True
    r = await checkout(client)
    assert r.status == 503 and yk.created == 0
    shop.cfg.site_test_open = True
    assert (await checkout(client)).status == 200


async def test_site_checkout_is_off_until_enabled(env):
    shop, client, yk = env
    shop.cfg.site_checkout = False
    r = await checkout(client)
    assert r.status == 503 and (await r.json())["error"] == "payments_disabled" and yk.created == 0
    assert (await (await client.get("/api/products")).json())["payments"] is False


async def test_products_endpoint(env):
    shop, client, yk = env
    data = await (await client.get("/api/products")).json()
    assert {"id": "start", "title": "Старт", "price": 1290, "kind": "bundle"} in data["products"]


def test_catalog_validation(tmp_path):
    bad = tmp_path / "p.json"
    for products, msg in [
        ([{"id": "a", "title": "A", "price": 0, "file": "a.pdf"}], "цена"),
        ([{"id": "A B", "title": "A", "price": 1, "file": "a.pdf"}], "id"),
        ([{"id": "a", "title": "A", "price": 1, "file": "../a.pdf"}], "без папок"),
        ([{"id": "b", "title": "B", "price": 1, "kind": "bundle", "items": ["x"]}], "не гайд"),
        ([{"id": "a", "title": "A", "price": 1, "file": "a.pdf"}] * 2, "дважды"),
    ]:
        bad.write_text(json.dumps({"products": products}), encoding="utf-8")
        with pytest.raises(CatalogError, match=msg):
            Catalog.load(bad, tmp_path)
    assert Catalog.load(tmp_path / "missing.json", tmp_path).products == {}


async def test_download_limit_grows_with_bundle(env):
    shop, client, yk = env
    data = await (await checkout(client, "builder")).json()
    await pay_and_notify(client, yk, data["order"])
    await shop.db._write("UPDATE site_orders SET downloads=? WHERE order_id=?", (MAX_DOWNLOADS_PER_FILE, data["order"]))
    assert (await client.get(f"/api/orders/{data['token']}/files/sites")).status == 200   # 2 файла — лимит вдвое больше


async def test_concurrent_downloads_stamp_once_and_cache_is_valid(env, monkeypatch):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    await pay_and_notify(client, yk, data["order"])
    import bot.site as site_mod
    calls = []
    real = site_mod.stamp_pdf

    def slow_stamp(src, text):
        calls.append(text)
        import time as t
        t.sleep(0.2)
        return real(src, text)
    monkeypatch.setattr(site_mod, "stamp_pdf", slow_stamp)
    url = f"/api/orders/{data['token']}/files/main"
    bodies = [await r.read() for r in await asyncio.gather(*[client.get(url) for _ in range(5)])]
    assert len(calls) == 1 and len(set(bodies)) == 1
    PdfReader(io.BytesIO(bodies[0]))                       # файл целый
    cached = list((shop.cfg.db_path.parent / "cache").glob("*.pdf"))
    assert len(cached) == 1 and cached[0].read_bytes() == bodies[0]
    assert not list((shop.cfg.db_path.parent / "cache").glob("*.tmp"))


async def test_old_cache_is_cleaned(env):
    shop, client, yk = env
    import os
    import time as t
    cache = shop.cfg.db_path.parent / "cache"
    cache.mkdir()
    old, new = cache / "s1-main-1-1.pdf", cache / "s2-main-1-1.pdf"
    old.write_bytes(b"x")
    new.write_bytes(b"y")
    past = t.time() - (CACHE_TTL_HOURS + 1) * 3600
    os.utime(old, (past, past))
    assert shop.site.clean_cache() == 1 and not old.exists() and new.exists()


async def test_pending_order_returns_payment_link(env):
    shop, client, yk = env
    data = await (await checkout(client)).json()
    info = await (await client.get(f"/api/orders/{data['token']}")).json()
    assert info["pay_url"] == data["confirmation_url"]
    await pay_and_notify(client, yk, data["order"])
    info = await (await client.get(f"/api/orders/{data['token']}")).json()
    assert "pay_url" not in info


async def test_missing_file_alert_is_not_repeated(env):
    shop, client, yk = env
    (shop.cfg.products_dir / "main.pdf").unlink()
    for _ in range(3):
        assert (await checkout(client)).status == 400
    assert sum("нет файла" in t for t in admin(shop)) == 1


async def test_site_uses_its_own_yookassa_shop(tmp_path, sample_pdf, yk):
    """ЮKassa одобрила сайт отдельным магазином: сайт платит через него, бот — через свой."""
    cfg = make_cfg(tmp_path, sample_pdf, yk.url)
    cfg.site_url, cfg.site_origins, cfg.site_checkout = SITE, [SITE], True
    cfg.products_file, cfg.products_dir = write_catalog(tmp_path, sample_pdf)
    cfg.site_shop_id_env, cfg.site_secret_key_env = "555", "live_site_secret_key_123"
    cfg.bot_token = "123456:" + "A" * 35
    cfg.validate()
    assert cfg.site_shop_id == "555" and cfg.shop_id != "555"
    yk.shop_id, yk.secret = "555", "live_site_secret_key_123"     # ЮKassa принимает только ключи сайта
    db = Database(cfg.db_path)
    await db.connect()
    bot_pay = YooKassa(cfg.shop_id, cfg.secret_key, cfg.api_url, timeout=1, backoff=0.01)
    site_pay = YooKassa(cfg.site_shop_id, cfg.site_secret_key, cfg.api_url, timeout=1, backoff=0.01)
    shop = Shop(cfg, db, bot_pay, FakeBot())
    shop.bot_username = "guide_bot"
    shop.site = SiteShop(shop, Catalog.load(cfg.products_file, cfg.products_dir), site_pay)
    await shop.site.init()
    client = TestClient(TestServer(make_app(shop)))
    await client.start_server()
    try:
        data = await (await checkout(client)).json()
        await pay_and_notify(client, yk, data["order"])
        info = await (await client.get(f"/api/orders/{data['token']}")).json()
        assert info["status"] == "succeeded"
        assert await shop.check_account(site_pay, "555") is None
    finally:
        await client.close()
        await bot_pay.close()
        await site_pay.close()
        await db.close()


def test_site_shop_needs_both_values(tmp_path, sample_pdf):
    cfg = make_cfg(tmp_path, sample_pdf, "https://api.yookassa.ru/v3")
    cfg.site_shop_id_env = "555"
    cfg.bot_token = "123456:" + "A" * 35
    cfg.validate()                       # бот не падает из-за магазина сайта
    assert "SITE_YOOKASSA_SECRET_KEY" in cfg.site_shop_error and not cfg.site_payments_enabled
    cfg.site_secret_key_env = "python3 /opt/guide-bot/deploy/set_env.py"   # вставилась чужая строка
    cfg.validate()
    assert "не похож" in cfg.site_shop_error
