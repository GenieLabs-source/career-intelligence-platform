from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from ..entitlements.limits import limit_for
from ..privacy_erasure import person_write_allowed
from .db import connect
from .followup import normalize_whatsapp_number

TEMPLATE_NAMES = frozenset(
    {
        "roadmap_checkin",
        "milestone_due",
        "milestone_overdue",
        "inactivity_nudge",
        "session_followup",
        "monthly_review",
        "welcome_linked",
    }
)
_COMPLETE_STATES = frozenset({"complete", "completed", "done"})
_TEMPLATE_VARIABLES: dict[str, tuple[str, ...]] = {
    "roadmap_checkin": ("goal",),
    "milestone_due": ("days_remaining", "deadline", "milestone"),
    "milestone_overdue": ("days_overdue", "deadline", "milestone"),
    "inactivity_nudge": ("days_inactive",),
    "session_followup": (),
    "monthly_review": ("roadmap",),
    "welcome_linked": (),
}


@dataclass(frozen=True)
class TemplateSendResult:
    ok: bool
    provider: str
    detail: str | None = None
    retry_safe: bool = False
    failure_kind: str | None = None


class TemplateSender(Protocol):
    async def send_template(
        self,
        *,
        to: str,
        template_name: str,
        language: str,
        components: list[dict[str, Any]],
    ) -> TemplateSendResult: ...


class MetaTemplateSender:
    """Minimal Meta Cloud API adapter for approved WhatsApp templates."""

    provider = "meta_whatsapp"

    def __init__(self) -> None:
        self._phone_number_id = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")
        self._access_token = os.environ.get("WHATSAPP_ACCESS_TOKEN", "")
        self._api_version = os.environ.get("WHATSAPP_API_VERSION", "v21.0")

    async def send_template(
        self,
        *,
        to: str,
        template_name: str,
        language: str,
        components: list[dict[str, Any]],
    ) -> TemplateSendResult:
        if template_name not in TEMPLATE_NAMES:
            return TemplateSendResult(
                False,
                self.provider,
                "unknown template",
                failure_kind="configuration",
            )
        if not self._phone_number_id or not self._access_token:
            return TemplateSendResult(
                False,
                self.provider,
                "provider not configured",
                failure_kind="configuration",
            )

        template: dict[str, Any] = {
            "name": template_name,
            "language": {"code": language},
        }
        if components:
            template["components"] = components

        number = to.removeprefix("whatsapp:").lstrip("+")
        url = (
            f"https://graph.facebook.com/{self._api_version}/"
            f"{self._phone_number_id}/messages"
        )
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                response = await client.post(
                    url,
                    headers={"Authorization": f"Bearer {self._access_token}"},
                    json={
                        "messaging_product": "whatsapp",
                        "recipient_type": "individual",
                        "to": number,
                        "type": "template",
                        "template": template,
                    },
                )
            if 200 <= response.status_code < 300:
                return TemplateSendResult(True, self.provider)
            auth_failure = response.status_code in {401, 403}
            if response.status_code == 400:
                try:
                    error = response.json().get("error", {})
                except (AttributeError, TypeError, ValueError):
                    error = {}
                auth_failure = error.get("code") == 190
            # A 4xx response is a provider-declared rejection: Meta did not
            # accept the request, so a bounded retry is safe. A 5xx response or
            # transport exception is ambiguous and must never be blindly sent.
            return TemplateSendResult(
                False,
                self.provider,
                f"HTTP {response.status_code}",
                retry_safe=400 <= response.status_code < 500,
                failure_kind="authentication" if auth_failure else "provider",
            )
        except httpx.RequestError as exc:
            return TemplateSendResult(
                False,
                self.provider,
                type(exc).__name__,
                failure_kind="ambiguous",
            )


