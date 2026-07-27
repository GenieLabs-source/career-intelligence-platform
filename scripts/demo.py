#!/usr/bin/env python3
"""
Brain demo script — experience the full pipeline end-to-end.

Usage:
    # From project root with services running:
    docker compose up -d
    python scripts/demo.py

What this does:
    1. Ingest a sample resume into Career DNA
    2. Run career_map request through /brain/invoke
    3. Run skill_gap request through /brain/invoke
    4. Run offer_evaluation request through /brain/invoke
    5. Print formatted results so you can see the brain in action
"""

import asyncio
import json
import os
import sys
import textwrap

import httpx
from dotenv import load_dotenv

load_dotenv()

from authn import SessionConfig, internal_service_headers  # noqa: E402
from settings import settings as app_settings  # noqa: E402

BRAIN_URL = os.environ.get("BRAIN_URL", "http://localhost:8000")
DNA_URL = os.environ.get("DNA_URL", "http://localhost:8001")
SERVICE_HEADERS = internal_service_headers(SessionConfig.from_settings(app_settings))

PERSON_ID = "demo-user-prajesh-001"

SAMPLE_RESUME = """
Prajesh Meshram
Co-Founder & CTO | meshramprajesh@gmail.com

EXPERIENCE

Co-Founder & CTO — Job Genie (2024–Present)
Building an AI-powered career intelligence platform. Led full product and engineering.
Stack: Python, FastAPI, Neo4j, PostgreSQL, Redis, Anthropic API, Docker.
Grew from 0 to 10K users in 6 months.

Senior Software Engineer — TechCorp (2021–2024)
Led backend team of 6. Architected microservices platform handling 1M+ daily requests.
Introduced LLM-based features that increased user engagement by 40%.
Technologies: Python, Go, Kubernetes, PostgreSQL, Redis.

Software Engineer — StartupXYZ (2019–2021)
Full-stack engineer. Built recommendation engine from scratch.
Technologies: Python, React, PostgreSQL.

EDUCATION
B.Tech Computer Science — IIT Bombay (2019)

SKILLS
Python, Go, FastAPI, Neo4j, PostgreSQL, Redis, Docker, Kubernetes,
Machine Learning, LLMs, Product Strategy, System Design, Team Leadership
"""


def print_section(title: str, data, indent: int = 0) -> None:
    pad = "  " * indent
    print(f"\n{pad}{'─' * (60 - indent * 2)}")
    print(f"{pad}  {title}")
    print(f"{pad}{'─' * (60 - indent * 2)}")
    if isinstance(data, (dict, list)):
        text = json.dumps(data, indent=2, default=str)
        for line in text.splitlines():
            print(f"{pad}  {line}")
    else:
        for line in textwrap.wrap(str(data), width=76 - indent * 2):
            print(f"{pad}  {line}")


async def check_services(client: httpx.AsyncClient) -> bool:
    print("\n▶  Checking services...")
    ok = True
    for name, url in [("Brain API", f"{BRAIN_URL}/health"), ("Career DNA", f"{DNA_URL}/health")]:
        try:
            r = await client.get(url, timeout=5)
            status = "✓  UP" if r.status_code == 200 else f"✗  HTTP {r.status_code}"
        except Exception as e:
            status = f"✗  UNREACHABLE ({e})"
            ok = False
        print(f"   {name:20s} {status}")
    return ok


async def step_ingest_resume(client: httpx.AsyncClient) -> dict:
    print("\n▶  Step 1: Ingesting resume into Career DNA...")
    r = await client.post(
        f"{DNA_URL}/career-dna/ingest/resume",
        json={"person_id": PERSON_ID, "resume_text": SAMPLE_RESUME},
        timeout=60,
    )
    r.raise_for_status()
    result = r.json()
    print_section("Resume Ingestion Result", result)
    return result


async def step_fetch_dna(client: httpx.AsyncClient) -> dict:
    print("\n▶  Step 2: Fetching Career DNA profile...")
    r = await client.get(f"{DNA_URL}/career-dna/{PERSON_ID}", timeout=15)
    r.raise_for_status()
    result = r.json()

    roles = result.get("roles", [])
    skills = result.get("skills", [])
    print(f"\n   Person ID : {result['person_id']}")
    print(f"   Roles     : {len(roles)} roles ingested")
    for role in roles[:3]:
        print(f"     • {role.get('title', '?')} at {role.get('employer', '?')} ({role.get('seniority', '?')})")
    print(f"   Skills    : {len(skills)} skills canonicalized")
    primary = [s for s in skills if s.get("is_primary")][:6]
    for s in primary:
        print(f"     • {s.get('skill_id', '')} (proficiency: {s.get('proficiency', '?')})")
    return result


