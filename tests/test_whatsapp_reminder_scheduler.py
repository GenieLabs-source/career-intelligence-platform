from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from brain_api.coaching import followup, scheduler
from brain_api.coaching import whatsapp_reminders as reminders

PERSON_ID = "reminder-person"
PHONE = "+919876543210"


@pytest.fixture(autouse=True)
def _approved_template_configuration(monkeypatch):
    monkeypatch.setenv(
        "WHATSAPP_TEMPLATE_CONFIG_JSON",
        json.dumps(
            {
                template_name: {
                    "language": "en",
                    "parameter_format": "named",
                    "parameters": [
                        {"source": source, "name": source} for source in source_names
                    ],
                }
                for template_name, source_names in reminders._TEMPLATE_VARIABLES.items()
            }
        ),
    )


def _configured_components(template_name, variables):
    configured = reminders._template_delivery_configuration(template_name, variables)
    assert configured is not None
    return configured[1]


def _preference(**overrides):
    value = {
        "person_id": PERSON_ID,
        "consent": True,
        "channel": "whatsapp",
        "whatsapp_number": PHONE,
        "created_at": datetime(2026, 9, 1, 3, 0, tzinfo=timezone.utc),
        "updated_at": datetime(2026, 9, 1, 3, 0, tzinfo=timezone.utc),
        "subscription_plan": "premium",
        "subscription_status": "active",
        "subscription_expires_at": None,
    }
    value.update(overrides)
    return value


def _fact(fact_id, fact_type, fact_key, fact_value, created_at):
    return {
        "id": fact_id,
        "person_id": PERSON_ID,
        "fact_type": fact_type,
        "fact_key": fact_key,
        "fact_value": fact_value,
        "created_at": created_at,
        "updated_at": created_at,
    }


def test_due_candidate_engine_covers_all_template_conditions(monkeypatch):
    monkeypatch.setenv("WHATSAPP_REMINDER_TIMEZONE", "Asia/Kolkata")
    now = datetime(2026, 9, 1, 3, 30, tzinfo=timezone.utc)  # 09:00 IST
    facts = [
        _fact(
            "goal-1",
            "goal",
            "target-role",
            {"title": "Move into platform leadership", "status": "active"},
            datetime(2026, 8, 25, 4, 0, tzinfo=timezone.utc),
        ),
        _fact(
            "milestone-7",
            "milestone",
            "portfolio",
            {"title": "Publish portfolio", "deadline": "2026-09-08"},
            now - timedelta(days=10),
        ),
        _fact(
            "milestone-1",
            "milestone",
            "application",
            {"name": "Submit application", "due_date": "2026-09-02"},
            now - timedelta(days=10),
        ),
        _fact(
            "milestone-late",
            "milestone",
            "mock-interview",
            {"title": "Complete mock interview", "deadline": "2026-08-29"},
            now - timedelta(days=10),
        ),
    ]
    events = [
        {
            "id": "invoke-old",
            "person_id": PERSON_ID,
            "session_id": "session-old",
            "turn_type": "brain_invoke",
            "occurred_at": now - timedelta(days=8),
        },
        {
            "id": "invoke-start-newer",
            "person_id": PERSON_ID,
            "session_id": "session-old",
            "turn_type": "invoke_start",
            "occurred_at": now - timedelta(days=8) + timedelta(hours=1),
        },
        {
            "id": "complete-48h",
            "person_id": PERSON_ID,
            "session_id": "session-recent",
            "turn_type": "invoke_complete",
            "occurred_at": now - timedelta(hours=48),
        },
    ]
    plans = [
        {
            "id": "plan-1",
            "person_id": PERSON_ID,
            "title": "Platform leadership roadmap",
        }
    ]

    candidates = reminders._build_candidates(
        now=now,
        preferences=[_preference(updated_at=now - timedelta(minutes=30))],
        semantic_facts=facts,
        latest_events=events,
        active_plans=plans,
    )

    assert {candidate.template_name for candidate in candidates} == (
        reminders.TEMPLATE_NAMES - {"welcome_linked"}
    )
    assert sum(c.template_name == "milestone_due" for c in candidates) == 2
    overdue = next(c for c in candidates if c.template_name == "milestone_overdue")
    assert overdue.dedupe_window == timedelta(hours=24)
    assert overdue.variables == {
        "milestone": "Complete mock interview",
        "deadline": "2026-08-29",
        "days_overdue": "3",
    }
    assert overdue.components == [
        {
            "type": "body",
            "parameters": [
                {"type": "text", "parameter_name": "days_overdue", "text": "3"},
                {"type": "text", "parameter_name": "deadline", "text": "2026-08-29"},
                {
                    "type": "text",
                    "parameter_name": "milestone",
                    "text": "Complete mock interview",
                },
            ],
        }
    ]
    assert {
        candidate.template_name: tuple(sorted(candidate.variables))
        for candidate in candidates
    } == {
        name: tuple(sorted(variable_names))
        for name, variable_names in reminders._TEMPLATE_VARIABLES.items()
        if name != "welcome_linked"
    }
    assert len({candidate.delivery_key for candidate in candidates}) == len(candidates)


