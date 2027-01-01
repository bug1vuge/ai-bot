"""Автоответчик Instagram против поддельного API Instagram."""
import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from bot.instagram import Instagram, RulesError, add_routes, check_signature, load_rules, normalize

SECRET = "app-secret"
VERIFY = "verify-me"
IG_ID = "17841400000000001"
RULES = {
    "public_replies": ["Отправил в директ"],
    "rules": [
        {"keywords": ["фото"], "guide": "sellers", "message": "Глава для селлеров: {link}"},
        {"keywords": ["контент план"], "guide": "smm", "message": "SMM: {link}"},
    ],
    "default": {"message": "Привет! Все главы: {link}", "every_days": 7},
}


class FakeGraph:
    def __init__(self):
        self.calls: list[tuple[str, dict, str]] = []
        self.fail_public = False

    def app(self) -> web.Application:
        async def post(request: web.Request) -> web.Response:
            body = await request.json()
            self.calls.append((request.path, body, request.headers.get("Authorization", "")))
            if self.fail_public and request.path.endswith("/replies"):
                return web.json_response({"error": {"message": "nope"}}, status=400)
            return web.json_response({"id": "x"})

        async def refresh(request: web.Request) -> web.Response:
            assert request.query["grant_type"] == "ig_refresh_token"
            return web.json_response({"access_token": "new-token", "expires_in": 5184000})

        app = web.Application()
        app.router.add_post("/v24.0/{tail:.*}", post)
        app.router.add_get("/refresh_access_token", refresh)
        return app


@pytest.fixture
async def graph():
    fake = FakeGraph()
    server = TestServer(fake.app())
    await server.start_server()
    fake.url = str(server.make_url(""))
    yield fake
    await server.close()


def make_ig(tmp_path, graph, rules=RULES, token="tok"):
    path = tmp_path / "instagram.json"
    path.write_text(json.dumps(rules, ensure_ascii=False), encoding="utf-8")
    cfg = SimpleNamespace(ig_access_token=token, ig_app_secret=SECRET, ig_verify_token=VERIFY,
                          ig_api_url=f"{graph.url}/v24.0", ig_refresh_url=f"{graph.url}/refresh_access_token")
    alerts = []

    async def notify(text):
        alerts.append(text)

    shop = SimpleNamespace(cfg=cfg, bot_username="ai_bez_lesa_bot", _notify_admins=notify)
    ig = Instagram(shop, load_rules(path), tmp_path / "state.json")
    ig.alerts = alerts
    return ig


def comment(cid, text, author="555", parent=None):
    value = {"id": cid, "text": text, "from": {"id": author, "username": "someone"}, "media": {"id": "m1"}}
    if parent:
        value["parent_id"] = parent
    return {"object": "instagram", "entry": [{"id": IG_ID, "time": 1, "changes": [{"field": "comments", "value": value}]}]}


def dm(mid, text, sender="777", echo=False):
    message = {"mid": mid, "text": text}
    if echo:
        message["is_echo"] = True
    return {"object": "instagram", "entry": [{"id": IG_ID, "time": 1, "messaging": [
        {"sender": {"id": sender}, "recipient": {"id": IG_ID}, "timestamp": 1, "message": message}]}]}


def test_normalize_and_match():
    assert normalize("ФОТО!!! 🔥 Ёлка") == ["фото", "елка"]
    rules = load_rules_from(RULES)
    assert rules.find("Хочу фото, пожалуйста").guide == "sellers"
    assert rules.find("фотография") is None            # слово целиком, а не часть
    assert rules.find("нужен КОНТЕНТ-ПЛАН").guide == "smm"  # фраза через дефис
    assert rules.find("просто привет") is None


def load_rules_from(data, tmp=None):
    import tempfile
    from pathlib import Path
    d = Path(tempfile.mkdtemp())
    p = d / "r.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return load_rules(p)


def test_rules_validation():
    with pytest.raises(RulesError):
        load_rules_from({"rules": [{"keywords": [], "message": "x"}]})
    with pytest.raises(RulesError):
        load_rules_from({"rules": [{"keywords": ["a"], "message": ""}]})
    with pytest.raises(RulesError):
        load_rules_from({"rules": [{"keywords": ["a"], "guide": "../etc", "message": "x"}]})


def test_repo_rules_file_is_valid():
    from pathlib import Path
    rules = load_rules(Path(__file__).resolve().parents[1] / "instagram.json")
    assert rules.rules and rules.default_message
    assert all("{link}" in r.message for r in rules.rules)
    for r in rules.rules:   # в Instagram без цен и «купите»
        assert "₽" not in r.message and "купит" not in r.message.lower()


def test_signature():
    body = b'{"a":1}'
    sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    assert check_signature(SECRET, body, sig)
    assert not check_signature(SECRET, body + b" ", sig)
    assert not check_signature(SECRET, body, "")
    assert not check_signature("", body, sig)


async def test_comment_keyword_sends_private_and_public_reply(tmp_path, graph):
    ig = make_ig(tmp_path, graph)
    await ig.handle_payload(comment("c1", "ФОТО"))
    paths = [c[0] for c in graph.calls]
    assert paths == [f"/v24.0/{IG_ID}/messages", "/v24.0/c1/replies"]
    body = graph.calls[0][1]
    assert body["recipient"] == {"comment_id": "c1"}
    assert "https://t.me/ai_bez_lesa_bot?start=f_sellers__ig" in body["message"]["text"]
    assert graph.calls[0][2] == "Bearer tok"
    # тот же комментарий повторно (Meta иногда присылает дважды) — без второго ответа
    await ig.handle_payload(comment("c1", "ФОТО"))
    assert len(graph.calls) == 2


