from __future__ import annotations

import http.server
import os
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest


def _require_browser_tests():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run browser profile tests")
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


def test_resume_upload_browser_flow_consumes_profile_adapter_shape():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            result = page.evaluate(
                """
                async () => {
                  const calls = [];
                  window.fetch = async (url, options = {}) => {
                    calls.push(String(url));
                    if (String(url).includes('/career-dna/ingest/resume/upload')) {
                      return {
                        ok: true,
                        json: async () => ({
                          status: 'ok',
                          nodes_created: 8,
                          edges_created: 7,
                          tokens_used: 1234
                        })
                      };
                    }
                    if (String(url).includes('/career-dna/profile/')) {
                      return {
                        ok: true,
                        json: async () => ({
                          person_id: 'browser_user_example_com',
                          roles: [{
                            title: 'Senior Backend Engineer',
                            title_canonical: 'Senior Backend Engineer',
                            title_raw: 'Sr Backend Eng',
                            company: 'FinGrid',
                            employer: 'FinGrid',
                            is_current: true
                          }],
                          skills: [
                            {name: 'FastAPI', display_name: 'FastAPI'},
                            {name: 'PostgreSQL', display_name: 'PostgreSQL'},
                            {name: 'Neo4j', display_name: 'Neo4j'}
                          ],
                          achievements: [{
                            description: 'Improved API latency by 38%.',
                            metric: '38%',
                            metric_type: 'percentage',
                            metric_value: 38,
                            metric_unit: '%'
                          }],
                          certifications: [{
                            name: 'AWS Certified Solutions Architect',
                            issuer: 'Amazon Web Services'
                          }]
                        })
                      };
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };

                  _user = {name: 'Browser User', email: 'browser.user@example.com', role: 'seeker'};
                  _prefs = {};
                  localStorage.setItem('jg_user', JSON.stringify(_user));
                  localStorage.setItem('jg_prefs', JSON.stringify(_prefs));

                  const file = new File(['resume text'], 'resume.txt', {type: 'text/plain'});
                  await _uploadResumeBackground(file);
                  return {
                    calls,
                    prefs: JSON.parse(localStorage.getItem('jg_prefs') || '{}'),
                    uploadStatus: document.getElementById('resume-upload-status')?.textContent || ''
                  };
                }
                """
            )
            browser.close()

    assert any("/career-dna/ingest/resume/upload" in call for call in result["calls"])
    assert any("/career-dna/profile/browser_user_example_com" in call for call in result["calls"])
    assert result["prefs"]["resumeIngested"] is True
    assert result["prefs"]["currentTitle"] == "Senior Backend Engineer"
    assert result["prefs"]["skills"] == ["FastAPI", "PostgreSQL", "Neo4j"]
    assert result["prefs"]["experienceYears"] == "2 years"
    assert result["prefs"]["resumeSummary"] == (
        "Senior Backend Engineer with skills in FastAPI, PostgreSQL, Neo4j"
    )
    assert "Resume uploaded" in result["uploadStatus"]