@dataclass(frozen=True)
class ReminderCandidate:
    person_id: str
    template_name: str
    entity_key: str
    occurrence_key: str
    variables: dict[str, str]
    language: str
    components: list[dict[str, Any]]
    scheduled_for: datetime
    dedupe_window: timedelta | None = None

    @property
    def delivery_key(self) -> str:
        material = (
            f"whatsapp-template-v1|{self.person_id}|{self.template_name}|"
            f"{self.entity_key}|{self.occurrence_key}"
        )
        return hashlib.sha256(material.encode()).hexdigest()


def _scheduler_timezone() -> ZoneInfo:
    name = os.environ.get("WHATSAPP_REMINDER_TIMEZONE", "Asia/Kolkata")
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _as_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return decoded if isinstance(decoded, dict) else {}
    return {}


def _as_utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _text(value: Any, *, fallback: str) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()[:500]
    return fallback[:500]


def _template_delivery_configuration(
    template_name: str,
    variables: dict[str, str],
) -> tuple[str, list[dict[str, Any]]] | None:
    """Resolve only operator-confirmed Meta language and parameter names."""
    try:
        configured = json.loads(os.environ.get("WHATSAPP_TEMPLATE_CONFIG_JSON", "{}"))
    except json.JSONDecodeError:
        return None
    if not isinstance(configured, dict):
        return None
    entry = configured.get(template_name)
    if not isinstance(entry, dict) or set(entry) != {
        "language",
        "parameter_format",
        "parameters",
    }:
        return None
    language = entry.get("language")
    parameter_format = entry.get("parameter_format")
    parameter_specs = entry.get("parameters")
    if (
        not isinstance(language, str)
        or not language.strip()
        or len(language.strip()) > 20
        or parameter_format not in {"named", "positional"}
        or not isinstance(parameter_specs, list)
    ):
        return None

    expected_sources = set(_TEMPLATE_VARIABLES.get(template_name, ()))
    parameters: list[dict[str, str]] = []
    seen_sources: set[str] = set()
    seen_names: set[str] = set()
    for spec in parameter_specs:
        if parameter_format == "named":
            if not isinstance(spec, dict) or set(spec) != {"source", "name"}:
                return None
            source = spec.get("source")
            name = spec.get("name")
        else:
            if isinstance(spec, str):
                source = spec
            elif isinstance(spec, dict) and set(spec) == {"source"}:
                source = spec.get("source")
            else:
                return None
            name = None
        if (
            not isinstance(source, str)
            or source not in expected_sources
            or source in seen_sources
            or source not in variables
        ):
            return None
        if parameter_format == "named" and (
            not isinstance(name, str)
            or not name.strip()
            or name != name.strip()
            or len(name) > 64
            or name in seen_names
        ):
            return None
        seen_sources.add(source)
        parameter = {"type": "text", "text": variables[source]}
        if isinstance(name, str):
            seen_names.add(name)
            parameter["parameter_name"] = name
        parameters.append(parameter)
    if seen_sources != expected_sources:
        return None
    components: list[dict[str, Any]] = (
        [{"type": "body", "parameters": parameters}] if parameters else []
    )
    return language.strip(), components


def _active(value: dict[str, Any]) -> bool:
    return str(value.get("status") or "").strip().casefold() not in _COMPLETE_STATES


def _whatsapp_entitled(row: dict[str, Any], now: datetime) -> bool:
    if row.get("subscription_status") != "active":
        return False
    expires_at = _as_utc(row.get("subscription_expires_at"))
    if expires_at is not None and expires_at <= now.astimezone(timezone.utc):
        return False
    plan = str(row.get("subscription_plan") or "free").removesuffix("_annual")
    return bool(limit_for(plan, "whatsapp"))


