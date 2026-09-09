"""Deleting an account wipes the Career DNA, but does not end the identity.

Before this, "Delete my account" was a one-way door with no exit anywhere in
the codebase: it DETACH DELETEd the graph, then wrote a tombstone that
`_graph_person_is_tombstoned` checks before every ingest - and nothing, in any
service, ever cleared that tombstone. Because person_id is derived from the
Google subject, signing in again returned the same dead identity: authenticated,
unable to ingest a resume, unrecoverable without a hand-written migration.

The shape now:

  Career DNA and uploaded files   deleted outright, not recoverable
  sign-in row, subscription       kept, marked deactivated
  the erasure barrier             still written, but liftable on sign-in

The barrier is deliberately kept. It is what stops an in-flight or queued write
from resurrecting data while the wipe is running; removing it would trade a
lockout for a resurrection race. Signing in lifts it instead.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
import inspect
import pathlib

import pytest
from fastapi import HTTPException, Request

from authn import AuthenticatedUser


ROOT = pathlib.Path(__file__).resolve().parents[1]


# -- The identity survives -----------------------------------------------------


def test_the_sign_in_row_is_marked_rather_than_dropped():
    """Deleting it would strand the subscription and audit rows that reference
    this person, and a returning customer would arrive as a stranger."""
    from brain_api import google_auth

    assert hasattr(google_auth, "deactivate_auth_account")
    source = inspect.getsource(google_auth.deactivate_auth_account)
    assert "UPDATE auth_accounts SET deactivated_at" in source
    assert "DELETE FROM auth_accounts" not in source


def test_nothing_hard_deletes_the_auth_row_any_more():
    source = (ROOT / "brain_api" / "google_auth.py").read_text(encoding="utf-8")

    assert "DELETE FROM auth_accounts" not in source


def test_the_column_is_added_to_tables_that_already_exist():
    """CREATE TABLE IF NOT EXISTS will not add a column to a live table, so the
    migration has to be explicit or production keeps the old schema."""
    from brain_api import google_auth

    assert "ADD COLUMN IF NOT EXISTS deactivated_at" in google_auth._ADD_DEACTIVATED_AT_SQL


# -- The Career DNA does not survive -------------------------------------------


def test_the_graph_is_deleted_not_flagged():
    """The uploaded resume lives in the graph as a ResumeSource; DETACH DELETE
    is what actually removes it."""
    source = (ROOT / "career_dna_service" / "main.py").read_text(encoding="utf-8")

    assert "DETACH DELETE" in source


def test_uploaded_files_are_removed_from_object_storage():
    source = (ROOT / "brain_api" / "main.py").read_text(encoding="utf-8")
    endpoint = source[source.index('@app.delete("/user/{person_id}")'):]
    endpoint = endpoint[:endpoint.index("\n@app.")]

    assert "list_documents" in endpoint
    assert "enqueue_final_sweep" in endpoint


# -- The lockout is gone -------------------------------------------------------


def test_a_reactivation_path_exists_at_all():
    """The absence of one is what made deletion permanent."""
    source = (ROOT / "career_dna_service" / "main.py").read_text(encoding="utf-8")

    assert '@app.post("/career-dna/{person_id}/reactivate")' in source
    assert "DELETE FROM privacy_erasure_tombstones" in source


def test_reactivation_removes_the_tombstone_node_entirely():
    """Clearing its properties would leave a Person the next ingest MERGEs
    onto; deleting it means the profile genuinely starts empty."""
    source = (ROOT / "career_dna_service" / "main.py").read_text(encoding="utf-8")
    endpoint = source[source.index("async def reactivate_person"):]
    endpoint = endpoint[:endpoint.index('@app.get("/health")')]

    assert "_DELETE_PERSON_TOMBSTONE_QUERY" in endpoint
    assert "_PERSON_GRAPH_CLEANUP_QUERIES" in endpoint


def test_reactivation_is_internal_only():
    """It lifts an erasure barrier - it must not be reachable from a browser."""
    source = (ROOT / "career_dna_service" / "main.py").read_text(encoding="utf-8")
    endpoint = source[source.index("async def reactivate_person"):]
    endpoint = endpoint[:endpoint.index('@app.get("/health")')]

    assert "BRAIN_INTERNAL_SHARED_SECRET" in endpoint
    assert "require_internal" in endpoint


def test_reactivation_has_a_rolling_deploy_protocol_barrier():
    migration = (
        ROOT
        / "infra"
        / "postgres"
        / "migrations"
        / "017_privacy_identity_epochs.sql"
    ).read_text(encoding="utf-8")
    client = (ROOT / "brain_api" / "career_dna_client.py").read_text(
        encoding="utf-8"
    )
    service = (ROOT / "career_dna_service" / "main.py").read_text(
        encoding="utf-8"
    )

    assert "privacy_tombstone_reactivation_protocol" in migration
    assert "current_setting(" in migration
    assert "identity-epoch-v1" in migration
    assert "X-Privacy-Reactivation-Protocol" in client
    assert "set_config(" in service


@pytest.mark.asyncio
async def test_career_reactivation_rejects_old_protocol_before_cleanup(monkeypatch):
    from career_dna_service import main

    cleanup_called = False

    async def unexpected(*_args, **_kwargs):
        nonlocal cleanup_called
        cleanup_called = True

    monkeypatch.setattr(main, "require_internal", unexpected)

    with pytest.raises(HTTPException) as error:
        await main.reactivate_person(
            "person-1",
            request=object(),
            x_privacy_reactivation_protocol="",
        )

    assert error.value.status_code == 409
    assert cleanup_called is False


def test_signing_in_lifts_the_deletion():
    from brain_api import google_auth

    source = (ROOT / "brain_api" / "google_auth.py").read_text(encoding="utf-8")

    assert hasattr(google_auth, "reactivate_auth_account")
    assert "reactivate_auth_account(person_id)" in source
    assert "reactivate_person(person_id)" in source


def test_a_failed_flag_clear_blocks_session_issuance():
    """The retained deletion-complete flag must agree before a session exists."""
    source = (ROOT / "brain_api" / "google_auth.py").read_text(encoding="utf-8")
    block = source[source.index("await reactivate_auth_account(person_id)"):]
    block = block[:block.index("user = AuthenticatedUser(")]

    assert "except Exception" in block
    assert "status_code=503" in block


def test_the_barrier_is_still_written_during_deletion():
    """Lifting it later is fine; never writing it would allow a queued ingest
    to resurrect data mid-wipe."""
    source = (ROOT / "brain_api" / "main.py").read_text(encoding="utf-8")
    endpoint = source[source.index('@app.delete("/user/{person_id}")'):]
    endpoint = endpoint[:endpoint.index("\n@app.")]

    assert "begin_erasure" in endpoint


@pytest.mark.asyncio
async def test_waiting_delete_rejects_completed_deletion_after_lock(monkeypatch):
    """A cookie that was current in middleware can become stale while waiting."""
    from brain_api import main

    events: list[str] = []

    @asynccontextmanager
    async def lifecycle_guard(_person_id):
        events.append("lock-acquired")
        try:
            yield
        finally:
            events.append("lock-released")

    async def identity_current(_user):
        events.append("epoch-rechecked")
        return False

    async def completed_deletion(_request, _user):
        events.append("partial-delete-rechecked")
        return False

    request = Request({
        "type": "http",
        "method": "DELETE",
        "scheme": "https",
        "path": "/user/person-1",
        "raw_path": b"/user/person-1",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 443),
    })
    request.state.auth_user = AuthenticatedUser(
        subject="google-subject-1",
        person_id="person-1",
        email="person@example.com",
        name="Test Person",
        identity_epoch=0,
    )
    # Middleware considered the cookie current. The dependency must not trust
    # that cached answer after it waits for another account lifecycle.
    request.state.auth_session_deletion_retry_allowed = False

    monkeypatch.setattr(main, "account_lifecycle_guard", lifecycle_guard)
    monkeypatch.setattr(main, "session_identity_is_current", identity_current)
    monkeypatch.setattr(
        main,
        "deletion_retry_session_is_allowed",
        completed_deletion,
    )

    dependency = main._account_deletion_lifecycle_guard("person-1", request)
    with pytest.raises(HTTPException) as error:
        await anext(dependency)

    assert error.value.status_code == 401
    assert events == [
        "lock-acquired",
        "epoch-rechecked",
        "partial-delete-rechecked",
        "lock-released",
    ]


# -- What the user is told -----------------------------------------------------


def test_the_copy_no_longer_promises_what_is_kept():
    """It claimed conversation history and billing records were erased. Under a
    soft delete they are not, and telling someone their data is gone when it is
    not is worse than any wording problem."""
    page = (ROOT / "ui" / "product" / "settings.html").read_text(encoding="utf-8")

    assert "billing records" not in page
    assert "This action cannot be undone" not in page
    assert "cannot be recovered" in page
    assert "signing in again" in page.lower()


def test_the_delete_button_is_still_offered():
    page = (ROOT / "ui" / "product" / "settings.html").read_text(encoding="utf-8")

    assert 'id="deleteBtn"' in page
    assert 'id="confirmDelete"' in page


def test_the_endpoint_reports_what_it_did():
    source = (ROOT / "brain_api" / "main.py").read_text(encoding="utf-8")

    assert '"status": "deactivated"' in source


def test_sign_in_does_no_schema_work():
    """Reactivation is a sign-in path. CREATE TABLE / ALTER TABLE there would
    take locks on the hot path for nothing; startup already initialized it."""
    import inspect
    from brain_api import google_auth

    body = inspect.getsource(google_auth.reactivate_auth_account).split('"""')[-1]

    assert "connection.execute(_CREATE_AUTH_ACCOUNTS_SQL)" not in body
    assert "connection.execute(_ADD_DEACTIVATED_AT_SQL)" not in body