def test_candidate_engine_fails_closed_for_missing_or_completed_data(monkeypatch):
    monkeypatch.setenv("WHATSAPP_REMINDER_TIMEZONE", "UTC")
    now = datetime(2026, 9, 2, 9, tzinfo=timezone.utc)
    facts = [
        _fact(
            "done",
            "milestone",
            "done",
            {"title": "Already done", "deadline": "2026-09-03", "status": "complete"},
            now - timedelta(days=8),
        ),
        _fact(
            "no-date",
            "milestone",
            "unknown",
            {"title": "No grounded deadline"},
            now - timedelta(days=8),
        ),
    ]

    candidates = reminders._build_candidates(
        now=now,
        preferences=[_preference(consent=False)],
        semantic_facts=facts,
        latest_events=[],
        active_plans=[],
    )

    assert candidates == []


def test_active_plan_json_is_a_grounded_fallback_for_product_roadmaps(monkeypatch):
    monkeypatch.setenv("WHATSAPP_REMINDER_TIMEZONE", "UTC")
    now = datetime(2026, 9, 1, 9, tzinfo=timezone.utc)
    plan = {
        "id": "plan-only",
        "person_id": PERSON_ID,
        "title": "Move into platform leadership",
        "plan": {
            "action_points": [
                {
                    "title": "Publish portfolio",
                    "due_date": "2026-09-08",
                    "status": "pending",
                },
                {
                    "title": "Completed action",
                    "due_date": "2026-09-02",
                    "status": "completed",
                },
            ]
        },
        "created_at": datetime(2026, 8, 25, 9, tzinfo=timezone.utc),
    }

    candidates = reminders._build_candidates(
        now=now,
        preferences=[_preference(updated_at=now - timedelta(minutes=30))],
        semantic_facts=[],
        latest_events=[],
        active_plans=[plan],
    )

    assert {candidate.template_name for candidate in candidates} == {
        "roadmap_checkin",
        "milestone_due",
        "monthly_review",
    }
    assert (
        next(
            candidate
            for candidate in candidates
            if candidate.template_name == "milestone_due"
        ).entity_key
        == "plan:plan-only:action:0"
    )


def test_whatsapp_entitlement_is_required_at_candidate_time(monkeypatch):
    monkeypatch.setenv("WHATSAPP_REMINDER_TIMEZONE", "UTC")
    now = datetime(2026, 9, 1, 9, tzinfo=timezone.utc)

    free_candidates = reminders._build_candidates(
        now=now,
        preferences=[
            _preference(
                subscription_plan="free", updated_at=now - timedelta(minutes=30)
            )
        ],
        semantic_facts=[],
        latest_events=[],
        active_plans=[],
    )
    annual_candidates = reminders._build_candidates(
        now=now,
        preferences=[
            _preference(
                subscription_plan="premium_annual",
                updated_at=now - timedelta(minutes=30),
            )
        ],
        semantic_facts=[],
        latest_events=[],
        active_plans=[],
    )

    assert free_candidates == []
    assert annual_candidates == []


