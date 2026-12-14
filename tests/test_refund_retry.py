import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from aiogram import Bot
from aiogram.types import Update

from app.bot import build_dispatcher
from app.provider import ProviderError
from app.service import BusinessError
from conftest import paid
from test_bot import TelegramStub


async def rejected_refund(service):
    order_id, payment_id = await paid(service, "standard")
    service.provider.refund_error = ProviderError("declined", definite=True)
    with pytest.raises(ProviderError):
        await service.refund(order_id, 101)
    service.provider.refund_error = None
    return order_id, payment_id


@pytest.mark.asyncio
async def test_old_definite_failure_requires_buyer_and_retries_once_with_new_key(service):
    order_id, _ = await rejected_refund(service)
    previous = service.db.one("SELECT * FROM refunds WHERE order_id=?", (order_id,))
    later = service.now() + timedelta(days=2)
    service.now = lambda: later
    await service.maintain()
    assert service.provider.refund_keys == [previous["idem_key"]]
    assert await service.refund(order_id) == "error"
    results = await asyncio.gather(*(service.refund(order_id, 101) for _ in range(6)))
    assert results == ["succeeded"] * 6
    assert len(service.provider.refund_keys) == 2
    assert len(set(service.provider.refund_keys)) == 2
    assert service.order(order_id)["status"] == "refunded"
    assert not service.tickets(101)
    archived = service.db.one("SELECT * FROM refund_attempts WHERE order_id=?", (order_id,))
    for key, value in previous.items():
        assert archived[key] == value


@pytest.mark.asyncio
async def test_canceled_retry_keeps_pending_key_and_ignores_old_callback(service):
    order_id, _ = await paid(service, "standard")
    service.provider.next_refund_status = "canceled"
    assert await service.refund(order_id, 101) == "canceled"
    previous = service.db.one("SELECT * FROM refunds WHERE order_id=?", (order_id,))
    service.provider.next_refund_status = "pending"
    assert await service.refund(order_id, 101) == "pending"
    current = service.db.one("SELECT * FROM refunds WHERE order_id=?", (order_id,))
    assert current["id"] != previous["id"]
    await service.refund(order_id, 101)
    await service.refund_webhook(previous["id"])
    await service.apply_refund(service.provider.refunds[previous["id"]])
    assert service.order(order_id)["status"] == "refund_pending"
    assert service.db.one("SELECT * FROM refunds WHERE order_id=?", (order_id,)) == current
    assert len(service.provider.refund_keys) == 2
    service.provider.refunds[current["id"]]["status"] = "succeeded"
    await service.refund_webhook(current["id"])
    assert service.order(order_id)["status"] == "refunded"


@pytest.mark.asyncio
async def test_timeout_during_new_attempt_reuses_new_key_without_another_attempt(service):
    order_id, _ = await rejected_refund(service)
    original_key = service.provider.refund_keys[0]
    service.provider.refund_error = ProviderError()
    with pytest.raises(ProviderError):
        await service.refund(order_id, 101)
    retry_key = service.provider.refund_keys[-1]
    assert retry_key != original_key
    assert service.order(order_id)["status"] == "refund_pending"
    service.provider.refund_error = None
    await service.maintain()
    assert service.provider.refund_keys == [original_key, retry_key, retry_key]
    assert len(service.db.all("SELECT * FROM refund_attempts")) == 1
    assert service.order(order_id)["status"] == "refunded"


@pytest.mark.asyncio
@pytest.mark.parametrize("block", ["owner", "deadline", "used"])
async def test_retry_rechecks_owner_deadline_and_ticket_use(service, block):
    order_id, _ = await rejected_refund(service)
    user = 101
    if block == "owner":
        user = 999
    elif block == "deadline":
        service.now = lambda: datetime.fromisoformat("2026-10-22T18:00:00.000001+03:00")
    else:
        service.redeem(service.tickets(101)[0]["token"])
    with pytest.raises(BusinessError):
        await service.refund(order_id, user)
    assert len(service.provider.refund_keys) == 1
    assert not service.db.all("SELECT * FROM refund_attempts")