@pytest.mark.asyncio
async def test_reactivation_commits_auth_clear_and_bearer_cutoff_together(
    monkeypatch,
):
    from brain_api import google_auth

    events: list[tuple[str, object]] = []

    class Transaction:
        async def __aenter__(self):
            events.append(("transaction-enter", None))
            return self

        async def __aexit__(self, exc_type, _exc, _traceback):
            events.append(("transaction-exit", exc_type))
            return False

    class Connection:
        def transaction(self):
            return Transaction()

        async def fetchval(self, statement, argument):
            normalized = " ".join(statement.split())
            events.append((normalized, argument))
            if statement == google_auth._REACTIVATE_AUTH_ACCOUNT_SQL:
                return "person-1"
            if statement == google_auth._SET_REACTIVATION_BEARER_CUTOFF_SQL:
                return argument
            raise AssertionError("unexpected reactivation statement")

        async def close(self):
            events.append(("connection-close", None))

    async def connect(_dsn):
        return Connection()

    monkeypatch.setattr(google_auth.asyncpg, "connect", connect)
    monkeypatch.setattr(
        google_auth,
        "_asyncpg_dsn",
        lambda: "postgresql://test",
    )

    assert await google_auth.reactivate_auth_account("person-1") is True

    auth_update_index = next(
        index for index, (statement, _argument) in enumerate(events)
        if statement.startswith("UPDATE auth_accounts")
    )
    cutoff_index = next(
        index for index, (statement, _argument) in enumerate(events)
        if statement.startswith("UPDATE privacy_identity_epochs")
    )
    assert auth_update_index < cutoff_index
    assert "clock_timestamp()" in events[cutoff_index][0]
    assert events[cutoff_index][1] == google_auth.person_erasure_hash("person-1")
    assert ("transaction-exit", None) in events
    assert events[-1] == ("connection-close", None)