def test_whatsapp_entitlement_accepts_exact_annual_plan():
    now = datetime(2026, 9, 1, 9, tzinfo=timezone.utc)

    assert reminders._whatsapp_entitled(
        _preference(subscription_plan="premium_annual"), now
    ) is True


def test_missing_approved_template_metadata_fails_before_enqueue(monkeypatch):
    monkeypatch.setenv("WHATSAPP_TEMPLATE_CONFIG_JSON", "{}")
    now = datetime(2026, 9, 1, 9, tzinfo=timezone.utc)

    candidates = reminders._build_candidates(
        now=now,
        preferences=[_preference(updated_at=now - timedelta(minutes=30))],
        semantic_facts=[],
        latest_events=[],
        active_plans=[],
    )

    assert candidates == []


def test_template_parameters_use_only_explicit_approved_name_mapping(monkeypatch):
    monkeypatch.setenv(
        "WHATSAPP_TEMPLATE_CONFIG_JSON",
        json.dumps(
            {
                "roadmap_checkin": {
                    "language": "en_US",
                    "parameter_format": "named",
                    "parameters": [{"source": "goal", "name": "approved_goal_name"}],
                }
            }
        ),
    )

    configured = reminders._template_delivery_configuration(
        "roadmap_checkin", {"goal": "Staff Engineer"}
    )

    assert configured == (
        "en_US",
        [
            {
                "type": "body",
                "parameters": [
                    {
                        "type": "text",
                        "parameter_name": "approved_goal_name",
                        "text": "Staff Engineer",
                    }
                ],
            }
        ],
    )


def test_template_parameters_support_explicit_positional_order(monkeypatch):
    monkeypatch.setenv(
        "WHATSAPP_TEMPLATE_CONFIG_JSON",
        json.dumps(
            {
                "milestone_due": {
                    "language": "en",
                    "parameter_format": "positional",
                    "parameters": ["milestone", "deadline", "days_remaining"],
                }
            }
        ),
    )

    configured = reminders._template_delivery_configuration(
        "milestone_due",
        {
            "days_remaining": "7",
            "deadline": "2026-09-08",
            "milestone": "Publish portfolio",
        },
    )

    assert configured == (
        "en",
        [
            {
                "type": "body",
                "parameters": [
                    {"type": "text", "text": "Publish portfolio"},
                    {"type": "text", "text": "2026-09-08"},
                    {"type": "text", "text": "7"},
                ],
            }
        ],
    )


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class _PreferenceTransitionConnection:
    def __init__(self, previous):
        self.previous = previous
        self.executions = []

    def transaction(self):
        return _Transaction()

    async def fetchrow(self, query, *_args):
        assert "FROM followup_preferences" in query
        assert "FOR UPDATE" in query
        return self.previous

    async def execute(self, query, *args):
        self.executions.append((query, args))
        return "INSERT 0 1"

    async def close(self):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("previous", "welcome_expected"),
    [
        (None, True),
        (
            {
                "consent": True,
                "channel": "whatsapp",
                "whatsapp_number": PHONE,
            },
            False,
        ),
        (
            {"consent": False, "channel": "webapp", "whatsapp_number": None},
            True,
        ),
        (
            {
                "consent": True,
                "channel": "whatsapp",
                "whatsapp_number": "+919999999999",
            },
            True,
        ),
    ],
)
async def test_welcome_is_atomic_only_on_real_phone_link_transition(
    monkeypatch, previous, welcome_expected
):
    connection = _PreferenceTransitionConnection(previous)

    async def connect():
        return connection

    monkeypatch.setattr(followup, "connect", connect)
    monkeypatch.setattr(followup, "person_write_allowed", lambda *_args: _true())

    result = await followup.set_preference(
        person_id=PERSON_ID,
        consent=True,
        channel="whatsapp",
        frequency="weekly",
        whatsapp_number=PHONE,
    )

    assert result["stored"] is True
    welcome_inserts = [
        (query, args)
        for query, args in connection.executions
        if "INSERT INTO whatsapp_template_outbox" in query
    ]
    assert bool(welcome_inserts) is welcome_expected
    if welcome_expected:
        query, args = welcome_inserts[0]
        assert "ON CONFLICT (delivery_key) DO NOTHING" in query
        assert args[1] == followup.whatsapp_welcome_entity_key(PHONE)
        assert args[2] == followup.whatsapp_welcome_delivery_key(PERSON_ID, PHONE)


