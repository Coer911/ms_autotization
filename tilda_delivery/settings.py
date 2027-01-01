"""Настройки из окружения. Секретов в коде нет."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field

# Коды регионов СДЭК без бесплатной доставки: Сибирь, Дальний Восток, Ямал и Ненецкий АО.
FAR_REGIONS = frozenset({
    2, 4, 13, 15, 23, 25, 53, 54, 74, 75,
    10, 12, 14, 18, 20, 49, 55, 56, 59, 76, 83,
    6, 77,
})
# Названия тех же регионов (регулярные выражения): в адресе пункта Ozon кода региона нет.
REGION_NAMES = {
    2: r"алтайск", 25: r"алтай\b", 12: r"бурят", 75: r"т[ыу]ва\b", 74: r"хакас", 13: r"красноярск",
    4: r"иркутск", 54: r"кемеровск", 23: r"новосибирск", 15: r"омск", 53: r"томск", 10: r"саха\b",
    49: r"забайкальск", 55: r"камчатск", 18: r"приморск", 14: r"хабаровск", 56: r"амурск", 59: r"магаданск",
    20: r"сахалинск", 76: r"еврейск", 83: r"чукотск", 6: r"ямало", 77: r"(?<!ямало-)ненецк",
}


def is_far(address: str, regions: frozenset[int]) -> bool:
    """Дальний ли регион у адреса «Россия, Приморский Край, Владивосток, ...». Непонятный адрес: да."""
    parts = [p.strip().lower() for p in address.split(",")]
    if len(parts) < 3 or parts[0] != "россия":
        return True
    return any(re.search(r"\b" + REGION_NAMES[code], parts[1]) for code in regions)


DEFAULT_ORIGINS = ("https://cultura-coffee.ru", "https://www.cultura-coffee.ru")


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    # OAuth-токен приложения «Ozon Доставка» в кабинете продавца. Api-Key не подходит.
    ozon_token: str = ""
    # Либо приложение: владелец один раз подтверждает доступ на /oauth/start, дальше токен обновляется сам.
    ozon_client_id: str = ""
    ozon_client_secret: str = ""
    ozon_token_url: str = "https://xapi.ozon.ru/oauth/token"
    ozon_redirect_uri: str = ""
    # Права через пробел. Запрашиваем только нужные для доставки.
    ozon_scopes: str = ""
    # Токен другого магазина сервер не примет.
    ozon_seller_id: str = ""
    # Файл на постоянном томе: refresh_token меняется при каждом обновлении.
    ozon_token_file: str = "/data/ozon_token.json"
    ozon_base_url: str = "https://api-seller.ozon.ru"
    # Ключ подписи расчёта доставки. Без него /api/options не работает.
    signing_key: str = ""
    # Сколько секунд действует подписанный расчёт.
    quote_ttl: int = 2 * 60 * 60
    # Схема доставки для /v2/delivery/checkout: MIX, FBO или FBS.
    delivery_schema: str = "MIX"
    # Цена для покупателя в рублях. None: сумма из расчёта Ozon.
    fixed_price: int | None = None
    # СДЭК: Account и Secure password из личного кабинета, раздел «Интеграция».
    cdek_account: str = ""
    cdek_password: str = ""
    cdek_base_url: str = "https://api.cdek.ru"
    # Код города отправления в справочнике СДЭК.
    cdek_from: int = 0
    cdek_tariff_pickup: int = 136  # Посылка склад-склад
    cdek_tariff_postamat: int = 368  # Посылка склад-постамат
    cdek_tariff_courier: int = 137  # Посылка склад-дверь
    # Бесплатно от этой суммы товаров, в рублях. 0: бесплатной доставки нет.
    free_from: int = 0
    far_regions: frozenset[int] = FAR_REGIONS
    # Вес штуки в граммах, если артикула нет в weights.json.
    default_grams: int = 500
    origins: tuple[str, ...] = DEFAULT_ORIGINS
    # Артикул товара в Тильде -> offer_id в Ozon. Кого нет в карте, тот идёт как есть.
    sku_map: dict[str, str] = field(default_factory=dict)
    # Запросов в минуту с одного IP.
    rate_per_minute: int = 60
    host: str = "0.0.0.0"
    port: int = 8080

    @property
    def ozon_oauth(self) -> bool:
        return bool(self.ozon_client_id and self.ozon_client_secret)

    @property
    def ozon_ready(self) -> bool:
        return bool(self.ozon_token) or self.ozon_oauth

    @property
    def cdek_ready(self) -> bool:
        return bool(self.cdek_account and self.cdek_password and self.cdek_from)

    @property
    def signing_ready(self) -> bool:
        return len(self.signing_key) >= 32


def _int(env: dict, name: str, default: int, low: int, high: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise SettingsError(f"{name} должен быть целым числом") from exc
    if not low <= value <= high:
        raise SettingsError(f"{name} должен быть от {low} до {high}")
    return value


def load(env: dict | None = None) -> Settings:
    env = os.environ if env is None else env
    schema = env.get("TILDA_DELIVERY_SCHEMA", "MIX").strip().upper() or "MIX"
    if schema not in {"MIX", "FBO", "FBS"}:
        raise SettingsError("TILDA_DELIVERY_SCHEMA должен быть MIX, FBO или FBS")
    origins_raw = env.get("TILDA_DELIVERY_ORIGINS", "").strip()
    origins = tuple(o.strip().rstrip("/") for o in origins_raw.split(",") if o.strip()) or DEFAULT_ORIGINS
    sku_map_raw = env.get("TILDA_DELIVERY_SKU_MAP", "").strip()
    sku_map: dict[str, str] = {}
    if sku_map_raw:
        try:
            parsed = json.loads(sku_map_raw)
        except json.JSONDecodeError as exc:
            raise SettingsError("TILDA_DELIVERY_SKU_MAP должен быть JSON-объектом") from exc
        if not isinstance(parsed, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and k and v for k, v in parsed.items()
        ):
            raise SettingsError("TILDA_DELIVERY_SKU_MAP: {\"артикул Тильды\": \"offer_id\"}")
        sku_map = parsed
    signing_key = env.get("TILDA_DELIVERY_SIGNING_KEY", "")
    if signing_key and len(signing_key) < 32:
        raise SettingsError("TILDA_DELIVERY_SIGNING_KEY короче 32 символов")
    client_id = env.get("OZON_DELIVERY_CLIENT_ID", "").strip()
    client_secret = env.get("OZON_DELIVERY_CLIENT_SECRET", "").strip()
    if bool(client_id) != bool(client_secret):
        raise SettingsError("OZON_DELIVERY_CLIENT_ID и OZON_DELIVERY_CLIENT_SECRET задаются вместе")
    token_url = env.get("OZON_DELIVERY_TOKEN_URL", "").strip() or "https://xapi.ozon.ru/oauth/token"
    if not token_url.startswith("https://"):
        raise SettingsError("OZON_DELIVERY_TOKEN_URL должен начинаться с https://")
    redirect_uri = env.get("OZON_DELIVERY_REDIRECT_URI", "").strip()
    if redirect_uri and not redirect_uri.startswith("https://"):
        raise SettingsError("OZON_DELIVERY_REDIRECT_URI должен начинаться с https://")
    seller_id = env.get("OZON_DELIVERY_SELLER_ID", "").strip()
    if seller_id and not seller_id.isdigit():
        raise SettingsError("OZON_DELIVERY_SELLER_ID должен быть числом")
    cdek_account = env.get("CDEK_ACCOUNT", "").strip()
    cdek_password = env.get("CDEK_PASSWORD", "").strip()
    if bool(cdek_account) != bool(cdek_password):
        raise SettingsError("CDEK_ACCOUNT и CDEK_PASSWORD задаются вместе")
    cdek_base_url = env.get("CDEK_BASE_URL", "").strip().rstrip("/") or "https://api.cdek.ru"
    if not cdek_base_url.startswith("https://"):
        raise SettingsError("CDEK_BASE_URL должен начинаться с https://")
    far_raw = env.get("TILDA_DELIVERY_FAR_REGIONS", "").replace(",", " ").split()
    if not all(r.isdigit() for r in far_raw):
        raise SettingsError("TILDA_DELIVERY_FAR_REGIONS: коды регионов СДЭК через запятую")
    if unknown := {int(r) for r in far_raw} - REGION_NAMES.keys():
        raise SettingsError(f"TILDA_DELIVERY_FAR_REGIONS: нет названий для {sorted(unknown)} в REGION_NAMES")
    return Settings(
        ozon_token=env.get("OZON_DELIVERY_TOKEN", "").strip(),
        ozon_client_id=client_id,
        ozon_client_secret=client_secret,
        ozon_token_url=token_url,
        ozon_redirect_uri=redirect_uri,
        ozon_scopes=" ".join(env.get("OZON_DELIVERY_SCOPES", "").replace(",", " ").split()),
        ozon_seller_id=seller_id,
        ozon_token_file=env.get("OZON_DELIVERY_TOKEN_FILE", "").strip() or "/data/ozon_token.json",
        ozon_base_url=env.get("OZON_DELIVERY_BASE_URL", "https://api-seller.ozon.ru").strip().rstrip("/"),
        signing_key=signing_key,
        quote_ttl=_int(env, "TILDA_DELIVERY_QUOTE_TTL", 2 * 60 * 60, 60, 24 * 60 * 60),
        delivery_schema=schema,
        free_from=_int(env, "TILDA_DELIVERY_FREE_FROM", 0, 0, 1_000_000),
        far_regions=frozenset(int(r) for r in far_raw) or FAR_REGIONS,
        cdek_account=cdek_account,
        cdek_password=cdek_password,
        cdek_base_url=cdek_base_url,
        cdek_from=_int(env, "CDEK_FROM_CITY", 0, 0, 10_000_000),
        cdek_tariff_pickup=_int(env, "CDEK_TARIFF_PICKUP", 136, 1, 100_000),
        cdek_tariff_postamat=_int(env, "CDEK_TARIFF_POSTAMAT", 368, 1, 100_000),
        cdek_tariff_courier=_int(env, "CDEK_TARIFF_COURIER", 137, 1, 100_000),
        default_grams=_int(env, "TILDA_DELIVERY_DEFAULT_GRAMS", 500, 1, 30_000),
        fixed_price=(_int(env, "TILDA_DELIVERY_FIXED_PRICE", 0, 0, 100_000)
                     if env.get("TILDA_DELIVERY_FIXED_PRICE", "").strip() else None),
        origins=origins,
        sku_map=sku_map,
        rate_per_minute=_int(env, "TILDA_DELIVERY_RATE", 60, 1, 10_000),
        port=_int(env, "PORT", 8080, 1, 65535),
    )
