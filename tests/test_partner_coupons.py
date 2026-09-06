"""A coupon must survive the whole journey, not just the order.

The failure this file exists to prevent: a customer redeems a coupon, Razorpay
captures the discounted amount, and verification compares that amount against
the undiscounted list price and refuses to activate. The money is gone and the
plan is not on. Every test about amounts here is about that.

The database is faked. These are tests about the decisions the billing code
makes, not about asyncpg.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import datetime

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import brain_api.auth as auth
import brain_api.main as brain_main
from brain_api.billing import issuing, razorpay_client, store


PREMIUM = store.PLANS["premium"]
DISCOUNTED = 119920  # premium at 20% off


def _request(headers: dict[str, str] | None = None) -> Request:
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [
            (name.lower().encode(), value.encode())
            for name, value in (headers or {}).items()
        ],
    })


async def _async(value):
    return value


class _Connection:
    """Enough of the coupons table to answer what verification asks it."""

    def __init__(self, paid_paise=None):
        self.paid_paise = paid_paise
        self.closed = False
        self.executions: list[tuple[str, tuple]] = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchrow(self, sql, *args):
        if "SELECT paid_paise" in sql:
            return None if self.paid_paise is None else {"paid_paise": self.paid_paise}
        return None

    async def execute(self, sql, *args):
        self.executions.append((sql, args))

    async def close(self):
        self.closed = True


def _order(amount, *, coupon="STAR7K2MQX4P"):
    notes = {"person_id": "person-1", "plan": "premium"}
    if coupon:
        notes["coupon"] = coupon
    return {"id": "order-1", "amount": amount, "currency": "INR", "notes": notes}


def _payment(amount):
    return {
        "id": "payment-1", "order_id": "order-1", "amount": amount,
        "currency": "INR", "status": "captured",
    }


def _verify_request():
    return brain_main.VerifyRequest(
        user_id="person-1", plan="premium",
        razorpay_order_id="order-1", razorpay_payment_id="payment-1",
        razorpay_signature="valid",
    )


def _wire(monkeypatch, *, order, payment, connection=None, activated=True):
    """Point verification at a fake Razorpay and a fake coupon table."""
    captured: dict = {}

    async def activate_plan(**kwargs):
        captured.update(kwargs)
        return activated

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(razorpay_client, "verify_payment_signature", lambda **_: True)
    monkeypatch.setattr(razorpay_client, "fetch_order", lambda _id: _async(order))
    monkeypatch.setattr(razorpay_client, "fetch_payment", lambda _id: _async(payment))
    monkeypatch.setattr(store, "activate_plan", activate_plan)
    monkeypatch.setattr(store, "get_status", lambda _p: _async(
        {"plan": "premium", "status": "active", "expires_at": None}
    ))
    if connection is not None:
        monkeypatch.setattr(
            "brain_api.coaching.db.connect", lambda: _async(connection),
        )
    return captured


# -- The blocker -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_discounted_payment_activates_the_plan(monkeypatch):
    """The whole point. Before this, a redeemed coupon took the money and left
    the customer on the free plan."""
    connection = _Connection(paid_paise=DISCOUNTED)
    captured = _wire(
        monkeypatch, order=_order(DISCOUNTED), payment=_payment(DISCOUNTED),
        connection=connection,
    )

    result = await brain_main.billing_verify(
        _verify_request(), _request({"X-Person-Id": "person-1"}),
    )

    assert result["verified"] is True
    assert captured["amount_paise"] == DISCOUNTED, (
        "the ledger must record what was paid, not what the plan lists at"
    )
    assert captured["coupon_code"] == "STAR7K2MQX4P"
    assert connection.closed is True


@pytest.mark.asyncio
async def test_a_payment_that_disagrees_with_our_reservation_is_refused(monkeypatch):
    """Razorpay says one amount, our own record of the checkout says another.
    That is not a payment we can activate."""
    captured = _wire(
        monkeypatch, order=_order(50000), payment=_payment(50000),
        connection=_Connection(paid_paise=DISCOUNTED),
    )

    with pytest.raises(HTTPException) as error:
        await brain_main.billing_verify(
            _verify_request(), _request({"X-Person-Id": "person-1"}),
        )

    assert error.value.status_code == 400
    assert captured == {}


@pytest.mark.asyncio
async def test_a_coupon_we_hold_no_reservation_for_is_refused(monkeypatch):
    """Falling back to the list price here would reject a payment already taken;
    guessing the discount would activate a plan we cannot price. Refuse."""
    captured = _wire(
        monkeypatch, order=_order(DISCOUNTED), payment=_payment(DISCOUNTED),
        connection=_Connection(paid_paise=None),
    )

    with pytest.raises(HTTPException) as error:
        await brain_main.billing_verify(
            _verify_request(), _request({"X-Person-Id": "person-1"}),
        )

    assert error.value.status_code == 409
    assert error.value.detail["error"] == "coupon_reservation_missing"
    assert captured == {}


@pytest.mark.asyncio
async def test_a_full_price_payment_never_touches_the_coupon_store(monkeypatch):
    """Checkout has never needed a database. Coupons must not hand every
    full-price purchase a new way to fail."""
    def refuse():
        raise AssertionError("the coupon store must not be consulted")

    captured = _wire(
        monkeypatch,
        order=_order(PREMIUM["amount_paise"], coupon=None),
        payment=_payment(PREMIUM["amount_paise"]),
    )
    monkeypatch.setattr("brain_api.coaching.db.connect", refuse)

    result = await brain_main.billing_verify(
        _verify_request(), _request({"X-Person-Id": "person-1"}),
    )

    assert result["verified"] is True
    assert captured["amount_paise"] == PREMIUM["amount_paise"]
    assert captured["coupon_code"] is None


# -- Redemption is tied to activation ----------------------------------------


@pytest.mark.asyncio
async def test_a_partner_is_credited_in_the_same_transaction_as_the_plan(monkeypatch):
    """A coupon redeemed without the plan activating, or the reverse, would put
    the ledger and the subscription permanently out of step."""
    connection = _Connection()

    async def allowed(_connection, _person_id):
        return True

    monkeypatch.setattr(store, "connect", lambda: _async(connection))
    monkeypatch.setattr(store, "person_write_allowed", allowed)

    await store.activate_plan(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", amount_paise=DISCOUNTED, currency="INR",
        coupon_code="STAR7K2MQX4P",
    )

    statements = [sql for sql, _ in connection.executions]
    assert any("INSERT INTO subscriptions" in sql for sql in statements)
    assert any("state = 'redeemed'" in sql for sql in statements)


@pytest.mark.asyncio
async def test_a_second_coupon_is_skipped_rather_than_failing_activation(monkeypatch):
    """Someone can hold two codes by starting a second checkout before paying
    for the first, then pay both. The one-per-person index would reject the
    second redemption and, running inside the activation transaction, take the
    plan down with it - paid for, not delivered. It must skip instead."""
    connection = _Connection()

    async def allowed(_connection, _person_id):
        return True

    monkeypatch.setattr(store, "connect", lambda: _async(connection))
    monkeypatch.setattr(store, "person_write_allowed", allowed)

    await store.activate_plan(
        person_id="person-1", plan="premium", order_id="order-2",
        payment_id="payment-2", amount_paise=DISCOUNTED, currency="INR",
        coupon_code="STAR7K2MQX4P",
    )

    redemption = next(
        sql for sql, _ in connection.executions if "state = 'redeemed'" in sql
    )
    assert "NOT EXISTS" in redemption, (
        "redeeming must not be able to violate the one-per-person index"
    )


@pytest.mark.asyncio
async def test_no_coupon_means_no_redemption_written(monkeypatch):
    connection = _Connection()

    async def allowed(_connection, _person_id):
        return True

    monkeypatch.setattr(store, "connect", lambda: _async(connection))
    monkeypatch.setattr(store, "person_write_allowed", allowed)

    await store.activate_plan(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", amount_paise=PREMIUM["amount_paise"], currency="INR",
    )

    assert not any(
        "redeemed" in sql for sql, _ in connection.executions
    )


# -- Issuing -----------------------------------------------------------------


class _IssuingConnection:
    def __init__(self, partner=None):
        self.partner = partner
        self.inserted: list[tuple] = []

    async def fetchrow(self, sql, *args):
        if "FROM coupon_partners" in sql:
            return self.partner
        if "INSERT INTO coupons" in sql:
            self.inserted.append(args)
            return {"code": args[0]}
        return None


@pytest.mark.asyncio
async def test_issuing_writes_one_row_per_code():
    connection = _IssuingConnection(
        partner={"id": "partner-1", "reference": "RAVI", "name": "Ravi Kumar"},
    )

    batch = await issuing.issue_batch(
        connection, reference="ravi", count=10, percent_off=20,
        plans=["premium"], expires_at=_future(),
    )

    assert len(batch["codes"]) == 10
    assert len(set(batch["codes"])) == 10
    assert len(connection.inserted) == 10
    assert all(code.startswith("STAR-") for code in batch["codes"])
    # Stored without the hyphen, printed with it.
    assert all("-" not in args[0] for args in connection.inserted)
    assert all(args[2] == batch["batch_id"] for args in connection.inserted)


def _future():
    return datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=30)


def _past():
    return datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs,expected",
    [
        ({"percent_off": 0, "flat_paise_off": 0}, "no discount"),
        ({"percent_off": 20, "flat_paise_off": 5000}, "not both"),
        ({"percent_off": 150}, "between 1 and 100"),
        ({"percent_off": 20, "count": 0}, "between 1 and"),
        ({"percent_off": 20, "plans": ["gold"]}, "Unknown plan"),
        ({"percent_off": 100}, "minimum"),
        ({"flat_paise_off": 10_000_00}, "minimum"),
    ],
)
async def test_a_batch_that_could_not_work_is_refused_before_it_is_issued(
    kwargs, expected,
):
    """A coupon that fails at checkout has already been handed to a partner and
    passed to a customer. Find out here instead."""
    connection = _IssuingConnection(
        partner={"id": "partner-1", "reference": "RAVI", "name": "Ravi Kumar"},
    )
    call = {
        "reference": "RAVI", "count": 5, "expires_at": _future(),
        **kwargs,
    }

    with pytest.raises(issuing.IssuingError) as failure:
        await issuing.issue_batch(connection, **call)

    assert expected in str(failure.value)
    assert connection.inserted == []


@pytest.mark.asyncio
async def test_a_batch_that_has_already_expired_is_refused():
    connection = _IssuingConnection(
        partner={"id": "partner-1", "reference": "RAVI", "name": "Ravi Kumar"},
    )

    with pytest.raises(issuing.IssuingError) as failure:
        await issuing.issue_batch(
            connection, reference="RAVI", count=5, percent_off=20,
            expires_at=_past(),
        )

    assert "in the future" in str(failure.value)


@pytest.mark.asyncio
async def test_issuing_to_an_unknown_partner_is_refused():
    with pytest.raises(issuing.IssuingError) as failure:
        await issuing.issue_batch(
            _IssuingConnection(partner=None), reference="NOBODY", count=5,
            percent_off=20, expires_at=_future(),
        )

    assert "No partner NOBODY" in str(failure.value)


# -- Refunds -----------------------------------------------------------------


class _RefundConnection:
    """Records what a refund writes, and whether a subscription was revoked."""

    def __init__(self, *, already_recorded=False, subscription_matched=True):
        self.already_recorded = already_recorded
        self.subscription_matched = subscription_matched
        self.executions: list[tuple[str, tuple]] = []
        self.closed = False

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchrow(self, sql, *args):
        if "INSERT INTO payment_refunds" in sql:
            return None if self.already_recorded else {"id": "refund-row-1"}
        if "UPDATE subscriptions" in sql:
            self.executions.append((sql, args))
            return {"person_id": args[0]} if self.subscription_matched else None
        raise AssertionError(f"unexpected query: {sql}")

    async def execute(self, sql, *args):
        self.executions.append((sql, args))

    async def close(self):
        self.closed = True

    def ran(self, fragment):
        return any(fragment in sql for sql, _ in self.executions)


def _refund(monkeypatch, connection):
    monkeypatch.setattr(
        "brain_api.billing.refunds.connect", lambda: _async(connection),
    )


@pytest.mark.asyncio
async def test_a_full_refund_takes_the_plan_away(monkeypatch):
    """Before this, the money went back and the access stayed."""
    from brain_api.billing import refunds
    connection = _RefundConnection()
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-1",
        amount_paid_paise=DISCOUNTED, amount_refunded_paise=DISCOUNTED,
    )

    assert result == {"applied": True, "revoked": True, "full_refund": True}
    assert connection.ran("SET status = 'refunded'")
    assert connection.ran("SET refunded_at = now()"), "the partner must lose the credit"
    assert connection.closed is True


@pytest.mark.asyncio
async def test_a_partial_refund_leaves_the_plan_alone(monkeypatch):
    """Refunding part of a charge is usually goodwill. Cutting the customer off
    mid-period would turn an apology into a second injury."""
    from brain_api.billing import refunds
    connection = _RefundConnection()
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-2",
        amount_paid_paise=DISCOUNTED, amount_refunded_paise=20000,
    )

    assert result == {"applied": True, "revoked": False, "full_refund": False}
    assert not connection.ran("UPDATE subscriptions")
    # The sale still stops counting towards a payout - the money went back.
    assert connection.ran("SET refunded_at = now()")


@pytest.mark.asyncio
async def test_a_replayed_refund_changes_nothing(monkeypatch):
    """Razorpay retries. A refund must not be applied or counted twice."""
    from brain_api.billing import refunds
    connection = _RefundConnection(already_recorded=True)
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-1",
        amount_paid_paise=DISCOUNTED, amount_refunded_paise=DISCOUNTED,
    )

    assert result["applied"] is False
    # Locks are taken before the insert decides; nothing is written after it.
    assert not connection.ran("UPDATE"), "a replay must not revoke or re-credit"


@pytest.mark.asyncio
async def test_a_refund_only_revokes_the_subscription_it_paid_for(monkeypatch):
    """Refunded in March, bought again in June: the old refund must not cancel
    the new plan. The payment id is what keeps them apart."""
    from brain_api.billing import refunds
    connection = _RefundConnection(subscription_matched=False)
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-old",
        payment_id="payment-old", refund_id="rfnd-3",
        amount_paid_paise=DISCOUNTED, amount_refunded_paise=DISCOUNTED,
    )

    assert result["full_refund"] is True
    assert result["revoked"] is False, "a newer subscription must survive"
    revocation = next(
        args for sql, args in connection.executions if "UPDATE subscriptions" in sql
    )
    assert revocation[1] == "payment-old"
    assert not connection.ran("SET access_revoked = TRUE")


@pytest.mark.asyncio
async def test_the_webhook_ignores_a_refund_on_a_payment_that_is_not_ours(monkeypatch):
    payment = {"id": "payment-x", "amount": 1000, "amount_refunded": 1000,
               "order_id": "order-x"}
    monkeypatch.setattr(razorpay_client, "fetch_payment", lambda _id: _async(payment))
    monkeypatch.setattr(razorpay_client, "fetch_order", lambda _id: _async(
        {"id": "order-x", "notes": {}}
    ))

    result = await brain_main._apply_refund_webhook({
        "event": "refund.processed",
        "payload": {"refund": {"entity": {"id": "rfnd-x", "payment_id": "payment-x"}}},
    })

    assert result["status"] == "ignored"


@pytest.mark.asyncio
async def test_the_webhook_reads_the_refunded_total_from_razorpay(monkeypatch):
    """Several partial refunds add up to a full one. The payment knows the
    running total; the webhook body only knows about its own refund."""
    payment = {
        "id": "payment-1", "amount": DISCOUNTED,
        "amount_refunded": DISCOUNTED, "order_id": "order-1",
    }
    captured = {}

    async def record_refund(**kwargs):
        captured.update(kwargs)
        return {"applied": True, "revoked": True, "full_refund": True}

    monkeypatch.setattr(razorpay_client, "fetch_payment", lambda _id: _async(payment))
    monkeypatch.setattr(razorpay_client, "fetch_order", lambda _id: _async(_order(DISCOUNTED)))
    monkeypatch.setattr("brain_api.billing.refunds.record_refund", record_refund)
    monkeypatch.setattr("brain_api.audit_log.record", lambda **_k: _async(None))

    result = await brain_main._apply_refund_webhook({
        "event": "refund.processed",
        "payload": {"refund": {"entity": {
            "id": "rfnd-9", "payment_id": "payment-1", "amount": 100,
        }}},
    })

    assert result["revoked"] is True
    # 100 is what this one refund was worth; DISCOUNTED is what the payment says
    # has now been refunded in total, and that is what must decide.
    assert captured["amount_refunded_paise"] == DISCOUNTED
    assert captured["person_id"] == "person-1"
