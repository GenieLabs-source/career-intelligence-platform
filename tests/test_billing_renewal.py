from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from brain_api.billing import store


class _Connection:
    def __init__(self):
        self.executions: list[tuple[str, tuple]] = []
        self.closed = False

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql, *args):
        self.executions.append((sql, args))

    async def fetchrow(self, *_args):
        return None

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_renewal_extends_from_existing_expiry_instead_of_discarding_time(
    monkeypatch,
):
    connection = _Connection()

    async def connect():
        return connection

    async def allowed(_connection, _person_id):
        return True

    monkeypatch.setattr(store, "connect", connect)
    monkeypatch.setattr(store, "person_write_allowed", allowed)

    activated = await store.activate_plan(
        person_id="person-1",
        plan="premium",
        order_id="order-renewal",
        payment_id="payment-renewal",
        amount_paise=99900,
        currency="INR",
    )

    subscription_sql, subscription_args = next(
        (sql, args)
        for sql, args in connection.executions
        if "INSERT INTO subscriptions" in sql
    )
    assert activated is True
    assert "GREATEST(" in subscription_sql
    assert "COALESCE(subscriptions.expires_at, now())" in subscription_sql
    assert "make_interval(days => $7)" in subscription_sql
    assert subscription_args[-1] == 30
    assert connection.closed is True
