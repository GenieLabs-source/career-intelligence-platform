from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request

from dotenv import load_dotenv

load_dotenv()

from authn import SessionConfig, internal_service_headers  # noqa: E402
from settings import settings as app_settings  # noqa: E402


BRAIN_URL = "http://127.0.0.1:8000"
DNA_URL = "http://127.0.0.1:8001"
SERVICE_HEADERS = internal_service_headers(SessionConfig.from_settings(app_settings))


def request(method: str, url: str, data: dict | None = None) -> tuple[int | str, object]:
    body = None
    headers = dict(SERVICE_HEADERS)
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode()
            return resp.status, json.loads(text) if text else None
    except urllib.error.HTTPError as exc:
        text = exc.read().decode()
        try:
            parsed = json.loads(text) if text else None
        except json.JSONDecodeError:
            parsed = text[:300]
        return exc.code, parsed
    except Exception as exc:
        return "ERR", str(exc)


def expect(name: str, method: str, url: str, data: dict | None = None, ok: set[int] | None = None):
    ok = ok or {200}
    status, payload = request(method, url, data)
    passed = status in ok
    print(f"{'PASS' if passed else 'FAIL'} {name}: {status}")
    if not passed:
        print(json.dumps(payload, indent=2, default=str) if isinstance(payload, (dict, list)) else payload)
    return passed, payload


