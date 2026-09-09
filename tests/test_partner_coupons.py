"""A coupon must survive the whole journey, not just the order.

The failure this file exists to prevent: a customer redeems a coupon, Razorpay
captures the discounted amount, and verification compares that amount against
the undiscounted list price and refuses to activate. The money is gone and the
plan is not on. Every test about amounts here is about that.

The database is faked. These are tests about the decisions the billing code
makes, not about asyncpg.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import datetime
import hashlib
import os
import pathlib
import uuid

import pytest
from fastapi import HTTPException
from starlette.requests import Request

import brain_api.auth as auth
import brain_api.main as brain_main
from brain_api.billing import coupons, issuing, razorpay_client, store


PREMIUM = store.PLANS["premium"]
DISCOUNTED = 119920  # premium at 20% off
ROOT = pathlib.Path(__file__).resolve().parents[1]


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

    def __init__(
        self, paid_paise=None, *, already_fully_refunded=False,
        legacy_paid_paise=None, processed_refund_amount_paise=None,
    ):
        self.paid_paise = paid_paise
        self.processed_refund_amount_paise = (
            DISCOUNTED
            if already_fully_refunded else processed_refund_amount_paise
        )
        self.legacy_paid_paise = legacy_paid_paise
        self.closed = False
        self.executions: list[tuple[str, tuple]] = []

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchrow(self, sql, *args):
        if "SELECT paid_paise" in sql:
            return None if self.paid_paise is None else {"paid_paise": self.paid_paise}
        if "reserved_plan = $4" in sql:
            self.executions.append((sql, args))
            return (
                {"paid_paise": self.legacy_paid_paise}
                if self.legacy_paid_paise is not None else None
            )
        if "FROM payment_refunds" in sql:
            return (
                {"amount_refunded_paise": self.processed_refund_amount_paise}
                if self.processed_refund_amount_paise is not None else None
            )
        if "SET state = 'redeemed'" in sql:
            self.executions.append((sql, args))
            return {"code": args[0]}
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
async def test_new_verifier_recovers_coupon_order_returned_by_old_task(monkeypatch):
    """During the rolling release, trusted Razorpay metadata can repair the
    exact legacy reservation before activation instead of rejecting paid users."""
    connection = _Connection(legacy_paid_paise=DISCOUNTED)
    captured = _wire(
        monkeypatch, order=_order(DISCOUNTED), payment=_payment(DISCOUNTED),
        connection=connection,
    )

    result = await brain_main.billing_verify(
        _verify_request(), _request({"X-Person-Id": "person-1"}),
    )

    assert result["verified"] is True
    assert captured["amount_paise"] == DISCOUNTED
    bind_sql, bind_args = next(
        (sql, args)
        for sql, args in connection.executions
        if "reserved_plan = $4" in sql
    )
    assert "reserved_plan IS NULL" in bind_sql
    assert bind_args[2:6] == (
        "order-1", "premium", DISCOUNTED, PREMIUM["amount_paise"],
    )


@pytest.mark.asyncio
async def test_legacy_coupon_bind_fails_closed_on_inexact_order_notes(monkeypatch):
    connection = _Connection(legacy_paid_paise=DISCOUNTED)
    order = _order(DISCOUNTED)
    order["notes"] = {**order["notes"], "unexpected": "metadata"}
    captured = _wire(
        monkeypatch, order=order, payment=_payment(DISCOUNTED),
        connection=connection,
    )

    with pytest.raises(HTTPException) as failure:
        await brain_main.billing_verify(
            _verify_request(), _request({"X-Person-Id": "person-1"}),
        )

    assert failure.value.status_code == 409
    assert captured == {}
    assert not any(
        "reserved_plan = $4" in sql for sql, _args in connection.executions
    )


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


@pytest.mark.asyncio
async def test_checkout_binds_the_coupon_before_returning_the_order(monkeypatch):
    """The browser must never receive a discounted order whose reservation is
    still identified only by person and coupon."""
    connection = _Connection()
    bound = {}

    async def create_order(**_kwargs):
        return {"id": "order-bound", "amount": DISCOUNTED, "currency": "INR"}

    async def hold(*_args, **_kwargs):
        return coupons.Claim(
            code="STAR7K2MQX4P",
            list_paise=PREMIUM["amount_paise"],
            discount_paise=PREMIUM["amount_paise"] - DISCOUNTED,
            paid_paise=DISCOUNTED,
        )

    async def bind_order(*_args, **kwargs):
        bound.update(kwargs)

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(auth, "AUTH_PARTIALLY_CONFIGURED", False)
    monkeypatch.setattr(brain_main, "_ensure_person_active", lambda _p: _async(None))
    monkeypatch.setattr(razorpay_client, "configured", lambda: True)
    monkeypatch.setattr(razorpay_client, "create_order", create_order)
    monkeypatch.setattr(coupons, "hold", hold)
    monkeypatch.setattr(coupons, "bind_order", bind_order)
    monkeypatch.setattr(
        "brain_api.coaching.db.connect", lambda: _async(connection),
    )

    result = await brain_main.billing_order(
        brain_main.OrderRequest(
            user_id="person-1", plan="premium", coupon="STAR-7K2MQX4P",
        ),
        _request({"X-Person-Id": "person-1"}),
    )

    assert result["order_id"] == "order-bound"
    assert bound == {
        "code": "STAR7K2MQX4P",
        "person_id": "person-1",
        "order_id": "order-bound",
    }
    assert connection.closed is True


@pytest.mark.asyncio
async def test_checkout_retry_recovers_the_same_bound_razorpay_order(monkeypatch):
    """A lost response after binding must not strand the code or create a
    second payable order. Even if the catalogue price changes, the retry returns
    every amount from the first order's immutable reservation."""
    connection = _Connection()
    bound_list_paise = PREMIUM["amount_paise"] - 10000
    bound_paid_paise = bound_list_paise * 80 // 100

    async def hold(*_args, **_kwargs):
        return coupons.Claim(
            code="STAR7K2MQX4P",
            list_paise=bound_list_paise,
            discount_paise=bound_list_paise - bound_paid_paise,
            paid_paise=bound_paid_paise,
            order_id="order-bound",
        )

    async def fetch_order(_order_id):
        return {
            "id": "order-bound", "amount": bound_paid_paise, "currency": "INR",
            "status": "created",
            "notes": {
                "person_id": "person-1", "plan": "premium",
                "coupon": "STAR7K2MQX4P",
            },
        }

    async def must_not_create(**_kwargs):
        raise AssertionError("retry must reuse the bound order")

    async def must_not_bind(*_args, **_kwargs):
        raise AssertionError("an immutable bound order must not be rebound")

    monkeypatch.setattr(auth, "AUTH_ENABLED", False)
    monkeypatch.setattr(auth, "AUTH_REQUIRED", False)
    monkeypatch.setattr(auth, "AUTH_PARTIALLY_CONFIGURED", False)
    monkeypatch.setattr(brain_main, "_ensure_person_active", lambda _p: _async(None))
    monkeypatch.setattr(razorpay_client, "configured", lambda: True)
    monkeypatch.setattr(razorpay_client, "fetch_order", fetch_order)
    monkeypatch.setattr(razorpay_client, "create_order", must_not_create)
    monkeypatch.setattr(coupons, "hold", hold)
    monkeypatch.setattr(coupons, "bind_order", must_not_bind)
    monkeypatch.setattr(
        "brain_api.coaching.db.connect", lambda: _async(connection),
    )

    result = await brain_main.billing_order(
        brain_main.OrderRequest(
            user_id="person-1", plan="premium", coupon="STAR-7K2MQX4P",
        ),
        _request({"X-Person-Id": "person-1"}),
    )

    assert result["order_id"] == "order-bound"
    assert result["amount"] == bound_paid_paise
    assert result["list_amount"] == bound_list_paise
    assert result["discount_paise"] == bound_list_paise - bound_paid_paise
    assert connection.closed is True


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
async def test_redemption_keeps_the_database_one_coupon_guard(monkeypatch):
    """Application locks prevent new duplicate holds; the NOT EXISTS predicate
    remains defense in depth for legacy rows and makes a mismatch roll back the
    activation transaction instead of violating the unique index."""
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