def _build_candidates(
    *,
    now: datetime,
    preferences: list[dict[str, Any]],
    semantic_facts: list[dict[str, Any]],
    latest_events: list[dict[str, Any]],
    active_plans: list[dict[str, Any]],
) -> list[ReminderCandidate]:
    """Translate durable source rows into deterministic reminder occurrences."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_utc = now.astimezone(timezone.utc)
    local_now = now_utc.astimezone(_scheduler_timezone())
    eligible = {
        str(row.get("person_id")): row
        for row in preferences
        if row.get("consent") is True
        and row.get("channel") == "whatsapp"
        and isinstance(row.get("whatsapp_number"), str)
        and row["whatsapp_number"].strip()
        and _whatsapp_entitled(row, now_utc)
    }
    candidates: list[ReminderCandidate] = []

    def add(
        person_id: str,
        template_name: str,
        entity_key: str,
        occurrence_key: str,
        variables: dict[str, Any] | None = None,
        *,
        dedupe_window: timedelta | None = None,
    ) -> None:
        if person_id not in eligible:
            return
        expected_variables = _TEMPLATE_VARIABLES.get(template_name)
        if expected_variables is None:
            return
        provided_variables = variables or {}
        grounded_variables: dict[str, str] = {}
        for key in expected_variables:
            value = _text(provided_variables.get(key), fallback="")
            if not value:
                return
            grounded_variables[key] = value
        delivery_configuration = _template_delivery_configuration(
            template_name,
            grounded_variables,
        )
        if delivery_configuration is None:
            return
        language, components = delivery_configuration
        candidates.append(
            ReminderCandidate(
                person_id=person_id,
                template_name=template_name,
                entity_key=entity_key,
                occurrence_key=occurrence_key,
                variables=grounded_variables,
                language=language,
                components=components,
                scheduled_for=now_utc,
                dedupe_window=dedupe_window,
            )
        )

    def add_milestone(
        person_id: str,
        entity_key: str,
        *,
        label: str,
        deadline: date,
    ) -> None:
        days_until = (deadline - local_now.date()).days
        variables = {"milestone": label, "deadline": deadline.isoformat()}
        if days_until in {7, 1}:
            add(
                person_id,
                "milestone_due",
                entity_key,
                f"{deadline.isoformat()}:{days_until}",
                {**variables, "days_remaining": str(days_until)},
            )
        elif days_until <= -3:
            add(
                person_id,
                "milestone_overdue",
                entity_key,
                local_now.date().isoformat(),
                {**variables, "days_overdue": str(abs(days_until))},
                dedupe_window=timedelta(hours=24),
            )

    semantic_goal_people: set[str] = set()
    semantic_milestone_people: set[str] = set()
    for row in semantic_facts:
        person_id = str(row.get("person_id") or "")
        fact_type = row.get("fact_type")
        value = _as_mapping(row.get("fact_value"))
        fact_id = str(row.get("id") or row.get("fact_key") or "")
        if not fact_id or not _active(value):
            continue
        if fact_type == "goal":
            created = _as_utc(row.get("created_at"))
            if created is None:
                continue
            semantic_goal_people.add(person_id)
            local_created = created.astimezone(local_now.tzinfo)
            if (
                local_created.date() < local_now.date()
                and local_created.weekday() == local_now.weekday()
            ):
                iso_year, iso_week, _weekday = local_now.isocalendar()
                add(
                    person_id,
                    "roadmap_checkin",
                    fact_id,
                    f"{iso_year}-W{iso_week:02d}",
                    {
                        "goal": _text(
                            value.get("title"),
                            fallback=str(row.get("fact_key") or "goal"),
                        )
                    },
                )
        elif fact_type == "milestone":
            deadline = _as_date(value.get("deadline") or value.get("due_date"))
            if deadline is None:
                continue
            semantic_milestone_people.add(person_id)
            label = _text(
                value.get("title") or value.get("name"),
                fallback=str(row.get("fact_key") or "milestone"),
            )
            add_milestone(person_id, fact_id, label=label, deadline=deadline)

    # Product roadmaps currently persist in coaching_plans rather than being
    # projected into semantic_memory. Use that same durable JSON as a fallback,
    # while preferring requirement-native semantic facts when they exist.
    for row in active_plans:
        person_id = str(row.get("person_id") or "")
        plan_id = str(row.get("id") or "")
        plan = _as_mapping(row.get("plan"))
        title = _text(row.get("title") or plan.get("title"), fallback="")
        created = _as_utc(row.get("created_at"))
        if (
            person_id not in semantic_goal_people
            and person_id
            and plan_id
            and title
            and created is not None
        ):
            local_created = created.astimezone(local_now.tzinfo)
            if (
                local_created.date() < local_now.date()
                and local_created.weekday() == local_now.weekday()
            ):
                iso_year, iso_week, _weekday = local_now.isocalendar()
                add(
                    person_id,
                    "roadmap_checkin",
                    f"plan:{plan_id}",
                    f"{iso_year}-W{iso_week:02d}",
                    {"goal": title},
                )
        if person_id in semantic_milestone_people or not person_id or not plan_id:
            continue
        actions = plan.get("action_points")
        if not isinstance(actions, list):
            continue
        for index, action in enumerate(actions):
            if not isinstance(action, dict) or not _active(action):
                continue
            deadline = _as_date(action.get("deadline") or action.get("due_date"))
            label = _text(action.get("title"), fallback="")
            if deadline is None or not label:
                continue
            add_milestone(
                person_id,
                f"plan:{plan_id}:action:{index}",
                label=label,
                deadline=deadline,
            )

    latest_invoke_by_person: dict[str, dict[str, Any]] = {}
    other_events: list[dict[str, Any]] = []
    for row in latest_events:
        if row.get("turn_type") not in {"brain_invoke", "invoke_start"}:
            other_events.append(row)
            continue
        person_id = str(row.get("person_id") or "")
        occurred = _as_utc(row.get("occurred_at"))
        previous = latest_invoke_by_person.get(person_id)
        previous_occurred = _as_utc(previous.get("occurred_at")) if previous else None
        if occurred is not None and (
            previous_occurred is None or occurred > previous_occurred
        ):
            latest_invoke_by_person[person_id] = row

    for row in [*latest_invoke_by_person.values(), *other_events]:
        person_id = str(row.get("person_id") or "")
        occurred = _as_utc(row.get("occurred_at"))
        event_id = str(row.get("id") or row.get("session_id") or "")
        if occurred is None or not event_id:
            continue
        elapsed = now_utc - occurred
        if row.get("turn_type") in {
            "brain_invoke",
            "invoke_start",
        } and elapsed > timedelta(days=7):
            add(
                person_id,
                "inactivity_nudge",
                event_id,
                local_now.date().isoformat(),
                {"days_inactive": str(elapsed.days)},
                dedupe_window=timedelta(hours=24),
            )
        elif row.get("turn_type") == "invoke_complete" and timedelta(
            hours=48
        ) <= elapsed < timedelta(hours=72):
            add(
                person_id,
                "session_followup",
                event_id,
                "48-hours",
            )

    if local_now.day == 1 and local_now.hour >= 9:
        latest_plan_by_person: dict[str, dict[str, Any]] = {}
        for row in active_plans:
            person_id = str(row.get("person_id") or "")
            if person_id and person_id not in latest_plan_by_person:
                latest_plan_by_person[person_id] = row
        for person_id, row in latest_plan_by_person.items():
            add(
                person_id,
                "monthly_review",
                str(row.get("id") or person_id),
                f"{local_now.year}-{local_now.month:02d}",
                {"roadmap": _text(row.get("title"), fallback="")},
            )

    candidates.sort(
        key=lambda item: (
            item.scheduled_for,
            item.person_id,
            item.template_name,
            item.entity_key,
        )
    )
    return candidates


async def _load_candidates(connection, now: datetime) -> list[ReminderCandidate]:
    preferences = await connection.fetch(
        """
        SELECT p.person_id, p.consent, p.channel, p.whatsapp_number,
               p.created_at, p.updated_at,
               s.plan AS subscription_plan,
               s.status AS subscription_status,
               s.expires_at AS subscription_expires_at
        FROM followup_preferences p
        JOIN subscriptions s ON s.person_id = p.person_id
        WHERE p.consent = TRUE
          AND p.channel = 'whatsapp'
          AND p.whatsapp_number IS NOT NULL
        """
    )
    semantic_facts = await connection.fetch(
        """
        SELECT memory.id, memory.person_id, memory.fact_type, memory.fact_key,
               memory.fact_value, memory.created_at, memory.updated_at
        FROM semantic_memory AS memory
        JOIN followup_preferences AS preference
          ON preference.person_id = memory.person_id
        JOIN subscriptions AS subscription
          ON subscription.person_id = memory.person_id
        WHERE memory.fact_type IN ('goal', 'milestone')
          AND preference.consent = TRUE
          AND preference.channel = 'whatsapp'
          AND preference.whatsapp_number IS NOT NULL
          AND subscription.status = 'active'
          AND (
              subscription.expires_at IS NULL
              OR subscription.expires_at > $1
          )
          AND subscription.plan IN (
              'premium', 'premium_annual', 'pro', 'pro_annual'
          )
        ORDER BY memory.person_id, memory.updated_at DESC
        """,
        now,
    )
    latest_events = await connection.fetch(
        """
        SELECT DISTINCT ON (person_id, turn_type)
               id, person_id, session_id, turn_type, occurred_at
        FROM episodic_memory
        WHERE turn_type IN ('brain_invoke', 'invoke_start', 'invoke_complete')
        ORDER BY person_id, turn_type, occurred_at DESC
        """
    )
    active_plans = await connection.fetch(
        """
        SELECT id, person_id, title, plan, created_at, updated_at
        FROM coaching_plans
        WHERE status = 'active'
        ORDER BY person_id, updated_at DESC
        """
    )
    return _build_candidates(
        now=now,
        preferences=[dict(row) for row in preferences],
        semantic_facts=[dict(row) for row in semantic_facts],
        latest_events=[dict(row) for row in latest_events],
        active_plans=[dict(row) for row in active_plans],
    )


async def _enqueue_candidate(connection, candidate: ReminderCandidate) -> bool:
    lock_scope = (
        f"whatsapp-reminder:{candidate.person_id}:{candidate.template_name}:"
        f"{candidate.entity_key}"
    )
    async with connection.transaction():
        if not await person_write_allowed(connection, candidate.person_id):
            return False
        preference = await connection.fetchrow(
            """
            SELECT p.whatsapp_number, s.plan AS subscription_plan,
                   s.status AS subscription_status,
                   s.expires_at AS subscription_expires_at
            FROM followup_preferences p
            JOIN subscriptions s ON s.person_id=p.person_id
            WHERE p.person_id=$1 AND p.consent=TRUE AND p.channel='whatsapp'
              AND p.whatsapp_number IS NOT NULL
            FOR UPDATE
            """,
            candidate.person_id,
        )
        if not preference or not _whatsapp_entitled(
            dict(preference), candidate.scheduled_for
        ):
            return False
        await connection.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))",
            lock_scope,
        )
        if candidate.dedupe_window is not None:
            recent = await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1 FROM whatsapp_template_outbox
                    WHERE person_id=$1 AND template_name=$2 AND entity_key=$3
                      AND status <> 'cancelled'
                      AND created_at > $4
                )
                """,
                candidate.person_id,
                candidate.template_name,
                candidate.entity_key,
                candidate.scheduled_for - candidate.dedupe_window,
            )
            if recent:
                return False
        row = await connection.fetchrow(
            """
            INSERT INTO whatsapp_template_outbox (
                person_id, template_name, language, entity_key, variables,
                components, delivery_key, scheduled_for
            ) VALUES ($1,$2,$3,$4,$5::jsonb,$6::jsonb,$7,$8)
            ON CONFLICT (delivery_key) DO NOTHING
            RETURNING id
            """,
            candidate.person_id,
            candidate.template_name,
            candidate.language,
            candidate.entity_key,
            json.dumps(candidate.variables, sort_keys=True),
            json.dumps(candidate.components, sort_keys=True),
            candidate.delivery_key,
            candidate.scheduled_for,
        )
        return row is not None