def main() -> int:
    failures = 0

    def check(*args, **kwargs):
        nonlocal failures
        passed, payload = expect(*args, **kwargs)
        if not passed:
            failures += 1
        return payload

    check("brain health", "GET", f"{BRAIN_URL}/health")
    check("career dna health", "GET", f"{DNA_URL}/health")
    check("workspace types", "GET", f"{BRAIN_URL}/brain/workspaces/types")

    workspace = check(
        "workspace create",
        "POST",
        f"{BRAIN_URL}/brain/workspace/create",
        {
            "workspace_type": "career_pivot",
            "user_id": "smoke-user",
            "initial_context": {"current_role": "Backend Engineer", "target_role": "Staff Engineer"},
        },
    )
    if isinstance(workspace, dict) and workspace.get("workspace_id"):
        wid = workspace["workspace_id"]
        check("workspace get", "GET", f"{BRAIN_URL}/brain/workspace/{wid}")
        check(
            "workspace advance",
            "POST",
            f"{BRAIN_URL}/brain/workspace/{wid}/advance",
            {"action": "next_phase", "user_message": "continue"},
        )
        check("workspace close", "POST", f"{BRAIN_URL}/brain/workspace/{wid}/close", {})

    check(
        "brain invoke no-key",
        "POST",
        f"{BRAIN_URL}/brain/invoke",
        {
            "user_id": "smoke-user",
            "surface": "web_app",
            "brain": "candidate",
            "request_type": "job_discover",
            "payload": {"target_title": "Backend Engineer", "skills": ["Python"]},
        },
    )

    jd = check(
        "jd create",
        "POST",
        f"{BRAIN_URL}/recruiter/jd/create",
        {
            "created_by": "hiring_manager",
            "created_by_id": "hm1",
            "company_name": "Acme",
            "job_title": "Backend Engineer",
            "department": "Engineering",
            "location": "Bangalore",
            "job_description": "Build APIs",
            "requirements": "Python, SQL",
            "approver_name": "Asha",
            "approver_id": "approver1",
        },
    )
    if isinstance(jd, dict) and jd.get("jd_id"):
        jid = jd["jd_id"]
        check("jd list", "GET", f"{BRAIN_URL}/recruiter/jds")
        check("jd get", "GET", f"{BRAIN_URL}/recruiter/jd/{jid}")
        check("jd hiring team", "GET", f"{BRAIN_URL}/recruiter/jd/{jid}/hiring-team")
        check("jd analyse no-key", "POST", f"{BRAIN_URL}/recruiter/jd/{jid}/analyse", {})
        check(
            "jd approve",
            "POST",
            f"{BRAIN_URL}/recruiter/jd/{jid}/approve",
            {"approver_id": "approver1", "approver_name": "Asha", "notes": "ok"},
        )
        check("jd publish", "PUT", f"{BRAIN_URL}/recruiter/jd/{jid}/publish")

    check(
        "recruiter brain no-key",
        "POST",
        f"{BRAIN_URL}/recruiter/brain/invoke",
        {"task": "pipeline_insight", "payload": {"company_name": "Acme"}},
    )
    check(
        "jd ai rewrite no-key",
        "POST",
        f"{BRAIN_URL}/recruiter/jd/ai-rewrite",
        {"rough_description": "Need backend engineer for APIs", "company_name": "Acme"},
        ok={503},
    )

    check(
        "resume optimize",
        "POST",
        f"{BRAIN_URL}/candidate/resume/optimize",
        {
            "person_id": "smoke-user",
            "resume_text": "- Built APIs by 30%\\n- Improved latency 20%",
            "job_title": "Backend Engineer",
            "job_description": "Python APIs",
        },
    )
    check(
        "career intelligence",
        "POST",
        f"{BRAIN_URL}/candidate/career-intelligence",
        {"person_id": "smoke-user", "current_role": "Backend Engineer", "target_role": "Staff Engineer"},
    )
    check(
        "match batch",
        "POST",
        f"{BRAIN_URL}/candidate/jobs/match-batch",
        {
            "person_id": "smoke-user",
            "career_dna_summary": "Backend engineer",
            "jobs": [
                {
                    "job_title": "Backend Engineer",
                    "company": "Acme",
                    "job_description": "Python APIs",
                    "url": "https://example.test",
                }
            ],
        },
    )

    check("jobs stats", "GET", f"{DNA_URL}/jobs/stats")
    check("jobs configs", "GET", f"{DNA_URL}/jobs/search-configs")
    if os.getenv("ENABLE_DEMO_JOBS", "").strip().lower() in {"1", "true", "yes", "on"}:
        before_status, before_payload = request("GET", f"{DNA_URL}/jobs/discovered?limit=200&min_score=0")
        before_count = len(before_payload.get("jobs", [])) if before_status == 200 and isinstance(before_payload, dict) else 0
        target_title = f"Smoke Demo Backend Engineer {int(time.time())}"
        check(
            "jobs scrape demo person",
            "POST",
            f"{DNA_URL}/jobs/scrape-for-person",
            {
                "person_id": "smoke-demo-seeker",
                "job_functions": ["Backend Engineer"],
                "locations": ["Remote"],
                "job_types": ["Remote", "Full-time"],
                "target_title": target_title,
                "skills": ["Python", "FastAPI", "SQL"],
                "experience_years": "5 years",
                "salary_expectation": "30-45 LPA",
            },
        )
        found_demo_job = False
        for _ in range(15):
            time.sleep(2)
            status, payload = request("GET", f"{DNA_URL}/jobs/discovered?limit=200&min_score=0")
            if status == 200 and isinstance(payload, dict):
                jobs = payload.get("jobs", [])
                found_demo_job = len(jobs) > before_count and any(target_title in (j.get("title") or "") for j in jobs)
                if found_demo_job:
                    break
        print(f"{'PASS' if found_demo_job else 'FAIL'} jobs demo discovery produces cards")
        if not found_demo_job:
            failures += 1
    check(
        "jobs interaction",
        "POST",
        f"{DNA_URL}/jobs/interaction",
        {
            "person_id": "smoke-user",
            "job_id": 777,
            "job_title": "Backend Engineer",
            "company": "Acme",
            "action": "viewed",
        },
    )
    check("jobs interactions get", "GET", f"{DNA_URL}/jobs/interactions/smoke-user")
    check(
        "resume ingest no-key",
        "POST",
        f"{DNA_URL}/career-dna/ingest/resume",
        {
            "person_id": "smoke-user",
            "resume_text": "Senior Backend Engineer with Python SQL FastAPI experience for six years.",
        },
        ok={422},
    )
    check("career graph profile", "GET", f"{DNA_URL}/career-dna/smoke-user", ok={200, 404, 503})
    check("shortlist graph", "GET", f"{DNA_URL}/jd/smoke-jd/shortlist", ok={200, 503})
    check("outcome types", "GET", f"{DNA_URL}/career-dna/outcomes/types")
    check(
        "outcome graph",
        "POST",
        f"{DNA_URL}/career-dna/outcomes",
        {
            "person_id": "smoke-user",
            "application_id": "app1",
            "outcome_type": "applied",
            "company": "Acme",
            "job_title": "Backend Engineer",
        },
        ok={200, 503},
    )
    check("applications graph", "GET", f"{DNA_URL}/career-dna/applications/smoke-user", ok={200, 503})
    check(
        "manual proof graph",
        "POST",
        f"{DNA_URL}/career-dna/proof/manual",
        {
            "person_id": "smoke-user",
            "title": "API Gateway",
            "description": "Built APIs",
            "proof_type": "project",
            "url": "https://example.test",
        },
        ok={200, 503},
    )

    if failures:
        print(f"Smoke failed: {failures} check(s)")
        return 1
    print("Smoke passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