@pytest.mark.asyncio
async def test_refund_before_capture_claims_payment_without_granting_access(monkeypatch):
    """If a full processed refund wins the race, the later capture must not
    resurrect access. The payment and coupon remain consumed commercial facts."""
    connection = _Connection(already_fully_refunded=True)

    async def allowed(_connection, _person_id):
        return True

    monkeypatch.setattr(store, "connect", lambda: _async(connection))
    monkeypatch.setattr(store, "person_write_allowed", allowed)

    activated = await store.activate_plan(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", amount_paise=DISCOUNTED, currency="INR",
        coupon_code="STAR7K2MQX4P",
    )

    statements = [sql for sql, _ in connection.executions]
    assert activated is False
    assert any("INSERT INTO payment_activations" in sql for sql in statements)
    assert not any("INSERT INTO subscriptions" in sql for sql in statements)
    assert any("state = 'redeemed'" in sql for sql in statements)
    assert any("SET refunded_at = now()" in sql for sql in statements)


@pytest.mark.asyncio
async def test_partial_refund_before_capture_excludes_coupon_but_grants_access(monkeypatch):
    """A prior processed partial refund is not enough to revoke access, but it
    must survive activation as a permanent partner-payout exclusion."""
    connection = _Connection(processed_refund_amount_paise=100)

    async def allowed(_connection, _person_id):
        return True

    monkeypatch.setattr(store, "connect", lambda: _async(connection))
    monkeypatch.setattr(store, "person_write_allowed", allowed)

    activated = await store.activate_plan(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", amount_paise=DISCOUNTED, currency="INR",
        coupon_code="STAR7K2MQX4P",
    )

    statements = [sql for sql, _ in connection.executions]
    assert activated is True
    assert any("INSERT INTO subscriptions" in sql for sql in statements)
    assert any("state = 'redeemed'" in sql for sql in statements)
    assert any("SET refunded_at = now()" in sql for sql in statements)


# -- Issuing -----------------------------------------------------------------


class _IssuingConnection:
    def __init__(self, partner=None):
        self.partner = partner
        self.inserted: list[tuple] = []
        self.fetches: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql, *args):
        if "FROM coupon_partners" in sql:
            return self.partner
        if "INSERT INTO coupons" in sql:
            self.inserted.append(args)
            return {"code": args[0]}
        return None

    async def fetch(self, sql, *args):
        self.fetches.append((sql, args))
        return []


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


def test_refund_state_change_is_a_forward_only_migration():
    migrations = ROOT / "infra" / "postgres" / "migrations"
    names = sorted(path.name for path in migrations.glob("*.sql"))
    assert names.index("014_partner_coupons.sql") < names.index(
        "015_payment_refunds.sql"
    ) < names.index("016_billing_order_and_refund_states.sql")

    migration = (
        migrations / "016_billing_order_and_refund_states.sql"
    ).read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS reserved_plan" in migration
    assert "ADD COLUMN IF NOT EXISTS refund_status" in migration
    assert "ADD COLUMN IF NOT EXISTS processed_at" in migration
    assert "ADD COLUMN IF NOT EXISTS refund_amount_paise" in migration
    assert "ADD COLUMN IF NOT EXISTS lifecycle_observed" in migration
    assert "DEFAULT 'processed'" in migration
    assert "LAG(amount_refunded_paise)" in migration
    assert "Leave lifecycle_observed false" in migration
    assert "payment_refunds_status_check" in migration
    assert "CREATE TRIGGER coupons_bound_order_immutable" in migration
    assert "bound coupon order reservation is immutable" in migration
    assert "active coupon reservation cannot be refreshed in place" in migration
    assert "active coupon checkout cannot be revoked" in migration
    assert "pg_advisory_xact_lock" in migration
    assert "another coupon checkout is already in progress" in migration
    assert "payment_refunds_require_lifecycle" in migration
    assert "refund lifecycle state must be observed explicitly" in migration
    assert "subscriptions_reject_refunded_activation" in migration
    assert "coupons_redemption_compatibility" in migration
    assert "payment_activations_coupon_order_guard" in migration