async def _claim_one(connection, now: datetime) -> dict[str, Any] | None:
    async with connection.transaction():
        row = await connection.fetchrow(
            """
            SELECT id, person_id, template_name, language, entity_key,
                   variables, components, delivery_key, attempt_count
            FROM whatsapp_template_outbox
            WHERE status='pending' AND scheduled_for <= $1
              AND next_attempt_at <= $1
            ORDER BY scheduled_for, created_at
            FOR UPDATE SKIP LOCKED
            LIMIT 1
            """,
            now,
        )
        if not row:
            return None
        if not await person_write_allowed(connection, str(row["person_id"])):
            await connection.execute(
                """
                UPDATE whatsapp_template_outbox
                SET status='cancelled', error='account erased', updated_at=now()
                WHERE id=$1 AND status='pending'
                """,
                row["id"],
            )
            return None
        status = await connection.execute(
            """
            UPDATE whatsapp_template_outbox
            SET status='dispatching', claimed_at=now(),
                attempt_count=attempt_count+1, updated_at=now()
            WHERE id=$1 AND status='pending'
            """,
            row["id"],
        )
        return dict(row) if status == "UPDATE 1" else None


async def _dispatch_claim(
    connection,
    claim: dict[str, Any],
    sender: TemplateSender,
) -> bool:
    person_id = str(claim["person_id"])
    async with connection.transaction():
        if not await person_write_allowed(connection, person_id):
            await connection.execute(
                """
                UPDATE whatsapp_template_outbox
                SET status='cancelled', error='account erased', updated_at=now()
                WHERE id=$1 AND status='dispatching'
                """,
                claim["id"],
            )
            return False
        preference = await connection.fetchrow(
            """
            SELECT p.whatsapp_number, s.plan AS subscription_plan,
                   s.status AS subscription_status,
                   s.expires_at AS subscription_expires_at
            FROM followup_preferences p
            JOIN subscriptions s ON s.person_id=p.person_id
            WHERE p.person_id=$1 AND p.consent=TRUE AND p.channel='whatsapp'
              AND p.whatsapp_number IS NOT NULL
            FOR UPDATE
            """,
            person_id,
        )
        if not preference or not _whatsapp_entitled(
            dict(preference), datetime.now(timezone.utc)
        ):
            await connection.execute(
                """
                UPDATE whatsapp_template_outbox
                SET status='cancelled', error='consent or entitlement inactive',
                    updated_at=now()
                WHERE id=$1 AND status='dispatching'
                """,
                claim["id"],
            )
            return False
        try:
            destination = normalize_whatsapp_number(preference["whatsapp_number"])
        except ValueError:
            await connection.execute(
                """
                UPDATE whatsapp_template_outbox
                SET status='cancelled', error='invalid destination', updated_at=now()
                WHERE id=$1 AND status='dispatching'
                """,
                claim["id"],
            )
            return False
        status = await connection.fetchval(
            "SELECT status FROM whatsapp_template_outbox WHERE id=$1 FOR UPDATE",
            claim["id"],
        )
        if status != "dispatching":
            return False
        variables = claim["variables"]
        if isinstance(variables, str):
            variables = _as_mapping(variables)
        if not isinstance(variables, dict):
            variables = {}
        delivery_configuration = _template_delivery_configuration(
            str(claim["template_name"]),
            {str(key): str(value) for key, value in variables.items()},
        )
        if delivery_configuration is None:
            result = TemplateSendResult(
                False,
                "meta_whatsapp",
                "template configuration unavailable",
                failure_kind="configuration",
            )
        else:
            language, components = delivery_configuration
            result = await sender.send_template(
                to=destination,
                template_name=str(claim["template_name"]),
                language=language,
                components=components,
            )
        attempt_count = int(claim.get("attempt_count") or 0) + 1
        if result.ok:
            await connection.execute(
                """
                UPDATE whatsapp_template_outbox
                SET status='sent', sent_at=now(), provider=$2, error=NULL,
                    updated_at=now()
                WHERE id=$1 AND status='dispatching'
                """,
                claim["id"],
                result.provider,
            )
        elif result.failure_kind in {"configuration", "authentication"}:
            # Missing template metadata and expired credentials are operational
            # configuration, not delivery attempts. Keep the occurrence pending
            # and undo the claim's attempt increment so it is not consumed.
            await connection.execute(
                """
                UPDATE whatsapp_template_outbox
                SET status='pending', claimed_at=NULL,
                    attempt_count=GREATEST(0, attempt_count-1),
                    next_attempt_at=now() + interval '1 hour',
                    provider=$2, error=$3, updated_at=now()
                WHERE id=$1 AND status='dispatching'
                """,
                claim["id"],
                result.provider,
                result.detail,
            )
        elif result.retry_safe and attempt_count < 3:
            await connection.execute(
                """
                UPDATE whatsapp_template_outbox
                SET status='pending', claimed_at=NULL,
                    next_attempt_at=now() + interval '15 minutes',
                    provider=$2, error=$3, updated_at=now()
                WHERE id=$1 AND status='dispatching'
                """,
                claim["id"],
                result.provider,
                result.detail,
            )
        elif result.retry_safe:
            await connection.execute(
                """
                UPDATE whatsapp_template_outbox
                SET status='failed', provider=$2, error=$3, updated_at=now()
                WHERE id=$1 AND status='dispatching'
                """,
                claim["id"],
                result.provider,
                result.detail,
            )
        else:
            # Ambiguous provider/transport failures remain dispatching. This is
            # intentionally not eligible for automatic retry: the provider may
            # have accepted the message before the response was lost.
            await connection.execute(
                """
                UPDATE whatsapp_template_outbox
                SET provider=$2, error=$3, updated_at=now()
                WHERE id=$1 AND status='dispatching'
                """,
                claim["id"],
                result.provider,
                result.detail,
            )
        if result.ok:
            await connection.execute(
                """
                INSERT INTO episodic_memory (
                    person_id, surface, turn_type, content, source, occurred_at
                ) VALUES ($1, 'whatsapp', 'whatsapp_reminder_sent', $2::jsonb,
                          'whatsapp_reminder_scheduler', now())
                """,
                person_id,
                json.dumps(
                    {
                        "template_name": claim["template_name"],
                        "entity_key": claim["entity_key"],
                        "delivery_key": claim["delivery_key"],
                        "provider": result.provider,
                    },
                    sort_keys=True,
                ),
            )
        return result.ok


async def run_whatsapp_reminders(
    *,
    sender: TemplateSender | None = None,
    now: datetime | None = None,
    batch_size: int = 100,
) -> dict[str, int | str]:
    """Discover, durably claim, and dispatch due WhatsApp template reminders."""
    observed_at = now or datetime.now(timezone.utc)
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=timezone.utc)
    sender = sender or MetaTemplateSender()
    try:
        connection = await connect()
    except Exception:  # noqa: BLE001 - asyncpg exposes several connection failures
        return {
            "candidates": 0,
            "enqueued": 0,
            "sent": 0,
            "failed": 0,
            "reason": "store unavailable",
        }

    enqueued = sent = failed = 0
    try:
        candidates = await _load_candidates(connection, observed_at)
        for candidate in candidates:
            if await _enqueue_candidate(connection, candidate):
                enqueued += 1

        for _index in range(max(0, min(batch_size, 500))):
            claim = await _claim_one(connection, observed_at)
            if claim is None:
                break
            if await _dispatch_claim(connection, claim, sender):
                sent += 1
            else:
                failed += 1
        return {
            "candidates": len(candidates),
            "enqueued": enqueued,
            "sent": sent,
            "failed": failed,
        }
    finally:
        await connection.close()
