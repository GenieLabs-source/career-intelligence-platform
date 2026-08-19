from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..coaching.db import connect

# Plan catalogue. Amounts in paise (₹1 = 100 paise). Annual options are handled via
# separate order amounts (annual ≈ 33% off — Premium ₹3,999/yr, Pro ₹7,999/yr).
PLANS = {
    "starter":        {"name": "Starter",        "amount_paise":  29900, "currency": "INR", "period_days": 30,
                       "period": "monthly", "tagline": "Get serious about your career"},
    "starter_annual": {"name": "Starter Annual", "amount_paise": 287000, "currency": "INR", "period_days": 365,
                       "period": "annual", "base_plan": "starter", "tagline": "Get serious about your career"},
    "premium":        {"name": "Premium",        "amount_paise":  99900, "currency": "INR", "period_days": 30,
                       "period": "monthly", "tagline": "For active job seekers"},
    "premium_annual": {"name": "Premium Annual", "amount_paise": 959000, "currency": "INR", "period_days": 365,
                       "period": "annual", "base_plan": "premium", "tagline": "For active job seekers"},
    "pro":            {"name": "Pro",            "amount_paise": 199900, "currency": "INR", "period_days": 30,
                       "period": "monthly", "tagline": "Full career intelligence"},
    "pro_annual":     {"name": "Pro Annual",     "amount_paise":1919000, "currency": "INR", "period_days": 365,
                       "period": "annual", "base_plan": "pro", "tagline": "Full career intelligence"},
}


async def activate_plan(*, person_id: str, plan: str, order_id: str, payment_id: str,
                        amount_paise: int, currency: str) -> None:
    """Mark a plan active for the person after a verified payment."""
    period = PLANS.get(plan, {}).get("period_days", 30)
    expires = datetime.now(timezone.utc) + timedelta(days=period)
    conn = await connect()
    try:
        await conn.execute(
            """
            INSERT INTO subscriptions
              (person_id, plan, status, razorpay_order_id, razorpay_payment_id,
               amount_paise, currency, started_at, expires_at, updated_at)
            VALUES ($1,$2,'active',$3,$4,$5,$6, now(), $7, now())
            ON CONFLICT (person_id) DO UPDATE SET
              plan=$2, status='active', razorpay_order_id=$3, razorpay_payment_id=$4,
              amount_paise=$5, currency=$6, started_at=now(), expires_at=$7, updated_at=now()
            """,
            person_id, plan, order_id, payment_id, amount_paise, currency, expires,
        )
    finally:
        await conn.close()


async def get_status(person_id: str) -> dict:
    """Current plan for feature-gating. Falls back to 'free'."""
    try:
        conn = await connect()
    except Exception:
        return {"plan": "free", "status": "unknown"}
    try:
        row = await conn.fetchrow(
            "SELECT plan, status, expires_at FROM subscriptions WHERE person_id=$1", person_id
        )
        if not row:
            return {"plan": "free", "status": "none"}
        active = row["status"] == "active" and (
            row["expires_at"] is None or row["expires_at"] > datetime.now(timezone.utc)
        )
        raw_plan = row["plan"] if active else "free"
        plan_info = PLANS.get(raw_plan, {})
        effective = plan_info.get("base_plan", raw_plan)
        return {
            "plan": effective,
            "plan_key": raw_plan,
            "status": "active" if active else "expired",
            "period": plan_info.get("period", "monthly"),
            "expires_at": row["expires_at"].isoformat() if row["expires_at"] else None,
        }
    finally:
        await conn.close()