@pytest.mark.asyncio
async def test_billing_migration_enforces_rollout_guards_in_postgres():
    if os.environ.get("RUN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("Set RUN_POSTGRES_INTEGRATION=1 to run live migration tests")

    asyncpg = pytest.importorskip("asyncpg")
    connection = await asyncpg.connect(
        host=os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        port=int(os.environ.get("POSTGRES_PORT", "5435")),
        user=os.environ.get("POSTGRES_USER", "brain"),
        password=os.environ.get("POSTGRES_PASSWORD", "brainsecret"),
        database=os.environ.get("POSTGRES_DB", "brain"),
    )
    schema = f"billing_order_guard_{uuid.uuid4().hex}"
    refund_connection = None
    activation_connection = None
    try:
        await connection.execute('CREATE EXTENSION IF NOT EXISTS "uuid-ossp"')
        await connection.execute(f'CREATE SCHEMA "{schema}"')
        await connection.execute(f'SET search_path TO "{schema}", public')
        await connection.execute(
            """
            CREATE TABLE coupons (
                code TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                reserved_person_hash TEXT,
                reserved_at TIMESTAMPTZ,
                redeemed_person_hash TEXT,
                redeemed_at TIMESTAMPTZ,
                razorpay_order_id TEXT,
                razorpay_payment_id TEXT,
                list_paise INTEGER,
                discount_paise INTEGER,
                paid_paise INTEGER,
                refunded_at TIMESTAMPTZ
            );
            CREATE TABLE payment_activations (
                id UUID DEFAULT uuid_generate_v4() PRIMARY KEY,
                subject_id_hash TEXT NOT NULL,
                plan TEXT NOT NULL,
                razorpay_order_id TEXT NOT NULL UNIQUE,
                razorpay_payment_id TEXT NOT NULL UNIQUE,
                amount_paise INTEGER NOT NULL,
                currency TEXT NOT NULL,
                activated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE TABLE subscriptions (
                person_id TEXT PRIMARY KEY,
                plan TEXT NOT NULL,
                status TEXT NOT NULL,
                razorpay_order_id TEXT,
                razorpay_payment_id TEXT,
                amount_paise INTEGER,
                currency TEXT,
                started_at TIMESTAMPTZ,
                expires_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE TABLE payment_refunds (
                id UUID DEFAULT uuid_generate_v4() PRIMARY KEY,
                razorpay_refund_id TEXT NOT NULL UNIQUE,
                razorpay_payment_id TEXT NOT NULL,
                razorpay_order_id TEXT,
                subject_id_hash TEXT NOT NULL,
                plan TEXT NOT NULL,
                amount_paid_paise INTEGER NOT NULL,
                amount_refunded_paise INTEGER NOT NULL,
                full_refund BOOLEAN NOT NULL,
                access_revoked BOOLEAN NOT NULL,
                recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            """
        )
        await connection.execute(
            """
            INSERT INTO payment_refunds (
                razorpay_refund_id, razorpay_payment_id,
                razorpay_order_id, subject_id_hash, plan,
                amount_paid_paise, amount_refunded_paise,
                full_refund, access_revoked, recorded_at
            ) VALUES
              ('legacy-1', 'legacy-payment', 'legacy-order', 'legacy-person',
               'premium', 1000, 400, FALSE, FALSE, now() - interval '2 min'),
              ('legacy-2', 'legacy-payment', 'legacy-order', 'legacy-person',
               'premium', 1000, 1000, TRUE, FALSE, now() - interval '1 min')
            """
        )
        migration = (
            ROOT / "infra" / "postgres" / "migrations"
            / "016_billing_order_and_refund_states.sql"
        ).read_text(encoding="utf-8")
        await connection.execute(migration)
        legacy_rows = await connection.fetch(
            """
            SELECT razorpay_refund_id, refund_status,
                   processed_at IS NULL AS processed_at_null,
                   refund_amount_paise, lifecycle_observed
              FROM payment_refunds
             WHERE razorpay_payment_id='legacy-payment'
             ORDER BY recorded_at
            """
        )
        assert [dict(row) for row in legacy_rows] == [
            {
                "razorpay_refund_id": "legacy-1",
                "refund_status": "processed",
                "processed_at_null": True,
                "refund_amount_paise": 400,
                "lifecycle_observed": False,
            },
            {
                "razorpay_refund_id": "legacy-2",
                "refund_status": "processed",
                "processed_at_null": True,
                "refund_amount_paise": 600,
                "lifecycle_observed": False,
            },
        ]
        # Every statement is forward/idempotent even though ensure_schema
        # normally records the checksum and executes it only once.
        await connection.execute(migration)
        await connection.execute(
            """
            INSERT INTO coupons (
                code, state, reserved_person_hash, reserved_at, reserved_plan,
                razorpay_order_id, list_paise, discount_paise, paid_paise
            ) VALUES
              ('BOUND1', 'reserved', 'person-hash', now(), 'premium',
               'order-1', 149900, 29980, 119920),
              ('OTHER1', 'available', NULL, NULL, NULL,
               NULL, NULL, NULL, NULL),
              ('UNBOUND1', 'reserved', 'second-person', now(), NULL,
               NULL, 149900, 29980, 119920)
            """
        )

        # This is the UPDATE shape issued by the previous app release. It must
        # not refresh/reprice an order that a new task has already bound.
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                UPDATE coupons
                   SET state='reserved', reserved_person_hash='person-hash',
                       reserved_at=now(), list_paise=299900,
                       discount_paise=59980, paid_paise=239920
                 WHERE code='BOUND1'
                """
            )

        # Prove the rolling-deploy race, not only the already-committed case.
        # A new refund transaction holds order/payment locks while its row is
        # invisible. The old activation INSERT must wait, then re-check after
        # the refund commits and fail closed.
        connection_options = {
            "host": os.environ.get("POSTGRES_HOST", "127.0.0.1"),
            "port": int(os.environ.get("POSTGRES_PORT", "5435")),
            "user": os.environ.get("POSTGRES_USER", "brain"),
            "password": os.environ.get("POSTGRES_PASSWORD", "brainsecret"),
            "database": os.environ.get("POSTGRES_DB", "brain"),
        }
        refund_connection = await asyncpg.connect(**connection_options)
        activation_connection = await asyncpg.connect(**connection_options)
        await refund_connection.execute(f'SET search_path TO "{schema}", public')
        await activation_connection.execute(f'SET search_path TO "{schema}", public')
        activation_pid = await activation_connection.fetchval(
            "SELECT pg_backend_pid()"
        )

        refund_transaction = refund_connection.transaction()
        await refund_transaction.start()
        await refund_connection.execute(
            """
            INSERT INTO payment_refunds (
                razorpay_refund_id, razorpay_payment_id,
                razorpay_order_id, subject_id_hash, plan,
                amount_paid_paise, amount_refunded_paise,
                refund_amount_paise, full_refund, access_revoked,
                refund_status, lifecycle_observed, processed_at
            ) VALUES (
                'refund-racing', 'payment-racing', 'order-racing',
                'racing-person', 'premium', 119920, 119920, 119920,
                TRUE, FALSE, 'processed', TRUE, now()
            )
            """
        )

        async def insert_racing_activation():
            async with activation_connection.transaction():
                await activation_connection.execute(
                    """
                    INSERT INTO subscriptions (
                        person_id, plan, status, razorpay_order_id,
                        razorpay_payment_id, amount_paise, currency
                    ) VALUES (
                        'racing-person', 'premium', 'active', 'order-racing',
                        'payment-racing', 119920, 'INR'
                    )
                    """
                )

        activation_task = asyncio.create_task(insert_racing_activation())
        activation_waiting = False
        for _attempt in range(200):
            activation_waiting = bool(await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                      FROM pg_locks
                     WHERE pid = $1
                       AND locktype = 'advisory'
                       AND granted = FALSE
                )
                """,
                activation_pid,
            ))
            if activation_waiting:
                break
            if activation_task.done():
                await activation_task
                pytest.fail("activation completed without waiting on refund lock")
            await asyncio.sleep(0.01)
        assert activation_waiting, "activation never waited on the advisory lock"
        await refund_transaction.commit()
        with pytest.raises(asyncpg.CheckViolationError):
            await asyncio.wait_for(activation_task, timeout=2)
        assert await connection.fetchval(
            """
            SELECT count(*)
              FROM subscriptions
             WHERE person_id = 'racing-person' AND status = 'active'
            """
        ) == 0

        # Two previous-release workers can start from separate payable legacy
        # reservations for one person. The activation trigger must serialize
        # them before checking coupon state, so the loser sees the committed
        # redemption and cannot create an unattributed discounted activation.
        await connection.execute(
            """
            INSERT INTO coupons (
                code, state, reserved_person_hash, reserved_at, reserved_plan,
                razorpay_order_id, list_paise, discount_paise, paid_paise
            ) VALUES
              ('RACEA', 'reserved', 'coupon-race-person', now(), 'starter',
               'coupon-race-order-a', 59900, 11980, 47920),
              ('RACEB', 'reserved', 'coupon-race-person', now(), 'pro',
               'coupon-race-order-b', 299900, 59980, 239920)
            """
        )
        first_activation_transaction = refund_connection.transaction()
        await first_activation_transaction.start()
        await refund_connection.execute(
            """
            INSERT INTO payment_activations (
                subject_id_hash, plan, razorpay_order_id,
                razorpay_payment_id, amount_paise, currency
            ) VALUES (
                'coupon-race-person', 'starter', 'coupon-race-order-a',
                'coupon-race-payment-a', 47920, 'INR'
            )
            """
        )
        await refund_connection.execute(
            """
            UPDATE coupons
               SET state = 'redeemed',
                   redeemed_person_hash = 'coupon-race-person',
                   redeemed_at = now(),
                   razorpay_payment_id = 'coupon-race-payment-a'
             WHERE code = 'RACEA'
            """
        )

        async def insert_second_coupon_activation():
            async with activation_connection.transaction():
                await activation_connection.execute(
                    """
                    INSERT INTO payment_activations (
                        subject_id_hash, plan, razorpay_order_id,
                        razorpay_payment_id, amount_paise, currency
                    ) VALUES (
                        'coupon-race-person', 'pro', 'coupon-race-order-b',
                        'coupon-race-payment-b', 239920, 'INR'
                    )
                    """
                )

        second_activation = asyncio.create_task(
            insert_second_coupon_activation()
        )
        coupon_activation_waiting = False
        for _attempt in range(200):
            coupon_activation_waiting = bool(await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                      FROM pg_locks
                     WHERE pid = $1
                       AND locktype = 'advisory'
                       AND granted = FALSE
                )
                """,
                activation_pid,
            ))
            if coupon_activation_waiting:
                break
            if second_activation.done():
                await second_activation
                pytest.fail(
                    "second coupon activation completed without waiting"
                )
            await asyncio.sleep(0.01)
        assert coupon_activation_waiting, (
            "second coupon activation never waited on the person lock"
        )
        await first_activation_transaction.commit()
        with pytest.raises(asyncpg.CheckViolationError):
            await asyncio.wait_for(second_activation, timeout=2)
        assert await connection.fetchval(
            """
            SELECT count(*)
              FROM payment_activations
             WHERE razorpay_payment_id = 'coupon-race-payment-b'
            """
        ) == 0

        # Same-row retry through an old task must not refresh the hold and
        # create a second payable order before either reaches lazy binding.
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                UPDATE coupons
                   SET state='reserved', reserved_person_hash='second-person',
                       reserved_at=now(), list_paise=149900,
                       discount_paise=29980, paid_paise=119920
                 WHERE code='UNBOUND1'
                """
            )

        # Likewise the previous operator SQL may not revoke an active old-task
        # checkout during the rolling overlap.
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                "UPDATE coupons SET state='revoked' WHERE code='UNBOUND1'"
            )

        # A previous-release handler omits lifecycle_observed and treats
        # refund.created as final. The database rejects it before that handler
        # can revoke access, causing Razorpay to retry against a new task.
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO payment_refunds (
                    razorpay_refund_id, razorpay_payment_id,
                    razorpay_order_id, subject_id_hash, plan,
                    amount_paid_paise, amount_refunded_paise,
                    full_refund, access_revoked
                ) VALUES (
                    'refund-old-writer', 'payment-old-writer',
                    'order-old-writer', 'old-writer-person', 'premium',
                    119920, 119920, TRUE, FALSE
                )
                """
            )

        # A processed partial refund can win before an old activation. Its
        # explicit lifecycle is accepted, and old redemption then derives the
        # plan from the exact activation and keeps the payout exclusion.
        await connection.execute(
            """
            INSERT INTO payment_refunds (
                razorpay_refund_id, razorpay_payment_id,
                razorpay_order_id, subject_id_hash, plan,
                amount_paid_paise, amount_refunded_paise,
                refund_amount_paise, full_refund, access_revoked,
                refund_status, lifecycle_observed, processed_at
            ) VALUES (
                'refund-partial', 'payment-unbound', 'order-unbound',
                'second-person', 'premium', 119920, 100, 100,
                FALSE, FALSE, 'processed', TRUE, now()
            )
            """
        )
        await connection.execute(
            """
            INSERT INTO payment_activations (
                subject_id_hash, plan, razorpay_order_id,
                razorpay_payment_id, amount_paise, currency
            ) VALUES (
                'second-person', 'premium', 'order-unbound',
                'payment-unbound', 119920, 'INR'
            )
            """
        )
        await connection.execute(
            """
            UPDATE coupons
               SET state='redeemed', redeemed_person_hash='second-person',
                   redeemed_at=now(), razorpay_order_id='order-unbound',
                   razorpay_payment_id='payment-unbound'
             WHERE code='UNBOUND1'
            """
        )
        old_redemption = await connection.fetchrow(
            """
            SELECT reserved_plan, refunded_at IS NOT NULL AS refunded
              FROM coupons WHERE code='UNBOUND1'
            """
        )
        assert dict(old_redemption) == {
            "reserved_plan": "premium", "refunded": True,
        }

        # The old verifier inserts before its zero-row redeem. Once the first
        # discounted order is attributed, a second pre-existing order is denied
        # at that insert and cannot extend the subscription unattributed.
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO payment_activations (
                    subject_id_hash, plan, razorpay_order_id,
                    razorpay_payment_id, amount_paise, currency
                ) VALUES (
                    'second-person', 'premium', 'order-second',
                    'payment-second', 119920, 'INR'
                )
                """
            )

        # Pre-016 code could reserve two different coupons for one person. A
        # different plan/amount on the redeemed code must not hide the second
        # legacy reservation from the one-coupon-per-person activation guard.
        await connection.execute(
            """
            INSERT INTO coupons (
                code, state, reserved_person_hash, reserved_at, reserved_plan,
                redeemed_person_hash, redeemed_at, razorpay_order_id,
                razorpay_payment_id, list_paise, discount_paise, paid_paise
            ) VALUES
              ('MULTIA', 'redeemed', 'multi-person', now(), 'starter',
               'multi-person', now(), 'order-multi-a', 'payment-multi-a',
               59900, 11980, 47920),
              ('MULTIB', 'reserved', 'multi-person', now(), NULL,
               NULL, NULL, NULL, NULL, 299900, 59980, 239920)
            """
        )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO payment_activations (
                    subject_id_hash, plan, razorpay_order_id,
                    razorpay_payment_id, amount_paise, currency
                ) VALUES (
                    'multi-person', 'pro', 'order-multi-b',
                    'payment-multi-b', 239920, 'INR'
                )
                """
            )

        # The same denial applies if a new verifier lazy-bound B before the old
        # activation task tries to consume that exact order.
        await connection.execute(
            """
            UPDATE coupons
               SET razorpay_order_id='order-multi-b', reserved_plan='pro'
             WHERE code='MULTIB'
            """
        )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO payment_activations (
                    subject_id_hash, plan, razorpay_order_id,
                    razorpay_payment_id, amount_paise, currency
                ) VALUES (
                    'multi-person', 'pro', 'order-multi-b',
                    'payment-multi-b', 239920, 'INR'
                )
                """
            )

        # A processed full refund also blocks the old subscription INSERT. New
        # code detects it before writing, while this trigger is the rollout
        # backstop for old activation code.
        await connection.execute(
            """
            INSERT INTO payment_refunds (
                razorpay_refund_id, razorpay_payment_id,
                razorpay_order_id, subject_id_hash, plan,
                amount_paid_paise, amount_refunded_paise,
                refund_amount_paise, full_refund, access_revoked,
                refund_status, lifecycle_observed, processed_at
            ) VALUES (
                'refund-full', 'payment-full', 'order-full', 'full-person',
                'premium', 119920, 119920, 119920, TRUE, FALSE,
                'processed', TRUE, now()
            )
            """
        )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO subscriptions (
                    person_id, plan, status, razorpay_order_id,
                    razorpay_payment_id, amount_paise, currency
                ) VALUES (
                    'full-person', 'premium', 'active', 'order-full',
                    'payment-full', 119920, 'INR'
                )
                """
            )

        # Nor may the old writer reserve another code for the same person while
        # a bound order remains payable.
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                UPDATE coupons
                   SET state='reserved', reserved_person_hash='person-hash',
                       reserved_at=now(), list_paise=149900,
                       discount_paise=29980, paid_paise=119920
                 WHERE code='OTHER1'
                """
            )

        # Exact capture and refund bookkeeping are the deliberate exceptions.
        await connection.execute(
            """
            UPDATE coupons
               SET state='redeemed', redeemed_person_hash='person-hash',
                   razorpay_payment_id='payment-1'
             WHERE code='BOUND1'
            """
        )
        await connection.execute(
            "UPDATE coupons SET refunded_at=now() WHERE code='BOUND1'"
        )
        row = await connection.fetchrow(
            """
            SELECT state, razorpay_order_id, razorpay_payment_id,
                   paid_paise, refunded_at IS NOT NULL AS refunded
              FROM coupons WHERE code='BOUND1'
            """
        )
        assert dict(row) == {
            "state": "redeemed",
            "razorpay_order_id": "order-1",
            "razorpay_payment_id": "payment-1",
            "paid_paise": 119920,
            "refunded": True,
        }
    finally:
        if refund_connection is not None:
            await refund_connection.close()
        if activation_connection is not None:
            await activation_connection.close()
        await connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await connection.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{"code": "STAR-X"}, {"batch_id": "batch-1"}])
