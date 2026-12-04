from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import keyvault_service as kv
import telegram_license_bot as bot
from repository.store_repository import StoreRepository

API_KEY = "test-secret-token"


def _config(**overrides) -> kv.KeyVaultConfig:
    values = dict(api_key=API_KEY, win10_master_key="MASTER-W10", win11_master_key="")
    values.update(overrides)
    return kv.KeyVaultConfig(**values)


def _client(handler, **config_overrides) -> kv.KeyVaultClient:
    return kv.KeyVaultClient(_config(**config_overrides), transport=httpx.MockTransport(handler))


def test_o365_request_and_response_mapping() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"email": "a@365tr.top", "password": "pw1", "display_name": "Khach Hang", "status": "active"})

    result = asyncio.run(_client(handler).fulfill({"order_id": "ORD-1-ABC", "product_code": "OFFICE_365_PLUS_12M", "quantity": 2}))
    assert result.ok and result.issued == 2
    assert "a@365tr.top" in result.delivery_text and "pw1" in result.delivery_text
    request = seen[0]
    assert request.method == "POST" and str(request.url) == "https://api.keyvault24.com/v1/o365/users"
    assert request.headers["Authorization"] == f"Bearer {API_KEY}"
    assert request.headers["Content-Type"] == "application/json"
    bodies = [json.loads(r.content) for r in seen]
    assert bodies[0]["first_name"] == "Khach" and bodies[0]["last_name"] == "Hang"
    assert bodies[0]["domain"] == "365tr.top"
    assert bodies[0]["username"] != bodies[1]["username"]


def test_o365_retries_without_domain_when_domain_rejected() -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "domain" in body:
            return httpx.Response(422, json={"message": "Invalid domain for this tenant"})
        return httpx.Response(200, json={"email": "b@default.onmicrosoft.com", "password": "pw2"})

    result = asyncio.run(_client(handler).fulfill({"order_id": "ORD-2", "product_code": "OFFICE_365_PLUS_12M", "quantity": 1}))
    assert result.ok and "b@default.onmicrosoft.com" in result.delivery_text
    assert "domain" in bodies[0] and "domain" not in bodies[1]


def test_windows_variations_uses_master_key_and_returns_first_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"keys": ["AAAAA-BBBBB"], "count": 1, "master_key": "MASTER-W10", "order_code": "X1"})

    result = asyncio.run(_client(handler).fulfill({"order_id": "ORD-3", "product_code": "WINDOWS_10", "quantity": 1}))
    assert result.ok and "AAAAA-BBBBB" in result.delivery_text and "Windows 10" in result.delivery_text
    assert str(seen[0].url) == "https://api.keyvault24.com/v1/variations"
    assert json.loads(seen[0].content) == {"key": "MASTER-W10", "count": 1}


def test_out_of_credit_is_reported_clearly() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"error": "Insufficient credit"})

    result = asyncio.run(_client(handler).fulfill({"order_id": "ORD-4", "product_code": "WINDOWS_10", "quantity": 1}))
    assert not result.ok and result.credit_problem and result.issued == 0
    assert "HẾT CREDIT" in result.message and API_KEY not in result.message


def test_network_error_and_bad_json_do_not_raise() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert not asyncio.run(_client(boom).fulfill({"order_id": "O", "product_code": "WINDOWS_10", "quantity": 1})).ok

    def bad(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>")

    assert not asyncio.run(_client(bad).fulfill({"order_id": "O", "product_code": "OFFICE_365_PLUS_12M", "quantity": 1})).ok


def test_serves_only_configured_products() -> None:
    config = _config()
    assert config.serves("OFFICE_365_PLUS_12M")
    assert config.serves("WINDOWS_10")
    assert not config.serves("WINDOWS_11")  # no master key -> internal inventory
    assert not config.serves("CAPCUT")
    assert not _config(api_key="THAY_KEY_DAY_DU_CUA_BAN_VAO_DAY").serves("OFFICE_365_PLUS_12M")


class FakeBot:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str]] = []

    async def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((int(chat_id), text))


REAL_CLIENT = kv.KeyVaultClient


