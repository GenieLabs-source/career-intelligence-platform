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