async def test_operator_revoke_skips_a_bound_payable_order(kwargs):
    connection = _IssuingConnection()

    assert await issuing.revoke(connection, **kwargs) == 0

    sql, _args = connection.fetches[0]
    assert "state = 'available'" in sql
    assert "state = 'reserved'" in sql
    assert "razorpay_order_id IS NULL" in sql
    assert "reserved_plan IS NOT NULL" in sql
    assert "reserved_at <= now() - make_interval(mins => $2)" in sql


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

    def __init__(
        self, *, already_recorded=False, subscription_matched=True,
        initial_status=None, lifecycle_observed=True, access_revoked=False,
        other_processed_refund=False, other_processed_full_refund=False,
    ):
        self.already_recorded = already_recorded
        self.subscription_matched = subscription_matched
        self.refund_row = None
        if already_recorded or initial_status is not None:
            self.refund_row = {
                "id": "refund-row-1",
                "razorpay_payment_id": "payment-1",
                "razorpay_order_id": "order-1",
                "subject_id_hash": hashlib.sha256(b"person-1").hexdigest(),
                "plan": "premium",
                "refund_status": initial_status or "processed",
                "processed_at": object() if already_recorded else None,
                "full_refund": already_recorded,
                "access_revoked": access_revoked,
                "lifecycle_observed": lifecycle_observed,
            }
        self.other_processed_refund = other_processed_refund
        self.other_processed_full_refund = other_processed_full_refund
        self.executions: list[tuple[str, tuple]] = []
        self.closed = False

    @asynccontextmanager
    async def transaction(self):
        yield

    async def fetchrow(self, sql, *args):
        if "AS has_processed_refund" in sql:
            return {
                "has_processed_refund": self.other_processed_refund,
                "has_processed_full_refund": self.other_processed_full_refund,
            }
        if "UPDATE subscriptions" in sql:
            self.executions.append((sql, args))
            return {"person_id": args[0]} if self.subscription_matched else None
        if "FROM payment_refunds" in sql:
            return self.refund_row
        if "INSERT INTO payment_refunds" in sql:
            self.refund_row = {
                "id": "refund-row-1",
                "razorpay_payment_id": args[1],
                "razorpay_order_id": args[2],
                "subject_id_hash": args[3],
                "plan": args[4],
                "refund_status": args[8],
                "processed_at": object() if args[8] == "processed" else None,
                "refund_amount_paise": args[7],
                "full_refund": False,
                "access_revoked": False,
                "lifecycle_observed": True,
            }
            return {"id": "refund-row-1"}
        raise AssertionError(f"unexpected query: {sql}")

    async def execute(self, sql, *args):
        self.executions.append((sql, args))
        if "SET refund_status = $2" in sql and self.refund_row is not None:
            self.refund_row["refund_status"] = args[1]
            self.refund_row["processed_at"] = (
                object() if args[1] == "processed" else None
            )
            self.refund_row["refund_amount_paise"] = args[4]
            self.refund_row["full_refund"] = False
            if args[1] == "failed":
                self.refund_row["access_revoked"] = False
            self.refund_row["lifecycle_observed"] = True
        if "SET full_refund = $2" in sql and self.refund_row is not None:
            self.refund_row["full_refund"] = args[1]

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
    """When activation wins the race, the later refund takes access away."""
    from brain_api.billing import refunds
    connection = _RefundConnection()
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-1",
        refund_status="processed",
        amount_paid_paise=DISCOUNTED, refund_amount_paise=DISCOUNTED,
        amount_refunded_paise=DISCOUNTED,
    )

    assert result == {"applied": True, "revoked": True, "full_refund": True}
    assert connection.ran("SET status = 'refunded'")
    assert connection.ran("SET refunded_at = now()"), "the partner must lose the credit"
    assert connection.closed is True