async def test_comment_ignored_cases(tmp_path, graph):
    ig = make_ig(tmp_path, graph)
    await ig.handle_payload(comment("c2", "классный ролик"))          # нет кодового слова
    await ig.handle_payload(comment("c3", "фото", author=IG_ID))      # наш собственный комментарий
    await ig.handle_payload(comment("c4", "фото", parent="c1"))       # ответ в ветке
    assert graph.calls == []


async def test_public_reply_failure_is_not_fatal(tmp_path, graph):
    graph.fail_public = True
    ig = make_ig(tmp_path, graph)
    await ig.handle_payload(comment("c5", "фото"))
    assert graph.calls[0][0].endswith("/messages")   # главное — сообщение в директ ушло
    assert ig.alerts == []


async def test_dm_keyword_and_default_once(tmp_path, graph):
    ig = make_ig(tmp_path, graph)
    await ig.handle_payload(dm("m1", "контент план"))
    assert graph.calls[-1][1]["recipient"] == {"id": "777"}
    assert "f_smm__ig" in graph.calls[-1][1]["message"]["text"]
    await ig.handle_payload(dm("m2", "привет", sender="888"))
    assert "start=ig" in graph.calls[-1][1]["message"]["text"]
    n = len(graph.calls)
    await ig.handle_payload(dm("m3", "а когда скидки?", sender="888"))   # общий ответ второй раз не шлём
    await ig.handle_payload(dm("m4", "фото", echo=True))                 # наше же исходящее
    await ig.handle_payload(dm("m2", "привет", sender="888"))            # повтор события
    assert len(graph.calls) == n


async def test_state_survives_restart_without_personal_ids(tmp_path, graph):
    ig = make_ig(tmp_path, graph)
    await ig.handle_payload(dm("m1", "привет", sender="999"))
    raw = (tmp_path / "state.json").read_text()
    assert "999" not in raw   # id собеседника хранится только хешем
    ig2 = make_ig(tmp_path, graph)
    n = len(graph.calls)
    await ig2.handle_payload(dm("m9", "ещё вопрос", sender="999"))
    await ig2.handle_payload(comment("c1x", "нет слова"))
    assert len(graph.calls) == n


async def test_token_refresh_persists_and_env_change_wins(tmp_path, graph):
    ig = make_ig(tmp_path, graph)
    await ig.refresh_token()
    assert ig.token == "new-token"
    assert make_ig(tmp_path, graph).token == "new-token"          # после перезапуска — продлённый
    assert make_ig(tmp_path, graph, token="other").token == "other"  # в .env вписали новый — берём его


async def test_webhook_routes(tmp_path, graph):
    ig = make_ig(tmp_path, graph)
    app = web.Application()
    add_routes(app, ig)
    async with TestClient(TestServer(app)) as client:
        r = await client.get("/api/instagram/webhook", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "42"})
        assert r.status == 200 and await r.text() == "42"
        r = await client.get("/api/instagram/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "42"})
        assert r.status == 403
        body = json.dumps(comment("c7", "фото")).encode()
        r = await client.post("/api/instagram/webhook", data=body, headers={"X-Hub-Signature-256": "sha256=bad"})
        assert r.status == 403
        sig = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
        r = await client.post("/api/instagram/webhook", data=body, headers={"X-Hub-Signature-256": sig})
        assert r.status == 200
        for _ in range(50):
            if graph.calls:
                break
            import asyncio
            await asyncio.sleep(0.02)
        assert graph.calls and graph.calls[0][1]["recipient"] == {"comment_id": "c7"}
    await ig.close()


def test_facebook_token_switches_api_url(tmp_path):
    cfg = SimpleNamespace(ig_access_token="IGAAexample", ig_app_secret=SECRET, ig_verify_token=VERIFY,
                          ig_api_url="https://graph.instagram.com/v24.0", ig_refresh_url="x")
    path = tmp_path / "instagram.json"
    path.write_text(json.dumps(RULES, ensure_ascii=False), encoding="utf-8")
    ig = Instagram(SimpleNamespace(cfg=cfg, bot_username="b"), load_rules(path), tmp_path / "s.json")
    assert not ig.facebook_token and ig.api_url == "https://graph.instagram.com/v24.0"
    ig.token = "EAAexample"
    assert ig.facebook_token and ig.api_url == "https://graph.facebook.com/v24.0"


async def test_free_chapter_file_attached(tmp_path, graph):
    rules = dict(RULES, rules=[{"keywords": ["фото"], "guide": "sellers", "message": "Глава: {file}\nБот: {link}"}])
    ig = make_ig(tmp_path, graph, rules=rules)
    ig.cfg.ig_free_url = "https://aibezlesa.ru/free"
    await ig.handle_payload(dm("m1", "фото"))
    text_call, file_call = graph.calls[-2], graph.calls[-1]
    assert "Глава: https://aibezlesa.ru/free/sellers.pdf" in text_call[1]["message"]["text"]
    assert file_call[1]["message"]["attachment"] == {
        "type": "file", "payload": {"url": "https://aibezlesa.ru/free/sellers.pdf", "is_reusable": True}}
    # главы нет в библиотеке: строка с {file} пропадает, файл не отправляется
    ig.shop.library = SimpleNamespace(free_path=lambda guide: None)
    n = len(graph.calls)
    await ig.handle_payload(dm("m2", "фото", sender="999"))
    assert len(graph.calls) == n + 1
    assert graph.calls[-1][1]["message"]["text"] == "Бот: https://t.me/ai_bez_lesa_bot?start=f_sellers__ig"
