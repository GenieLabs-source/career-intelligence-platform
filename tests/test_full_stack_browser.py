from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import struct
import time
from urllib.request import Request, urlopen
from uuid import UUID

import pytest


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_FULL_STACK_BROWSER_TESTS") != "1",
    reason="Set RUN_FULL_STACK_BROWSER_TESTS=1 after starting the Docker test stack",
)


def _local_setting(name: str, default: str) -> str:
    value = os.environ.get(name)
    if value:
        return value
    env_path = Path(__file__).resolve().parents[1] / ".env"
    if env_path.exists():
        for raw_line in env_path.read_text().splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, configured = line.split("=", 1)
            if key.strip() == name:
                return configured.split(" #", 1)[0].strip() or default
    return default


async def _clean_postgres_test_data(person_id: str | None = None) -> None:
    asyncpg = pytest.importorskip("asyncpg")
    connection = await asyncpg.connect(
        host=_local_setting("POSTGRES_HOST", "127.0.0.1"),
        port=int(_local_setting("POSTGRES_HOST_PORT", "5435")),
        user=_local_setting("POSTGRES_USER", "brain"),
        password=_local_setting("POSTGRES_PASSWORD", "brainsecret"),
        database=_local_setting("POSTGRES_DB", "brain"),
    )
    try:
        if person_id:
            await connection.execute(
                "DELETE FROM discovered_jobs WHERE person_id = $1",
                person_id,
            )
            for table in (
                "event_log",
                "episodic_memory",
                "semantic_memory",
                "behavioral_memory",
                "consent_records",
            ):
                await connection.execute(
                    f'DELETE FROM "{table}" WHERE person_id = $1',
                    person_id,
                )
    finally:
        await connection.close()


async def _postgres_test_row_count(person_id: str) -> int:
    asyncpg = pytest.importorskip("asyncpg")
    connection = await asyncpg.connect(
        host=_local_setting("POSTGRES_HOST", "127.0.0.1"),
        port=int(_local_setting("POSTGRES_HOST_PORT", "5435")),
        user=_local_setting("POSTGRES_USER", "brain"),
        password=_local_setting("POSTGRES_PASSWORD", "brainsecret"),
        database=_local_setting("POSTGRES_DB", "brain"),
    )
    try:
        total = 0
        for table in (
            "discovered_jobs",
            "event_log",
            "episodic_memory",
            "semantic_memory",
            "behavioral_memory",
            "consent_records",
        ):
            total += int(await connection.fetchval(
                f'SELECT COUNT(*) FROM "{table}" WHERE person_id = $1',
                person_id,
            ))
        return total
    finally:
        await connection.close()


def _clean_neo4j_test_data(person_id: str) -> None:
    neo4j = pytest.importorskip("neo4j")
    uri = _local_setting("NEO4J_URI", "bolt://127.0.0.1:7687")
    if "neo4j:7687" in uri:
        uri = "bolt://127.0.0.1:7687"
    driver = neo4j.GraphDatabase.driver(
        uri,
        auth=(
            _local_setting("NEO4J_USER", "neo4j"),
            _local_setting("NEO4J_PASSWORD", "brainsecret"),
        ),
    )
    try:
        with driver.session() as session:
            session.run(
                """
                MATCH (p:Person {id: $person_id})
                OPTIONAL MATCH (p)-[:HELD_ROLE]->(r:Role)
                OPTIONAL MATCH (r)-[:HAS_ACHIEVEMENT]->(a:Achievement)
                OPTIONAL MATCH (p)-[:EARNED_DEGREE]->(d:Degree)
                WITH p, [node IN collect(DISTINCT r) + collect(DISTINCT a) +
                         collect(DISTINCT d) WHERE node IS NOT NULL] AS owned
                FOREACH (node IN owned | DETACH DELETE node)
                DETACH DELETE p
                """,
                person_id=person_id,
            ).consume()
            session.run(
                "MATCH (node) WHERE node.person_id = $person_id DETACH DELETE node",
                person_id=person_id,
            ).consume()
    finally:
        driver.close()


def _neo4j_test_graph_counts(person_id: str) -> dict[str, int]:
    neo4j = pytest.importorskip("neo4j")
    uri = _local_setting("NEO4J_URI", "bolt://127.0.0.1:7687")
    if "neo4j:7687" in uri:
        uri = "bolt://127.0.0.1:7687"
    driver = neo4j.GraphDatabase.driver(
        uri,
        auth=(
            _local_setting("NEO4J_USER", "neo4j"),
            _local_setting("NEO4J_PASSWORD", "brainsecret"),
        ),
    )
    try:
        with driver.session() as session:
            row = session.run(
                """
                MATCH (p:Person {id: $person_id})
                OPTIONAL MATCH path=(p)-[*0..2]->(node)
                WITH collect(DISTINCT node) AS nodes, collect(path) AS paths
                UNWIND paths AS path
                UNWIND CASE
                  WHEN size(relationships(path)) = 0 THEN [null]
                  ELSE relationships(path)
                END AS rel
                RETURN size(nodes) AS nodes,
                       count(DISTINCT rel) AS relationships
                """,
                person_id=person_id,
            ).single()
            if row is None:
                return {"nodes": 0, "relationships": 0}
            return {
                "nodes": int(row["nodes"]),
                "relationships": int(row["relationships"]),
            }
    finally:
        driver.close()


