"""Every AI invocation must record what it cost.

Both services already computed spend and handed it back in the response body,
but nothing wrote it down, so the real cost of a request type could only be
estimated by hand. These tests pin the log line's shape: the fields are what
CloudWatch Logs Insights parses, so a rename is a breaking change to the
dashboards built on it.

The line must never carry a person_id — trace_id is the correlation key.
"""

from __future__ import annotations

import logging

import pytest

import brain_api.main as brain_main
import career_dna_service.main as career_main
from brain_api.models.orchestrator import TokenUsage


def _spend_lines(caplog, marker: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith(marker)
    ]


def test_orchestrator_spend_line_carries_the_fields_dashboards_parse(caplog):
    with caplog.at_level(logging.INFO, logger="brain_api.invoke"):
        brain_main._log_ai_spend(
            request_type="career_map",
            outcome="ok",
            cost_usd=0.0231456,
            tokens=TokenUsage(input=1840, output=1120),
            latency_ms=8123,
            trace_id="trace-abc",
            surface="web_app",
            agents=["planner", "career_forecasting"],
        )

    line = _spend_lines(caplog, "ai_spend")[0]
    assert "request_type=career_map" in line
    assert "outcome=ok" in line
    assert "cost_usd=0.023146" in line
    assert "input_tokens=1840" in line
    assert "output_tokens=1120" in line
    assert "agents=planner,career_forecasting" in line
    assert "latency_ms=8123" in line
    assert "surface=web_app" in line
    assert "trace_id=trace-abc" in line


def test_orchestrator_spend_line_never_carries_a_person_id(caplog):
    with caplog.at_level(logging.INFO, logger="brain_api.invoke"):
        brain_main._log_ai_spend(
            request_type="behavioral_profile",
            outcome="ok",
            cost_usd=0.01,
            tokens=TokenUsage(input=10, output=10),
            latency_ms=100,
            trace_id="trace-xyz",
            surface="web_app",
        )

    line = _spend_lines(caplog, "ai_spend")[0]
    assert "person_id" not in line
    assert "user_id" not in line
    # No agents supplied must still produce a parseable field.
    assert "agents=-" in line


@pytest.mark.parametrize(
    ("cost", "tokens", "latency"),
    [
        (None, TokenUsage(input=None, output=None), None),
        (-5.0, TokenUsage(input=-3, output=-9), -100),
    ],
)
def test_orchestrator_spend_line_never_reports_negative_or_missing_usage(
    caplog, cost, tokens, latency
):
    with caplog.at_level(logging.INFO, logger="brain_api.invoke"):
        brain_main._log_ai_spend(
            request_type="salary_intelligence",
            outcome="ok",
            cost_usd=cost,
            tokens=tokens,
            latency_ms=latency,
            trace_id="trace-guard",
        )

    line = _spend_lines(caplog, "ai_spend")[0]
    assert "cost_usd=0.000000" in line
    assert "input_tokens=0" in line
    assert "output_tokens=0" in line
    assert "latency_ms=0" in line


def test_resume_ingest_spend_reports_cost_and_canonicalization_calls(caplog):
    result = {
        "status": "ok",
        "extracted_chars": 4210,
        "ai_usage": {
            "total": {
                "input_tokens": 2082,
                "output_tokens": 3400,
                "estimated_cost_usd": 0.0281,
                "cost_complete": True,
            },
            "canonicalization": {"calls": 8},
        },
    }

    with caplog.at_level(logging.INFO, logger="career_dna_service.main"):
        career_main._log_resume_ingest_spend(result, source="upload")

    line = _spend_lines(caplog, "resume_ingest_spend")[0]
    assert "source=upload" in line
    assert "status=ok" in line
    assert "cost_usd=0.028100" in line
    assert "cost_complete=True" in line
    assert "canonicalization_calls=8" in line
    assert "extracted_chars=4210" in line
    assert "reason=-" in line
    assert "person_id" not in line


def test_resume_ingest_spend_says_unknown_rather_than_inventing_a_zero(caplog):
    """An unpriced run must not be logged as free — that would understate spend."""
    result = {
        "status": "partial",
        "ai_usage": {
            "total": {
                "input_tokens": None,
                "output_tokens": 900,
                "estimated_cost_usd": None,
                "cost_complete": False,
            }
        },
    }

    with caplog.at_level(logging.INFO, logger="career_dna_service.main"):
        career_main._log_resume_ingest_spend(result, source="text")

    line = _spend_lines(caplog, "resume_ingest_spend")[0]
    assert "cost_usd=unknown" in line
    assert "cost_complete=False" in line
    assert "canonicalization_calls=0" in line


def test_resume_ingest_spend_survives_a_result_with_no_usage_block(caplog):
    with caplog.at_level(logging.INFO, logger="career_dna_service.main"):
        career_main._log_resume_ingest_spend({"status": "superseded"}, source="upload")

    line = _spend_lines(caplog, "resume_ingest_spend")[0]
    assert "status=superseded" in line
    assert "cost_usd=unknown" in line


