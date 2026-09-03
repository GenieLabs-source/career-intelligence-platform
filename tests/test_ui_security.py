from __future__ import annotations

import http.server
import os
import re
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest


def _require_browser_tests():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run UI security tests")
    return pytest.importorskip("playwright.sync_api")


@contextmanager
def _serve_ui():
    ui_dir = Path(__file__).resolve().parents[1] / "ui"

    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    handler = lambda *args, **kwargs: http.server.SimpleHTTPRequestHandler(  # noqa: E731
        *args,
        directory=str(ui_dir),
        **kwargs,
    )
    with ReusableTCPServer(("127.0.0.1", 0), handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_address[1]}"
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


def test_malicious_job_and_ai_values_are_text_and_unsafe_urls_are_removed():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script("window.__uiSecurityExecuted = 0")
        page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            async () => {
              const attack = '<img data-xss-marker src=x onerror="window.__uiSecurityExecuted += 1">';
              _user = {name: 'Security User', email: 'security@example.test', role: 'seeker'};
              _prefs = {};
              showPage('page-app');
              _discoveredJobs = [normaliseJob({
                id: 1,
                title: `${attack} JOB_TITLE_VISIBLE`,
                company: `${attack} COMPANY_VISIBLE`,
                location: `${attack} LOCATION_VISIBLE`,
                salary: `${attack} SALARY_VISIBLE`,
                job_type: `${attack} TYPE_VISIBLE`,
                via: `${attack} SOURCE_VISIBLE`,
                description: `${attack} DESCRIPTION_VISIBLE with enough text to render in the detail view.`,
                top_reasons: `${attack} REASON_VISIBLE`,
                red_flags: `${attack} RISK_VISIBLE`,
                match_score: 74,
                match_quality: `${attack} QUALITY_VISIBLE`,
                match_source: 'brain',
                career_dna_score: 72,
                industry_score: 68,
                salary_score: 61,
                growth_score: 70,
                url: 'javascript:window.__uiSecurityExecuted += 10',
                thumbnail: 'data:image/svg+xml,<svg onload="window.__uiSecurityExecuted += 100"></svg>'
              })];
              renderJobs(_discoveredJobs);
              const cardText = document.querySelector('.jc-card')?.innerText || '';
              openJobDetail(0);
              const detailText = document.getElementById('job-detail-overlay')?.innerText || '';
              showMatchModal(_discoveredJobs[0], {
                overall_score: 74,
                tier: `${attack} AI_TIER_VISIBLE`,
                top_3_reasons_to_apply: [`${attack} AI_REASON_VISIBLE`],
                top_3_risks: [`${attack} AI_RISK_VISIBLE`]
              });
              await new Promise(resolve => setTimeout(resolve, 50));
              return {
                executed: window.__uiSecurityExecuted,
                cardText,
                detailText,
                modalText: document.getElementById('modal-content')?.innerText || '',
                injectedMarkers: document.querySelectorAll('[data-xss-marker]').length,
                unsafeLinks: [...document.querySelectorAll('a[href]')]
                  .map(node => node.getAttribute('href') || '')
                  .filter(href => /^(?:javascript|data):/i.test(href)),
                thumbnailSources: [...document.querySelectorAll('.jc-logo img')]
                  .map(node => node.getAttribute('src') || ''),
                csp: document.querySelector('meta[http-equiv="Content-Security-Policy"]')?.content || ''
              };
            }
            """
        )
        browser.close()

    assert result["executed"] == 0
    assert result["injectedMarkers"] == 0
    assert result["unsafeLinks"] == []
    assert result["thumbnailSources"] == []
    assert "JOB_TITLE_VISIBLE" in result["cardText"]
    assert "DESCRIPTION_VISIBLE" in result["detailText"]
    assert "AI_REASON_VISIBLE" in result["modalText"]
    assert "object-src 'none'" in result["csp"]
    assert "base-uri 'self'" in result["csp"]


def test_recruiter_profile_session_tracker_and_local_storage_values_are_escaped():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script("window.__uiSecurityExecuted = 0")
        page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            async () => {
              const attack = '<img data-stored-xss src=x onerror="window.__uiSecurityExecuted += 1">';
              const hostileId = 'candidate");window.__uiSecurityExecuted += 100;//';
              _user = {name: `${attack} PROFILE_VISIBLE`, email: 'profile@example.test', role: 'coach'};
              _prefs = {resume: `${attack} RESUME_VISIBLE`};
              renderSeekerProfile();
              previewResume();
              const profileText = document.getElementById('modal-content')?.innerText || '';
              const hostileCareerProfile = {
                completeness_pct: 52,
                roles: [{
                  title: `${attack} CAREER_ROLE_VISIBLE`,
                  company: `${attack} CAREER_COMPANY_VISIBLE`,
                  start_date: '2020-01-01',
                  end_date: '2024-12-31',
                  is_current: true
                }],
                skills: [{name: `${attack} CAREER_SKILL_VISIBLE`}],
                achievements: [{description: `${attack} CAREER_ACHIEVEMENT_VISIBLE`}],
                certifications: [{name: `${attack} CERTIFICATION_VISIBLE`}],
                proof_of_work: [{title: `${attack} PROOF_VISIBLE`}],
                additional_evidence: [{
                  category: `${attack} EVIDENCE_CATEGORY_VISIBLE`,
                  text: `${attack} EVIDENCE_TEXT_VISIBLE`
                }],
                goals: [{
                  target_role: `${attack} SALARY_ROLE_VISIBLE`,
                  salary_floor_inr: `${attack} SALARY_VALUE_VISIBLE`
                }]
              };
              renderCareerDNAProfile(hostileCareerProfile, '');
              _renderInsightsProfile(hostileCareerProfile);

              _recJDs = [{
                id: hostileId,
                title: `${attack} RECRUITER_JOB_VISIBLE`,
                dept: `${attack} DEPARTMENT_VISIBLE`,
                loc: `${attack} RECRUITER_LOCATION_VISIBLE`,
                sal: `${attack} RECRUITER_SALARY_VISIBLE`,
                status: `${attack} STATUS_VISIBLE`
              }];
              _recCands = [{
                id: hostileId,
                name: `${attack} RECRUITER_VISIBLE`,
                role: `${attack} CANDIDATE_ROLE_VISIBLE`,
                match: 65,
                stage: `${attack} STAGE_VISIBLE`
              }];
              renderRecDashboard();
              renderJDs();
              renderCandidates();
              renderRecPipeline();

              localStorage.setItem('jg_coach_sessions', JSON.stringify([{
                id: hostileId,
                name: `${attack} SESSION_NAME_VISIBLE`,
                type: `${attack} SESSION_TYPE_VISIBLE`,
                date: `${attack} SESSION_DATE_VISIBLE`,
                time: `${attack} SESSION_TIME_VISIBLE`,
                price: 1000,
                status: 'Upcoming',
                candidateId: hostileId
              }]));
              renderCoachDashboard();
              renderCoachSessions();

              _trackerCards = [{
                id: hostileId,
                name: `${attack} TRACKER_COMPANY_VISIBLE`,
                role: `${attack} TRACKER_ROLE_VISIBLE`,
                stage: 'Applied',
                date: `${attack} TRACKER_DATE_VISIBLE`,
                status: 'applied'
              }];
              renderTracker();
                  document.querySelector('#cands-table button')?.click();
                  await new Promise(resolve => setTimeout(resolve, 50));
                  const renderedText = [
                    'rec-recent-jobs',
                    'rec-top-cands',
                    'jds-list',
                    'cands-table',
                    'rec-pipeline-board',
                    'coach-recent-sessions',
                    'sessions-table',
                    'tracker-board',
                    'section-resume',
                    'section-insights'
                  ].map(id => document.getElementById(id)?.textContent || '').join(' ');
                  return {
                    executed: window.__uiSecurityExecuted,
                    injectedMarkers: document.querySelectorAll('[data-stored-xss]').length,
                    renderedText,
                    profileText,
                    profileInput: document.getElementById('prof-name')?.value || ''
                  };
            }
            """
        )
        browser.close()

    assert result["executed"] == 0
    assert result["injectedMarkers"] == 0
    for visible_text in (
        "RECRUITER_JOB_VISIBLE",
        "RECRUITER_VISIBLE",
        "SESSION_NAME_VISIBLE",
        "SESSION_TYPE_VISIBLE",
        "TRACKER_COMPANY_VISIBLE",
        "TRACKER_ROLE_VISIBLE",
        "CAREER_ROLE_VISIBLE",
        "CAREER_SKILL_VISIBLE",
        "CAREER_ACHIEVEMENT_VISIBLE",
        "EVIDENCE_TEXT_VISIBLE",
        "SALARY_VALUE_VISIBLE",
    ):
        assert visible_text in result["renderedText"]
    assert "RESUME_VISIBLE" in result["profileText"]
    assert "PROFILE_VISIBLE" in result["profileInput"]