@pytest.mark.asyncio
async def test_activation_and_refund_serialize_on_the_same_business_locks(monkeypatch):
    """Matching lock names and order make both race outcomes equivalent to one
    of the two safe sequential orderings covered by this module."""
    from brain_api.billing import refunds
    activation_connection = _Connection()
    refund_connection = _RefundConnection()

    async def allowed(_connection, _person_id):
        return True

    monkeypatch.setattr(store, "connect", lambda: _async(activation_connection))
    monkeypatch.setattr(store, "person_write_allowed", allowed)
    _refund(monkeypatch, refund_connection)

    await store.activate_plan(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", amount_paise=DISCOUNTED, currency="INR",
    )
    await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-1",
        refund_status="processed", amount_paid_paise=DISCOUNTED,
        refund_amount_paise=DISCOUNTED,
        amount_refunded_paise=DISCOUNTED,
    )

    def lock_keys(connection):
        return [
            args[0]
            for sql, args in connection.executions
            if "pg_advisory_xact_lock" in sql
        ]

    expected = sorted({
        "subscription:person:person-1",
        "subscription:order:order-1",
        "subscription:payment:payment-1",
    })
    assert lock_keys(activation_connection) == expected
    assert [
        key for key in lock_keys(refund_connection)
        if key.startswith("subscription:")
    ] == expected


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
        refund_status="processed",
        amount_paid_paise=DISCOUNTED, refund_amount_paise=20000,
        amount_refunded_paise=20000,
    )

    assert result == {"applied": True, "revoked": False, "full_refund": False}
    assert not connection.ran("UPDATE subscriptions")
    # The sale still stops counting towards a payout - the money went back.
    assert connection.ran("SET refunded_at = now()")


