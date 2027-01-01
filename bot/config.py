"""Настройки бота. Все значения берутся из переменных окружения (файл .env)."""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
# interpolate=False: пароли с «$» (например, «a$b» или «${x}») читаются как есть
load_dotenv(BASE_DIR / ".env", interpolate=False)


class ConfigError(SystemExit):
    """Понятная ошибка настройки вместо трассировки Python."""


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "да"}


def _int(name: str, default: int, minimum: int | None = None) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} в .env должно быть целым числом, сейчас: «{raw}»") from None
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} в .env должно быть не меньше {minimum}, сейчас: {value}")
    return value


def _int_list(name: str) -> list[int]:
    raw = os.getenv(name, "")
    items = [x for x in raw.replace(" ", "").split(",") if x]
    bad = [x for x in items if not x.lstrip("-").isdigit()]
    if bad:
        raise ConfigError(f"{name} в .env — числовые Telegram ID через запятую, непонятно: {', '.join(bad)}")
    return [int(x) for x in items]


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


@dataclass
class Config:
    bot_token: str = field(default_factory=lambda: _env("BOT_TOKEN"))

    # ---- ЮKassa ----
    # Идентификатор магазина (shopId) и секретный ключ: личный кабинет ЮKassa → Интеграция → Ключи API
    shop_id: str = field(default_factory=lambda: _env("YOOKASSA_SHOP_ID"))
    secret_key: str = field(default_factory=lambda: _env("YOOKASSA_SECRET_KEY"))
    # Отдельный магазин ЮKassa для оплаты на сайте (ЮKassa одобряет сайт как отдельный магазин).
    # Пусто — сайт принимает оплату через магазин бота (YOOKASSA_SHOP_ID).
    site_shop_id_env: str = field(default_factory=lambda: _env("SITE_YOOKASSA_SHOP_ID"))
    site_secret_key_env: str = field(default_factory=lambda: _env("SITE_YOOKASSA_SECRET_KEY"))
    api_url: str = field(default_factory=lambda: _env("YOOKASSA_API_URL", "https://api.yookassa.ru/v3").rstrip("/"))
    # Принимать уведомления только с адресов ЮKassa. Даже без этой проверки поддельное уведомление
    # ничего не даёт: бот всегда перепроверяет платёж через API.
    check_ip: bool = field(default_factory=lambda: _bool("YOOKASSA_CHECK_IP", True))
    # Второй успешный платёж того же покупателя автоматически возвращается
    auto_refund_duplicates: bool = field(default_factory=lambda: _bool("AUTO_REFUND_DUPLICATES", True))
    # Тестовый режим (тестовый магазин ЮKassa): ссылку на оплату получают только администраторы.
    test_mode: bool = field(default_factory=lambda: _bool("PAYMENTS_TEST_MODE", False))

    # ---- товар ----
    price_rub: int = field(default_factory=lambda: _int("PRICE_RUB", 1490, minimum=1))
    product_title: str = field(default_factory=lambda: _env("PRODUCT_TITLE", "Гайд «ИИ без тёмного леса»"))
    payment_description: str = field(default_factory=lambda: _env("PAYMENT_DESCRIPTION", "Гайд ИИ без тёмного леса, PDF"))
    product_file: Path = field(default_factory=lambda: BASE_DIR / _env("PRODUCT_FILE", "data/guide.pdf"))
    product_filename: str = field(default_factory=lambda: _env("PRODUCT_FILENAME", "ИИ без тёмного леса — гайд 2026.pdf"))
    watermark: bool = field(default_factory=lambda: _bool("WATERMARK", True))

    # ---- контакты ----
    admin_ids: list[int] = field(default_factory=lambda: _int_list("ADMIN_IDS"))
    offer_url: str = field(default_factory=lambda: _env("OFFER_URL"))
    support_username: str = field(default_factory=lambda: _env("SUPPORT_USERNAME").lstrip("@"))
    # Реквизиты продавца — подставляются в оферту и в раздел «Поддержка»
    seller_name: str = field(default_factory=lambda: _env("SELLER_NAME"))
    seller_inn: str = field(default_factory=lambda: _env("SELLER_INN"))
    seller_email: str = field(default_factory=lambda: _env("SELLER_EMAIL"))
    seller_info: str = field(default_factory=lambda: _env("SELLER_INFO"))

    # ---- веб-сервер для уведомлений об оплате ----
    web_enabled: bool = field(default_factory=lambda: _bool("WEB_ENABLED", True))
    web_host: str = field(default_factory=lambda: _env("WEB_HOST", "127.0.0.1"))
    web_port: int = field(default_factory=lambda: _int("WEB_PORT", 8080, minimum=1))
    public_url: str = field(default_factory=lambda: _env("PUBLIC_URL").rstrip("/"))

    # ---- продажи на сайте ----
    # Адрес сайта без «/» в конце: сюда ЮKassa возвращает покупателя (страница заказа /order/)
    site_url: str = field(default_factory=lambda: _env("SITE_URL").rstrip("/"))
    # Адреса (origin), с которых сайт обращается к API, через запятую. По умолчанию — из SITE_URL.
    site_origins: list[str] = field(default_factory=lambda: [x.strip().rstrip("/") for x in _env("SITE_ORIGINS").split(",") if x.strip()])
    products_file: Path = field(default_factory=lambda: BASE_DIR / _env("PRODUCTS_FILE", "products.json"))
    products_dir: Path = field(default_factory=lambda: BASE_DIR / _env("PRODUCTS_DIR", "data/products"))
    # В тестовом режиме оплата на сайте закрыта (на сайте нельзя узнать администратора). Для проверки
    # тестовым магазином ЮKassa её можно временно открыть.
    site_test_open: bool = field(default_factory=lambda: _bool("SITE_TEST_OPEN", False))
    # Приём оплаты на сайте включается отдельно — после того как ЮKassa одобрит сайт как канал продаж
    site_checkout: bool = field(default_factory=lambda: _bool("SITE_CHECKOUT", False))
    # Бесплатные первые главы ({id}.pdf) — бот присылает их по ссылке t.me/бот?start=f_{id}.
    # На сервере с сайтом это папка free собранного сайта.
    free_dir: Path = field(default_factory=lambda: BASE_DIR / _env("FREE_DIR", "data/free"))

    # ---- автоответчик Instagram (bot/instagram.py) ----
    # Приложение в кабинете разработчика Meta → Instagram → «API setup with Instagram login».
    # Токен — долгоживущий токен аккаунта; бот сам продлевает его раз в неделю.
    ig_access_token: str = field(default_factory=lambda: _env("IG_ACCESS_TOKEN"))
    ig_app_secret: str = field(default_factory=lambda: _env("IG_APP_SECRET"))
    # Любая длинная случайная строка: её же вписываете в кабинете Meta при подключении вебхука
    ig_verify_token: str = field(default_factory=lambda: _env("IG_VERIFY_TOKEN"))
    ig_rules_file: Path = field(default_factory=lambda: BASE_DIR / _env("IG_RULES_FILE", "instagram.json"))
    ig_api_url: str = field(default_factory=lambda: _env("IG_API_URL", "https://graph.instagram.com/v24.0").rstrip("/"))
    ig_refresh_url: str = field(default_factory=lambda: _env("IG_REFRESH_URL", "https://graph.instagram.com/refresh_access_token"))
    # Откуда Instagram скачивает PDF бесплатных глав ({id}.pdf). По умолчанию — папка free сайта.
    ig_free_url: str = field(default_factory=lambda: _env("IG_FREE_URL").rstrip("/"))

    # ---- связь с Telegram ----
    # Примеры: socks5://user:pass@1.2.3.4:1080  или  http://127.0.0.1:10809
    telegram_proxy: str = field(default_factory=lambda: _env("TELEGRAM_PROXY"))

    # ---- техническое ----
    poll_interval_sec: int = field(default_factory=lambda: _int("POLL_INTERVAL_SEC", 15, minimum=1))
    payment_ttl_min: int = field(default_factory=lambda: _int("PAYMENT_TTL_MIN", 60, minimum=5))
    db_path: Path = field(default_factory=lambda: BASE_DIR / _env("DB_PATH", "data/bot.db"))

    def __post_init__(self) -> None:
        # своя страница оферты на сервере бота, если ссылка не задана вручную
        if not self.offer_url and self.public_url:
            self.offer_url = f"{self.public_url}/offer"
        if not self.ig_free_url and self.public_url:
            self.ig_free_url = f"{self.public_url}/free"
        if self.site_url and not self.site_origins:
            m = re.match(r"^(https?://[^/]+)", self.site_url)
            if m:
                self.site_origins = [m.group(1)]
        if not self.seller_info and self.seller_name:
            self.seller_info = f"{self.seller_name}, самозанятый" + (f", ИНН {self.seller_inn}" if self.seller_inn else "")

    @property
    def instagram_enabled(self) -> bool:
        return bool(self.ig_access_token and self.ig_app_secret and self.ig_verify_token)

    @property
    def payments_enabled(self) -> bool:
        """Без данных ЮKassa бот работает в режиме витрины: всё показывает, но оплату не принимает."""
        return bool(self.shop_id and self.secret_key and self.public_url)

    @property
    def site_separate_shop(self) -> bool:
        return bool(self.site_shop_id_env or self.site_secret_key_env)

    @property
    def site_shop_id(self) -> str:
        return self.site_shop_id_env if self.site_separate_shop else self.shop_id

    @property
    def site_secret_key(self) -> str:
        return self.site_secret_key_env if self.site_separate_shop else self.secret_key

    @property
    def site_payments_enabled(self) -> bool:
        if getattr(self, "site_shop_error", ""):
            return False
        return bool(self.site_shop_id and self.site_secret_key and self.public_url)

    def _site_shop_problem(self) -> str:
        if not self.site_separate_shop:
            return ""
        if not self.site_shop_id_env:
            return "не заполнен SITE_YOOKASSA_SHOP_ID"
        if not self.site_secret_key_env:
            return "не заполнен SITE_YOOKASSA_SECRET_KEY"
        if not self.site_shop_id_env.isdigit():
            return f"SITE_YOOKASSA_SHOP_ID — числовой идентификатор магазина, сейчас: «{self.site_shop_id_env[:20]}»"
        if not re.fullmatch(r"(live|test)_[A-Za-z0-9_-]{10,}", self.site_secret_key_env):
            return "SITE_YOOKASSA_SECRET_KEY не похож на секретный ключ ЮKassa (live_…)"
        if self.site_secret_key_env.startswith("test_") and not self.test_mode:
            return "ключ тестового магазина сайта (test_…) — включите PAYMENTS_TEST_MODE=true"
        if not self.public_url:
            return "не заполнен PUBLIC_URL"
        return ""

    @property
    def showcase_reason(self) -> str:
        """Почему оплата выключена (пусто — включена)."""
        if self.payments_enabled:
            return ""
        missing = [name for name, value in (("YOOKASSA_SHOP_ID", self.shop_id), ("YOOKASSA_SECRET_KEY", self.secret_key),
                                            ("PUBLIC_URL", self.public_url)) if not value]
        return "не заполнено в .env: " + ", ".join(missing)

    def can_buy(self, user_id: int) -> bool:
        """Можно ли этому пользователю выдать ссылку на оплату."""
        if not self.payments_enabled:
            return False
        return not self.test_mode or user_id in self.admin_ids

    def validate(self) -> None:
        if not self.bot_token:
            raise ConfigError("Не заполнен BOT_TOKEN в файле .env")
        # Неполные данные ЮKassa — не повод останавливать бота: он работает в режиме витрины,
        # а причину пишет в журнал и присылает администратору (см. showcase_reason).
        if self.shop_id and not self.shop_id.isdigit():
            raise ConfigError(f"YOOKASSA_SHOP_ID — числовой идентификатор магазина, сейчас: «{self.shop_id}»")
        if self.secret_key and not re.fullmatch(r"(live|test)_[A-Za-z0-9_-]{10,}", self.secret_key):
            raise ConfigError("YOOKASSA_SECRET_KEY — секретный ключ вида live_… (или test_… для тестового магазина)")
        if self.secret_key.startswith("test_") and not self.test_mode:
            raise ConfigError("Ключ тестового магазина (test_…) — включите PAYMENTS_TEST_MODE=true, иначе гайд "
                              "получал бы любой, кто «оплатил» тестовой картой")
        # Ошибка в данных магазина сайта не останавливает бота: оплата на сайте выключается,
        # а причина приходит администратору (site_shop_error) — бот и выдача купленного продолжают работать.
        self.site_shop_error = self._site_shop_problem()
        if not self.api_url.startswith("https://") and not self.api_url.startswith("http://127.0.0.1"):
            raise ConfigError("YOOKASSA_API_URL должен начинаться с https://")
        if self.shop_id and self.secret_key and not self.public_url:
            raise ConfigError("Для приёма оплаты нужен PUBLIC_URL — адрес бота с https://, на него ЮKassa "
                              "возвращает покупателя и присылает уведомления")
        if not 1 <= self.web_port <= 65535:
            raise ConfigError(f"WEB_PORT должен быть от 1 до 65535, сейчас: {self.web_port}")
        if self.public_url and not self.public_url.startswith("https://"):
            raise ConfigError("PUBLIC_URL должен начинаться с https:// — уведомления об оплате принимаются только по HTTPS")
        if self.site_url and not self.site_url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
            raise ConfigError("SITE_URL должен начинаться с https://")
        if not self.product_file.exists():
            raise ConfigError(f"Не найден файл продукта: {self.product_file}. Положите PDF в папку data/.")

    @property
    def site_enabled(self) -> bool:
        return bool(self.site_url)

    @property
    def price_str(self) -> str:
        return f"{self.price_rub:.2f}"

    @property
    def return_url(self) -> str:
        """Куда ЮKassa возвращает покупателя после оплаты (оттуда — обратно в бота)."""
        return f"{self.public_url}/pay/success" if self.public_url else ""

    @property
    def notify_url(self) -> str:
        """Адрес для HTTP-уведомлений — его вписывают в кабинете ЮKassa (Интеграция → HTTP-уведомления)."""
        return f"{self.public_url}/pay/notify" if self.public_url else ""
