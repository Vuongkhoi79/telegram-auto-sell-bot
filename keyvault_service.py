"""KeyVault24 API integration (Office 365 accounts + Windows key cloning).

Only products that are explicitly configured are served through KeyVault24;
everything else keeps using the internal SQLite inventory.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Mapping

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.keyvault24.com"
DEFAULT_O365_DOMAIN = "365tr.top"
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_STOCK_DISPLAY = 99
PLACEHOLDER_API_KEYS = {"", "THAY_KEY_DAY_DU_CUA_BAN_VAO_DAY"}

OFFICE_365_CODE = "OFFICE_365_PLUS_12M"
WINDOWS_10_CODE = "WINDOWS_10"
WINDOWS_11_CODE = "WINDOWS_11"
WINDOWS_LABELS = {WINDOWS_10_CODE: "Windows 10", WINDOWS_11_CODE: "Windows 11"}

AUTODESK_3Y_CODE = "AUTODESK_3Y"
CANVA_1Y_CODE = "CANVA_1Y"
GET_CID_CODE = "GET_CID"
KEY_CHECK_CODE = "KEY_CHECK"
ENVATO_DL_CODE = "ENVATO_DOWNLOAD"

ALL_NEW_KV_CODES = frozenset({
    AUTODESK_3Y_CODE, CANVA_1Y_CODE, GET_CID_CODE, KEY_CHECK_CODE, ENVATO_DL_CODE
})

KEYVAULT_PRODUCT_CODES = frozenset({OFFICE_365_CODE, WINDOWS_10_CODE, WINDOWS_11_CODE}) | ALL_NEW_KV_CODES


class KeyVaultError(RuntimeError):
    """Base error; message is safe to show to admins (never contains the API key)."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class KeyVaultConfigError(KeyVaultError):
    pass


class KeyVaultInsufficientCreditError(KeyVaultError):
    pass


class KeyVaultAPIError(KeyVaultError):
    pass


def normalize_product_code(raw: object) -> str:
    text = re.sub(r"[\s_-]+", "_", str(raw or "").strip().upper())
    if not text:
        return ""
    if text.startswith("OFFICE_365"):
        return OFFICE_365_CODE
    if text in ("WINDOWS_10", "WINDOWS_10_PRO", "WINDOWS_10_PRO_ONLINE", "WINDOWS_10_PRO_RETAIL", "WINDOWS_10_PRO_OEM"):
        return WINDOWS_10_CODE
    if text in ("WINDOWS_11", "WINDOWS_11_PRO", "WINDOWS_11_PRO_ONLINE", "WINDOWS_11_PRO_RETAIL", "WINDOWS_11_PRO_OEM"):
        return WINDOWS_11_CODE
    if text.startswith(("WINSERVER_", "WINDOWS_", "WIN10", "WIN11", "OFFICE_", "PROJECT_", "VISIO_", "ACCESS_", "FREEPIK", "AUTODESK", "CANVA", "GET_CID", "GETCID", "KEY_CHECK", "KEYCHECK", "ENVATO")):
        return text
    return ""


def order_product_code(order: Mapping[str, Any]) -> str:
    for name in ("product_code", "package_code", "product_id", "package_name", "product_name"):
        code = normalize_product_code(order.get(name))
        if code:
            return code
    return ""


