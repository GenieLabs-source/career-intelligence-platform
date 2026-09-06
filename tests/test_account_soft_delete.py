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

import inspect
import pathlib

import pytest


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

    assert "WHERE p.deleted_at IS NOT NULL" in endpoint
    assert "DETACH DELETE p" in endpoint


def test_reactivation_is_internal_only():
    """It lifts an erasure barrier - it must not be reachable from a browser."""
    source = (ROOT / "career_dna_service" / "main.py").read_text(encoding="utf-8")
    endpoint = source[source.index("async def reactivate_person"):]
    endpoint = endpoint[:endpoint.index('@app.get("/health")')]

    assert "BRAIN_INTERNAL_SHARED_SECRET" in endpoint
    assert "require_internal" in endpoint


def test_signing_in_lifts_the_deletion():
    from brain_api import google_auth

    source = (ROOT / "brain_api" / "google_auth.py").read_text(encoding="utf-8")

    assert hasattr(google_auth, "reactivate_auth_account")
    assert "reactivate_auth_account(person_id)" in source
    assert "reactivate_person(person_id)" in source


def test_a_failed_flag_clear_does_not_block_sign_in():
    """Clearing deactivated_at is bookkeeping. Failing it must not lock someone
    out - unlike failing to lift the erasure barrier, which must, because an
    account admitted with the barrier still up is signed in and unable to
    ingest: the exact broken state this work exists to remove."""
    source = (ROOT / "brain_api" / "google_auth.py").read_text(encoding="utf-8")
    block = source[source.index("await reactivate_auth_account(person_id)"):]
    block = block[:block.index("user = AuthenticatedUser(")]

    assert "except Exception" in block
    assert "warning" in block


def test_the_barrier_is_still_written_during_deletion():
    """Lifting it later is fine; never writing it would allow a queued ingest
    to resurrect data mid-wipe."""
    source = (ROOT / "brain_api" / "main.py").read_text(encoding="utf-8")
    endpoint = source[source.index('@app.delete("/user/{person_id}")'):]
    endpoint = endpoint[:endpoint.index("\n@app.")]

    assert "begin_erasure" in endpoint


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
    """reactivate_auth_account runs on every login. CREATE TABLE / ALTER TABLE
    there would take locks on the hot path for nothing - initialize_auth_schema
    has already run at startup."""
    import inspect
    from brain_api import google_auth

    body = inspect.getsource(google_auth.reactivate_auth_account).split('"""')[-1]

    assert "connection.execute(_CREATE_AUTH_ACCOUNTS_SQL)" not in body
    assert "connection.execute(_ADD_DEACTIVATED_AT_SQL)" not in body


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