def _bot_env(monkeypatch, root: Path, handler):
    db_path = root / "store.db"
    bot._initialize_store_db(db_path)
    monkeypatch.setenv("STORE_DB_PATH", str(db_path))
    monkeypatch.setenv("KEYVAULT_API_KEY", API_KEY)
    monkeypatch.setenv("KEYVAULT_WIN10_MASTER_KEY", "MASTER-W10")
    monkeypatch.setattr(bot, "ORDERS_DB_PATH", root / "orders.json")
    monkeypatch.setattr(bot, "BUSINESS_PARTNERS_PATH", root / "partners.json")
    monkeypatch.setattr(
        bot.keyvault_service, "KeyVaultClient",
        lambda cfg: REAL_CLIENT(cfg, transport=httpx.MockTransport(handler)),
    )
    fake = FakeBot()
    context = SimpleNamespace(
        application=SimpleNamespace(bot_data={"admin_ids": {99}}), bot=fake, user_data={},
    )
    return StoreRepository(db_path), context, fake


def _insert_paid_order(repo: StoreRepository, order_id: str, code: str, quantity: int = 1) -> None:
    repo.upsert_order({
        "order_id": order_id, "telegram_user_id": 555, "username": "cust", "product_id": code,
        "product_code": code, "product_name": code, "package_name": code, "quantity": quantity,
        "unit_price": 1000, "total": 1000 * quantity, "delivery_type": "account",
        "payment_status": "paid", "order_status": "paid", "inventory_source": "keyvault",
    })


def test_fulfill_order_delivers_keyvault_windows_key_to_customer(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"keys": ["WIN-KEY-1"], "count": 1})

    with tempfile.TemporaryDirectory() as directory:
        repo, context, fake = _bot_env(monkeypatch, Path(directory), handler)
        _insert_paid_order(repo, "ORD-KV-1", "WINDOWS_10")
        result = asyncio.run(bot.fulfill_order(context, "ORD-KV-1"))
        assert result["ok"] is True
        assert any(chat == 555 and "WIN-KEY-1" in text for chat, text in fake.messages)
        order = repo.find_order("ORD-KV-1")
        assert order["order_status"] == "delivered" and "WIN-KEY-1" in order["delivery"]
        # replay (webhook + /paid) must not issue a second key
        again = asyncio.run(bot.fulfill_order(context, "ORD-KV-1"))
        assert again["ok"] is True
        assert sum("WIN-KEY-1" in text for _, text in fake.messages) == 1


def test_fulfill_order_notifies_admin_on_credit_error_and_allows_retry(monkeypatch) -> None:
    state = {"ok": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if not state["ok"]:
            return httpx.Response(402, json={"error": "Insufficient credit"})
        return httpx.Response(200, json={"keys": ["WIN-KEY-2"], "count": 1})

    with tempfile.TemporaryDirectory() as directory:
        repo, context, fake = _bot_env(monkeypatch, Path(directory), handler)
        _insert_paid_order(repo, "ORD-KV-2", "WINDOWS_10")
        result = asyncio.run(bot.fulfill_order(context, "ORD-KV-2"))
        assert result["ok"] is False
        admin_texts = [text for chat, text in fake.messages if chat == 99]
        assert admin_texts and "HẾT CREDIT" in admin_texts[0] and "/paid ORD-KV-2" in admin_texts[0]
        assert API_KEY not in admin_texts[0]
        assert repo.find_order("ORD-KV-2")["order_status"] == "paid"
        state["ok"] = True
        retry = asyncio.run(bot.fulfill_order(context, "ORD-KV-2"))
        assert retry["ok"] is True and repo.find_order("ORD-KV-2")["order_status"] == "delivered"


def test_partial_o365_delivery_is_marked_manual(monkeypatch) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json={"email": "x@365tr.top", "password": "p"})
        return httpx.Response(500, json={"message": "boom"})

    with tempfile.TemporaryDirectory() as directory:
        repo, context, fake = _bot_env(monkeypatch, Path(directory), handler)
        _insert_paid_order(repo, "ORD-KV-3", "OFFICE_365_PLUS_12M", quantity=2)
        result = asyncio.run(bot.fulfill_order(context, "ORD-KV-3"))
        assert result["ok"] is False
        assert repo.find_order("ORD-KV-3")["order_status"] == "manual_delivery"
        assert any(chat == 555 and "x@365tr.top" in text for chat, text in fake.messages)
        again = asyncio.run(bot.fulfill_order(context, "ORD-KV-3"))
        assert again["ok"] is False and calls["n"] == 2  # no re-issue