class _EnqueueConnection:
    def __init__(self, *, recent=False):
        self.recent = recent
        self.queries = []
        self.inserted = False

    def transaction(self):
        return _Transaction()

    async def fetchrow(self, query, *args):
        self.queries.append((query, args))
        if "FROM followup_preferences" in query:
            return _preference()
        if "INSERT INTO whatsapp_template_outbox" in query:
            self.inserted = True
            return {"id": "outbox-1"}
        raise AssertionError(query)

    async def fetchval(self, query, *args):
        self.queries.append((query, args))
        assert "created_at > $4" in query
        return self.recent

    async def execute(self, query, *args):
        self.queries.append((query, args))
        assert "pg_advisory_xact_lock" in query
        return "SELECT 1"


@pytest.mark.asyncio
async def test_enqueue_uses_transaction_lock_recent_window_and_unique_key(monkeypatch):
    monkeypatch.setattr(reminders, "person_write_allowed", lambda *_args: _true())
    candidate = reminders.ReminderCandidate(
        person_id=PERSON_ID,
        template_name="milestone_overdue",
        entity_key="milestone-1",
        occurrence_key="2026-09-01",
        variables={"milestone": "Publish portfolio"},
        language="en",
        components=[],
        scheduled_for=datetime(2026, 9, 1, 9, tzinfo=timezone.utc),
        dedupe_window=timedelta(hours=24),
    )
    first = _EnqueueConnection()

    assert await reminders._enqueue_candidate(first, candidate) is True
    assert first.inserted is True
    insert_query, insert_args = next(
        item
        for item in first.queries
        if "INSERT INTO whatsapp_template_outbox" in item[0]
    )
    assert "ON CONFLICT (delivery_key) DO NOTHING" in insert_query
    assert insert_args[-2] == candidate.delivery_key

    duplicate = _EnqueueConnection(recent=True)
    assert await reminders._enqueue_candidate(duplicate, candidate) is False
    assert duplicate.inserted is False


async def _true():
    return True


class _DispatchConnection:
    def __init__(self, *, preference=None):
        self.executions = []
        self.preference = preference or _preference()

    def transaction(self):
        return _Transaction()

    async def fetchrow(self, query, *args):
        assert "FROM followup_preferences" in query
        return self.preference

    async def fetchval(self, query, *args):
        assert "SELECT status FROM whatsapp_template_outbox" in query
        return "dispatching"

    async def execute(self, query, *args):
        self.executions.append((query, args))
        return (
            "UPDATE 1" if "UPDATE whatsapp_template_outbox" in query else "INSERT 0 1"
        )


class _FakeSender:
    def __init__(self):
        self.calls = []

    async def send_template(self, **kwargs):
        self.calls.append(kwargs)
        return reminders.TemplateSendResult(True, "fake-meta")