@pytest.mark.asyncio
async def test_partial_refund_before_capture_marks_the_bound_coupon(monkeypatch):
    """Refund delivery can beat capture delivery. Before redemption there is
    no coupon payment id yet, so the immutable order binding must exclude the
    sale from partner payout until activation attaches that payment id."""
    from brain_api.billing import refunds
    connection = _RefundConnection(subscription_matched=False)
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-early-partial",
        refund_status="processed", amount_paid_paise=DISCOUNTED,
        refund_amount_paise=100, amount_refunded_paise=100,
    )

    assert result == {"applied": True, "revoked": False, "full_refund": False}
    sql, args = next(
        (sql, args)
        for sql, args in connection.executions
        if "SET refunded_at = now()" in sql
    )
    assert "razorpay_payment_id = $1" in sql
    assert "razorpay_order_id = $2" in sql
    assert "reserved_person_hash = $3" in sql
    assert args == (
        "payment-1", "order-1", hashlib.sha256(b"person-1").hexdigest(),
    )


@pytest.mark.asyncio
async def test_a_replayed_refund_changes_nothing(monkeypatch):
    """Razorpay retries. A refund must not be applied or counted twice."""
    from brain_api.billing import refunds
    connection = _RefundConnection(already_recorded=True)
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-1",
        refund_status="processed",
        amount_paid_paise=DISCOUNTED, refund_amount_paise=DISCOUNTED,
        amount_refunded_paise=DISCOUNTED,
    )

    assert result["applied"] is False
    # Locks are taken before the insert decides; nothing is written after it.
    assert not connection.ran("UPDATE"), "a replay must not revoke or re-credit"


