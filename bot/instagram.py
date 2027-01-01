"""Автоответчик Instagram: кодовое слово в комментарии или в директе — ссылка на бесплатную главу.

Работает через официальный API Instagram (Instagram API with Instagram Login) для своего
профессионального аккаунта: Meta присылает события на /api/instagram/webhook, бот отвечает
под комментарием и пишет автору в директ (private reply — разрешено в течение 7 дней).

Правила (кодовые слова, тексты, гайды) лежат в instagram.json рядом с products.json.
Персональные данные не хранятся: id собеседников в файле состояния — только в виде хеша.
"""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import random
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from aiohttp import ClientSession, ClientTimeout, web

if TYPE_CHECKING:
    from .service import Shop

log = logging.getLogger(__name__)

REFRESH_EVERY_SEC = 7 * 24 * 3600   # долгоживущий токен живёт 60 дней, продлеваем раз в неделю
SEEN_LIMIT = 5000                   # сколько id событий помнить, чтобы не ответить дважды
ALERT_EVERY_SEC = 6 * 3600
WORD_RE = re.compile(r"[0-9a-zа-я]+")
GUIDE_RE = re.compile(r"^[a-z0-9_-]{1,32}$")


class RulesError(ValueError):
    pass


def normalize(text: str) -> list[str]:
    """Слова сообщения в нижнем регистре, «ё» как «е», без знаков и смайликов."""
    return WORD_RE.findall(text.lower().replace("ё", "е"))


@dataclass
class Rule:
    keywords: list[list[str]]   # каждое ключевое слово — список слов (бывают фразы)
    guide: str
    message: str

    def matches(self, words: list[str]) -> bool:
        for kw in self.keywords:
            n = len(kw)
            if any(words[i:i + n] == kw for i in range(len(words) - n + 1)):
                return True
        return False


@dataclass
class Rules:
    rules: list[Rule] = field(default_factory=list)
    public_replies: list[str] = field(default_factory=list)
    default_message: str = ""
    default_guide: str = ""
    default_every_days: int = 7

    def find(self, text: str) -> Rule | None:
        words = normalize(text)
        return next((r for r in self.rules if r.matches(words)), None)


def load_rules(path: Path) -> Rules:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RulesError(f"нет файла {path.name}") from None
    except (ValueError, UnicodeDecodeError) as e:
        raise RulesError(f"{path.name}: не JSON ({e})") from None
    if not isinstance(data, dict):
        raise RulesError(f"{path.name}: ожидается объект")
    rules = []
    for i, r in enumerate(data.get("rules") or []):
        if not isinstance(r, dict):
            raise RulesError(f"правило {i + 1}: ожидается объект")
        kws = [normalize(str(k)) for k in r.get("keywords") or []]
        kws = [k for k in kws if k]
        guide = str(r.get("guide", "")).strip()
        message = str(r.get("message", "")).strip()
        if not kws:
            raise RulesError(f"правило {i + 1}: нет кодовых слов")
        if guide and not GUIDE_RE.match(guide):
            raise RulesError(f"правило {i + 1}: странный id гайда {guide!r}")
        if not message:
            raise RulesError(f"правило {i + 1}: нет текста сообщения")
        if len(message) > 1000:
            raise RulesError(f"правило {i + 1}: сообщение длиннее 1000 знаков")
        rules.append(Rule(kws, guide, message))
    default = data.get("default") or {}
    replies = [str(x).strip() for x in data.get("public_replies") or [] if str(x).strip()]
    guide = str(default.get("guide", "")).strip()
    if guide and not GUIDE_RE.match(guide):
        raise RulesError(f"default: странный id гайда {guide!r}")
    try:
        every = max(1, int(default.get("every_days", 7)))
    except (TypeError, ValueError):
        raise RulesError("default.every_days: ожидается число") from None
    return Rules(rules, replies, str(default.get("message", "")).strip(), guide, every)