@pytest.mark.asyncio
async def test_claim_is_durably_marked_dispatching_before_it_is_returned(monkeypatch):
    monkeypatch.setattr(reminders, "person_write_allowed", lambda *_args: _true())

    class ClaimConnection:
        def __init__(self):
            self.executions = []

        def transaction(self):
            return _Transaction()

        async def fetchrow(self, query, *_args):
            assert "FOR UPDATE SKIP LOCKED" in query
            return {
                "id": "outbox-claim",
                "person_id": PERSON_ID,
                "template_name": "welcome_linked",
                "language": "en",
                "entity_key": "phone-hash",
                "variables": {},
                "components": [],
                "delivery_key": "delivery-claim",
                "attempt_count": 0,
            }

        async def execute(self, query, *args):
            self.executions.append((query, args))
            return "UPDATE 1"

    connection = ClaimConnection()
    claim = await reminders._claim_one(
        connection, datetime(2026, 9, 1, 9, tzinfo=timezone.utc)
    )

    assert claim["id"] == "outbox-claim"
    assert any(
        "status='dispatching'" in query and "attempt_count=attempt_count+1" in query
        for query, _args in connection.executions
    )


@pytest.mark.asyncio
async def test_dispatch_rechecks_consent_and_logs_sent_event(monkeypatch):
    monkeypatch.setattr(reminders, "person_write_allowed", lambda *_args: _true())
    connection = _DispatchConnection()
    sender = _FakeSender()
    components = _configured_components("roadmap_checkin", {"goal": "Staff Engineer"})
    claim = {
        "id": "outbox-1",
        "person_id": PERSON_ID,
        "template_name": "roadmap_checkin",
        "language": "en",
        "entity_key": "goal-1",
        "variables": {"goal": "Staff Engineer"},
        "components": components,
        "delivery_key": "delivery-1",
        "attempt_count": 0,
    }

    assert await reminders._dispatch_claim(connection, claim, sender) is True
    assert sender.calls == [
        {
            "to": PHONE,
            "template_name": "roadmap_checkin",
            "language": "en",
            "components": components,
        }
    ]
    assert any("status='sent'" in query for query, _args in connection.executions)
    event_query, event_args = next(
        item
        for item in connection.executions
        if "INSERT INTO episodic_memory" in item[0]
    )
    assert "'whatsapp_reminder_sent'" in event_query
    assert json.loads(event_args[1]) == {
        "delivery_key": "delivery-1",
        "entity_key": "goal-1",
        "provider": "fake-meta",
        "template_name": "roadmap_checkin",
    }


@pytest.mark.asyncio
async def test_dispatch_cancels_when_whatsapp_entitlement_has_expired(monkeypatch):
    monkeypatch.setattr(reminders, "person_write_allowed", lambda *_args: _true())
    connection = _DispatchConnection(
        preference=_preference(subscription_status="expired")
    )
    sender = _FakeSender()
    claim = {
        "id": "outbox-expired",
        "person_id": PERSON_ID,
        "template_name": "welcome_linked",
        "language": "en",
        "entity_key": "phone-hash",
        "variables": {},
        "components": [],
        "delivery_key": "delivery-expired",
        "attempt_count": 0,
    }

    assert await reminders._dispatch_claim(connection, claim, sender) is False
    assert sender.calls == []
    assert any(
        "consent or entitlement inactive" in query
        for query, _args in connection.executions
    )


@pytest.mark.asyncio
async def test_dispatch_without_approved_template_metadata_preserves_occurrence(
    monkeypatch,
):
    monkeypatch.setattr(reminders, "person_write_allowed", lambda *_args: _true())
    monkeypatch.setenv("WHATSAPP_TEMPLATE_CONFIG_JSON", "{}")
    connection = _DispatchConnection()
    sender = _FakeSender()
    claim = {
        "id": "outbox-unconfigured",
        "person_id": PERSON_ID,
        "template_name": "welcome_linked",
        "language": "en",
        "entity_key": "phone-hash",
        "variables": {},
        "components": [],
        "delivery_key": "delivery-unconfigured",
        "attempt_count": 0,
    }

    assert await reminders._dispatch_claim(connection, claim, sender) is False
    assert sender.calls == []
    assert any(
        "attempt_count=GREATEST(0, attempt_count-1)" in query
        and "status='pending'" in query
        for query, _args in connection.executions
    )