@pytest.mark.asyncio
async def test_a_created_refund_is_pending_until_processed(monkeypatch):
    """The same refund id must advance instead of the created event consuming
    the idempotency key and swallowing the later processed event."""
    from brain_api.billing import refunds
    connection = _RefundConnection()
    _refund(monkeypatch, connection)
    kwargs = {
        "person_id": "person-1",
        "plan": "premium",
        "order_id": "order-1",
        "payment_id": "payment-1",
        "refund_id": "rfnd-1",
        "amount_paid_paise": DISCOUNTED,
        "refund_amount_paise": DISCOUNTED,
        "amount_refunded_paise": DISCOUNTED,
    }

    created = await refunds.record_refund(refund_status="pending", **kwargs)

    assert created == {"applied": False, "revoked": False, "full_refund": False}
    assert connection.refund_row["refund_status"] == "pending"
    assert not connection.ran("UPDATE subscriptions")
    assert not connection.ran("SET refunded_at = now()")

    processed = await refunds.record_refund(refund_status="processed", **kwargs)

    assert processed == {"applied": True, "revoked": True, "full_refund": True}
    assert connection.refund_row["refund_status"] == "processed"
    assert connection.refund_row["processed_at"] is not None
    assert connection.ran("UPDATE subscriptions")
    assert connection.ran("SET refunded_at = now()")


@pytest.mark.asyncio
async def test_first_terminal_event_reconciles_a_legacy_unobserved_row(monkeypatch):
    """Migration 015 did not store which event won. Migration 016 leaves those
    rows open for one authoritative post-upgrade lifecycle observation."""
    from brain_api.billing import refunds
    connection = _RefundConnection(
        initial_status="processed", lifecycle_observed=False,
    )
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-legacy",
        refund_status="processed", amount_paid_paise=DISCOUNTED,
        refund_amount_paise=DISCOUNTED,
        amount_refunded_paise=DISCOUNTED,
    )

    assert result == {"applied": True, "revoked": True, "full_refund": True}
    assert connection.refund_row["lifecycle_observed"] is True


@pytest.mark.asyncio
async def test_pending_event_does_not_consume_legacy_reconciliation(monkeypatch):
    from brain_api.billing import refunds
    connection = _RefundConnection(
        initial_status="processed", lifecycle_observed=False,
    )
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-legacy",
        refund_status="pending", amount_paid_paise=DISCOUNTED,
        refund_amount_paise=DISCOUNTED,
        amount_refunded_paise=DISCOUNTED,
    )

    assert result == {"applied": False, "revoked": False, "full_refund": False}
    assert connection.refund_row["refund_status"] == "processed"
    assert connection.refund_row["lifecycle_observed"] is False
    assert not connection.ran("SET refund_status = $2")


@pytest.mark.asyncio
async def test_a_failed_refund_never_revokes_access(monkeypatch):
    from brain_api.billing import refunds
    connection = _RefundConnection()
    _refund(monkeypatch, connection)

    failed = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-1", refund_status="failed",
        amount_paid_paise=DISCOUNTED, refund_amount_paise=DISCOUNTED,
        amount_refunded_paise=DISCOUNTED,
    )

    assert failed == {"applied": False, "revoked": False, "full_refund": False}
    assert connection.refund_row["refund_status"] == "failed"
    assert not connection.ran("UPDATE subscriptions")
    assert not connection.ran("SET refunded_at = now()")


@pytest.mark.asyncio
async def test_failed_legacy_refund_reverses_its_eager_business_effects(monkeypatch):
    """Version 015 applied refund.created immediately. A definitive failure
    must restore both partner credit and access when that row was the only cause."""
    from brain_api.billing import refunds
    connection = _RefundConnection(
        initial_status="processed", lifecycle_observed=False,
        access_revoked=True,
    )
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-legacy",
        refund_status="failed", amount_paid_paise=DISCOUNTED,
        refund_amount_paise=DISCOUNTED,
        amount_refunded_paise=DISCOUNTED,
    )

    assert result == {
        "applied": False, "revoked": False, "full_refund": False,
        "access_restored": True,
    }
    assert connection.refund_row["refund_status"] == "failed"
    assert connection.refund_row["access_revoked"] is False
    assert connection.ran("SET refunded_at = NULL")
    assert connection.ran("SET status = 'active'")
    restore_sql, restore_args = next(
        (sql, args)
        for sql, args in connection.executions
        if "SET status = 'active'" in sql
    )
    assert "refund.refund_status = 'processed'" in restore_sql
    assert restore_args == ("person-1", "payment-1", 30)