def test_local_demo_person_ids_do_not_collide_and_preserve_existing_identity():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            () => {
              localStorage.clear();
              _user = {name: 'Dot User', email: 'a.b@example.com', role: 'seeker'};
              const dotId = _personId();
              _user = {name: 'Dot User Again', email: 'a.b@example.com', role: 'seeker'};
              const stableDotId = _personId();
              _user = {name: 'Underscore User', email: 'a_b@example.com', role: 'seeker'};
              const underscoreId = _personId();
              const storedUser = {email: 'stored@example.com', personId: 'existing-person-id'};
              const storedId = _ensureLocalDemoPersonId(storedUser);
              const legacyUser = {email: 'legacy.user@example.com'};
              const legacyId = _ensureLocalDemoPersonId(legacyUser, {preserveLegacy: true});
              return {dotId, stableDotId, underscoreId, storedId, legacyId};
            }
            """
        )
        browser.close()

    uuid_pattern = re.compile(
        r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
        re.IGNORECASE,
    )
    assert uuid_pattern.match(result["dotId"])
    assert uuid_pattern.match(result["underscoreId"])
    assert result["dotId"] == result["stableDotId"]
    assert result["dotId"] != result["underscoreId"]
    assert result["storedId"] == "existing-person-id"
    assert result["legacyId"] == "legacy_user_example_com"


def test_unknown_ai_scores_do_not_inherit_local_scores_and_salary_disclaimer_is_visible():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script("window.__uiSecurityExecuted = 0")
        page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            async () => {
              const dimensions = {};
              JOB_MATCH_DIMENSIONS.forEach(key => {
                dimensions[key] = {score: 0, signal: 'unknown', rationale: 'No evidence available.'};
              });
              const job = normaliseJob({
                id: 9,
                title: 'Evidence Test Role',
                company: 'Evidence Co',
                match_score: 91,
                career_dna_score: 96,
                industry_score: 95,
                salary_score: 94,
                growth_score: 93
              });
              _applyBrainMatchToJob(job, {
                overall_score: 42,
                tier: 'Partial',
                dimensions,
                top_3_reasons_to_apply: [],
                top_3_risks: []
              });
              _discoveredJobs = [job];
              renderJobs(_discoveredJobs);
              const unknownText = document.querySelector('.jc-why')?.innerText || '';

              const attack = '<img data-salary-xss src=x onerror="window.__uiSecurityExecuted += 1">';
              window.fetch = async () => ({
                ok: true,
                json: async () => ({
                  career_map: {summary: 'Career path available.'},
                  salary_intelligence: {
                    summary: 'Salary estimate available.',
                    data_quality: {
                      status: 'model_estimate_unverified',
                      verification_required: true,
                      disclaimer: `${attack} VERIFY_WITH_CURRENT_MARKET_DATA`
                    }
                  },
                  alternate_paths: {summary: 'Alternate path available.'}
                })
              });
              _user = {name: 'Salary User', email: 'salary@example.test', role: 'seeker'};
              _prefs = {currentTitle: 'Engineer', targetRole: 'Staff Engineer'};
              await generateRoadmap();
              await new Promise(resolve => setTimeout(resolve, 50));
              return {
                unknownText,
                scores: [job.career_dna_score, job.industry_score, job.salary_score, job.growth_score],
                roadmapText: document.getElementById('roadmap-content')?.innerText || '',
                executed: window.__uiSecurityExecuted,
                injectedMarkers: document.querySelectorAll('[data-salary-xss]').length
              };
            }
            """
        )
        browser.close()

    assert result["scores"] == [None, None, None, None]
    assert result["unknownText"].count("Evidence unavailable") >= 3
    assert "96%" not in result["unknownText"]
    assert "strongly aligns" not in result["unknownText"].lower()
    assert "closely aligns" not in result["unknownText"].lower()
    assert "Data quality: model estimate unverified." in result["roadmapText"]
    assert "Verification required: Yes." in result["roadmapText"]
    assert "VERIFY_WITH_CURRENT_MARKET_DATA" in result["roadmapText"]
    assert result["executed"] == 0
    assert result["injectedMarkers"] == 0


def test_demo_ui_does_not_present_fixture_coaches_or_unmeasured_accuracy_as_verified():
    html = (
        Path(__file__).resolve().parents[1] / "ui" / "index.html"
    ).read_text(encoding="utf-8")

    assert "AI job matching with 90%+ accuracy" not in html
    assert "✓ Verified" not in html
    assert "Sample coach profiles for local product evaluation" in html
    assert "Sample profile" in html