@pytest.mark.asyncio
async def test_provider_declared_rejection_is_requeued_but_ambiguous_failure_is_not(
    monkeypatch,
):
    monkeypatch.setattr(reminders, "person_write_allowed", lambda *_args: _true())
    claim = {
        "id": "outbox-retry",
        "person_id": PERSON_ID,
        "template_name": "welcome_linked",
        "language": "en",
        "entity_key": "phone-hash",
        "variables": {},
        "components": [],
        "delivery_key": "delivery-retry",
        "attempt_count": 0,
    }

    class RejectedSender:
        async def send_template(self, **_kwargs):
            return reminders.TemplateSendResult(
                False, "fake-meta", "HTTP 400", retry_safe=True
            )

    retry_connection = _DispatchConnection()
    assert (
        await reminders._dispatch_claim(retry_connection, claim, RejectedSender())
        is False
    )
    assert any(
        "status='pending'" in query and "interval '15 minutes'" in query
        for query, _args in retry_connection.executions
    )

    class AmbiguousSender:
        async def send_template(self, **_kwargs):
            return reminders.TemplateSendResult(False, "fake-meta", "ReadTimeout")

    ambiguous_connection = _DispatchConnection()
    assert (
        await reminders._dispatch_claim(ambiguous_connection, claim, AmbiguousSender())
        is False
    )
    ambiguous_updates = [
        query
        for query, _args in ambiguous_connection.executions
        if "UPDATE whatsapp_template_outbox" in query
    ]
    assert all("status='pending'" not in query for query in ambiguous_updates)
    assert all("status='failed'" not in query for query in ambiguous_updates)

    class AuthenticationSender:
        async def send_template(self, **_kwargs):
            return reminders.TemplateSendResult(
                False,
                "fake-meta",
                "HTTP 400",
                retry_safe=True,
                failure_kind="authentication",
            )

    auth_connection = _DispatchConnection()
    assert (
        await reminders._dispatch_claim(auth_connection, claim, AuthenticationSender())
        is False
    )
    assert any(
        "attempt_count=GREATEST(0, attempt_count-1)" in query
        and "interval '1 hour'" in query
        for query, _args in auth_connection.executions
    )


@pytest.mark.asyncio
async def test_meta_sender_posts_candidate_supplied_template_without_real_network(
    monkeypatch,
):
    monkeypatch.setenv("WHATSAPP_PHONE_NUMBER_ID", "phone-number-id")
    monkeypatch.setenv("WHATSAPP_ACCESS_TOKEN", "test-token")
    captured = {}

    class Response:
        status_code = 200

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def post(self, url, **kwargs):
            captured["url"] = url
            captured["json"] = kwargs["json"]
            return Response()

    monkeypatch.setattr(reminders.httpx, "AsyncClient", Client)
    components = _configured_components("roadmap_checkin", {"goal": "Staff Engineer"})

    result = await reminders.MetaTemplateSender().send_template(
        to=PHONE,
        template_name="roadmap_checkin",
        language="en",
        components=components,
    )

    assert result.ok is True
    assert captured["json"] == {
        "messaging_product": "whatsapp",
        "recipient_type": "individual",
        "to": PHONE.lstrip("+"),
        "type": "template",
        "template": {
            "name": "roadmap_checkin",
            "language": {"code": "en"},
            "components": components,
        },
    }


def test_migration_and_erasure_registry_cover_template_outbox():
    root = Path(__file__).resolve().parents[1]
    migration = (
        root / "infra/postgres/migrations/018_whatsapp_template_outbox.sql"
    ).read_text(encoding="utf-8")
    privacy = (root / "brain_api/privacy_consent.py").read_text(encoding="utf-8")

    assert "delivery_key   TEXT         NOT NULL UNIQUE" in migration
    assert "language       TEXT" in migration
    assert "components     JSONB" in migration
    assert "attempt_count  INTEGER      NOT NULL DEFAULT 0" in migration
    assert "whatsapp_template_outbox_dedupe_idx" in migration
    assert '"whatsapp_template_outbox"' in privacy