@pytest.mark.asyncio
async def test_reactivation_rolls_back_when_retained_epoch_is_missing(monkeypatch):
    from brain_api import google_auth

    transaction_exit_type = None

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, _exc, _traceback):
            nonlocal transaction_exit_type
            transaction_exit_type = exc_type
            return False

    class Connection:
        def transaction(self):
            return Transaction()

        async def fetchval(self, statement, _argument):
            if statement == google_auth._REACTIVATE_AUTH_ACCOUNT_SQL:
                return "person-1"
            if statement == google_auth._SET_REACTIVATION_BEARER_CUTOFF_SQL:
                return None
            raise AssertionError("unexpected reactivation statement")

        async def close(self):
            return None

    async def connect(_dsn):
        return Connection()

    monkeypatch.setattr(google_auth.asyncpg, "connect", connect)
    monkeypatch.setattr(
        google_auth,
        "_asyncpg_dsn",
        lambda: "postgresql://test",
    )

    with pytest.raises(RuntimeError, match="identity epoch is missing"):
        await google_auth.reactivate_auth_account("person-1")

    assert transaction_exit_type is RuntimeError


def test_deactivation_still_self_heals_the_schema():
    """It is rare and must not fail on a deployment that predates the column."""
    import inspect
    from brain_api import google_auth

    body = inspect.getsource(google_auth.deactivate_auth_account).split('"""')[-1]

    assert "connection.execute(_ADD_DEACTIVATED_AT_SQL)" in body