async def step_career_map(client: httpx.AsyncClient) -> dict:
    print("\n▶  Step 3: Career Map — CTO → VP Engineering trajectory...")
    r = await client.post(
        f"{BRAIN_URL}/brain/invoke",
        json={
            "request_type": "career_map",
            "user_id": PERSON_ID,
            "surface": "web_app",
            "payload": {
                "current_role": "co-founder",
                "current_seniority": "executive",
                "target_role": "vp-engineering",
                "max_years": 4,
            },
            "brain": "candidate",
        },
        timeout=120,
    )
    r.raise_for_status()
    result = r.json()

    print(f"\n   Confidence  : {result.get('confidence', 0):.0%}")
    print(f"   Agents used : {', '.join(result.get('agents_invoked', []))}")
    print(f"   Latency     : {result.get('latency_ms', 0)}ms")
    print(f"   Audit       : {result.get('audit', {}).get('verdict', '?')}")

    explanation = result.get("explanation", {})
    if explanation:
        print_section("Brain's Answer", explanation.get("summary", ""), indent=1)
        if explanation.get("reasoning"):
            print_section("Reasoning", explanation.get("reasoning", ""), indent=1)
        if explanation.get("evidence"):
            print_section("Evidence", explanation.get("evidence", []), indent=1)

    return result


async def step_skill_gap(client: httpx.AsyncClient) -> dict:
    print("\n▶  Step 4: Skill Gap — what's missing for Staff Engineer role...")
    r = await client.post(
        f"{BRAIN_URL}/brain/invoke",
        json={
            "request_type": "skill_gap",
            "user_id": PERSON_ID,
            "surface": "extension",
            "payload": {
                "target_role": "staff-engineer",
                "context": "Transitioning from startup CTO to FAANG staff engineer",
            },
            "brain": "candidate",
        },
        timeout=120,
    )
    r.raise_for_status()
    result = r.json()

    print(f"\n   Confidence  : {result.get('confidence', 0):.0%}")
    print(f"   Agents used : {', '.join(result.get('agents_invoked', []))}")

    explanation = result.get("explanation", {})
    if explanation:
        print_section("Skill Gap Analysis", explanation.get("summary", ""), indent=1)

    return result


async def step_offer_eval(client: httpx.AsyncClient) -> dict:
    print("\n▶  Step 5: Offer Evaluation — ₹80L vs current equity...")
    r = await client.post(
        f"{BRAIN_URL}/brain/invoke",
        json={
            "request_type": "offer_evaluation",
            "user_id": PERSON_ID,
            "surface": "web_app",
            "payload": {
                "offer_ctc": "80,00,000 INR",
                "company": "BigTechCo",
                "role": "Staff Engineer",
                "equity": "0.05% vesting 4yr",
                "current_comp": "startup equity + market salary",
                "concerns": ["role scope", "growth ceiling", "mission fit"],
            },
            "brain": "candidate",
            "confidence_required": 0.85,
        },
        timeout=120,
    )
    r.raise_for_status()
    result = r.json()

    print(f"\n   Confidence  : {result.get('confidence', 0):.0%}")
    print(f"   Agents used : {', '.join(result.get('agents_invoked', []))}")
    print(f"   Audit       : {result.get('audit', {}).get('verdict', '?')}")

    explanation = result.get("explanation", {})
    if explanation:
        print_section("Offer Evaluation", explanation.get("summary", ""), indent=1)
        if explanation.get("confidence_note"):
            print(f"\n   Confidence note: {explanation['confidence_note']}")

    return result


async def main():
    print("=" * 64)
    print("  JOB GENIE — BRAIN DEMO")
    print("  Full end-to-end pipeline test")
    print("=" * 64)

    async with httpx.AsyncClient(headers=SERVICE_HEADERS) as client:
        if not await check_services(client):
            print("\n✗  Services are not running. Start them first:")
            print("   docker compose up -d")
            sys.exit(1)

        await step_ingest_resume(client)
        await asyncio.sleep(1)  # Allow embedding task to start

        await step_fetch_dna(client)
        await step_career_map(client)
        await step_skill_gap(client)
        await step_offer_eval(client)

    print("\n" + "=" * 64)
    print("  Demo complete. The Brain is working.")
    print("=" * 64)


if __name__ == "__main__":
    asyncio.run(main())