def _neo4j_resume_integrity(person_id: str) -> dict[str, int | str]:
    neo4j = pytest.importorskip("neo4j")
    uri = _local_setting("NEO4J_URI", "bolt://127.0.0.1:7687")
    if "neo4j:7687" in uri:
        uri = "bolt://127.0.0.1:7687"
    driver = neo4j.GraphDatabase.driver(
        uri,
        auth=(
            _local_setting("NEO4J_USER", "neo4j"),
            _local_setting("NEO4J_PASSWORD", "brainsecret"),
        ),
    )
    try:
        with driver.session() as session:
            row = session.run(
                """
                MATCH (p:Person {id: $person_id})
                OPTIONAL MATCH path=(p)-[*0..2]->(node)
                WITH p, collect(DISTINCT node) AS nodes, collect(path) AS paths
                UNWIND paths AS path
                UNWIND CASE
                  WHEN size(relationships(path)) = 0 THEN [null]
                  ELSE relationships(path)
                END AS rel
                WITH p, nodes, [item IN collect(DISTINCT rel)
                                WHERE item IS NOT NULL] AS rels
                WITH p,
                     [item IN nodes WHERE item:Role OR item:Achievement
                       OR item:Degree OR item:AdditionalEvidence
                       OR item:ResumeSource] AS resume_nodes,
                     [item IN rels WHERE type(item) IN [
                       'HELD_ROLE', 'EARNED_DEGREE', 'HAS_EDUCATION',
                       'HAS_SKILL', 'HAS_CERTIFICATION',
                       'HAS_ADDITIONAL_EVIDENCE', 'HAS_RESUME_SOURCE'
                     ]] AS resume_rels
                RETURN p.current_resume_fingerprint AS current_fingerprint,
                       p.current_resume_upload_order AS current_upload_order,
                       p.latest_resume_upload_order AS latest_upload_order,
                       head([item IN resume_nodes WHERE item:ResumeSource |
                         item.upload_order]) AS source_upload_order,
                       head([item IN resume_rels
                         WHERE type(item) = 'HAS_RESUME_SOURCE' |
                         item.upload_order]) AS relationship_upload_order,
                       size([item IN resume_nodes
                         WHERE coalesce(item.resume_fingerprint, '')
                           <> p.current_resume_fingerprint]) AS stale_nodes,
                       size([item IN resume_rels
                         WHERE coalesce(item.resume_fingerprint, '')
                           <> p.current_resume_fingerprint]) AS stale_relationships,
                       size([item IN resume_nodes WHERE item:ResumeSource])
                         AS resume_sources
                """,
                person_id=person_id,
            ).single()
            if row is None:
                return {
                    "current_fingerprint": "",
                    "current_upload_order": 0,
                    "latest_upload_order": 0,
                    "source_upload_order": 0,
                    "relationship_upload_order": 0,
                    "stale_nodes": 0,
                    "stale_relationships": 0,
                    "resume_sources": 0,
                }
            return {
                "current_fingerprint": str(row["current_fingerprint"] or ""),
                "current_upload_order": int(row["current_upload_order"] or 0),
                "latest_upload_order": int(row["latest_upload_order"] or 0),
                "source_upload_order": int(row["source_upload_order"] or 0),
                "relationship_upload_order": int(
                    row["relationship_upload_order"] or 0
                ),
                "stale_nodes": int(row["stale_nodes"]),
                "stale_relationships": int(row["stale_relationships"]),
                "resume_sources": int(row["resume_sources"]),
            }
    finally:
        driver.close()


def _provider_requests(url: str) -> list[dict]:
    token = os.environ.get("TEST_PROVIDER_INSPECTION_TOKEN", "")
    request = Request(
        url,
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )
    with urlopen(request, timeout=5) as response:
        return json.load(response)["requests"]


def _png_dimensions(path: Path) -> tuple[int, int]:
    payload = path.read_bytes()
    assert payload.startswith(b"\x89PNG\r\n\x1a\n")
    return struct.unpack(">II", payload[16:24])