def test_the_startup_path_applies_the_migration():
    source = (ROOT / "brain_api" / "main.py").read_text(encoding="utf-8")

    assert "await initialize_auth_schema()" in source


def test_the_barrier_is_lifted_before_the_login_refusal():
    """The lift used to run in google_login after upsert_auth_account returned.
    But upsert_auth_account calls _ensure_login_allowed first, which raises 410
    for an erased person - so the lift could never execute and every deleted
    account stayed permanently locked out. The soft delete was unreachable for
    exactly the people it was written for."""
    import inspect
    from brain_api import google_auth

    body = inspect.getsource(google_auth._ensure_login_allowed)
    assert "reactivate_person" in body
    # The lift must precede the refusal, not follow it.
    assert body.index("reactivate_person") < body.index("cannot be reactivated")


def test_a_still_erased_person_is_still_refused():
    """Lifting is attempted, not assumed. If the barrier survives the attempt,
    the sign-in is refused rather than waved through."""
    import inspect
    from brain_api import google_auth

    body = inspect.getsource(google_auth._ensure_login_allowed)
    assert "erased = await person_is_erased(person_id)" in body
    assert "if erased:" in body
    assert "status_code=410" in body


def test_a_failed_lift_does_not_silently_admit_the_account():
    """Being unable to reach the graph service must not look like success."""
    import inspect
    from brain_api import google_auth

    body = inspect.getsource(google_auth._ensure_login_allowed)
    assert "status_code=503" in body
    assert "warning" in body


@pytest.mark.asyncio
async def test_career_reactivation_clears_postgres_barrier_last(monkeypatch):
    from career_dna_service import cache
    from career_dna_service import main
    from career_dna_service.graph import neo4j_client

    events: list[str] = []

    async def authorize(_request):
        events.append("authorize")

    async def clear_graph(_query, _params):
        events.append("graph")
        return []

    async def clear_cache(_person_id):
        events.append("cache")
        return 1

    async def lift_postgres(_person_id):
        events.append("postgres")

    async def purge_postgres(_person_id):
        events.append("postgres-purge")
        return []

    async def clear_sessions(_person_id):
        events.append("sessions")
        return 0

    async def clear_graph_batch(_statements):
        events.append("graph-batch")
        return []

    monkeypatch.setattr(main, "require_internal", authorize)
    monkeypatch.setattr(neo4j_client, "run_write", clear_graph)
    monkeypatch.setattr(neo4j_client, "run_write_batch", clear_graph_batch)
    monkeypatch.setattr(main, "_purge_postgres_person_data", purge_postgres)
    monkeypatch.setattr(
        "career_dna_service.ingestion.discovery_pipeline.erase_person_sessions",
        clear_sessions,
    )
    monkeypatch.setattr(cache, "reactivate_person", clear_cache)
    monkeypatch.setattr(main, "_lift_postgres_erasure_barrier", lift_postgres)

    result = await main.reactivate_person(
        "person-1",
        request=object(),
        x_privacy_reactivation_protocol=main._PRIVACY_REACTIVATION_PROTOCOL,
    )

    assert result["status"] == "reactivated"
    assert events == [
        "authorize",
        "postgres-purge",
        "graph",
        "graph-batch",
        "sessions",
        "graph",
        "cache",
        "postgres",
    ]