@dataclass(frozen=True)
class KeyVaultConfig:
    api_key: str = ""
    base_url: str = DEFAULT_BASE_URL
    o365_domain: str = DEFAULT_O365_DOMAIN
    win10_master_key: str = ""
    win11_master_key: str = ""
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    stock_display: int = DEFAULT_STOCK_DISPLAY

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "KeyVaultConfig":
        src = os.environ if env is None else env

        def get(name: str, default: str = "") -> str:
            return str(src.get(name, default) or "").strip()

        try:
            timeout = float(get("KEYVAULT_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS)))
        except ValueError:
            timeout = DEFAULT_TIMEOUT_SECONDS
        try:
            stock = int(get("KEYVAULT_STOCK_DISPLAY", str(DEFAULT_STOCK_DISPLAY)))
        except ValueError:
            stock = DEFAULT_STOCK_DISPLAY
        return cls(
            api_key=get("KEYVAULT_API_KEY"),
            base_url=(get("KEYVAULT_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL).rstrip("/"),
            # Explicitly empty KEYVAULT_O365_DOMAIN => omit the field (API picks default tenant).
            o365_domain=get("KEYVAULT_O365_DOMAIN", DEFAULT_O365_DOMAIN) if "KEYVAULT_O365_DOMAIN" in src else DEFAULT_O365_DOMAIN,
            win10_master_key=get("KEYVAULT_WIN10_MASTER_KEY"),
            win11_master_key=get("KEYVAULT_WIN11_MASTER_KEY"),
            timeout_seconds=timeout if timeout > 0 else DEFAULT_TIMEOUT_SECONDS,
            stock_display=max(stock, 0),
        )

    @property
    def has_api_key(self) -> bool:
        return self.api_key.upper() not in PLACEHOLDER_API_KEYS

    def master_key_for(self, product_code: str) -> str:
        mapping = {
            WINDOWS_10_CODE: self.win10_master_key,
            WINDOWS_11_CODE: self.win11_master_key,
        }
        if product_code in mapping and mapping[product_code]:
            return mapping[product_code]
        env_key = f"KEYVAULT_{product_code}_MASTER_KEY"
        val = os.environ.get(env_key, "").strip()
        if val:
            return val
        if product_code.startswith("WINDOWS_10"):
            return self.win10_master_key
        if product_code.startswith("WINDOWS_11"):
            return self.win11_master_key
        return ""

    def serves(self, product_code: object) -> bool:
        """True when this product must be delivered through KeyVault24."""
        code = normalize_product_code(product_code)
        return bool(code and self.has_api_key)


@dataclass
class KeyVaultResult:
    ok: bool
    product_code: str
    delivery_text: str = ""
    message: str = ""
    issued: int = 0
    requested: int = 0
    credit_problem: bool = False


def build_o365_payload(order: Mapping[str, Any], index: int, domain: str) -> dict[str, str]:
    base = re.sub(r"[^a-z0-9]", "", str(order.get("order_id", "")).lower())[-18:] or "order"
    username = f"kh{base}{index + 1}{secrets.token_hex(2)}"
    payload = {"first_name": "Khach", "last_name": "Hang", "username": username}
    if domain:
        payload["domain"] = domain
    return payload


def _error_detail(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return (response.text or "").strip()[:200] or f"HTTP {response.status_code}"
    if isinstance(body, dict):
        for key in ("message", "error", "detail"):
            value = body.get(key)
            if isinstance(value, dict):
                value = value.get("message")
            if isinstance(value, str) and value.strip():
                return value.strip()[:200]
    return f"HTTP {response.status_code}"


_CREDIT_WORDS = ("credit", "balance", "insufficient", "funds", "số dư")


def format_o365(items: list[dict[str, str]]) -> str:
    blocks = []
    for number, item in enumerate(items, start=1):
        lines = [f"📦 Tài khoản #{number}"] if len(items) > 1 else []
        lines += ["Email:", item["email"], "", "Password:", item["password"], "", "Login:", "https://portal.office.com"]
        blocks.append("\n".join(lines))
    return "\n\n━━━━━━━━━━━━━━\n\n".join(blocks)


def format_windows(product_code: str, keys: list[str]) -> str:
    version = WINDOWS_LABELS.get(product_code, product_code)
    blocks = []
    for number, key in enumerate(keys, start=1):
        lines = [f"📦 Key #{number}"] if len(keys) > 1 else []
        lines += ["🔑 Product Key:", key, "", "📦 Phiên bản:", version, "", "🛡 Bảo hành:", "Trọn đời"]
        blocks.append("\n".join(lines))
    return "\n\n━━━━━━━━━━━━━━\n\n".join(blocks)


class KeyVaultClient:
    def __init__(self, config: KeyVaultConfig | None = None, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.config = config or KeyVaultConfig.from_env()
        self._transport = transport

    async def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.config.has_api_key:
            raise KeyVaultConfigError("Chưa cấu hình KEYVAULT_API_KEY thật trong .env.")
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=self.config.timeout_seconds, transport=self._transport) as client:
                response = await client.post(f"{self.config.base_url}{path}", json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise KeyVaultAPIError(f"KeyVault24 không phản hồi kịp ({path}).") from exc
        except httpx.HTTPError as exc:
            raise KeyVaultAPIError(f"Không kết nối được KeyVault24 ({path}): {type(exc).__name__}") from exc

        if response.status_code >= 400:
            detail = _error_detail(response)
            status = response.status_code
            if status == 401:
                raise KeyVaultConfigError("KeyVault24 từ chối xác thực (401): kiểm tra KEYVAULT_API_KEY.", status_code=status)
            if status == 402 or (status in (400, 403, 422) and any(w in detail.lower() for w in _CREDIT_WORDS)):
                raise KeyVaultInsufficientCreditError(f"KeyVault24 HẾT CREDIT/không đủ số dư ({status}): {detail}", status_code=status)
            raise KeyVaultAPIError(f"KeyVault24 lỗi HTTP {status} tại {path}: {detail}", status_code=status)
        try:
            body = response.json()
        except ValueError as exc:
            raise KeyVaultAPIError(f"KeyVault24 trả về dữ liệu không phải JSON ({path}).") from exc
        if not isinstance(body, dict):
            raise KeyVaultAPIError(f"KeyVault24 trả về JSON không đúng định dạng ({path}).")
        return body

    async def create_o365_user(self, order: Mapping[str, Any], index: int = 0) -> dict[str, str]:
        domain = self.config.o365_domain
        payload = build_o365_payload(order, index, domain)
        try:
            body = await self._post("/v1/o365/users", payload)
        except KeyVaultAPIError as exc:
            # Account without the custom domain: drop "domain" so the API picks its default tenant.
            if domain and exc.status_code in (400, 403, 404, 422) and "domain" in str(exc).lower():
                logger.warning("KEYVAULT24 domain %s rejected; retrying without domain", domain)
                payload.pop("domain", None)
                body = await self._post("/v1/o365/users", payload)
            else:
                raise
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        email = str(data.get("email") or "").strip()
        password = str(data.get("password") or "").strip()
        if not email or not password:
            raise KeyVaultAPIError("Phản hồi /v1/o365/users thiếu email hoặc password.")
        return {
            "email": email,
            "password": password,
            "display_name": str(data.get("display_name") or ""),
            "status": str(data.get("status") or ""),
        }

    def _resolve_kv_product_id(self, product_code: str) -> int:
        c = product_code.upper()
        # Office 2016
        if c == "OFFICE_2016_PRO_ONLINE":
            return 25
        if c == "OFFICE_2016_HB_RETAIL":
            return 101
        if c.startswith("OFFICE_2016"):
            return 18
        # Office 2019
        if c == "OFFICE_2019_PRO_ONLINE":
            return 30
        if c == "OFFICE_2019_PRO_OEM":
            return 99
        if c == "OFFICE_2019_HB_PHONE":
            return 50
        if c == "OFFICE_2019_HS_PHONE":
            return 71
        if c.startswith("OFFICE_2019"):
            return 17
        # Office 2021
        if c == "OFFICE_2021_PRO_ONLINE":
            return 9
        if c.startswith("OFFICE_2021"):
            return 16
        # Office 2024
        if c == "OFFICE_2024_STD_PHONE":
            return 43
        if c == "OFFICE_2024_HB_PHONE":
            return 59
        if c.startswith("OFFICE_2024"):
            return 20
        # Windows Server 1PC (< $7)
        if c == "WINSERVER_KV_234":
            return 234
        if c == "WINSERVER_KV_236":
            return 236
        if c == "WINSERVER_KV_237":
            return 237
        if c == "WINSERVER_KV_238":
            return 238
        if c == "WINSERVER_KV_239":
            return 239
        if c == "WINSERVER_KV_240":
            return 240
        if c == "WINSERVER_KV_241":
            return 241
        if c == "WINSERVER_KV_242":
            return 242
        if c == "WINSERVER_KV_243":
            return 243
        if c == "WINSERVER_KV_245":
            return 245
        if c == "WINSERVER_KV_246":
            return 246
        if c == "WINSERVER_KV_247":
            return 247
        if c == "WINSERVER_KV_252":
            return 252
        if c == "WINSERVER_KV_260":
            return 260
        if c == "WINSERVER_KV_292":
            return 292
        if c == "WINSERVER_KV_116":
            return 116
        if c == "WINSERVER_KV_114":
            return 114
        if c == "WINSERVER_KV_113":
            return 113
        if c == "WINSERVER_KV_111":
            return 111
        if c == "WINSERVER_KV_108":
            return 108
        if c == "WINSERVER_KV_107":
            return 107
        if c == "WINSERVER_KV_106":
            return 106
        if c == "WINSERVER_KV_79":
            return 79
        if c == "WINSERVER_KV_73":
            return 73
        if c == "WINSERVER_KV_66":
            return 66
        # Windows 10 / 11
        if c.startswith(("WINDOWS_10", "WINDOWS_11", "WIN10", "WIN11")):
            return 23
        # Autodesk / Canva / Envato / GetCID
        if c.startswith("AUTODESK"):
            return 54
        if c.startswith("CANVA"):
            return 53
        if c == "OFFICE_2013_PRO_ONLINE":
            return 97
        if c.startswith("OFFICE_2013"):
            return 100
        if c == "OFFICE_2019_STD_ONLINE":
            return 98
        if c == "OFFICE_2019_HS_OEM":
            return 102
        if c.startswith("PROJECT_2021"):
            return 67
        if c.startswith("PROJECT_2019"):
            return 72
        if c == "PROJECT_2016_ONLINE":
            return 105
        if c.startswith("PROJECT_2016"):
            return 77
        if c.startswith("VISIO_2021"):
            return 68
        if c.startswith("VISIO_2019"):
            return 74
        if c.startswith("ACCESS_2021"):
            return 118
        if c.startswith("ACCESS_2016"):
            return 117
        if c in ("FREEPIK_12M", "FREEPIK_1Y"):
            return 47
        if c == "FREEPIK_6M":
            return 46
        if c.startswith("FREEPIK"):
            return 45
        if c in ("ENVATO_12M", "ENVATO_1Y"):
            return 42
        if c == "ENVATO_6M":
            return 41
        if c == "ENVATO_3M":
            return 40
        if c.startswith("ENVATO"):
            return 39
        if c.startswith(("GET_CID", "GETCID")):
            return 82
        raise KeyVaultConfigError(f"Chưa ánh xạ product_id KeyVault24 cho mã gói {product_code}.")

    async def clone_windows_keys(self, product_code: str, count: int) -> list[str]:
        kv_id = self._resolve_kv_product_id(product_code)
        body = await self._post(f"/v1/products/{kv_id}/purchase", {"quantity": count})
        data = body.get("data") if isinstance(body.get("data"), dict) else body
        raw_keys = data.get("keys") if isinstance(data, dict) else None
        if not raw_keys and isinstance(body.get("keys"), list):
            raw_keys = body.get("keys")
        keys = [str(k).strip() for k in raw_keys if str(k).strip()] if isinstance(raw_keys, list) else []
        if not keys and isinstance(data, dict):
            single = str(data.get("key") or data.get("item") or data.get("delivery") or "").strip()
            if single:
                keys = [single]
        if len(keys) < count:
            raise KeyVaultAPIError(f"Phản hồi /v1/products/{kv_id}/purchase chỉ có {len(keys)}/{count} key.")
        logger.warning(
            "KEYVAULT24 purchase ok product=%s kv_id=%s count=%s order_code=%s",
            product_code, kv_id, count, data.get("order_code", body.get("order_code", "")),
        )
        return keys[:count]

    async def fulfill(self, order: Mapping[str, Any]) -> KeyVaultResult:
        code = order_product_code(order)
        quantity = max(1, int(order.get("quantity", 1) or 1))
        if not code:
            return KeyVaultResult(False, "", message="Sản phẩm không thuộc KeyVault24.", requested=quantity)
        o365_items: list[dict[str, str]] = []
        keys: list[str] = []
        try:
            if code == OFFICE_365_CODE:
                for index in range(quantity):
                    o365_items.append(await self.create_o365_user(order, index))
            else:
                keys = await self.clone_windows_keys(code, quantity)
        except KeyVaultError as exc:
            issued = len(o365_items)
            text = format_o365(o365_items) if o365_items else ""
            logger.error("KEYVAULT24 FAIL order_id=%s product=%s issued=%s/%s: %s", order.get("order_id", ""), code, issued, quantity, exc)
            return KeyVaultResult(
                False, code, delivery_text=text, message=str(exc), issued=issued, requested=quantity,
                credit_problem=isinstance(exc, KeyVaultInsufficientCreditError),
            )
        text = format_o365(o365_items) if code == OFFICE_365_CODE else format_windows(code, keys)
        issued = len(o365_items) or len(keys)
        return KeyVaultResult(True, code, delivery_text=text, message=f"Đã giao {issued} sản phẩm qua KeyVault24.", issued=issued, requested=quantity)