@pytest.mark.asyncio
@pytest.mark.parametrize("refundable,refunded", [(False, "0.00"), (True, "1.00"), (False, "890.00")])
async def test_retry_cannot_return_money_already_refunded_or_unavailable(service, refundable, refunded):
    order_id, payment_id = await rejected_refund(service)
    service.provider.payments[payment_id].update(
        refundable=refundable, refunded_amount={"value": refunded, "currency": "RUB"}
    )
    with pytest.raises(BusinessError):
        await service.refund(order_id, 101)
    assert len(service.provider.refund_keys) == 1
    assert not service.db.all("SELECT * FROM refund_attempts")


@pytest.mark.asyncio
async def test_ticket_used_while_verifying_retry_prevents_new_refund(service):
    order_id, _ = await rejected_refund(service)
    original_get = service.provider.get_payment
    token = service.tickets(101)[0]["token"]

    async def get_then_redeem(payment_id):
        result = await original_get(payment_id)
        service.redeem(token)
        return result

    service.provider.get_payment = get_then_redeem
    with pytest.raises(BusinessError):
        await service.refund(order_id, 101)
    assert len(service.provider.refund_keys) == 1
    assert not service.db.all("SELECT * FROM refund_attempts")
    assert service.ticket(token)["status"] == "used"


@pytest.mark.asyncio
async def test_provider_success_is_recovered_instead_of_creating_another_refund(service):
    order_id, _ = await paid(service, "standard")
    service.provider.next_refund_status = "canceled"
    await service.refund(order_id, 101)
    previous = service.db.one("SELECT * FROM refunds WHERE order_id=?", (order_id,))
    service.provider.refunds[previous["id"]]["status"] = "succeeded"
    assert await service.refund(order_id, 101) == "succeeded"
    assert len(service.provider.refund_keys) == 1
    assert service.order(order_id)["status"] == "refunded"
    assert not service.db.all("SELECT * FROM refund_attempts")


@pytest.mark.asyncio
async def test_schema_upgrade_preserves_existing_failed_refund_and_tickets(service):
    await rejected_refund(service)
    tables = ("orders", "payments", "refunds", "tickets")
    before = {table: service.db.all(f"SELECT * FROM {table}") for table in tables}
    with service.db.transaction() as con:
        con.execute("DROP TABLE refund_attempts")
        con.execute("DELETE FROM schema_migrations WHERE version=2")
    service.db.migrate()
    service.db.migrate()
    assert {table: service.db.all(f"SELECT * FROM {table}") for table in tables} == before
    assert not service.db.all("SELECT * FROM refund_attempts")
    assert service.db.all("SELECT version FROM schema_migrations ORDER BY version") == [
        {"version": 1}, {"version": 2}
    ]


@pytest.mark.asyncio
async def test_buyer_can_confirm_retry_in_telegram_after_definite_failure(service):
    order_id, _ = await paid(service, "standard")
    session = TelegramStub()
    bot = Bot("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi", session=session)
    dispatcher = build_dispatcher(service)
    counter = 0

    async def press(action):
        nonlocal counter
        counter += 1
        await dispatcher.feed_update(bot, Update.model_validate({
            "update_id": counter, "callback_query": {
                "id": str(counter), "from": {"id": 101, "first_name": "Покупатель", "is_bot": False},
                "chat_instance": "retry-test", "data": action,
                "message": {"message_id": counter, "date": datetime.now(timezone.utc),
                            "chat": {"id": 101, "type": "private"}, "text": "Билет"},
            },
        }))

    try:
        service.provider.refund_error = ProviderError("declined", definite=True)
        await press("refund_yes:" + order_id)
        assert "Возврат не выполнен" in session.calls[-1].text
        assert "Мои билеты" in session.calls[-1].text
        service.provider.refund_error = None
        await press("refund:" + order_id)
        assert "Вернуть билет — 890 ₽?" in session.calls[-1].text
        assert len(service.provider.refund_keys) == 1
        await press("refund_yes:" + order_id)
        assert "Возврат оформлен" in session.calls[-1].text
        assert service.order(order_id)["status"] == "refunded"
        assert len(service.provider.refund_keys) == 2
    finally:
        await dispatcher.storage.close()
        await bot.session.close()