@pytest.mark.asyncio
async def test_career_reactivation_failure_leaves_postgres_blocked(monkeypatch):
    from career_dna_service import cache
    from career_dna_service import main
    from career_dna_service.graph import neo4j_client

    postgres_lifted = False

    async def noop(*_args, **_kwargs):
        return []

    async def fail_cache(_person_id):
        raise ConnectionError("redis unavailable")

    async def lift_postgres(_person_id):
        nonlocal postgres_lifted
        postgres_lifted = True

    async def purge_postgres(_person_id):
        return []

    monkeypatch.setattr(main, "require_internal", noop)
    monkeypatch.setattr(neo4j_client, "run_write", noop)
    monkeypatch.setattr(neo4j_client, "run_write_batch", noop)
    monkeypatch.setattr(main, "_purge_postgres_person_data", purge_postgres)
    monkeypatch.setattr(
        "career_dna_service.ingestion.discovery_pipeline.erase_person_sessions",
        noop,
    )
    monkeypatch.setattr(cache, "reactivate_person", fail_cache)
    monkeypatch.setattr(main, "_lift_postgres_erasure_barrier", lift_postgres)

    with pytest.raises(ConnectionError, match="redis unavailable"):
        await main.reactivate_person(
            "person-1",
            request=object(),
            x_privacy_reactivation_protocol=main._PRIVACY_REACTIVATION_PROTOCOL,
        )

    assert postgres_lifted is False


@pytest.mark.asyncio
async def test_postgres_barrier_cannot_lift_before_deletion_completed(monkeypatch):
    import asyncpg
    from career_dna_service import main

    statements: list[str] = []

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return False

    class Connection:
        def transaction(self):
            return Transaction()

        async def execute(self, sql, *_args):
            statements.append(" ".join(sql.split()))

        async def fetchval(self, sql, *_args):
            assert "deactivated_at IS NOT NULL" in sql
            return False

        async def close(self):
            return None

    async def connect(_dsn):
        return Connection()

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(main, "_asyncpg_dsn", lambda: "postgresql://test")

    with pytest.raises(HTTPException) as error:
        await main._lift_postgres_erasure_barrier("partly-deleted")

    assert getattr(error.value, "status_code", None) == 409
    assert not any(
        statement.startswith("DELETE FROM privacy_erasure_tombstones")
        for statement in statements
    )


@pytest.mark.asyncio
async def test_postgres_barrier_sets_protocol_in_delete_transaction(monkeypatch):
    import asyncpg
    from career_dna_service import main

    statements: list[tuple[str, tuple]] = []

    class Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, _exc_type, _exc, _traceback):
            return False

    class Connection:
        def transaction(self):
            return Transaction()

        async def execute(self, sql, *args):
            statements.append((" ".join(sql.split()), args))

        async def fetchval(self, sql, *_args):
            assert "deactivated_at IS NOT NULL" in sql
            return True

        async def close(self):
            return None

    async def connect(_dsn):
        return Connection()

    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(main, "_asyncpg_dsn", lambda: "postgresql://test")

    await main._lift_postgres_erasure_barrier("deleted-person")

    set_index = next(
        index for index, (sql, _args) in enumerate(statements)
        if "set_config(" in sql
    )
    delete_index = next(
        index for index, (sql, _args) in enumerate(statements)
        if sql.startswith("DELETE FROM privacy_erasure_tombstones")
    )
    assert set_index < delete_index
    assert statements[set_index][1] == (main._PRIVACY_REACTIVATION_PROTOCOL,)