def test_browser_job_match_flow_prefers_brain_ai_and_keeps_trace_metadata():
    sync_api = _require_browser_tests()
    screenshot_path = Path(__file__).resolve().parents[1] / "testruns" / "browser-career-dna-ai-match.png"
    screenshot_path.parent.mkdir(exist_ok=True)

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            page.evaluate(
                """
                () => {
                  window.__testCalls = [];
                  window.fetch = async (url, options = {}) => {
                    window.__testCalls.push(String(url));
                    if (String(url).includes('/brain/invoke')) {
                      return {
                        ok: true,
                        json: async () => ({
                          trace_id: 'trace-ui-ai-match-1',
                          result: {
                            job_title: 'Senior Backend Platform Engineer',
                            company: 'Acme Cloud',
                            overall_score: 86,
                            tier: 'Excellent',
                            analysis_mode: 'ai_semantic',
                            ai_semantic_used: true,
                            fallback_used: false,
                            dimensions: {
                              skill_alignment: {score: 92, rationale: 'Python and FastAPI align strongly.', signal: 'strong'},
                              experience_relevance: {score: 88, rationale: 'Backend platform history aligns.', signal: 'strong'},
                              career_narrative_fit: {score: 82, rationale: 'Next logical backend platform step.', signal: 'strong'},
                              behavioral_fit: {score: 76, rationale: 'Profile suggests structured execution.', signal: 'moderate'},
                              motivational_alignment: {score: 78, rationale: 'Platform scale is aligned.', signal: 'moderate'},
                              cultural_fit: {score: 74, rationale: 'Moderate culture signal.', signal: 'moderate'},
                              financial_alignment: {score: 80, rationale: 'Salary appears aligned.', signal: 'moderate'},
                              growth_trajectory: {score: 84, rationale: 'Good growth path.', signal: 'strong'},
                              hidden_strengths: {score: 79, rationale: 'Systems thinking is a hidden edge.', signal: 'moderate'},
                              job_readiness: {score: 86, rationale: 'Ready for backend platform scope.', signal: 'strong'},
                              retention_probability: {score: 72, rationale: 'Moderate retention confidence.', signal: 'moderate'}
                            },
                            top_3_reasons_to_apply: ['Python/FastAPI platform experience is a strong fit'],
                            top_3_risks: []
                          }
                        })
                      };
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };

                  _user = {name: 'Browser User', email: 'browser.user@example.com', role: 'seeker'};
                  _prefs = {
                    jobFunctions: ['Backend Engineering'],
                    skills: ['Python', 'FastAPI', 'PostgreSQL'],
                    locations: ['Remote']
                  };
                  localStorage.setItem('jg_user', JSON.stringify(_user));
                  localStorage.setItem('jg_prefs', JSON.stringify(_prefs));

                  showPage('page-app');
                  navTo('discover');
                  subNavTo('discover', 'jobs');

                  _discoveredJobs = [normaliseJob({
                    id: 101,
                    title: 'Senior Backend Platform Engineer',
                    company: 'Acme Cloud',
                    description: 'Build Python FastAPI services with PostgreSQL and Redis.',
                    location: 'Remote',
                    salary: '40-55 LPA',
                    job_type: 'Full-time',
                    match_score: 61,
                    match_quality: 'Good',
                    match_source: 'local'
                  })];
                  renderJobs(_discoveredJobs);
                }
                """
            )
            page.hover(".jc-card")
            page.locator(".jc-analyse-btn").click(force=True)
            page.wait_for_function("() => _discoveredJobs[0] && _discoveredJobs[0].aiScored === true")
            result = page.evaluate(
                """
                () => {
                  const job = _discoveredJobs[0];
                  return {
                    calls: window.__testCalls || [],
                    match: job.match,
                    quality: job.quality,
                    aiScored: job.aiScored,
                    matchSource: job.match_source,
                    analysisMode: job.analysis_mode,
                    aiSemanticUsed: job.ai_semantic_used,
                    fallbackUsed: job.fallback_used,
                    traceId: job.match_trace_id,
                    cardText: document.querySelector('.jc-card')?.textContent || ''
                  };
                }
                """
            )
            page.screenshot(path=str(screenshot_path), full_page=True)
            browser.close()

    assert any("/brain/invoke" in call for call in result["calls"])
    assert result["match"] == 86
    assert result["quality"] == "Excellent"
    assert result["aiScored"] is True
    assert result["matchSource"] == "brain"
    assert result["analysisMode"] == "ai_semantic"
    assert result["aiSemanticUsed"] is True
    assert result["fallbackUsed"] is False
    assert result["traceId"] == "trace-ui-ai-match-1"
    assert "BRAIN AI" in result["cardText"]
    assert screenshot_path.exists()


def test_browser_job_match_flow_rejects_partial_brain_dimensions():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            page.evaluate(
                """
                () => {
                  window.__testCalls = [];
                  window.fetch = async (url, options = {}) => {
                    window.__testCalls.push(String(url));
                    if (String(url).includes('/brain/invoke')) {
                      return {
                        ok: true,
                        json: async () => ({
                          trace_id: 'trace-ui-partial-match',
                          result: {
                            job_title: 'Senior Backend Platform Engineer',
                            company: 'Acme Cloud',
                            overall_score: 86,
                            tier: 'Excellent',
                            dimensions: {
                              skill_alignment: {score: 92, rationale: 'Python and FastAPI align strongly.', signal: 'strong'}
                            },
                            top_3_reasons_to_apply: ['Partial payload should not be trusted'],
                            top_3_risks: []
                          }
                        })
                      };
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };

                  _user = {name: 'Browser User', email: 'browser.user@example.com', role: 'seeker'};
                  _prefs = {jobFunctions: ['Backend Engineering'], skills: ['Python'], locations: ['Remote']};
                  localStorage.setItem('jg_user', JSON.stringify(_user));
                  localStorage.setItem('jg_prefs', JSON.stringify(_prefs));

                  showPage('page-app');
                  navTo('discover');
                  subNavTo('discover', 'jobs');

                  _discoveredJobs = [normaliseJob({
                    id: 102,
                    title: 'Senior Backend Platform Engineer',
                    company: 'Acme Cloud',
                    description: 'Build Python FastAPI services.',
                    location: 'Remote',
                    salary: '40-55 LPA',
                    job_type: 'Full-time',
                    match_score: 61,
                    match_quality: 'Good',
                    match_source: 'local'
                  })];
                  renderJobs(_discoveredJobs);
                }
                """
            )
            page.hover(".jc-card")
            page.locator(".jc-analyse-btn").click(force=True)
            page.wait_for_function(
                "() => document.querySelector('.jc-why')?.textContent.includes('Brain AI analysis is unavailable')"
            )
            result = page.evaluate(
                """
                () => {
                  const job = _discoveredJobs[0];
                  return {
                    calls: window.__testCalls || [],
                    match: job.match,
                    aiScored: job.aiScored,
                    matchSource: job.match_source,
                    analysisMode: job.analysis_mode,
                    fallbackText: document.querySelector('.jc-why')?.textContent || ''
                  };
                }
                """
            )
            browser.close()

    assert any("/brain/invoke" in call for call in result["calls"])
    assert result["match"] == 61
    assert result["aiScored"] is False
    assert result["matchSource"] == "local"
    assert result["analysisMode"] == ""
    assert "Brain AI analysis is unavailable" in result["fallbackText"]