def test_semantic_candidate_query_has_no_global_user_starvation_cap():
    source = Path(reminders.__file__).read_text(encoding="utf-8")
    loader = source[source.index("async def _load_candidates(") :]
    semantic_query = loader[loader.index("SELECT memory.id") :]
    semantic_query = semantic_query[: semantic_query.index("latest_events =")]

    assert "JOIN followup_preferences AS preference" in semantic_query
    assert "JOIN subscriptions AS subscription" in semantic_query
    assert "subscription.status = 'active'" in semantic_query
    assert "subscription.expires_at > $1" in semantic_query
    assert "LIMIT" not in semantic_query


def test_iac_keeps_hourly_template_scheduler_safely_disabled():
    root = Path(__file__).resolve().parents[1]
    ecs = (root / "iac/ecs.tf").read_text(encoding="utf-8")

    generic = ecs[ecs.index('name  = "FOLLOWUP_SCHEDULER_ENABLED"') :]
    generic = generic[: generic.index("},")]
    template = ecs[ecs.index('name  = "WHATSAPP_REMINDER_SCHEDULER_ENABLED"') :]
    template = template[: template.index("},")]

    assert 'value = "false"' in generic
    assert 'value = "false"' in template
    assert 'name  = "WHATSAPP_REMINDER_INTERVAL_MIN"' in ecs
    assert (
        'value = "60"'
        in ecs[ecs.index('name  = "WHATSAPP_REMINDER_INTERVAL_MIN"') :][:100]
    )


def test_scheduler_starts_only_enabled_template_job_and_is_idempotent(monkeypatch):
    import apscheduler.schedulers.asyncio as apscheduler_asyncio

    instances = []

    class FakeScheduler:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.jobs = []
            self.running = False
            instances.append(self)

        def add_job(self, function, trigger, **kwargs):
            self.jobs.append((function, trigger, kwargs))

        def start(self):
            self.running = True

    monkeypatch.setattr(apscheduler_asyncio, "AsyncIOScheduler", FakeScheduler)
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setenv("FOLLOWUP_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("WHATSAPP_REMINDER_SCHEDULER_ENABLED", "true")
    monkeypatch.setenv("WHATSAPP_REMINDER_INTERVAL_MIN", "5")

    scheduler.start_scheduler()
    scheduler.start_scheduler()

    assert len(instances) == 1
    assert [(job[0], job[2]["id"], job[2]["minutes"]) for job in instances[0].jobs] == [
        (
            reminders.run_whatsapp_reminders,
            "whatsapp-template-reminders",
            60,
        )
    ]
    assert instances[0].jobs[0][2]["replace_existing"] is True
    assert instances[0].jobs[0][2]["max_instances"] == 1
    assert instances[0].jobs[0][2]["coalesce"] is True


def test_scheduler_preserves_separate_generic_cadence(monkeypatch):
    import apscheduler.schedulers.asyncio as apscheduler_asyncio

    class FakeScheduler:
        def __init__(self, **_kwargs):
            self.jobs = []
            self.running = False

        def add_job(self, function, trigger, **kwargs):
            self.jobs.append((function, trigger, kwargs))

        def start(self):
            self.running = True

    monkeypatch.setattr(apscheduler_asyncio, "AsyncIOScheduler", FakeScheduler)
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setenv("FOLLOWUP_SCHEDULER_ENABLED", "true")
    monkeypatch.setenv("WHATSAPP_REMINDER_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("FOLLOWUP_SCHEDULER_INTERVAL_MIN", "invalid")

    scheduler.start_scheduler()

    assert [
        (job[0], job[2]["id"], job[2]["minutes"]) for job in scheduler._scheduler.jobs
    ] == [(scheduler.run_due_followups, "followups", 15)]


def test_scheduler_does_not_start_when_both_jobs_are_disabled(monkeypatch):
    monkeypatch.setattr(scheduler, "_scheduler", None)
    monkeypatch.setenv("FOLLOWUP_SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("WHATSAPP_REMINDER_SCHEDULER_ENABLED", "false")

    scheduler.start_scheduler()

    assert scheduler._scheduler is None