@pytest.mark.parametrize(
    (
        "scenario",
        "resume_filename",
        "expected_title",
        "expected_skill_terms",
        "expected_score",
        "expected_tier",
        "expected_prompt_evidence",
        "replacement_resume_filename",
        "replacement_expected_title",
    ),
    [
        pytest.param(
            "backend",
            "01-senior-backend-engineer.docx",
            "Senior Backend Engineer",
            ("Python", "FastAPI"),
            50,
            "Weak",
            "Improved API latency by 38",
            "02-growth-product-manager.docx",
            "Principal Product Manager",
            id="aligned-backend-resume",
        ),
        pytest.param(
            "product-management",
            "02-growth-product-manager.docx",
            "Principal Product Manager",
            ("product management", "research"),
            13,
            "Weak",
            "Improved activation by 24",
            "01-senior-backend-engineer.docx",
            "Senior Backend Engineer",
            id="unrelated-product-manager-resume",
        ),
    ],
)
@pytest.mark.parametrize(
    ("viewport_name", "viewport"),
    [
        pytest.param("desktop", {"width": 1280, "height": 900}, id="desktop"),
        pytest.param("mobile", {"width": 390, "height": 844}, id="mobile"),
    ],
)
def test_real_ui_resume_upload_and_career_dna_match_through_configured_provider(
    scenario: str,
    resume_filename: str,
    expected_title: str,
    expected_skill_terms: tuple[str, ...],
    expected_score: int,
    expected_tier: str,
    expected_prompt_evidence: str,
    replacement_resume_filename: str,
    replacement_expected_title: str,
    viewport_name: str,
    viewport: dict[str, int],
):
    sync_api = pytest.importorskip("playwright.sync_api")
    expected_provider = os.environ.get("EXPECTED_TEST_PROVIDER", "openai_compatible")
    expected_match_model = os.environ.get("EXPECTED_MATCH_MODEL")
    requests_url = os.environ.get(
        "TEST_PROVIDER_REQUESTS_URL",
        "http://127.0.0.1:8099/requests",
    )
    initial_request_count = len(_provider_requests(requests_url))
    screenshot_dir = Path(__file__).resolve().parents[1] / "testruns" / "provider-portability"
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    scenario_suffix = "" if scenario == "backend" else f"-{scenario}"
    viewport_suffix = "" if viewport_name == "desktop" else "-mobile"
    screenshot_path = screenshot_dir / (
        f"full-stack-{expected_provider}{scenario_suffix}{viewport_suffix}.png"
    )
    profile_screenshot_path = screenshot_dir / (
        f"full-stack-{expected_provider}{scenario_suffix}-profile{viewport_suffix}.png"
    )
    replacement_screenshot_path = screenshot_dir / (
        f"full-stack-{expected_provider}{scenario_suffix}-replacement-profile"
        f"{viewport_suffix}.png"
    )
    coaching_screenshot_path = screenshot_dir / (
        f"full-stack-{expected_provider}-coaching{viewport_suffix}.png"
    )
    interview_screenshot_path = screenshot_dir / (
        f"full-stack-{expected_provider}-interview{viewport_suffix}.png"
    )
    roadmap_screenshot_path = screenshot_dir / (
        f"full-stack-{expected_provider}-roadmap{viewport_suffix}.png"
    )
    insights_screenshot_path = screenshot_dir / (
        f"full-stack-{expected_provider}-insights{viewport_suffix}.png"
    )
    deletion_screenshot_path = screenshot_dir / (
        f"full-stack-{expected_provider}{scenario_suffix}-deletion{viewport_suffix}.png"
    )
    resume_path = (
        Path(__file__).resolve().parents[1]
        / "test-resumes"
        / resume_filename
    )
    replacement_resume_path = (
        Path(__file__).resolve().parents[1]
        / "test-resumes"
        / replacement_resume_filename
    )
    unique_email = (
        f"browser.portability.{expected_provider}.{scenario}.{time.time_ns()}@example.com"
    )
    person_id = None
    result = None
    persisted_match = None
    match_api_result = None
    profile_result = None
    coaching_result = None
    interview_result = None
    insights_result = None
    roadmap_api_result = None
    repeat_upload_result = None
    repeat_upload_provider_requests = None
    graph_counts_before_repeat_upload = None
    graph_counts_after_repeat_upload = None
    replacement_upload_result = None
    restored_upload_result = None
    same_control_repeat_result = None
    graph_counts_after_restore = None
    action_layout = None
    match_provider_call_count = None
    deletion_result = None
    deletion_ui_result = None
    deletion_postgres_rows = None
    deletion_neo4j_graph = None
    page_errors: list[str] = []
    console_errors: list[str] = []
    request_errors: list[str] = []
    response_errors: list[str] = []
    first_party_origins = (
        "http://127.0.0.1:3000/",
        "http://localhost:3000/",
        "http://localhost:8000/",
        "http://localhost:8001/",
    )

    def record_console_error(message):
        if message.type != "error":
            return
        location = message.location or {}
        source_url = location.get("url", "")
        if source_url and not source_url.startswith(first_party_origins):
            return
        console_errors.append(
            f"{source_url or 'inline'}: {message.text}"
        )

    def await_resume_profile_refresh(page):
        refresh_result = page.evaluate(
            """
            async () => {
              if (_resumeUploadPromise) await _resumeUploadPromise;
              const pendingRefresh = _resumeProfileRefreshPromise;
              const profile = pendingRefresh ? await pendingRefresh : _careerDNAProfile;
              return {
                loaded: Boolean(profile),
                error: _careerDNAProfileError || ''
              };
            }
            """
        )
        assert refresh_result["loaded"] is True, refresh_result
        assert refresh_result["error"] == "", refresh_result

    asyncio.run(_clean_postgres_test_data())

    try:
        with sync_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport=viewport)
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.on("console", record_console_error)
            page.on(
                "requestfailed",
                lambda request: request_errors.append(
                    f"{request.method} {request.url}: {request.failure}"
                )
                if request.url.startswith(first_party_origins)
                else None,
            )
            page.on(
                "response",
                lambda response: response_errors.append(
                    f"{response.status} {response.request.method} {response.url}"
                )
                if response.status >= 400
                and response.url.startswith(first_party_origins)
                else None,
            )
            try:
                page.goto("http://127.0.0.1:3000/index.html", wait_until="domcontentloaded")

                page.get_by_role("button", name="Sign in").first.click()
                page.locator("#auth-email").fill(unique_email)
                page.locator("#auth-pass").fill("provider-portability-test")
                page.locator("#page-auth button.btn-primary").click()
                person_id = page.evaluate("() => _personId()")
                page.locator("#page-role .ws-card", has_text="Job Seeker").get_by_role(
                    "button",
                    name="Get Started",
                ).click()
                page.locator("#target-role-input").fill("Senior Backend Platform Engineer")
                page.locator("#jf-chips .jf-chip", has_text="Software Engineering").click()
                page.locator("#loc-chips .jf-chip", has_text="Remote").click()
                page.locator("#page-ob1 button", has_text="Continue").click()
                page.locator("#resume-file").set_input_files(str(resume_path))
                page.locator("#resume-upload-status").wait_for(state="visible", timeout=30_000)
                page.locator("#resume-upload-status").filter(has_text="Resume uploaded").wait_for(
                    state="visible",
                    timeout=30_000,
                )
                await_resume_profile_refresh(page)
                with page.expect_response(
                    lambda response: response.url.endswith("/jobs/scrape-for-person")
                    and response.request.method == "POST",
                    timeout=30_000,
                ) as scrape_response_info:
                    page.locator("#ob2-submit-btn").click()
                assert scrape_response_info.value.ok
                page.locator("#page-app").wait_for(state="visible")

                page.locator("#nav-resume").click()
                page.locator("#career-dna-request-state").filter(
                    has_text="Career DNA loaded"
                ).wait_for(state="visible", timeout=30_000)
                profile_result = page.evaluate(
                    """
                    () => {
                      const profile = _careerDNAProfile || {};
                      const current = profile.summary?.current_role
                        || profile.roles?.find(role => role.is_current)
                        || profile.roles?.[0]
                        || {};
                      return {
                        completeness: profile.completeness_pct,
                        currentTitle: current.title_canonical || current.title || current.title_raw || '',
                        skills: (profile.skills || []).map(skill => skill.name || skill.display_name || ''),
                        roleCount: (profile.roles || []).length,
                        achievementCount: (profile.achievements || []).length,
                        additionalEvidenceCount: (profile.additional_evidence || []).length,
                        additionalEvidence: profile.additional_evidence || [],
                        text: document.getElementById('section-resume')?.innerText || '',
                        completenessText: document.getElementById('dna-completeness')?.textContent || '',
                        experienceText: document.getElementById('dna-experience')?.textContent || '',
                        experienceBasis: document.getElementById('dna-experience')?.title || '',
                        activeNavIds: [...document.querySelectorAll('#page-app [id^="nav-"].active')]
                          .map(node => node.id),
                        scrollWidth: document.documentElement.scrollWidth,
                        viewportWidth: window.innerWidth
                      };
                    }
                    """
                )
                assert profile_result["currentTitle"] == expected_title
                profile_skills = " ".join(profile_result["skills"]).lower()
                assert all(term.lower() in profile_skills for term in expected_skill_terms)
                assert profile_result["roleCount"] > 0
                assert profile_result["achievementCount"] > 0
                assert profile_result["completenessText"] == f"{profile_result['completeness']}%"
                assert profile_result["experienceText"] != "Unknown"
                assert profile_result["experienceBasis"] == (
                    "Calculated from non-overlapping role date ranges"
                )
                assert profile_result["activeNavIds"] == ["nav-resume"]
                assert expected_prompt_evidence in profile_result["text"]
                if profile_result["additionalEvidenceCount"]:
                    displayable_evidence = [
                        item.get("text") or item.get("reason") or item.get("category")
                        for item in profile_result["additionalEvidence"]
                    ]
                    assert any(
                        value and str(value) in profile_result["text"]
                        for value in displayable_evidence
                    )
                else:
                    assert "No certifications, proof of work, or additional evidence" in (
                        profile_result["text"]
                    )
                    assert profile_result["additionalEvidenceCount"] == 0
                assert "ATS Score" not in profile_result["text"]
                assert profile_result["scrollWidth"] <= profile_result["viewportWidth"] + 1
                page.screenshot(path=str(profile_screenshot_path))

                graph_counts_before_repeat_upload = _neo4j_test_graph_counts(person_id)
                repeat_provider_count_before = len(_provider_requests(requests_url))
                with page.expect_response(
                    lambda response: response.url.endswith(
                        "/career-dna/ingest/resume/upload"
                    )
                    and response.request.method == "POST",
                    timeout=30_000,
                ) as repeat_upload_response_info:
                    page.locator("#resume-upload-2").set_input_files(str(resume_path))
                repeat_upload_response = repeat_upload_response_info.value
                assert repeat_upload_response.ok
                repeat_upload_result = repeat_upload_response.json()
                page.locator("#resume-page-status").filter(
                    has_text="Resume uploaded"
                ).wait_for(state="visible", timeout=30_000)
                await_resume_profile_refresh(page)
                graph_counts_after_repeat_upload = _neo4j_test_graph_counts(person_id)
                repeat_upload_provider_requests = _provider_requests(requests_url)[
                    repeat_provider_count_before:
                ]
                assert repeat_upload_result["reused_snapshot"] is True
                assert repeat_upload_result["graph_status"] == "unchanged"
                assert repeat_upload_result["nodes_created"] == 0
                assert repeat_upload_result["edges_created"] == 0
                assert type(repeat_upload_result["upload_order"]) is int
                assert repeat_upload_result["upload_order"] >= 2
                assert graph_counts_after_repeat_upload == graph_counts_before_repeat_upload
                assert not any(
                    "structured résumé extraction agent"
                    in request.get("prompt", "").lower()
                    for request in repeat_upload_provider_requests
                )

                page.locator("#nav-discover").click()

                ask_coach = page.get_by_role("button", name="Ask Coach").first
                ask_coach.wait_for(state="visible", timeout=90_000)
                action_layout = page.evaluate(
                    """
                    () => {
                      const action = [...document.querySelectorAll('.jc-btn-secondary')]
                        .find(el => el.textContent.includes('Ask Coach'))?.getBoundingClientRect();
                      const match = document.querySelector('.jc-match')?.getBoundingClientRect();
                      if (!action || !match) return null;
                      const overlaps = !(
                        action.right <= match.left || action.left >= match.right ||
                        action.bottom <= match.top || action.top >= match.bottom
                      );
                      return {
                        overlaps,
                        actionLeft: action.left,
                        actionRight: action.right,
                        viewportWidth: window.innerWidth
                      };
                    }
                    """
                )
                persisted_match = page.evaluate(
                    """
                    async () => {
                      const personId = _personId();
                      const response = await fetch(
                        `${DAPI}/jobs/discovered?person_id=${encodeURIComponent(personId)}&limit=50&min_score=0`
                      );
                      const payload = await response.json();
                      const saved = payload.jobs?.[0] || {};
                      const visible = _discoveredJobs[0] || {};
                      return {
                        responseOk: response.ok,
                        savedScore: saved.match_score,
                        savedSource: saved.match_source,
                        savedCoverage: saved.evidence_coverage,
                        visibleScore: visible.match,
                        visibleSource: visible.match_source,
                        visibleCoverage: visible.evidence_coverage
                      };
                    }
                    """
                )
                match_provider_request_count_before = len(
                    _provider_requests(requests_url)
                )
                with page.expect_response(
                    lambda response: response.url.endswith("/brain/invoke")
                    and response.request.method == "POST",
                    timeout=30_000,
                ) as match_response_info:
                    ask_coach.click()
                match_api_result = match_response_info.value.json()
                match_provider_call_count = (
                    len(_provider_requests(requests_url))
                    - match_provider_request_count_before
                )
                page.locator("#modal-overlay").wait_for(state="visible", timeout=30_000)

                result = page.evaluate(
                    """
                    async () => {
                      const healthResponse = await fetch(`${BAPI}/health`);
                      const health = await healthResponse.json();
                      return {
                        health,
                        prefs: JSON.parse(localStorage.getItem('jg_prefs') || '{}'),
                        personId: _personId(),
                        discoveredJobCount: _discoveredJobs.length,
                        discoveredJobSource: _discoveredJobs[0]?.source || '',
                        discoveredJobPersonId: _discoveredJobs[0]?.personId || '',
                        displayedJobScore: _discoveredJobs[0]?.match,
                        displayedJobAiScored: _discoveredJobs[0]?.aiScored,
                        firstJobCardText: document.querySelector('.jc-card')?.textContent || '',
                        uploadStatus: document.getElementById('resume-upload-status')?.textContent || '',
                        modalText: document.getElementById('modal-content')?.textContent || '',
                        modalDisplay: document.getElementById('modal-overlay')?.style.display || '',
                        progressToastCount: document.querySelectorAll('.toast').length,
                        healthText: JSON.stringify(health)
                      };
                    }
                    """,
                )

                layout = page.evaluate(
                    """
                    () => {
                      const rect = document.getElementById('modal-box').getBoundingClientRect();
                      return {
                        left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom,
                        width: window.innerWidth, height: window.innerHeight,
                        scrollWidth: document.documentElement.scrollWidth
                      };
                    }
                    """
                )
                page.screenshot(path=str(screenshot_path))

                if scenario == "backend":
                    page.evaluate("closeModal()")
                    page.locator("#nav-coach").click()
                    page.locator("#subtab-brain").click()

                    page.locator("#brain-input").fill(
                        "How should I use my latency evidence to prepare for Staff Engineer scope?"
                    )
                    with page.expect_response(
                        lambda response: response.url.endswith("/brain/invoke")
                        and response.request.method == "POST"
                        and response.request.post_data_json.get("request_type") == "mentor_session",
                        timeout=90_000,
                    ) as mentor_response_info:
                        page.locator("#brain-input").press("Enter")
                    assert mentor_response_info.value.ok
                    page.locator("#brain-chat").filter(
                        has_text="lead with the Python platform work"
                    ).wait_for(timeout=90_000)

                    page.locator("#brain-input").fill(
                        "Which cross-team evidence should I add next?"
                    )
                    with page.expect_response(
                        lambda response: response.url.endswith("/brain/invoke")
                        and response.request.method == "POST"
                        and response.request.post_data_json.get("request_type") == "mentor_session",
                        timeout=90_000,
                    ) as second_mentor_response_info:
                        page.locator("#brain-input").press("Enter")
                    second_mentor_response = second_mentor_response_info.value
                    assert second_mentor_response.ok, (
                        f"Second mentor turn returned HTTP {second_mentor_response.status}: "
                        f"{second_mentor_response.text()}"
                    )
                    second_visible_response = page.locator(
                        "#brain-chat .bubble-brain",
                        has_text="Add one cross-team platform initiative",
                    )
                    second_visible_response.wait_for(state="visible", timeout=90_000)
                    page.locator(
                        "#brain-chat .bubble-user",
                        has_text="Which cross-team evidence should I add next?",
                    ).wait_for(state="visible")
                    coaching_visible = page.evaluate(
                        """
                        () => {
                          const saved = JSON.parse(
                            localStorage.getItem(`jg_brain_session_${_personId()}`) || '{}'
                          );
                          const firstResponses = [...document.querySelectorAll('#brain-chat .bubble-brain')]
                            .filter(node => node.textContent.includes('lead with the Python platform work'));
                          const contextualResponses = [...document.querySelectorAll('#brain-chat .bubble-brain')]
                            .filter(node => node.textContent.includes('Add one cross-team platform initiative'));
                          return {
                            text: document.getElementById('brain-chat')?.innerText || '',
                            firstResponseCount: firstResponses.length,
                            contextualResponseCount: contextualResponses.length,
                            turns: saved.turns || [],
                            scrollWidth: document.documentElement.scrollWidth,
                            viewportWidth: window.innerWidth
                          };
                        }
                        """
                    )
                    assert coaching_visible["firstResponseCount"] == 1
                    assert coaching_visible["contextualResponseCount"] == 1
                    assert "Which cross-team evidence should I add next?" in coaching_visible["text"]
                    assert len(coaching_visible["turns"]) == 4
                    assert coaching_visible["turns"][2]["content"] == (
                        "Which cross-team evidence should I add next?"
                    )
                    assert coaching_visible["scrollWidth"] <= coaching_visible["viewportWidth"] + 1
                    page.screenshot(path=str(coaching_screenshot_path))

                    page.locator("#subtab-interview").click()
                    page.locator("#ip-role").select_option(label="Software Engineer")
                    page.locator("#ip-type").select_option(label="Technical")
                    with page.expect_response(
                        lambda response: response.url.endswith("/candidate/interview-focus")
                        and response.request.method == "POST",
                        timeout=90_000,
                    ) as focus_response_info:
                        page.get_by_role("button", name="Start Practice").click()
                    assert focus_response_info.value.ok
                    page.locator("#ip-chat").filter(
                        has_text="How did you diagnose and reduce API latency by 38%?"
                    ).wait_for(timeout=90_000)
                    page.locator("#ip-input-row").wait_for(state="visible")
                    page.locator("#ip-input").fill(
                        "I profiled the hot path, changed caching, and reduced p95 latency by 38%."
                    )
                    with page.expect_response(
                        lambda response: response.url.endswith("/brain/invoke")
                        and response.request.method == "POST"
                        and response.request.post_data_json.get("request_type") == "interview_prep",
                        timeout=90_000,
                    ) as feedback_response_info:
                        page.locator("#ip-input").press("Enter")
                    assert feedback_response_info.value.ok
                    page.locator("#ip-chat").filter(
                        has_text="gives a measurable outcome"
                    ).wait_for(timeout=90_000)
                    interview_result = page.evaluate(
                        """
                        () => {
                          const chat = document.getElementById('ip-chat');
                          const inputRow = document.getElementById('ip-input-row');
                          return {
                            text: chat?.innerText || '',
                            inputRowDisplay: inputRow ? getComputedStyle(inputRow).display : '',
                            chatRight: chat?.getBoundingClientRect().right || 0,
                            scrollWidth: document.documentElement.scrollWidth,
                            viewportWidth: window.innerWidth
                          };
                        }
                        """
                    )
                    assert "How did you diagnose and reduce API latency by 38%?" in (
                        interview_result["text"]
                    )
                    assert "gives a measurable outcome" in interview_result["text"]
                    assert interview_result["inputRowDisplay"] == "flex"
                    assert interview_result["chatRight"] <= interview_result["viewportWidth"] + 1
                    assert interview_result["scrollWidth"] <= interview_result["viewportWidth"] + 1
                    page.screenshot(path=str(interview_screenshot_path))

                    page.locator("#subtab-roadmap").click()
                    with page.expect_response(
                        lambda response: response.url.endswith("/candidate/career-intelligence")
                        and response.request.method == "POST",
                        timeout=120_000,
                    ) as roadmap_response_info:
                        page.get_by_role("button", name="Generate My Roadmap").click()
                    assert roadmap_response_info.value.ok
                    roadmap_api_result = roadmap_response_info.value.json()
                    for analysis_name in (
                        "career_map",
                        "salary_intelligence",
                        "alternate_paths",
                    ):
                        assert not roadmap_api_result.get(analysis_name, {}).get("error"), (
                            analysis_name,
                            roadmap_api_result,
                        )
                    page.locator("#roadmap-content").filter(
                        has_text="Career Path"
                    ).wait_for(timeout=120_000)
                    page.locator("#roadmap-content").filter(
                        has_text="Salary Intelligence"
                    ).wait_for(timeout=120_000)
                    page.locator("#roadmap-content").filter(
                        has_text="Alternate Paths"
                    ).wait_for(timeout=120_000)
                    page.screenshot(path=str(roadmap_screenshot_path))

                    coaching_result = page.evaluate(
                        """
                        () => {
                              const saved = JSON.parse(
                                localStorage.getItem(`jg_brain_session_${_personId()}`) || '{}'
                              );
                              const roadmap = document.getElementById('roadmap-content');
                              const sidebar = document.querySelector('#page-app > div:first-child');
                              const roadmapCard = document.querySelector('#sub-panel-roadmap .card');
                              const tabs = [...document.querySelectorAll('#app-subtabs .sub-tab')];
                              const userName = document.getElementById('app-name');
                              const signOut = [...sidebar.querySelectorAll('.nav-item')]
                                .find(item => item.textContent.includes('Sign out'));
                              const signOutRect = signOut?.getBoundingClientRect();
                              return {
                                brainText: document.getElementById('brain-chat')?.innerText || '',
                                interviewText: document.getElementById('ip-chat')?.innerText || '',
                            roadmapText: roadmap?.innerText || '',
                            sessionId: saved.id || '',
                            sessionTurns: saved.turns || [],
                                inputRowDisplay: getComputedStyle(document.getElementById('ip-input-row')).display,
                                scrollWidth: document.documentElement.scrollWidth,
                                viewportWidth: window.innerWidth,
                                roadmapRight: roadmap?.getBoundingClientRect().right || 0,
                                roadmapCardTop: roadmapCard?.getBoundingClientRect().top || 0,
                                sidebarHeight: sidebar?.getBoundingClientRect().height || 0,
                                tabsInViewport: tabs.length === 4 && tabs.every(tab => {
                                  const rect = tab.getBoundingClientRect();
                                  return rect.left >= 0 && rect.right <= window.innerWidth + 1;
                                }),
                                userNameOverflow: userName
                                  ? getComputedStyle(userName).textOverflow
                                  : '',
                                signOutVisible: signOut
                                  ? getComputedStyle(signOut).display !== 'none'
                                  : false,
                                signOutRight: signOutRect?.right || 0
                              };
                        }
                        """
                    )

                    page.locator("#nav-insights").click()
                    page.locator("#insights-request-state").filter(
                        has_text="Insights loaded"
                    ).wait_for(state="visible", timeout=30_000)
                    insights_result = page.evaluate(
                        """
                        () => ({
                          state: document.getElementById('insights-request-state')?.innerText || '',
                          jobsCount: document.getElementById('insight-jobs-count')?.textContent || '',
                          applicationsCount: document.getElementById('insight-applications-count')?.textContent || '',
                          profileState: document.getElementById('insight-profile-state')?.textContent || '',
                          profileText: document.getElementById('insight-profile-summary')?.innerText || '',
                          activeNavIds: [...document.querySelectorAll('#page-app [id^="nav-"].active')]
                            .map(node => node.id),
                          scrollWidth: document.documentElement.scrollWidth,
                          viewportWidth: window.innerWidth
                        })
                        """
                    )
                    assert insights_result["activeNavIds"] == ["nav-insights"]
                    assert insights_result["jobsCount"] != "Unknown"
                    assert insights_result["applicationsCount"] != "Unknown"
                    assert insights_result["profileState"] != "Unknown"
                    assert expected_title in insights_result["profileText"]
                    assert insights_result["scrollWidth"] <= insights_result["viewportWidth"] + 1
                    page.screenshot(path=str(insights_screenshot_path))

                page.evaluate("closeModal()")
                page.locator("#nav-resume").click()
                with page.expect_response(
                    lambda response: response.url.endswith(
                        "/career-dna/ingest/resume/upload"
                    )
                    and response.request.method == "POST",
                    timeout=30_000,
                ) as replacement_upload_response_info:
                    page.locator("#resume-upload-2").set_input_files(
                        str(replacement_resume_path)
                    )
                replacement_upload_response = replacement_upload_response_info.value
                assert replacement_upload_response.ok
                replacement_upload_result = replacement_upload_response.json()
                assert replacement_upload_result["reused_snapshot"] is False
                assert replacement_upload_result["graph_status"] == "committed"
                assert (
                    replacement_upload_result["upload_order"]
                    > repeat_upload_result["upload_order"]
                )
                await_resume_profile_refresh(page)
                page.wait_for_function(
                    """
                    expectedTitle => {
                      const profile = _careerDNAProfile || {};
                      const current = profile.summary?.current_role
                        || profile.roles?.find(role => role.is_current)
                        || profile.roles?.[0]
                        || {};
                      return (current.title_canonical || current.title || current.title_raw || '')
                        === expectedTitle;
                    }
                    """,
                    arg=replacement_expected_title,
                    timeout=30_000,
                )
                page.screenshot(path=str(replacement_screenshot_path))
                replacement_integrity = _neo4j_resume_integrity(person_id)
                assert replacement_integrity == {
                    "current_fingerprint": replacement_upload_result["resume_fingerprint"],
                    "current_upload_order": replacement_upload_result["upload_order"],
                    "latest_upload_order": replacement_upload_result["upload_order"],
                    "source_upload_order": replacement_upload_result["upload_order"],
                    "relationship_upload_order": replacement_upload_result["upload_order"],
                    "stale_nodes": 0,
                    "stale_relationships": 0,
                    "resume_sources": 1,
                }

                with page.expect_response(
                    lambda response: response.url.endswith(
                        "/career-dna/ingest/resume/upload"
                    )
                    and response.request.method == "POST",
                    timeout=30_000,
                ) as restored_upload_response_info:
                    page.locator("#resume-upload-2").set_input_files(str(resume_path))
                restored_upload_response = restored_upload_response_info.value
                assert restored_upload_response.ok
                restored_upload_result = restored_upload_response.json()
                assert restored_upload_result["reused_snapshot"] is False
                assert restored_upload_result["graph_status"] == "committed"
                assert (
                    restored_upload_result["upload_order"]
                    > replacement_upload_result["upload_order"]
                )
                await_resume_profile_refresh(page)
                page.wait_for_function(
                    """
                    expectedTitle => {
                      const profile = _careerDNAProfile || {};
                      const current = profile.summary?.current_role
                        || profile.roles?.find(role => role.is_current)
                        || profile.roles?.[0]
                        || {};
                      return (current.title_canonical || current.title || current.title_raw || '')
                        === expectedTitle;
                    }
                    """,
                    arg=expected_title,
                    timeout=30_000,
                )
                restored_profile = page.evaluate(
                    """
                    () => {
                      const profile = _careerDNAProfile || {};
                      const current = profile.summary?.current_role
                        || profile.roles?.find(role => role.is_current)
                        || profile.roles?.[0]
                        || {};
                      return {
                        currentTitle: current.title_canonical || current.title
                          || current.title_raw || '',
                        roleTitles: (profile.roles || []).map(role =>
                          role.title_canonical || role.title || role.title_raw || ''
                        )
                      };
                    }
                    """
                )
                assert restored_profile["currentTitle"] == expected_title
                assert replacement_expected_title not in restored_profile["roleTitles"]
                graph_counts_after_restore = _neo4j_test_graph_counts(person_id)
                assert graph_counts_after_restore == graph_counts_before_repeat_upload
                restored_integrity = _neo4j_resume_integrity(person_id)
                assert restored_integrity == {
                    "current_fingerprint": restored_upload_result["resume_fingerprint"],
                    "current_upload_order": restored_upload_result["upload_order"],
                    "latest_upload_order": restored_upload_result["upload_order"],
                    "source_upload_order": restored_upload_result["upload_order"],
                    "relationship_upload_order": restored_upload_result["upload_order"],
                    "stale_nodes": 0,
                    "stale_relationships": 0,
                    "resume_sources": 1,
                }

                same_control_provider_count_before = len(
                    _provider_requests(requests_url)
                )
                with page.expect_response(
                    lambda response: response.url.endswith(
                        "/career-dna/ingest/resume/upload"
                    )
                    and response.request.method == "POST",
                    timeout=30_000,
                ) as same_control_repeat_response_info:
                    page.locator("#resume-upload-2").set_input_files(str(resume_path))
                same_control_repeat_response = same_control_repeat_response_info.value
                assert same_control_repeat_response.ok
                same_control_repeat_result = same_control_repeat_response.json()
                assert same_control_repeat_result["reused_snapshot"] is True
                assert same_control_repeat_result["graph_status"] == "unchanged"
                assert same_control_repeat_result["nodes_created"] == 0
                assert same_control_repeat_result["edges_created"] == 0
                assert (
                    same_control_repeat_result["upload_order"]
                    > restored_upload_result["upload_order"]
                )
                await_resume_profile_refresh(page)
                assert _neo4j_test_graph_counts(person_id) == graph_counts_after_restore
                assert _neo4j_resume_integrity(person_id) == {
                    **restored_integrity,
                    "current_upload_order": same_control_repeat_result["upload_order"],
                    "latest_upload_order": same_control_repeat_result["upload_order"],
                    "source_upload_order": same_control_repeat_result["upload_order"],
                    "relationship_upload_order": same_control_repeat_result["upload_order"],
                }
                same_control_provider_requests = _provider_requests(requests_url)[
                    same_control_provider_count_before:
                ]
                assert not any(
                    "structured résumé extraction agent"
                    in request.get("prompt", "").lower()
                    for request in same_control_provider_requests
                )
            finally:
                if person_id:
                    try:
                        page.evaluate(
                            """
                            () => {
                              closeModal();
                              showPage('page-app');
                              navTo('profile');
                            }
                            """
                        )
                        page.locator("#delete-my-data-button").wait_for(state="visible")
                        page.locator("#delete-my-data-button").click()
                        page.locator("#delete-data-confirmation-input").fill("DELETE")
                        assert page.locator("#confirm-delete-data-button").is_enabled()
                        with page.expect_response(
                            lambda response: response.url.endswith(
                                f"/user/{person_id}"
                            )
                            and response.request.method == "DELETE",
                            timeout=90_000,
                        ) as delete_response_info:
                            page.locator("#confirm-delete-data-button").click()
                        delete_response = delete_response_info.value
                        deletion_result = {
                            "ok": delete_response.ok,
                            "status": delete_response.status,
                            "body": delete_response.json(),
                        }
                        page.locator("#delete-data-success-view").wait_for(
                            state="visible",
                            timeout=90_000,
                        )
                        deletion_ui_result = page.evaluate(
                            """
                            () => ({
                              modalText: document.getElementById('modal-content')?.innerText || '',
                              authVisible: getComputedStyle(document.getElementById('page-auth')).display !== 'none',
                              localKeys: Object.keys(localStorage).filter(key => key.startsWith('jg_')),
                              sessionKeys: Object.keys(sessionStorage).filter(key => key.startsWith('jg_')),
                              userCleared: _user === null,
                              prefsCleared: Object.keys(_prefs).length === 0,
                              scrollWidth: document.documentElement.scrollWidth,
                              viewportWidth: window.innerWidth
                            })
                            """
                        )
                        assert deletion_result["ok"] is True, deletion_result
                        assert deletion_result["body"]["status"] == "deleted"
                        assert "Your data has been deleted" in deletion_ui_result["modalText"]
                        assert deletion_ui_result["authVisible"] is True
                        assert deletion_ui_result["localKeys"] == []
                        assert deletion_ui_result["sessionKeys"] == []
                        assert deletion_ui_result["userCleared"] is True
                        assert deletion_ui_result["prefsCleared"] is True
                        assert deletion_ui_result["scrollWidth"] <= (
                            deletion_ui_result["viewportWidth"] + 1
                        )
                        page.screenshot(path=str(deletion_screenshot_path))
                    except Exception as exc:
                        deletion_ui_result = {"error": str(exc)}
                        if not deletion_result or not deletion_result.get("ok"):
                            try:
                                deletion_result = page.evaluate(
                                    """
                                    async (personId) => {
                                      const response = await fetch(
                                        `${BAPI}/user/${encodeURIComponent(personId)}`,
                                        {method: 'DELETE'}
                                      );
                                      const body = await response.json().catch(() => ({}));
                                      return {ok: response.ok, status: response.status, body};
                                    }
                                    """,
                                    person_id,
                                )
                            except Exception:
                                pass
                browser.close()
    finally:
        try:
            if person_id:
                try:
                    deletion_postgres_rows = asyncio.run(
                        _postgres_test_row_count(person_id)
                    )
                    deletion_neo4j_graph = _neo4j_test_graph_counts(person_id)
                finally:
                    _clean_neo4j_test_data(person_id)
        finally:
            asyncio.run(_clean_postgres_test_data(person_id))

    assert result is not None
    assert UUID(result["personId"]).version == 4
    assert profile_result is not None
    assert repeat_upload_result is not None
    assert repeat_upload_provider_requests is not None
    assert graph_counts_before_repeat_upload is not None
    assert graph_counts_after_repeat_upload == graph_counts_before_repeat_upload
    assert replacement_upload_result is not None
    assert restored_upload_result is not None
    assert same_control_repeat_result is not None
    assert graph_counts_after_restore == graph_counts_before_repeat_upload
    assert persisted_match is not None
    assert match_api_result is not None
    assert action_layout is not None
    assert action_layout["overlaps"] is False
    assert action_layout["actionLeft"] >= 0
    assert action_layout["actionRight"] <= action_layout["viewportWidth"] + 1
    assert page_errors == []
    assert console_errors == []
    assert request_errors == []
    assert response_errors == []
    provider_requests = _provider_requests(requests_url)[initial_request_count:]
    match_requests = [
        request
        for request in provider_requests
        if "job match intelligence engine" in request.get("prompt", "").lower()
        and result["personId"].lower() in request.get("prompt", "").lower()
    ]

    assert result["health"]["llm_provider"] == expected_provider
    assert result["health"]["llm_provider_configured"] is True
    assert "api_key" not in result["healthText"].lower()
    assert "base_url" not in result["healthText"].lower()
    assert result["prefs"].get("resumeIngested") is True, result
    assert result["prefs"]["currentTitle"] == expected_title
    normalized_skills = " ".join(result["prefs"]["skills"]).lower()
    assert all(term.lower() in normalized_skills for term in expected_skill_terms)
    assert "Resume uploaded" in result["uploadStatus"]
    assert result["discoveredJobCount"] > 0
    assert result["discoveredJobSource"].startswith("ai:")
    assert result["discoveredJobPersonId"] == result["personId"]
    assert persisted_match["responseOk"] is True
    assert persisted_match["savedScore"] == expected_score
    assert persisted_match["savedSource"] == "brain"
    assert persisted_match["savedCoverage"]["percentage"] == 57
    assert persisted_match["visibleScore"] == expected_score
    assert persisted_match["visibleSource"] == "brain"
    assert persisted_match["visibleCoverage"]["percentage"] == 57
    assert result["displayedJobScore"] == expected_score
    assert result["displayedJobAiScored"] is True
    assert f"{expected_score}%" in result["firstJobCardText"]
    assert result["modalDisplay"] == "block"
    assert result["progressToastCount"] == 0
    assert "Career DNA Match" in result["modalText"]
    assert f"{expected_score}%" in result["modalText"]
    assert expected_tier in result["modalText"]
    assert "57% weighted evidence coverage" in result["modalText"]
    assert "Brain AI analysis is unavailable" not in result["modalText"]
    assert expected_provider.lower() not in result["modalText"].lower()
    assert match_provider_call_count is not None
    assert match_provider_call_count >= 5
    assert match_api_result["tokens_used"] == {
        "input": match_provider_call_count * 120,
        "output": match_provider_call_count * 80,
    }
    assert match_api_result["result"]["overall_score"] == expected_score
    assert match_api_result["result"]["tier"] == expected_tier
    assert match_api_result["result"]["evidence_coverage"]["percentage"] == 57
    audit_tokens = match_api_result["audit"]["tokens_used"]
    expected_audit_cost = (
        audit_tokens["input"] + (audit_tokens["output"] * 2)
    ) / 1_000_000
    total_tokens = match_api_result["tokens_used"]
    expected_total_cost = (
        total_tokens["input"] + (total_tokens["output"] * 2)
    ) / 1_000_000
    assert match_api_result["audit"]["cost_usd"] == pytest.approx(
        expected_audit_cost
    )
    assert match_api_result["cost_usd"] == pytest.approx(expected_total_cost)
    assert match_requests, "The visible match action did not reach the configured provider"
    discovery_requests = [
        request
        for request in provider_requests
        if "generate 15 realistic job listings" in request.get("prompt", "").lower()
        and result["personId"].lower() in request.get("prompt", "").lower()
    ]
    assert discovery_requests, "The browser flow did not execute person-scoped AI discovery"
    if expected_match_model:
        assert match_requests[-1]["model"] == expected_match_model
    assert expected_prompt_evidence in match_requests[-1]["prompt"]
    assert layout["left"] >= 0
    assert layout["right"] <= layout["width"] + 1
    assert layout["top"] >= 0
    assert layout["bottom"] <= layout["height"] + 1
    assert layout["scrollWidth"] <= layout["width"] + 1
    assert screenshot_path.stat().st_size > 5_000
    assert _png_dimensions(screenshot_path) == (viewport["width"], viewport["height"])
    assert profile_screenshot_path.stat().st_size > 5_000
    assert _png_dimensions(profile_screenshot_path) == (
        viewport["width"],
        viewport["height"],
    )
    assert replacement_screenshot_path.stat().st_size > 5_000
    assert _png_dimensions(replacement_screenshot_path) == (
        viewport["width"],
        viewport["height"],
    )
    if scenario == "backend":
        assert coaching_result is not None
        assert interview_result is not None
        assert insights_result is not None
        assert "lead with the Python platform work" in coaching_result["brainText"]
        assert "Add one cross-team platform initiative" in coaching_result["brainText"]
        assert "How did you diagnose and reduce API latency by 38%?" in coaching_result["interviewText"]
        assert "gives a measurable outcome" in coaching_result["interviewText"]
        assert "Career Path" in coaching_result["roadmapText"]
        assert "Salary Intelligence" in coaching_result["roadmapText"]
        assert "Alternate Paths" in coaching_result["roadmapText"]
        assert "Own one cross-team platform initiative" in coaching_result["roadmapText"]
        assert "38-46 LPA" in coaching_result["roadmapText"]
        assert "Developer Productivity Lead" in coaching_result["roadmapText"]
        assert coaching_result["sessionId"].startswith(f"coach_{result['personId']}_")
        assert len(coaching_result["sessionTurns"]) == 4
        assert coaching_result["sessionTurns"][0]["role"] == "user"
        assert coaching_result["sessionTurns"][2]["content"] == (
            "Which cross-team evidence should I add next?"
        )
        assert coaching_result["inputRowDisplay"] == "flex"
        assert coaching_result["scrollWidth"] <= coaching_result["viewportWidth"] + 1
        assert coaching_result["roadmapRight"] <= coaching_result["viewportWidth"] + 1
        assert coaching_result["userNameOverflow"] == "ellipsis"
        if viewport_name == "mobile":
            assert coaching_result["sidebarHeight"] <= 180
            assert coaching_result["roadmapCardTop"] <= 380
            assert coaching_result["tabsInViewport"] is True
            assert coaching_result["signOutVisible"] is True
            assert coaching_result["signOutRight"] <= coaching_result["viewportWidth"] + 1
        assert coaching_screenshot_path.stat().st_size > 5_000
        assert _png_dimensions(coaching_screenshot_path) == (
            viewport["width"],
            viewport["height"],
        )
        assert interview_screenshot_path.stat().st_size > 5_000
        assert _png_dimensions(interview_screenshot_path) == (
            viewport["width"],
            viewport["height"],
        )
        assert roadmap_screenshot_path.stat().st_size > 5_000
        assert _png_dimensions(roadmap_screenshot_path) == (
            viewport["width"],
            viewport["height"],
        )
        assert insights_screenshot_path.stat().st_size > 5_000
        assert _png_dimensions(insights_screenshot_path) == (
            viewport["width"],
            viewport["height"],
        )
        coaching_prompts = "\n".join(
            request.get("prompt", "") for request in provider_requests
        )
        assert "job genie's mentor" in coaching_prompts.lower()
        assert "interview answer evaluator" in coaching_prompts.lower()
        assert "career forecasting agent" in coaching_prompts.lower()
        assert result["personId"].lower() in coaching_prompts.lower()
        assert "Improved API latency by 38" in coaching_prompts
        mentor_requests = [
            request
            for request in provider_requests
            if "job genie's mentor" in request.get("prompt", "").lower()
        ]
        assert len(mentor_requests) >= 2
        second_mentor_prompt = mentor_requests[-1]["prompt"]
        assert (
            "How should I use my latency evidence to prepare for Staff Engineer scope?"
            in second_mentor_prompt
        )
        assert "lead with the Python platform work" in second_mentor_prompt
        assert "Which cross-team evidence should I add next?" in second_mentor_prompt
    if person_id:
        assert deletion_result is not None
        assert deletion_result["ok"] is True, deletion_result
        assert deletion_result["status"] == 200
        assert deletion_result["body"]["status"] == "deleted"
        assert set(
            deletion_result["body"]["career_dna"]["persistence"].values()
        ) == {"complete"}
        assert deletion_ui_result is not None
        assert "error" not in deletion_ui_result, deletion_ui_result
        assert "Your data has been deleted" in deletion_ui_result["modalText"]
        assert deletion_ui_result["localKeys"] == []
        assert deletion_ui_result["sessionKeys"] == []
        assert deletion_screenshot_path.stat().st_size > 5_000
        assert _png_dimensions(deletion_screenshot_path) == (
            viewport["width"],
            viewport["height"],
        )
        assert deletion_postgres_rows == 0
        assert deletion_neo4j_graph == {"nodes": 0, "relationships": 0}