@pytest.mark.asyncio
async def test_last_failed_legacy_snapshot_restores_payment_wide_revocation(monkeypatch):
    """A different legacy row may have revoked access before failing first.

    When this non-revoking row is the last default-processed snapshot to fail,
    the absence of any processed full refund is what restores the subscription.
    """
    from brain_api.billing import refunds

    connection = _RefundConnection(
        initial_status="processed",
        lifecycle_observed=False,
        access_revoked=False,
        other_processed_refund=False,
        other_processed_full_refund=False,
    )
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-legacy-last",
        refund_status="failed", amount_paid_paise=DISCOUNTED,
        refund_amount_paise=DISCOUNTED,
        amount_refunded_paise=DISCOUNTED,
    )

    assert result["access_restored"] is True
    assert connection.ran("SET status = 'active'")


@pytest.mark.asyncio
async def test_other_processed_partial_refund_keeps_only_payout_exclusion(monkeypatch):
    from brain_api.billing import refunds
    connection = _RefundConnection(
        initial_status="processed", lifecycle_observed=False,
        access_revoked=True, other_processed_refund=True,
    )
    _refund(monkeypatch, connection)

    await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-legacy",
        refund_status="failed", amount_paid_paise=DISCOUNTED,
        refund_amount_paise=DISCOUNTED,
        amount_refunded_paise=DISCOUNTED,
    )

    assert not connection.ran("SET refunded_at = NULL")
    assert connection.ran("SET status = 'active'")


@pytest.mark.asyncio
async def test_other_processed_full_refund_preserves_both_effects(monkeypatch):
    from brain_api.billing import refunds
    connection = _RefundConnection(
        initial_status="processed", lifecycle_observed=False,
        access_revoked=True, other_processed_refund=True,
        other_processed_full_refund=True,
    )
    _refund(monkeypatch, connection)

    await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-legacy",
        refund_status="failed", amount_paid_paise=DISCOUNTED,
        refund_amount_paise=DISCOUNTED,
        amount_refunded_paise=DISCOUNTED,
    )

    assert not connection.ran("SET refunded_at = NULL")
    assert not connection.ran("SET status = 'active'")


@pytest.mark.asyncio
async def test_processed_event_uses_razorpays_cumulative_refunded_total(monkeypatch):
    """A prior partial-refund webhook may be delayed or missed. The current
    processed event must still converge from Razorpay's payment snapshot."""
    from brain_api.billing import refunds
    connection = _RefundConnection()
    _refund(monkeypatch, connection)

    result = await refunds.record_refund(
        person_id="person-1", plan="premium", order_id="order-1",
        payment_id="payment-1", refund_id="rfnd-final",
        refund_status="processed", amount_paid_paise=DISCOUNTED,
        refund_amount_paise=100, amount_refunded_paise=DISCOUNTED,
    )

    assert result == {"applied": True, "revoked": True, "full_refund": True}
    assert connection.refund_row["refund_amount_paise"] == 100
    assert connection.ran("UPDATE subscriptions")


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
        refund_status="processed",
        amount_paid_paise=DISCOUNTED, refund_amount_paise=DISCOUNTED,
        amount_refunded_paise=DISCOUNTED,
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
@pytest.mark.parametrize(
    "event,entity_status,expected_status",
    [
        ("refund.created", "pending", "pending"),
        ("refund.created", "processed", "pending"),
        ("refund.processed", "pending", "pending"),
        ("refund.failed", "failed", "failed"),
    ],
)
async def test_non_processed_refund_events_have_no_business_effect(
    monkeypatch, event, entity_status, expected_status,
):
    """Only the processed event carrying a processed entity is definitive."""
    payment = {
        "id": "payment-1", "amount": DISCOUNTED,
        "amount_refunded": DISCOUNTED, "order_id": "order-1",
    }
    captured = {}

    async def record_refund(**kwargs):
        captured.update(kwargs)
        return {"applied": False, "revoked": False, "full_refund": True}

    async def must_not_publish(_person_id):
        raise AssertionError("pending and failed refunds must not change entitlements")

    monkeypatch.setattr(
        razorpay_client, "fetch_payment", lambda _id: _async(payment),
    )
    monkeypatch.setattr(
        razorpay_client, "fetch_order", lambda _id: _async(_order(DISCOUNTED)),
    )
    monkeypatch.setattr("brain_api.billing.refunds.record_refund", record_refund)
    monkeypatch.setattr(brain_main, "_publish_plan_change", must_not_publish)

    result = await brain_main._apply_refund_webhook({
        "event": event,
        "payload": {"refund": {"entity": {
            "id": "rfnd-state", "payment_id": "payment-1",
            "status": entity_status,
        }}},
    })

    assert result["applied"] is False
    assert captured["refund_status"] == expected_status


@pytest.mark.asyncio
async def test_failed_legacy_refund_publishes_restored_access(monkeypatch):
    payment = {
        "id": "payment-1", "amount": DISCOUNTED,
        "amount_refunded": 0, "order_id": "order-1",
    }
    published = []

    async def record_refund(**_kwargs):
        return {
            "applied": False, "revoked": False, "full_refund": False,
            "access_restored": True,
        }

    async def publish(person_id):
        published.append(person_id)

    monkeypatch.setattr(
        razorpay_client, "fetch_payment", lambda _id: _async(payment),
    )
    monkeypatch.setattr(
        razorpay_client, "fetch_order", lambda _id: _async(_order(DISCOUNTED)),
    )
    monkeypatch.setattr("brain_api.billing.refunds.record_refund", record_refund)
    monkeypatch.setattr(brain_main, "_publish_plan_change", publish)

    result = await brain_main._apply_refund_webhook({
        "event": "refund.failed",
        "payload": {"refund": {"entity": {
            "id": "rfnd-legacy", "payment_id": "payment-1", "status": "failed",
        }}},
    })

    assert result["access_restored"] is True
    assert published == ["person-1"]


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
            "status": "processed",
        }}},
    })

    assert result["revoked"] is True
    # 100 is what this one refund was worth; DISCOUNTED is what the payment says
    # has now been refunded in total, and that is what must decide.
    assert captured["amount_refunded_paise"] == DISCOUNTED
    assert captured["refund_amount_paise"] == 100
    assert captured["person_id"] == "person-1"
    assert captured["refund_status"] == "processed"