def check_signature(secret: str, body: bytes, header: str) -> bool:
    if not secret or not header.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[7:])


class InstagramError(Exception):
    pass


class Instagram:
    def __init__(self, shop: Shop, rules: Rules, state_path: Path):
        self.shop = shop
        self.cfg = shop.cfg
        self.rules = rules
        self.state_path = state_path
        self.token = self.cfg.ig_access_token
        self._token_source = _hash(self.cfg.ig_access_token)
        self._token_at = 0.0           # когда токен получен или продлён (0 — неизвестно)
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._default_sent: dict[str, float] = {}   # хеш собеседника → когда отправили общий ответ
        self._tasks: set[asyncio.Task] = set()
        self._http: ClientSession | None = None
        self._last_alert = 0.0
        self._load_state()

    # ---------- состояние ----------
    def _load_state(self) -> None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError, UnicodeDecodeError):
            return
        if not isinstance(data, dict):
            return
        # продлённый токен берём из файла, только если в .env с тех пор не вписали новый
        if data.get("token") and data.get("token_source") == self._token_source:
            self.token = str(data["token"])
            self._token_at = float(data.get("token_at") or 0)
        for k in data.get("seen") or []:
            self._seen[str(k)] = None
        self._default_sent = {str(k): float(v) for k, v in (data.get("default_sent") or {}).items()}

    def _save_state(self) -> None:
        cutoff = time.time() - self.rules.default_every_days * 86400
        self._default_sent = {k: v for k, v in self._default_sent.items() if v > cutoff}
        data = {"token": self.token if self.token != self.cfg.ig_access_token else "",
                "token_source": self._token_source, "token_at": self._token_at,
                "seen": list(self._seen)[-SEEN_LIMIT:], "default_sent": self._default_sent}
        tmp = self.state_path.with_suffix(".tmp")
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(self.state_path)

    def _first_time(self, key: str) -> bool:
        if key in self._seen:
            return False
        self._seen[key] = None
        while len(self._seen) > SEEN_LIMIT:
            self._seen.popitem(last=False)
        return True

    # ---------- ссылки и тексты ----------
    def link(self, guide: str, tag: str = "ig") -> str:
        bot = self.shop.bot_username or "ai_bez_lesa_bot"
        payload = f"f_{guide}__{tag}" if guide else tag
        return f"https://t.me/{bot}?start={payload}"

    def file_url(self, guide: str) -> str:
        """Ссылка на PDF бесплатной главы или пустая строка, если главы нет."""
        base = getattr(self.cfg, "ig_free_url", "")
        if not guide or not base:
            return ""
        library = getattr(self.shop, "library", None)
        if library is not None and library.free_path(guide) is None:
            return ""
        return f"{base}/{guide}.pdf"

    def render(self, message: str, guide: str) -> str:
        text = message.replace("{link}", self.link(guide))
        if "{file}" in text:
            url = self.file_url(guide)
            # главы нет — убираем строку со ссылкой на файл целиком
            lines = text.split("\n") if not url else [text.replace("{file}", url)]
            text = "\n".join(line for line in lines if "{file}" not in line)
        return text

    # ---------- API Instagram ----------
    async def _session(self) -> ClientSession:
        if self._http is None or self._http.closed:
            self._http = ClientSession(timeout=ClientTimeout(total=20))
        return self._http

    @property
    def facebook_token(self) -> bool:
        """Токен входа через Facebook (EAA…): бессрочный, работает через graph.facebook.com."""
        return self.token.startswith("EAA")

    @property
    def api_url(self) -> str:
        if self.facebook_token and "graph.instagram.com" in self.cfg.ig_api_url:
            return self.cfg.ig_api_url.replace("graph.instagram.com", "graph.facebook.com")
        return self.cfg.ig_api_url

    async def _post(self, path: str, payload: dict) -> dict:
        http = await self._session()
        url = f"{self.api_url}/{path.lstrip('/')}"
        async with http.post(url, json=payload, headers={"Authorization": f"Bearer {self.token}"}) as r:
            text = await r.text()
            if r.status >= 400:
                raise InstagramError(f"{path}: HTTP {r.status} {text[:300]}")
            try:
                return json.loads(text)
            except ValueError:
                return {}

    async def private_reply(self, ig_id: str, comment_id: str, text: str) -> None:
        await self._post(f"{ig_id}/messages", {"recipient": {"comment_id": comment_id}, "message": {"text": text}})

    async def send_file(self, ig_id: str, recipient: dict, url: str) -> None:
        attachment = {"type": "file", "payload": {"url": url, "is_reusable": True}}
        await self._post(f"{ig_id}/messages", {"recipient": recipient, "message": {"attachment": attachment}})

    async def _try_file(self, ig_id: str, recipient: dict, guide: str) -> None:
        """Прикладывает PDF главы. Текст со ссылкой уже ушёл, поэтому ошибка здесь не критична."""
        url = self.file_url(guide)
        if not url:
            return
        try:
            await self.send_file(ig_id, recipient, url)
        except InstagramError as e:
            log.info("Instagram: файл главы не отправлен (%s)", e)

    async def public_reply(self, comment_id: str, text: str) -> None:
        await self._post(f"{comment_id}/replies", {"message": text})

    async def send_dm(self, ig_id: str, user_id: str, text: str) -> None:
        await self._post(f"{ig_id}/messages", {"recipient": {"id": user_id}, "message": {"text": text}})

    async def refresh_token(self) -> bool:
        http = await self._session()
        url = f"{self.cfg.ig_refresh_url}?grant_type=ig_refresh_token&access_token={self.token}"
        async with http.get(url) as r:
            data = await r.json(content_type=None)
            if r.status >= 400 or not isinstance(data, dict) or not data.get("access_token"):
                raise InstagramError(f"продление токена: HTTP {r.status}")
        self.token = str(data["access_token"])
        self._token_at = time.time()
        self._save_state()
        log.info("Instagram: токен продлён ещё на %s дн.", int(data.get("expires_in", 0)) // 86400)
        return True

    async def run_refresh(self) -> None:
        """Фоновое продление токена раз в неделю (первое — через сутки после запуска)."""
        if self.facebook_token:
            log.info("Instagram: токен входа через Facebook, продление не нужно.")
            return
        await asyncio.sleep(24 * 3600 if not self._token_at else max(60.0, self._token_at + REFRESH_EVERY_SEC - time.time()))
        while True:
            try:
                await self.refresh_token()
            except Exception as e:
                log.warning("Instagram: не удалось продлить токен: %s", e)
                await self._alert(f"Instagram: не удалось продлить токен ({e}). Автоответы могут перестать работать.")
                await asyncio.sleep(6 * 3600)
                continue
            await asyncio.sleep(REFRESH_EVERY_SEC)

    async def _alert(self, text: str) -> None:
        now = time.monotonic()
        if not self._last_alert or now - self._last_alert > ALERT_EVERY_SEC:
            self._last_alert = now
            with contextlib.suppress(Exception):
                await self.shop._notify_admins(text)

    # ---------- события ----------
    async def handle_payload(self, data: dict) -> None:
        if data.get("object") != "instagram":
            return
        for entry in data.get("entry") or []:
            if not isinstance(entry, dict):
                continue
            ig_id = str(entry.get("id", ""))
            for change in entry.get("changes") or []:
                if isinstance(change, dict) and change.get("field") == "comments":
                    await self._safe(self.on_comment(ig_id, change.get("value") or {}))
            for msg in entry.get("messaging") or []:
                if isinstance(msg, dict):
                    await self._safe(self.on_message(ig_id, msg))
        self._save_state()

    async def _safe(self, coro) -> None:
        try:
            await coro
        except InstagramError as e:
            log.warning("Instagram: %s", e)
            await self._alert(f"Instagram: ошибка ответа — {e}")
        except Exception:
            log.exception("Instagram: ошибка обработки события")

    async def on_comment(self, ig_id: str, value: dict) -> None:
        comment_id = str(value.get("id", ""))
        text = str(value.get("text", ""))
        author = value.get("from") or {}
        if not comment_id or not ig_id or str(author.get("id", "")) == ig_id:
            return   # свои комментарии (в том числе наши же ответы) пропускаем
        if value.get("parent_id"):
            return   # ответ в ветке — не реагируем, чтобы не отвечать на наши же ответы и переписки
        rule = self.rules.find(text)
        if rule is None or not self._first_time(f"c:{comment_id}"):
            return
        await self.private_reply(ig_id, comment_id, self.render(rule.message, rule.guide))
        # Instagram разрешает одно личное сообщение на комментарий до ответа человека; пробуем, но без гарантий
        await self._try_file(ig_id, {"comment_id": comment_id}, rule.guide)
        if self.rules.public_replies:
            with contextlib.suppress(InstagramError):   # публичный ответ — приятный бонус, не критично
                await self.public_reply(comment_id, random.choice(self.rules.public_replies))
        log.info("Instagram: ответ на комментарий по слову, гайд %s", rule.guide or "—")

    async def on_message(self, ig_id: str, msg: dict) -> None:
        message = msg.get("message") or {}
        sender = str((msg.get("sender") or {}).get("id", ""))
        mid = str(message.get("mid", ""))
        if not sender or sender == ig_id or message.get("is_echo") or not mid:
            return
        if not self._first_time(f"m:{mid}"):
            return
        text = str(message.get("text", ""))
        rule = self.rules.find(text) if text else None
        who = _hash(sender)
        if rule is not None:
            await self.send_dm(ig_id, sender, self.render(rule.message, rule.guide))
            await self._try_file(ig_id, {"id": sender}, rule.guide)
            self._default_sent[who] = time.time()
            log.info("Instagram: ответ в директ по слову, гайд %s", rule.guide or "—")
            return
        # общий ответ — не чаще раза в N дней одному человеку, чтобы не мешать живой переписке
        last = self._default_sent.get(who, 0)
        if self.rules.default_message and time.time() - last > self.rules.default_every_days * 86400:
            await self.send_dm(ig_id, sender, self.render(self.rules.default_message, self.rules.default_guide))
            self._default_sent[who] = time.time()
            log.info("Instagram: общий ответ в директ")

    def spawn(self, data: dict) -> None:
        task = asyncio.create_task(self.handle_payload(data), name="instagram")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def close(self) -> None:
        for t in list(self._tasks):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(t, 10)
        if self._http is not None:
            await self._http.close()


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16] if value else ""


def add_routes(app: web.Application, ig: Instagram) -> None:
    async def verify(request: web.Request) -> web.Response:
        q = request.query
        if q.get("hub.mode") == "subscribe" and ig.cfg.ig_verify_token and \
                hmac.compare_digest(q.get("hub.verify_token", ""), ig.cfg.ig_verify_token):
            return web.Response(text=q.get("hub.challenge", ""))
        return web.Response(status=403, text="forbidden")

    async def receive(request: web.Request) -> web.Response:
        body = await request.read()
        if not check_signature(ig.cfg.ig_app_secret, body, request.headers.get("X-Hub-Signature-256", "")):
            log.warning("Instagram: событие с неверной подписью отклонено")
            return web.Response(status=403, text="bad signature")
        try:
            data = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return web.Response(status=400, text="bad json")
        if isinstance(data, dict):
            ig.spawn(data)   # Meta ждёт ответа быстро — обрабатываем в фоне
        return web.Response(text="ok")

    app.router.add_get("/api/instagram/webhook", verify)
    app.router.add_post("/api/instagram/webhook", receive)