def test_a_failed_coaching_operation_records_why(caplog, monkeypatch):
    """The 503 body cannot name a cause, so the log has to.

    `run_once` wraps any operation failure as CoachingOperationUnavailable and
    `/brain/chat` turns that into a generic "chat_unavailable" 503. Production
    returned exactly that with no traceback anywhere, leaving the real reason
    unknowable. This drives the real wrapper — a hand-rolled imitation of it
    could not catch the logging being removed.
    """
    import asyncio

    import brain_api.coaching.idempotency as idempotency

    class _Transaction:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    class _Connection:
        def transaction(self):
            return _Transaction()

        async def fetchrow(self, *_args):
            # A fresh claim: run_once proceeds to call the operation.
            return {"request_hash": "h", "status": "pending", "response": None}

        async def close(self):
            return None

    async def fake_connect():
        return _Connection()

    async def allow_write(*_args, **_kwargs):
        return True

    async def noop_abandon(*_args, **_kwargs):
        return None

    monkeypatch.setattr(idempotency, "connect", fake_connect)
    monkeypatch.setattr(idempotency, "person_write_allowed", allow_write)
    monkeypatch.setattr(idempotency, "_abandon_claim", noop_abandon)

    async def failing_operation():
        raise RuntimeError("upstream refused the coaching call")

    with caplog.at_level(logging.ERROR, logger="brain_api.coaching.idempotency"):
        with pytest.raises(idempotency.CoachingOperationUnavailable):
            asyncio.run(
                idempotency.run_once(
                    person_id="p1",
                    request_type="chat",
                    request_id="req-1",
                    request_hash="h",
                    operation=failing_operation,
                )
            )

    record = next(
        r for r in caplog.records
        if r.getMessage().startswith("coaching_operation_failed")
    )
    assert "request_type=chat" in record.getMessage()
    assert "p1" not in record.getMessage()
    # The traceback is the whole point — a bare message would not have helped.
    assert record.exc_info is not None
    assert "upstream refused the coaching call" in str(record.exc_info[1])


def test_a_failed_ingest_names_the_reason_it_failed(caplog):
    """status=error alone cannot be acted on; the reason is the whole point."""
    with caplog.at_level(logging.INFO, logger="career_dna_service.main"):
        career_main._log_resume_ingest_spend(
            {"status": "error", "reason": "extraction_truncated"}, source="failed"
        )

    line = _spend_lines(caplog, "resume_ingest_spend")[0]
    assert "reason=extraction_truncated" in line


def test_application_logging_is_actually_enabled_at_info(caplog):
    """The spend lines were emitted, and dropped, for an entire deploy.

    Uvicorn leaves the root logger at WARNING and nothing configured it, so
    every logger.info() in both services was discarded before it reached
    CloudWatch. Every other test here forces the level via caplog, so none of
    them could catch it. This one asserts the real runtime configuration.
    """
    import logging as _logging

    for name in (
        "career_dna_service.main",
        "brain_api.invoke",
        "ai_gateway.providers",
    ):
        assert _logging.getLogger(name).isEnabledFor(_logging.INFO), name


def test_a_failed_ingest_logs_at_warning_so_it_cannot_be_filtered_out(caplog):
    """Routine spend is INFO; a failure is a defect report and must outrank it."""
    with caplog.at_level(logging.WARNING, logger="career_dna_service.main"):
        career_main._log_resume_ingest_spend(
            {"status": "error", "reason": "extraction_truncated"}, source="failed"
        )
        career_main._log_resume_ingest_spend({"status": "ok"}, source="upload")

    # Only the failure survives a WARNING threshold.
    levels = {
        r.levelno for r in caplog.records
        if r.getMessage().startswith("resume_ingest_spend")
    }
    assert levels == {logging.WARNING}
    assert "reason=extraction_truncated" in _spend_lines(
        caplog, "resume_ingest_spend"
    )[0]


def test_a_quality_gate_failure_is_greppable():
    """It logged "-" for every gate rejection: _validation_failure_summary read
    validation["errors"], which a quality-gate failure does not have - the
    detail sits under contract.errors and correlation.completeness. Every 422
    therefore had to be caught in a browser to be diagnosed at all."""
    from career_dna_service.main import _validation_failure_summary

    summary = _validation_failure_summary({
        "validation": {
            "contract": {"passed": True, "errors": []},
            "correlation": {
                "claims_unsupported": 8,
                "recheck": {"claims_unsupported": 0},
                "quarantined_records": ["$.work_history[0] (title_canonical)"],
                "completeness": {
                    "passed": False,
                    "failure_reasons": ["unpreserved_numeric_source_anchors"],
                    "source_token_coverage": 0.9554,
                    "source_unit_coverage": 0.9221,
                    "numeric_anchors": 11,
                    "numeric_anchors_accounted": 10,
                },
            },
        }
    })

    assert summary != "-"
    assert "completeness:unpreserved_numeric_source_anchors" in summary
    # The coverage figures separate "the model summarised it" from "one number
    # went missing".
    assert "num=10/11" in summary
    assert "quarantined=1" in summary


def test_a_claim_that_survived_quarantine_is_not_logged_as_a_failure():
    """The recheck decides. Listing claims that were dropped and re-verified
    would point at the wrong cause."""
    from career_dna_service.main import _validation_failure_summary

    summary = _validation_failure_summary({
        "validation": {
            "contract": {"passed": True, "errors": []},
            "correlation": {
                "claims_unsupported": 8,
                "recheck": {"claims_unsupported": 0},
                "unsupported_claims": [
                    {"path": "$.work_history[0]", "reason": "invalid_canonical_identity"}
                ],
                "completeness": {"passed": True, "failure_reasons": []},
            },
        }
    })

    assert "invalid_canonical_identity" not in summary


def test_remaining_unsupported_claims_are_named():
    from career_dna_service.main import _validation_failure_summary

    summary = _validation_failure_summary({
        "validation": {
            "contract": {"passed": True, "errors": []},
            "correlation": {
                "recheck": {"claims_unsupported": 1},
                "unsupported_claims": [{
                    "path": "$.work_history[2]",
                    "reason": "unverified_source_evidence",
                    "evidence_failures": [{"field": "employer_raw"}],
                }],
                "completeness": {"passed": True, "failure_reasons": []},
            },
        }
    })

    assert "$.work_history[2]:unverified_source_evidence[employer_raw]" in summary
