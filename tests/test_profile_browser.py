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


def test_resume_upload_browser_flow_renders_dynamic_career_dna_from_profile_adapter():
    sync_api = _require_browser_tests()
    screenshot_path = (
        Path(__file__).resolve().parents[1]
        / "testruns"
        / "browser-career-dna-profile.png"
    )
    screenshot_path.parent.mkdir(exist_ok=True)

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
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
                            start_date: '2022-01-01',
                            end_date: '2024-12-31',
                            is_current: true
                          }, {
                            title: 'Backend Engineer',
                            company: 'DataWorks',
                            start_date: '2020-01-01',
                            end_date: '2021-12-31',
                            is_current: false
                          }],
                          completeness_pct: 37,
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
                          }],
                          additional_evidence: [{
                            category: 'Community',
                            text: 'Maintains an internal API reliability guild.'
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
                  await _uploadResumeBackground(
                    file, null, _personId(), _resumeUploadSessionId,
                    {uploadOrder: 1, identityEpoch: 0}
                  );
                  showPage('page-app');
                  navTo('resume');
                  await renderResumeStatus();
                  return {
                    calls,
                    personId: _personId(),
                    prefs: JSON.parse(localStorage.getItem('jg_prefs') || '{}'),
                    uploadStatus: document.getElementById('resume-upload-status')?.textContent || '',
                    resumeText: document.getElementById('section-resume')?.innerText || ''
                    };
                }
                """
            )
            assert page.locator("#dna-current-role").inner_text() == "Senior Backend Engineer"
            assert page.locator("#dna-experience").inner_text() == "5 years"
            assert "Maintains an internal API reliability guild." in page.locator(
                "#dna-additional-evidence"
            ).inner_text()
            page.screenshot(path=str(screenshot_path))
            browser.close()

    assert any("/career-dna/ingest/resume/upload" in call for call in result["calls"])
    assert any(f"/career-dna/profile/{result['personId']}" in call for call in result["calls"])
    assert result["prefs"]["resumeIngested"] is True
    assert result["prefs"]["currentTitle"] == "Senior Backend Engineer"
    assert result["prefs"]["skills"] == ["FastAPI", "PostgreSQL", "Neo4j"]
    assert result["prefs"]["experienceYears"] == "5"
    assert result["prefs"]["experienceSource"] == "career_dna_role_dates"
    assert result["prefs"]["resumeSummary"] == (
        "Senior Backend Engineer with skills in FastAPI, PostgreSQL, Neo4j"
    )
    assert "Resume uploaded" in result["uploadStatus"]
    for expected in (
        "37%",
        "Senior Backend Engineer",
        "5 years",
        "FastAPI",
        "Backend Engineer at DataWorks",
        "Improved API latency by 38%.",
        "AWS Certified Solutions Architect",
        "Maintains an internal API reliability guild.",
    ):
        assert expected in result["resumeText"]
    assert "ATS Score" not in result["resumeText"]
    assert screenshot_path.stat().st_size > 5_000


def test_refresh_preserves_onboarding_role_and_location_filters():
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
                    calls.push({url: String(url), options});
                    return {ok: true, json: async () => ({status: 'started'})};
                  };
                  window.setInterval = () => 1;
                  _user = {name: 'Refresh User', email: 'refresh@example.test', role: 'seeker'};
                  localStorage.setItem('jg_user', JSON.stringify(_user));
                  localStorage.setItem('jg_prefs', JSON.stringify({
                    jf: ['Software Engineering', 'Platform Engineering'],
                    loc: ['Remote', 'Bengaluru']
                  }));

                  await triggerScrape();
                  return {
                    url: calls[0]?.url || '',
                    payload: JSON.parse(calls[0]?.options?.body || '{}')
                  };
                }
                """
            )
            browser.close()

    assert result["url"].endswith("/jobs/scrape")
    assert result["payload"]["career_dna"]["role_keywords"] == [
        "Software Engineering",
        "Platform Engineering",
    ]
    assert result["payload"]["career_dna"]["preferred_locations"] == [
        "Remote",
        "Bengaluru",
    ]


def test_latest_career_dna_request_wins_when_forced_refreshes_finish_out_of_order():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            result = page.evaluate(
                """
                async () => {
                  const pending = [];
                  window.fetch = () => new Promise(resolve => pending.push(resolve));
                  _user = {name: 'Race User', email: 'race@example.test', role: 'seeker'};
                  _prefs = {};

                  const older = loadCareerDNAProfile({force:true});
                  const newer = loadCareerDNAProfile({force:true});
                  pending[1]({
                    ok: true,
                    json: async () => ({
                      roles: [{title: 'Principal Product Manager', is_current: true}],
                      skills: [{name: 'Product Research'}],
                      achievements: []
                    })
                  });
                  await newer;
                  pending[0]({
                    ok: true,
                    json: async () => ({
                      roles: [{title: 'Senior Backend Engineer', is_current: true}],
                      skills: [{name: 'Python'}],
                      achievements: []
                    })
                  });
                  await older;

                  return {
                    title: _currentProfileRole(_careerDNAProfile)?.title || '',
                    prefs: JSON.parse(localStorage.getItem('jg_prefs') || '{}')
                  };
                }
                """
            )
            browser.close()

    assert result["title"] == "Principal Product Manager"
    assert result["prefs"]["currentTitle"] == "Principal Product Manager"
    assert result["prefs"]["skills"] == ["Product Research"]


def test_resume_selections_upload_serially_in_selection_order():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.route("https://accounts.google.com/**", lambda route: route.abort())
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
            page.evaluate(
                "async () => { if(_authBootstrapPromise) await _authBootstrapPromise; }"
            )

            page.evaluate(
                """
                () => {
                  window.__resumeQueueTest = {
                    uploadOrder: [], uploadOrderValues: [], identityEpochValues: [], releases: [],
                    activeUploads: 0, maxActiveUploads: 0, reservationOrder: 0
                  };
                  window.fetch = async (url, options = {}) => {
                    if(String(url).includes('/career-dna/ingest/resume/reserve')) {
                      __resumeQueueTest.reservationOrder += 1;
                      return {ok: true, json: async () => ({
                        upload_order: __resumeQueueTest.reservationOrder,
                        identity_epoch: 0
                      })};
                    }
                    if(String(url).includes('/career-dna/ingest/resume/upload')) {
                      const file = options.body.get('file');
                      __resumeQueueTest.uploadOrder.push(file.name);
                      __resumeQueueTest.uploadOrderValues.push(Number(options.body.get('upload_order')));
                      __resumeQueueTest.identityEpochValues.push(Number(options.body.get('identity_epoch')));
                      __resumeQueueTest.activeUploads += 1;
                      __resumeQueueTest.maxActiveUploads = Math.max(
                        __resumeQueueTest.maxActiveUploads,
                        __resumeQueueTest.activeUploads
                      );
                      await new Promise(resolve => __resumeQueueTest.releases.push(resolve));
                      __resumeQueueTest.activeUploads -= 1;
                      return {ok: true, json: async () => ({status: 'ok'})};
                    }
                    if(String(url).includes('/career-dna/profile/')) {
                      return {
                        ok: true,
                        json: async () => ({
                          roles: [{title: 'Principal Product Manager', is_current: true}],
                          skills: [{name: 'Product Research'}],
                          achievements: []
                        })
                      };
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };
                  _user = {name: 'Queue User', email: 'queue@example.test', role: 'seeker'};
                  _prefs = {};

                  setResumeFile(new File(['first'], 'first-resume.pdf', {type: 'application/pdf'}));
                  __resumeQueueTest.firstUpload = _resumeUploadPromise;
                  setResumeFile(new File(['second'], 'second-resume.pdf', {type: 'application/pdf'}));
                  __resumeQueueTest.allUploads = _resumeUploadPromise;
                }
                """
            )
            page.wait_for_function(
                "() => __resumeQueueTest.uploadOrder.length === 1"
            )
            before_first_release = page.evaluate("[...__resumeQueueTest.uploadOrder]")
            page.evaluate("__resumeQueueTest.releases[0]()")
            page.evaluate("async () => await __resumeQueueTest.firstUpload")
            page.wait_for_function(
                "() => __resumeQueueTest.uploadOrder.length === 2"
            )
            page.evaluate("__resumeQueueTest.releases[1]()")
            page.evaluate("async () => await __resumeQueueTest.allUploads")
            page.evaluate(
                "async () => { if(_resumeProfileRefreshPromise) await _resumeProfileRefreshPromise; }"
            )
            result = page.evaluate(
                """
                beforeFirstRelease => ({
                  beforeFirstRelease,
                  uploadOrder: __resumeQueueTest.uploadOrder,
                  uploadOrderValues: __resumeQueueTest.uploadOrderValues,
                  identityEpochValues: __resumeQueueTest.identityEpochValues,
                  maxActiveUploads: __resumeQueueTest.maxActiveUploads,
                  prefs: JSON.parse(localStorage.getItem('jg_prefs') || '{}')
                })
                """,
                before_first_release,
            )
            browser.close()

    assert result["beforeFirstRelease"] == ["first-resume.pdf"]
    assert result["uploadOrder"] == ["first-resume.pdf", "second-resume.pdf"]
    assert result["uploadOrderValues"][0] < result["uploadOrderValues"][1]
    assert result["identityEpochValues"] == [0, 0]
    assert result["maxActiveUploads"] == 1
    assert result["prefs"]["currentTitle"] == "Principal Product Manager"


def test_committed_upload_refreshes_profile_when_newer_selection_fails():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            page.evaluate(
                """
                () => {
                  window.__commitThenFailure = {
                    reservationOrder:0,
                    uploads:[],
                    profileCalls:0
                  };
                  window.fetch = async (url, options = {}) => {
                    const target = String(url);
                    if(target.includes('/career-dna/ingest/resume/reserve')) {
                      __commitThenFailure.reservationOrder += 1;
                      return {
                        ok:true,
                        json:async () => ({
                          upload_order:__commitThenFailure.reservationOrder,
                          identity_epoch:0
                        })
                      };
                    }
                    if(target.includes('/career-dna/ingest/resume/upload')) {
                      const filename = options.body.get('file').name;
                      const uploadOrder = Number(options.body.get('upload_order'));
                      __commitThenFailure.uploads.push({filename, uploadOrder});
                      if(filename === 'committed.pdf') {
                        await new Promise(resolve => {
                          __commitThenFailure.releaseCommitted = resolve;
                        });
                        return {
                          ok:true,
                          json:async () => ({status:'ok', upload_order:uploadOrder})
                        };
                      }
                      return {
                        ok:false,
                        status:422,
                        json:async () => ({detail:{message:'newer upload failed'}})
                      };
                    }
                    if(target.includes('/career-dna/profile/')) {
                      __commitThenFailure.profileCalls += 1;
                      return {
                        ok:true,
                        json:async () => ({
                          roles:[{title:'Committed Resume Role', is_current:true}],
                          skills:[{name:'Committed Skill'}],
                          achievements:[]
                        })
                      };
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };
                  _user = {
                    name:'Commit Queue User',
                    email:'commit-queue@example.test',
                    role:'seeker',
                    personId:'commit-queue-person'
                  };
                  _prefs = {};
                  setResumeFile(new File(['first'], 'committed.pdf', {type:'application/pdf'}));
                  __commitThenFailure.firstUpload = _resumeUploadPromise;
                  setResumeFile(new File(['second'], 'failed.pdf', {type:'application/pdf'}));
                  __commitThenFailure.secondUpload = _resumeUploadPromise;
                }
                """
            )
            page.wait_for_function(
                "() => typeof __commitThenFailure.releaseCommitted === 'function'"
            )
            page.evaluate("__commitThenFailure.releaseCommitted()")
            page.evaluate(
                """
                async () => await Promise.all([
                  __commitThenFailure.firstUpload,
                  __commitThenFailure.secondUpload
                ])
                """
            )
            page.wait_for_function(
                "() => _careerDNAProfile?.roles?.[0]?.title === 'Committed Resume Role'"
            )
            result = page.evaluate(
                """
                async () => {
                  await renderResumeStatus();
                  return {
                    uploads:__commitThenFailure.uploads,
                    profileCalls:__commitThenFailure.profileCalls,
                    profileTitle:_careerDNAProfile?.roles?.[0]?.title || '',
                    status:document.getElementById('resume-upload-status').textContent,
                    pageStatus:document.getElementById('resume-page-status').textContent,
                    prefs:JSON.parse(localStorage.getItem('jg_prefs') || '{}')
                  };
                }
                """
            )
            browser.close()

    assert result["uploads"] == [
        {"filename": "committed.pdf", "uploadOrder": 1},
        {"filename": "failed.pdf", "uploadOrder": 2},
    ]
    assert result["profileCalls"] == 2
    assert result["profileTitle"] == "Committed Resume Role"
    assert "newer upload failed" in result["status"]
    assert result["pageStatus"] == "Current resume: committed.pdf"
    assert result["prefs"]["resume"] == "committed.pdf"
    assert result["prefs"]["resumeUploadOrder"] == 1
    assert "pendingResume" not in result["prefs"]
    assert result["prefs"]["resumeIngested"] is True


def test_older_reservation_failure_cannot_replace_newer_selection_status():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            page.evaluate(
                """
                () => {
                  window.__reservationRace = {calls:0, uploads:[]};
                  window.fetch = (url, options = {}) => {
                    if(String(url).includes('/career-dna/ingest/resume/reserve')) {
                      __reservationRace.calls += 1;
                      const call = __reservationRace.calls;
                      return new Promise((resolve, reject) => {
                        if(call === 1) __reservationRace.rejectFirst = reject;
                        else __reservationRace.resolveSecond = () => resolve({
                          ok:true,
                          json:async () => ({upload_order:2, identity_epoch:0})
                        });
                      });
                    }
                    if(String(url).includes('/career-dna/ingest/resume/upload')) {
                      __reservationRace.uploads.push(options.body.get('file').name);
                      return Promise.resolve({ok:true, json:async () => ({status:'ok'})});
                    }
                    if(String(url).includes('/career-dna/profile/')) {
                      return Promise.resolve({
                        ok:true,
                        json:async () => ({roles:[], skills:[], achievements:[]})
                      });
                    }
                    return Promise.reject(new Error(`Unexpected fetch ${url}`));
                  };
                  _user = {
                    name:'Reservation User',
                    email:'reservation@example.test',
                    role:'seeker',
                    personId:'reservation-person'
                  };
                  _prefs = {};
                  setResumeFile(new File(['old'], 'old.pdf', {type:'application/pdf'}));
                  __reservationRace.firstUpload = _resumeUploadPromise;
                  setResumeFile(new File(['new'], 'new.pdf', {type:'application/pdf'}));
                  __reservationRace.secondUpload = _resumeUploadPromise;
                }
                """
            )
            page.wait_for_function(
                "() => typeof __reservationRace.rejectFirst === 'function'"
            )
            page.evaluate("__reservationRace.rejectFirst(new Error('old reservation failed'))")
            page.wait_for_function(
                "() => typeof __reservationRace.resolveSecond === 'function'"
            )
            status_before_new_reservation = page.locator(
                "#resume-upload-status"
            ).inner_text()
            page.evaluate("__reservationRace.resolveSecond()")
            result = page.evaluate(
                """
                async () => {
                  await Promise.all([
                    __reservationRace.firstUpload,
                    __reservationRace.secondUpload
                  ]);
                  return {
                    uploads:__reservationRace.uploads,
                    status:document.getElementById('resume-upload-status').textContent
                  };
                }
                """
            )
            browser.close()

    assert status_before_new_reservation == "Uploading resume in the background..."
    assert result["uploads"] == ["new.pdf"]
    assert "resume uploaded" in result["status"].lower()


def test_sign_out_invalidates_active_and_queued_resume_uploads():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.route("https://accounts.google.com/**", lambda route: route.abort())
            page.goto(f"{base_url}/index.html", wait_until="load")

            page.evaluate(
                """
                () => {
                  window.__accountUploadTest = {
                    uploads: [], releases: [], reservationOrder: 0
                  };
                  window.fetch = async (url, options = {}) => {
                    if(String(url).includes('/career-dna/ingest/resume/reserve')) {
                      __accountUploadTest.reservationOrder += 1;
                      return {ok: true, json: async () => ({
                        upload_order: __accountUploadTest.reservationOrder,
                        identity_epoch: 0
                      })};
                    }
                    if(String(url).includes('/career-dna/ingest/resume/upload')) {
                      __accountUploadTest.uploads.push({
                        personId: options.body.get('person_id'),
                        filename: options.body.get('file').name
                      });
                      await new Promise(resolve => __accountUploadTest.releases.push(resolve));
                      return {ok: true, json: async () => ({status: 'ok'})};
                    }
                    if(String(url).includes('/career-dna/profile/')) {
                      return {ok: true, json: async () => ({roles: [], skills: [], achievements: []})};
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };

                  _user = {name:'Account A', email:'a@example.test', role:'seeker', personId:'person-a'};
                  _prefs = {};
                  setResumeFile(new File(['a1'], 'a-active.pdf', {type:'application/pdf'}));
                  __accountUploadTest.activeA = _resumeUploadPromise;
                }
                """
            )
            page.wait_for_function(
                "() => __accountUploadTest.uploads.length === 1"
            )
            page.evaluate(
                """
                () => {
                  setResumeFile(new File(['a2'], 'a-queued.pdf', {type:'application/pdf'}));
                  __accountUploadTest.queuedA = _resumeUploadPromise;

                  signOutUser();
                  _user = {name:'Account B', email:'b@example.test', role:'seeker', personId:'person-b'};
                  _prefs = {};
                  __accountUploadTest.releases[0]();
                }
                """
            )
            page.evaluate(
                "async () => await Promise.all([__accountUploadTest.activeA, __accountUploadTest.queuedA])"
            )
            page.evaluate(
                """
                () => {
                  setResumeFile(new File(['b1'], 'b-current.pdf', {type:'application/pdf'}));
                  __accountUploadTest.currentB = _resumeUploadPromise;
                }
                """
            )
            page.wait_for_function(
                "() => __accountUploadTest.uploads.length === 2"
            )
            page.evaluate("__accountUploadTest.releases[1]()")
            page.evaluate("async () => await __accountUploadTest.currentB")
            result = page.evaluate("__accountUploadTest.uploads")
            browser.close()

    assert result == [
        {"personId": "person-a", "filename": "a-active.pdf"},
        {"personId": "person-b", "filename": "b-current.pdf"},
    ]


def test_hanging_profile_refresh_does_not_block_next_resume_upload():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            result = page.evaluate(
                """
                async () => {
                  const uploads = [];
                  let profileCalls = 0;
                  let abortedProfiles = 0;
                  let reservationOrder = 0;
                  window.fetch = async (url, options = {}) => {
                    if(String(url).includes('/career-dna/ingest/resume/reserve')) {
                      reservationOrder += 1;
                      return {ok: true, json: async () => ({
                        upload_order: reservationOrder,
                        identity_epoch: 0
                      })};
                    }
                    if(String(url).includes('/career-dna/ingest/resume/upload')) {
                      uploads.push(options.body.get('file').name);
                      return {ok: true, json: async () => ({status: 'ok'})};
                    }
                    if(String(url).includes('/career-dna/profile/')) {
                      profileCalls += 1;
                      return new Promise((resolve, reject) => {
                        const abort = () => {
                          abortedProfiles += 1;
                          reject(new DOMException('Aborted', 'AbortError'));
                        };
                        if(options.signal?.aborted) abort();
                        else options.signal?.addEventListener('abort', abort, {once:true});
                      });
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };
                  _user = {name:'Queue User', email:'queue@example.test', role:'seeker', personId:'queue-person'};
                  _prefs = {};

                  setResumeFile(new File(['first'], 'first.pdf', {type:'application/pdf'}));
                  await _resumeUploadPromise;
                  setResumeFile(new File(['second'], 'second.pdf', {type:'application/pdf'}));
                  await _resumeUploadPromise;
                  for(let attempt=0; attempt<20 && abortedProfiles<1; attempt += 1) {
                    await new Promise(resolve => setTimeout(resolve, 0));
                  }
                  return {uploads, profileCalls, abortedProfiles};
                }
                """
            )
            browser.close()

    assert result["uploads"] == ["first.pdf", "second.pdf"]
    assert result["profileCalls"] == 2
    assert result["abortedProfiles"] == 1


def test_resume_upload_order_is_shared_across_browser_tabs():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context()
            reservation = {"value": 0}
            uploads: list[tuple[str, bytes]] = []
            profile_calls = {"first": 0, "second": 0}
            server_profile = {"title": "No resume"}

            def reserve_route(route):
                reservation["value"] += 1
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=(
                        '{"person_id":"shared-person","upload_order":'
                        f'{reservation["value"]}'
                        ',"identity_epoch":0}'
                    ),
                )

            def upload_route(label, title, upload_order):
                def handle(route):
                    uploads.append((label, route.request.post_data_buffer or b""))
                    server_profile["title"] = title
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=(
                            '{"status":"ok","upload_order":'
                            f'{upload_order}'
                            '}'
                        ),
                    )

                return handle

            def profile_route(label):
                def handle(route):
                    profile_calls[label] += 1
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=(
                            '{"roles":[{"title":"'
                            f'{server_profile["title"]}'
                            '",'
                            '"is_current":true}],"skills":[],"achievements":[]}'
                        ),
                    )

                return handle

            context.route("**/career-dna/ingest/resume/reserve", reserve_route)
            first_page = context.new_page()
            second_page = context.new_page()
            first_page.route(
                "**/career-dna/ingest/resume/upload",
                upload_route("first", "First Role", 1),
            )
            second_page.route(
                "**/career-dna/ingest/resume/upload",
                upload_route("second", "Newest Role", 2),
            )
            first_page.route("**/career-dna/profile/**", profile_route("first"))
            second_page.route("**/career-dna/profile/**", profile_route("second"))
            first_page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
            second_page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            first_page.evaluate(
                "_user = {name:'Shared', email:'shared@example.test', role:'seeker', personId:'shared-person'}"
            )
            first_page.evaluate(
                """
                () => {
                  setResumeFile(new File(['first'], 'first.pdf', {type:'application/pdf'}));
                  window.__tabUpload = _resumeUploadPromise;
                }
                """
            )
            first_result = first_page.evaluate(
                "async () => await window.__tabUpload"
            )
            first_page.wait_for_function(
                "() => _careerDNAProfile?.roles?.[0]?.title === 'First Role'"
            )
            second_page.evaluate(
                "_user = {name:'Shared', email:'shared@example.test', role:'seeker', personId:'shared-person'}"
            )
            second_page.evaluate(
                """
                () => {
                  setResumeFile(new File(['second'], 'second.pdf', {type:'application/pdf'}));
                  window.__tabUpload = _resumeUploadPromise;
                }
                """
            )
            second_result = second_page.evaluate(
                "async () => await window.__tabUpload"
            )
            second_page.wait_for_function(
                "() => _careerDNAProfile?.roles?.[0]?.title === 'Newest Role'"
            )
            first_page.wait_for_function(
                "() => _careerDNAProfile?.roles?.[0]?.title === 'Newest Role'"
            )
            first_status = first_page.locator("#resume-upload-status").inner_text()
            second_status = second_page.locator("#resume-upload-status").inner_text()
            first_resume = first_page.evaluate("_prefs.resume")
            second_resume = second_page.evaluate("_prefs.resume")
            browser.close()

    assert reservation["value"] == 2
    assert first_result["status"] == "ok"
    assert second_result["status"] == "ok"
    assert [label for label, _body in uploads] == ["first", "second"]
    assert b'filename="first.pdf"' in uploads[0][1]
    assert b'name="upload_order"\r\n\r\n1' in uploads[0][1]
    assert b'name="identity_epoch"\r\n\r\n0' in uploads[0][1]
    assert b'filename="second.pdf"' in uploads[1][1]
    assert b'name="upload_order"\r\n\r\n2' in uploads[1][1]
    assert b'name="identity_epoch"\r\n\r\n0' in uploads[1][1]
    assert profile_calls == {"first": 2, "second": 1}
    assert "resume uploaded" in first_status.lower()
    assert "resume uploaded" in second_status.lower()
    assert first_resume == "second.pdf"
    assert second_resume == "second.pdf"


def test_delayed_lower_order_response_cannot_regress_cross_tab_filename():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context()
            first_page = context.new_page()
            second_page = context.new_page()
            first_page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
            second_page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            first_page.evaluate(
                """
                () => {
                  window.__delayedUpload = {};
                  window.fetch = (url, options = {}) => {
                    const target = String(url);
                    if(target.includes('/career-dna/ingest/resume/reserve')) {
                      return Promise.resolve({ok:true, json:async () => ({upload_order:1, identity_epoch:0})});
                    }
                    if(target.includes('/career-dna/ingest/resume/upload')) {
                      return new Promise(resolve => {
                        __delayedUpload.resolve = () => resolve({
                          ok:true,
                          json:async () => ({status:'ok', upload_order:1})
                        });
                      });
                    }
                    if(target.includes('/career-dna/profile/')) {
                      return Promise.resolve({
                        ok:true,
                        json:async () => ({
                          roles:[{title:'Second Resume Role', is_current:true}],
                          skills:[],
                          achievements:[]
                        })
                      });
                    }
                    return Promise.reject(new Error(`Unexpected fetch ${url}`));
                  };
                  _user = {
                    name:'Shared', email:'shared@example.test',
                    role:'seeker', personId:'shared-delayed-person'
                  };
                  _prefs = {};
                  setResumeFile(new File(['first'], 'first.pdf', {type:'application/pdf'}));
                  __delayedUpload.promise = _resumeUploadPromise;
                }
                """
            )
            first_page.wait_for_function(
                "() => typeof __delayedUpload.resolve === 'function'"
            )
            second_page.evaluate(
                """
                () => {
                  window.fetch = (url, options = {}) => {
                    const target = String(url);
                    if(target.includes('/career-dna/ingest/resume/reserve')) {
                      return Promise.resolve({ok:true, json:async () => ({upload_order:2, identity_epoch:0})});
                    }
                    if(target.includes('/career-dna/ingest/resume/upload')) {
                      return Promise.resolve({
                        ok:true,
                        json:async () => ({status:'ok', upload_order:2})
                      });
                    }
                    if(target.includes('/career-dna/profile/')) {
                      return Promise.resolve({
                        ok:true,
                        json:async () => ({
                          roles:[{title:'Second Resume Role', is_current:true}],
                          skills:[],
                          achievements:[]
                        })
                      });
                    }
                    return Promise.reject(new Error(`Unexpected fetch ${url}`));
                  };
                  _user = {
                    name:'Shared', email:'shared@example.test',
                    role:'seeker', personId:'shared-delayed-person'
                  };
                  _prefs = {};
                  setResumeFile(new File(['second'], 'second.pdf', {type:'application/pdf'}));
                  window.__secondUpload = _resumeUploadPromise;
                }
                """
            )
            second_page.evaluate("async () => await window.__secondUpload")
            first_page.wait_for_function(
                "() => _prefs.resume === 'second.pdf' && _prefs.resumeUploadOrder === 2"
            )
            first_page.evaluate("__delayedUpload.resolve()")
            first_page.evaluate("async () => await __delayedUpload.promise")
            first_page.wait_for_function(
                "() => _careerDNAProfile?.roles?.[0]?.title === 'Second Resume Role'"
            )
            result = {
                "first": first_page.evaluate(
                    "({resume:_prefs.resume, order:_prefs.resumeUploadOrder, pending:_prefs.pendingResume || null})"
                ),
                "second": second_page.evaluate(
                    "({resume:_prefs.resume, order:_prefs.resumeUploadOrder, pending:_prefs.pendingResume || null})"
                ),
                "first_status": first_page.locator(
                    "#resume-upload-status"
                ).inner_text(),
            }
            browser.close()

    assert result["first"] == {"resume": "second.pdf", "order": 2, "pending": None}
    assert result["second"] == {"resume": "second.pdf", "order": 2, "pending": None}
    assert "newer resume upload" in result["first_status"].lower()


def test_an_undated_project_does_not_erase_dated_position_experience():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            result = page.evaluate(
                """
                () => {
                  const profile = {
                    completeness_pct: 20,
                    roles: [
                      {
                        title: 'Platform Engineer', company: 'Northstar',
                        start_date: '2020-01', end_date: '2022-01',
                        entry_kind: 'employment', sequence: 1
                      },
                      {
                        title: 'Migration Automation', company: 'Northstar',
                        start_date: null, end_date: null,
                        entry_kind: 'project', sequence: 2
                      }
                    ],
                    skills: [{name: 'Python'}], achievements: []
                  };
                  _prefs = {
                    experienceYears: '9',
                    experienceSource: 'career_dna_role_dates'
                  };
                  _careerDNAProfile = profile;
                  _syncPrefsFromCareerDNA(profile);
                  renderCareerDNAProfile(profile, '');
                  _renderInsightsProfile(profile);
                  previewResume();
                  return {
                    prefs: JSON.parse(localStorage.getItem('jg_prefs') || '{}'),
                    experience: document.getElementById('dna-experience')?.textContent || '',
                    totals: document.getElementById('dna-evidence-totals')?.textContent || '',
                    insights: document.getElementById('insight-profile-summary')?.innerText || '',
                    preview: document.getElementById('modal-content')?.innerText || ''
                  };
                }
                """
            )
            browser.close()

    assert result["experience"] == "2 years"
    assert result["prefs"]["experienceYears"] == "2"
    assert result["prefs"]["experienceSource"] == "career_dna_role_dates"
    assert result["totals"].startswith("1 roles |")
    assert "2 years" in result["insights"]
    assert "1 roles" in result["insights"]
    assert "2 years" in result["preview"]


def test_resume_upload_keeps_experience_unknown_when_role_dates_are_incomplete():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            result = page.evaluate(
                """
                async () => {
                  window.fetch = async (url) => {
                    if (String(url).includes('/career-dna/ingest/resume/upload')) {
                      return {ok: true, json: async () => ({status: 'ok'})};
                    }
                    if (String(url).includes('/career-dna/profile/')) {
                      return {
                        ok: true,
                        json: async () => ({
                          completeness_pct: 10,
                          roles: [{
                            title: 'Product Manager',
                            company: 'Growth Labs',
                            is_current: true,
                            start_date: null,
                            end_date: null
                          }],
                          skills: [{name: 'Research'}],
                          achievements: [],
                          additional_evidence: []
                        })
                      };
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };
                  _user = {name: 'Undated User', email: 'undated@example.test', role: 'seeker'};
                  _prefs = {};
                  const file = new File(['resume text'], 'undated.txt', {type: 'text/plain'});
                  await _uploadResumeBackground(
                    file, null, _personId(), _resumeUploadSessionId,
                    {uploadOrder: 1, identityEpoch: 0}
                  );
                  showPage('page-app');
                  navTo('resume');
                  await renderResumeStatus();
                  return {
                    prefs: JSON.parse(localStorage.getItem('jg_prefs') || '{}'),
                    experience: document.getElementById('dna-experience')?.textContent || '',
                    experienceTitle: document.getElementById('dna-experience')?.title || ''
                  };
                }
                """
            )
            browser.close()

    assert result["experience"] == "Unknown"
    assert "incomplete or invalid" in result["experienceTitle"]
    assert "experienceYears" not in result["prefs"]
    assert "experienceSource" not in result["prefs"]


def test_resume_upload_browser_flow_hides_provider_configuration_details():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            result = page.evaluate(
                """
                async () => {
                  window.fetch = async () => ({
                    ok: false,
                    status: 422,
                    json: async () => ({
                      detail: {
                        reason: 'llm_provider_not_configured',
                        message: 'Configure the selected AI provider to enable resume extraction.'
                      }
                    })
                  });

                  _user = {name: 'Browser User', email: 'browser.user@example.com', role: 'seeker'};
                  _prefs = {};
                  localStorage.setItem('jg_user', JSON.stringify(_user));
                  localStorage.setItem('jg_prefs', JSON.stringify(_prefs));

                  const file = new File(['resume text'], 'resume.txt', {type: 'text/plain'});
                  await _uploadResumeBackground(
                    file, null, _personId(), _resumeUploadSessionId,
                    {uploadOrder: 1, identityEpoch: 0}
                  );
                  return {
                    status: document.getElementById('resume-upload-status')?.textContent || '',
                    prefs: JSON.parse(localStorage.getItem('jg_prefs') || '{}')
                  };
                }
                """
            )
            browser.close()

    status_lower = result["status"].lower()
    assert "resume parsing is unavailable right now" in status_lower
    assert "anthropic" not in status_lower
    assert "api_key" not in status_lower
    assert "api key" not in status_lower
    assert result["prefs"].get("resumeIngested") is not True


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


def test_browser_match_refresh_failure_preserves_saved_brain_score_and_coverage():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
            page.evaluate(
                "async () => { if(_authBootstrapPromise) await _authBootstrapPromise; }"
            )

            modal_text = page.evaluate(
                """
                () => {
                  const job = normaliseJob({
                    id: 103,
                    title: 'Platform Engineer',
                    company: 'Acme Cloud',
                    match_score: 81,
                    match_quality: 'Excellent',
                    match_source: 'brain',
                    evidence_coverage: {
                      percentage: 73,
                      unknown_dimensions: ['cultural_fit']
                    }
                  });
                  showMatchModal(job, null, 'temporary provider timeout');
                  return document.getElementById('modal-content')?.textContent || '';
                }
                """
            )
            browser.close()

    assert "81%" in modal_text
    assert "Excellent" in modal_text
    assert "73% weighted evidence coverage" in modal_text
    assert "Showing the saved Brain AI score instead" in modal_text
    assert "Showing the local Career DNA score instead" not in modal_text


def test_browser_career_roadmap_hides_internal_agent_failure():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            roadmap_text = page.evaluate(
                """
                async () => {
                  window.fetch = async (url) => {
                    if (String(url).includes('/candidate/career-intelligence')) {
                      return {
                        ok: true,
                        json: async () => ({career_map: {error: 'agent_failed'}})
                      };
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };

                  _user = {name: 'Browser User', email: 'browser.user@example.com', role: 'seeker'};
                  _prefs = {currentTitle: 'Backend Engineer', targetRole: 'Staff Engineer'};
                  showPage('page-app');
                  navTo('coach');
                  subNavTo('coach', 'roadmap');
                  await generateRoadmap();
                  return document.getElementById('roadmap-content')?.innerText || '';
                }
                """
            )
            browser.close()

    assert "agent_failed" not in roadmap_text
    assert "Brain AI roadmap is unavailable right now." in roadmap_text


def test_browser_ai_coaching_interview_and_roadmap_use_dynamic_candidate_context():
    sync_api = _require_browser_tests()
    screenshot_dir = Path(__file__).resolve().parents[1] / "testruns"
    screenshot_dir.mkdir(exist_ok=True)
    coaching_screenshot_path = screenshot_dir / "browser-coaching-mobile.png"
    interview_screenshot_path = screenshot_dir / "browser-interview-mobile.png"

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            result = page.evaluate(
                """
                async () => {
                  const calls = [];
                  window.fetch = async (url, options = {}) => {
                    const body = options.body ? JSON.parse(options.body) : null;
                    calls.push({url: String(url), body});
                    if (String(url).includes('/candidate/interview-focus')) {
                      return {
                        ok: true,
                        json: async () => ({
                          predicted_focus_areas: ['Quantified platform impact'],
                          likely_questions: ['How did you reduce p95 latency by 38%?'],
                          preparation_tips: ['Explain the baseline and trade-off'],
                          red_flags_to_address: []
                        })
                      };
                    }
                    if (String(url).includes('/candidate/career-intelligence')) {
                      return {
                        ok: true,
                        json: async () => ({
                          career_map: {
                            highest_leverage_move: 'Own one cross-team platform initiative with measured outcomes.'
                          },
                          salary_intelligence: {
                            summary: 'Target the market median and validate total compensation.'
                          },
                          alternate_paths: {
                            summary: 'Developer productivity is a credible adjacent path.'
                          }
                        })
                      };
                    }
                    if (String(url).includes('/brain/invoke')) {
                      if (body.request_type === 'mentor_session') {
                        return {
                          ok: true,
                          json: async () => ({result: {
                            response: 'Use your Python platform evidence and clarify cross-team scope.'
                          }})
                        };
                      }
                      if (body.request_type === 'interview_prep') {
                        return {
                          ok: true,
                          json: async () => ({result: {
                            feedback: 'Your measured result is strong; add the initial constraint and trade-off.'
                          }})
                        };
                      }
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };

                  _user = {name: 'Ananya Rao', email: 'ananya.rao@example.test', role: 'seeker'};
                  _prefs = {
                    currentTitle: 'Senior Backend Engineer',
                    targetRole: 'Staff Platform Engineer',
                    skills: ['Python', 'FastAPI', 'PostgreSQL'],
                    salaryExpectation: '45 LPA',
                    locations: ['Pune, India'],
                    resumeSummary: 'Reduced p95 latency by 38% at FinGrid.'
                  };
                  showPage('page-app');
                  navTo('coach');

                  subNavTo('coach', 'brain');
                  document.getElementById('brain-input').value = 'How should I prepare for Staff scope?';
                  await sendBrain();
                  document.getElementById('brain-input').value = 'Which evidence should I lead with?';
                  await sendBrain();
                  document.getElementById('brain-chat').innerHTML = '';
                  renderBrainConversation();
                  const rehydratedBrainText = document.getElementById('brain-chat').innerText;

                  subNavTo('coach', 'interview');
                  document.getElementById('ip-role').value = 'Software Engineer';
                  await startInterviewPrep();
                  const inputRowDisplay = getComputedStyle(document.getElementById('ip-input-row')).display;
                  document.getElementById('ip-input').value = 'I profiled the hot path and reduced p95 latency by 38%.';
                  await sendIPAnswer();

                  subNavTo('coach', 'roadmap');
                  await generateRoadmap();

                  return {
                    calls,
                    personId: _personId(),
                    brainText: document.getElementById('brain-chat').innerText,
                    rehydratedBrainText,
                    interviewText: document.getElementById('ip-chat').innerText,
                    roadmapText: document.getElementById('roadmap-content').innerText,
                    inputRowDisplay,
                    scrollWidth: document.documentElement.scrollWidth,
                    viewportWidth: window.innerWidth
                    };
                }
                """
            )
            page.locator("#subtab-brain").click()
            assert "Which evidence should I lead with?" in page.locator(
                "#brain-chat"
            ).inner_text()
            assert page.locator(
                "#brain-chat .bubble-brain",
                has_text="Use your Python platform evidence",
            ).count() == 2
            page.screenshot(path=str(coaching_screenshot_path))

            page.locator("#subtab-interview").click()
            assert "How did you reduce p95 latency by 38%?" in page.locator(
                "#ip-chat"
            ).inner_text()
            assert "Your measured result is strong" in page.locator(
                "#ip-chat"
            ).inner_text()
            page.screenshot(path=str(interview_screenshot_path))
            browser.close()

    assert len(result["personId"].split("-")) == 5
    assert "Use your Python platform evidence" in result["brainText"]
    assert "Which evidence should I lead with?" in result["rehydratedBrainText"]
    assert "How did you reduce p95 latency by 38%?" in result["interviewText"]
    assert "Your measured result is strong" in result["interviewText"]
    assert "Own one cross-team platform initiative" in result["roadmapText"]
    assert "Target the market median" in result["roadmapText"]
    assert "Developer productivity" in result["roadmapText"]
    assert result["inputRowDisplay"] == "flex"
    assert result["scrollWidth"] <= result["viewportWidth"] + 1

    mentor_calls = [
        call["body"] for call in result["calls"]
        if call["body"] and call["body"].get("request_type") == "mentor_session"
    ]
    mentor = mentor_calls[0]
    interview = next(
        call["body"] for call in result["calls"]
        if call["body"] and call["body"].get("request_type") == "interview_prep"
    )
    focus = next(
        call["body"] for call in result["calls"]
        if "/candidate/interview-focus" in call["url"]
    )
    roadmap = next(
        call["body"] for call in result["calls"]
        if "/candidate/career-intelligence" in call["url"]
    )
    assert mentor["user_id"] == result["personId"]
    assert mentor["payload"]["current_role"] == "Senior Backend Engineer"
    assert mentor["payload"]["target_role"] == "Staff Platform Engineer"
    assert mentor["payload"]["skills"] == ["Python", "FastAPI", "PostgreSQL"]
    assert len(mentor_calls) == 2
    assert mentor_calls[0]["session_id"] == mentor_calls[1]["session_id"]
    assert mentor_calls[0]["payload"]["conversation_history"] == []
    assert mentor_calls[1]["payload"]["conversation_history"] == [
        {"role": "user", "content": "How should I prepare for Staff scope?"},
        {
            "role": "assistant",
            "content": "Use your Python platform evidence and clarify cross-team scope."
        },
    ]
    assert interview["user_id"] == result["personId"]
    assert interview["payload"]["question"] == "How did you reduce p95 latency by 38%?"
    assert "reduced p95 latency by 38%" in interview["payload"]["answer"]
    assert focus["person_id"] == result["personId"]
    assert focus["interview_type"] == "Behavioral"
    assert roadmap["person_id"] == result["personId"]
    assert roadmap["current_role"] == "Senior Backend Engineer"
    assert roadmap["target_role"] == "Staff Platform Engineer"
    assert "38%" in roadmap["career_dna_summary"]
    assert coaching_screenshot_path.stat().st_size > 5_000
    assert interview_screenshot_path.stat().st_size > 5_000


def test_browser_mobile_job_actions_are_not_covered_by_match_panel():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
            page.evaluate(
                """
                () => {
                  _user = {name: 'Mobile User', email: 'mobile@example.test', role: 'seeker'};
                  _prefs = {currentTitle: 'Backend Engineer', skills: ['Python']};
                  showPage('page-app');
                  navTo('discover');
                  _discoveredJobs = [normaliseJob({
                    id: 901,
                    title: 'Senior Backend Platform Engineer',
                    company: 'Acme Cloud',
                    location: 'Remote',
                    match_score: 72,
                    match_quality: 'Strong',
                    match_source: 'brain',
                    career_dna_score: 80,
                    industry_score: 75,
                    salary_score: 70,
                    growth_score: 78,
                    top_reasons: 'Strong platform evidence'
                  })];
                  renderJobs(_discoveredJobs);
                  window.__coachClicked = false;
                  deepMatchJob = () => { window.__coachClicked = true; };
                }
                """
            )

            coach_button = page.locator(".jc-btn-secondary", has_text="Ask Coach")
            coach_button.click()
            layout = page.evaluate(
                """
                () => {
                  const action = [...document.querySelectorAll('.jc-btn-secondary')]
                    .find(el => el.textContent.includes('Ask Coach')).getBoundingClientRect();
                  const match = document.querySelector('.jc-match').getBoundingClientRect();
                  const card = document.querySelector('.jc-card').getBoundingClientRect();
                  return {
                    clicked: window.__coachClicked,
                    action: {left: action.left, right: action.right, top: action.top, bottom: action.bottom},
                    match: {left: match.left, right: match.right, top: match.top, bottom: match.bottom},
                    card: {left: card.left, right: card.right},
                    viewportWidth: window.innerWidth,
                    scrollWidth: document.documentElement.scrollWidth
                  };
                }
                """
            )
            browser.close()

    assert layout["clicked"] is True
    assert layout["action"]["bottom"] <= layout["match"]["top"] + 1
    assert layout["action"]["left"] >= layout["card"]["left"]
    assert layout["action"]["right"] <= layout["card"]["right"] + 1
    assert layout["scrollWidth"] <= layout["viewportWidth"] + 1


def test_browser_insights_use_person_scoped_jobs_applications_and_profile_evidence():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page_errors: list[str] = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            result = page.evaluate(
                """
                async () => {
                  const calls = [];
                  window.fetch = async (url) => {
                    calls.push(String(url));
                    if (String(url).includes('/jobs/discovered?')) {
                      return {ok: true, json: async () => ({count: 2, jobs: [{id: 1}, {id: 2}]})};
                    }
                    if (String(url).includes('/career-dna/applications/')) {
                      return {ok: true, json: async () => ({applications: [
                        {application_id: 'a1', current_status: 'applied'},
                        {application_id: 'a2', current_status: 'interview_scheduled'},
                        {application_id: 'a3', current_status: 'offer_received'}
                      ]})};
                    }
                    if (String(url).includes('/career-dna/profile/')) {
                      return {ok: true, json: async () => ({
                        completeness_pct: 64,
                        roles: [{
                          title: 'Senior Backend Engineer',
                          company: 'FinGrid',
                          start_date: '2019-01-01',
                          end_date: '2024-12-31',
                          is_current: true
                        }],
                        skills: [{name: 'Python'}, {name: 'FastAPI'}],
                        achievements: [],
                        goals: [{target_role: 'Staff Platform Engineer', salary_floor_inr: 4500000}],
                        additional_evidence: []
                      })};
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };
                  _user = {
                    name: 'Scoped User',
                    email: 'scoped@example.test',
                    role: 'seeker',
                    personId: 'person-insights-123'
                  };
                  _prefs = {};
                  showPage('page-app');
                  await navTo('insights');
                  return {
                    calls,
                    text: document.getElementById('section-insights')?.innerText || '',
                    jobs: document.getElementById('insight-jobs-count')?.textContent || '',
                    applications: document.getElementById('insight-applications-count')?.textContent || '',
                    interviews: document.getElementById('insight-interviews-count')?.textContent || '',
                    salaryState: document.getElementById('insight-salary-state')?.textContent || '',
                    requestState: document.getElementById('insights-request-state')?.innerText || '',
                    scrollWidth: document.documentElement.scrollWidth,
                    viewportWidth: window.innerWidth
                  };
                }
                """
            )
            browser.close()

    assert page_errors == []
    assert result["jobs"] == "2"
    assert result["applications"] == "3"
    assert result["interviews"] == "1"
    assert result["salaryState"] == "Unverified"
    assert "Senior Backend Engineer" in result["text"]
    assert "6 years" in result["text"]
    assert "₹45,00,000" in result["text"]
    assert "not verified market estimates" in result["text"]
    assert "person-scoped API evidence" in result["requestState"]
    assert all("person-insights-123" in call for call in result["calls"])
    assert result["scrollWidth"] <= result["viewportWidth"] + 1


def test_stale_insights_response_cannot_restore_signed_out_account_data():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            page.evaluate(
                """
                () => {
                  window.__staleInsights = {requests:[]};
                  window.fetch = (url, options = {}) => new Promise(resolve => {
                    __staleInsights.requests.push({url:String(url), options, resolve});
                  });
                  _user = {
                    name:'Account A',
                    email:'a@example.test',
                    role:'seeker',
                    personId:'person-a'
                  };
                  _prefs = {currentTitle:'Account A Current'};
                  localStorage.setItem('jg_user', JSON.stringify(_user));
                  localStorage.setItem('jg_prefs', JSON.stringify(_prefs));
                  __staleInsights.promise = loadInsights();
                }
                """
            )
            page.wait_for_function(
                "() => __staleInsights.requests.length === 3"
            )
            result = page.evaluate(
                """
                async () => {
                  signOutUser();
                  _user = {
                    name:'Account B',
                    email:'b@example.test',
                    role:'seeker',
                    personId:'person-b'
                  };
                  _prefs = {currentTitle:'Account B Current'};
                  localStorage.setItem('jg_user', JSON.stringify(_user));
                  localStorage.setItem('jg_prefs', JSON.stringify(_prefs));

                  __staleInsights.requests.forEach(request => {
                    let payload;
                    if(request.url.includes('/jobs/discovered?')) payload = {count:1, jobs:[{id:1}]};
                    else if(request.url.includes('/applications/')) payload = {applications:[]};
                    else payload = {
                      roles:[{title:'Account A Stale Role', is_current:true}],
                      skills:[{name:'Account A Skill'}],
                      achievements:[]
                    };
                    request.resolve({ok:true, json:async () => payload});
                  });
                  await __staleInsights.promise;
                  return {
                    profile:_careerDNAProfile,
                    profilePersonId:_careerDNAProfilePersonId,
                    prefs:JSON.parse(localStorage.getItem('jg_prefs') || '{}'),
                    profileText:document.getElementById('dna-current-role')?.textContent || ''
                  };
                }
                """
            )
            browser.close()

    assert result["profile"] is None
    assert result["profilePersonId"] == ""
    assert result["prefs"] == {"currentTitle": "Account B Current"}
    assert "Account A" not in result["profileText"]


def test_successful_upload_invalidates_insights_started_during_upload():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            page.evaluate(
                """
                () => {
                  window.__uploadInsightsRace = {
                    insightRequests:[],
                    uploadCommitted:false
                  };
                  window.fetch = (url, options = {}) => {
                    const target = String(url);
                    if(target.includes('/career-dna/ingest/resume/reserve')) {
                      return Promise.resolve({
                        ok:true,
                        json:async () => ({upload_order:1, identity_epoch:0})
                      });
                    }
                    if(target.includes('/career-dna/ingest/resume/upload')) {
                      return new Promise(resolve => {
                        __uploadInsightsRace.resolveUpload = () => {
                          __uploadInsightsRace.uploadCommitted = true;
                          resolve({
                            ok:true,
                            json:async () => ({status:'ok', upload_order:1})
                          });
                        };
                      });
                    }
                    if(
                      target.includes('/jobs/discovered?')
                      && __uploadInsightsRace.uploadCommitted
                    ) {
                      return Promise.resolve({
                        ok:true,
                        json:async () => ({count:2, jobs:[{id:1}, {id:2}]})
                      });
                    }
                    if(
                      target.includes('/career-dna/applications/')
                      && __uploadInsightsRace.uploadCommitted
                    ) {
                      return Promise.resolve({
                        ok:true,
                        json:async () => ({applications:[]})
                      });
                    }
                    if(
                      target.includes('/career-dna/profile/')
                      && __uploadInsightsRace.uploadCommitted
                    ) {
                      return Promise.resolve({
                        ok:true,
                        json:async () => ({
                          roles:[{title:'Current Resume Role', is_current:true}],
                          skills:[{name:'Current Skill'}],
                          achievements:[]
                        })
                      });
                    }
                    if(
                      target.includes('/jobs/discovered?')
                      || target.includes('/career-dna/applications/')
                      || target.includes('/career-dna/profile/')
                    ) {
                      return new Promise(resolve => {
                        __uploadInsightsRace.insightRequests.push({target, options, resolve});
                      });
                    }
                    return Promise.reject(new Error(`Unexpected fetch ${url}`));
                  };
                  _user = {
                    name:'Upload Insights User',
                    email:'upload-insights@example.test',
                    role:'seeker',
                    personId:'upload-insights-person'
                  };
                  _prefs = {};
                  showPage('page-app');
                  document.querySelectorAll('.section-panel').forEach(section => {
                    section.classList.remove('active');
                  });
                  document.getElementById('section-insights').classList.add('active');
                  setResumeFile(new File(['resume'], 'current.pdf', {type:'application/pdf'}));
                  __uploadInsightsRace.uploadPromise = _resumeUploadPromise;
                }
                """
            )
            page.wait_for_function(
                "() => typeof __uploadInsightsRace.resolveUpload === 'function'"
            )
            page.evaluate(
                "() => { __uploadInsightsRace.insightsPromise = loadInsights(); }"
            )
            page.wait_for_function(
                "() => __uploadInsightsRace.insightRequests.length === 3"
            )
            page.evaluate("__uploadInsightsRace.resolveUpload()")
            page.evaluate(
                """
                async () => {
                  await __uploadInsightsRace.uploadPromise;
                  if(_resumeProfileRefreshPromise) await _resumeProfileRefreshPromise;
                }
                """
            )
            page.wait_for_function(
                "() => document.getElementById('insights-request-state').innerText.includes('person-scoped API evidence')"
            )
            result = page.evaluate(
                """
                async () => {
                  __uploadInsightsRace.insightRequests.forEach(request => {
                    let payload;
                    if(request.target.includes('/jobs/discovered?')) payload = {count:1, jobs:[{id:1}]};
                    else if(request.target.includes('/applications/')) payload = {applications:[]};
                    else payload = {
                      roles:[{title:'Stale Pre-upload Role', is_current:true}],
                      skills:[{name:'Stale Skill'}],
                      achievements:[]
                    };
                    request.resolve({ok:true, json:async () => payload});
                  });
                  await __uploadInsightsRace.insightsPromise;
                  return {
                    title:_careerDNAProfile?.roles?.[0]?.title || '',
                    profilePersonId:_careerDNAProfilePersonId,
                    prefs:JSON.parse(localStorage.getItem('jg_prefs') || '{}'),
                    insightText:document.getElementById('section-insights').innerText,
                    insightState:document.getElementById('insights-request-state').innerText
                  };
                }
                """
            )
            browser.close()

    assert result["title"] == "Current Resume Role"
    assert result["profilePersonId"] == "upload-insights-person"
    assert result["prefs"]["currentTitle"] == "Current Resume Role"
    assert result["prefs"]["skills"] == ["Current Skill"]
    assert "Current Resume Role" in result["insightText"]
    assert "Stale Pre-upload Role" not in result["insightText"]
    assert "person-scoped API evidence" in result["insightState"]


def test_browser_profile_and_insight_request_errors_are_visible_and_values_stay_unknown():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page_errors: list[str] = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            result = page.evaluate(
                """
                async () => {
                  window.fetch = async () => ({
                    ok: false,
                    status: 503,
                    json: async () => ({detail: 'provider_internal_secret'})
                  });
                  _user = {
                    name: 'Failure User',
                    email: 'failure@example.test',
                    role: 'seeker',
                    personId: 'person-failure-123'
                  };
                  _prefs = {};
                  showPage('page-app');
                  await navTo('resume');
                  const resumeState = document.getElementById('career-dna-request-state')?.innerText || '';
                  const resumeText = document.getElementById('section-resume')?.innerText || '';
                  await navTo('insights');
                  return {
                    resumeState,
                    resumeText,
                    insightState: document.getElementById('insights-request-state')?.innerText || '',
                    insightText: document.getElementById('section-insights')?.innerText || '',
                    scrollWidth: document.documentElement.scrollWidth,
                    viewportWidth: window.innerWidth
                  };
                }
                """
            )
            browser.close()

    assert page_errors == []
    assert "Career DNA could not be loaded" in result["resumeState"]
    assert "Unknown" in result["resumeText"]
    assert "All values remain unknown" in result["insightState"]
    assert result["insightText"].count("Unknown") >= 5
    assert "provider_internal_secret" not in result["resumeText"]
    assert "provider_internal_secret" not in result["insightText"]
    assert result["scrollWidth"] <= result["viewportWidth"] + 1


def test_browser_delete_my_data_confirms_calls_api_cleans_local_state_and_shows_success():
    sync_api = _require_browser_tests()
    screenshot_path = (
        Path(__file__).resolve().parents[1]
        / "testruns"
        / "browser-delete-my-data-success.png"
    )
    screenshot_path.parent.mkdir(exist_ok=True)

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
            page.evaluate(
                """
                () => {
                  window.__deleteCalls = [];
                  window.fetch = async (url, options = {}) => {
                    window.__deleteCalls.push({url: String(url), method: options.method || 'GET'});
                    return {
                      ok: true,
                      status: 200,
                      json: async () => ({status: 'deleted', person_id: 'person-delete-123'})
                    };
                  };
                  _user = {
                    name: 'Delete User',
                    email: 'delete@example.test',
                    role: 'seeker',
                    personId: 'person-delete-123'
                  };
                  _prefs = {skills: ['Python'], resume: 'private-resume.pdf'};
                  localStorage.setItem('jg_user', JSON.stringify(_user));
                  localStorage.setItem('jg_prefs', JSON.stringify(_prefs));
                  localStorage.setItem('jg_brain_session_person-delete-123', JSON.stringify({turns: ['private']}));
                  sessionStorage.setItem('jg_private_session', 'private');
                  showPage('page-app');
                  navTo('profile');
                }
                """
            )

            page.locator("#delete-my-data-button").click()
            assert page.locator("#confirm-delete-data-button").is_disabled()
            page.locator("#delete-data-confirmation-input").fill("DELETE")
            assert page.locator("#confirm-delete-data-button").is_enabled()
            page.locator("#confirm-delete-data-button").click()
            page.locator("#delete-data-success-view").wait_for(state="visible")

            assert "Your data has been deleted" in page.locator("#modal-content").inner_text()
            assert page.locator("#page-auth").is_visible()
            state = page.evaluate(
                """
                () => ({
                  calls: window.__deleteCalls,
                  localKeys: Object.keys(localStorage).filter(key => key.startsWith('jg_')),
                  sessionKeys: Object.keys(sessionStorage).filter(key => key.startsWith('jg_')),
                  user: _user,
                  prefs: _prefs
                })
                """
            )
            assert state["calls"] == [
                {
                    "url": "http://localhost:8000/user/person-delete-123",
                    "method": "DELETE",
                }
            ]
            assert state["localKeys"] == []
            assert state["sessionKeys"] == []
            assert state["user"] is None
            assert state["prefs"] == {}
            page.screenshot(path=str(screenshot_path))
            browser.close()

    assert screenshot_path.stat().st_size > 5_000


def test_browser_delete_my_data_failure_preserves_local_state_and_shows_retry():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
            page.evaluate(
                """
                () => {
                  window.fetch = async () => ({
                    ok: false,
                    status: 503,
                    json: async () => ({detail: {status: 'partial'}})
                  });
                  _user = {
                    name: 'Retry User',
                    email: 'retry@example.test',
                    role: 'seeker',
                    personId: 'person-retry-123'
                  };
                  _prefs = {skills: ['Python']};
                  localStorage.setItem('jg_user', JSON.stringify(_user));
                  localStorage.setItem('jg_prefs', JSON.stringify(_prefs));
                  showPage('page-app');
                  navTo('profile');
                }
                """
            )
            page.locator("#delete-my-data-button").click()
            page.locator("#delete-data-confirmation-input").fill("DELETE")
            page.locator("#confirm-delete-data-button").click()
            page.get_by_role("button", name="Retry deletion").wait_for(state="visible")
            state = page.evaluate(
                """
                () => ({
                  modalText: document.getElementById('modal-content')?.innerText || '',
                  pageStatus: document.getElementById('delete-data-status')?.innerText || '',
                  user: JSON.parse(localStorage.getItem('jg_user') || 'null'),
                  prefs: JSON.parse(localStorage.getItem('jg_prefs') || 'null')
                })
                """
            )
            browser.close()

    assert "did not complete in every data store" in state["modalText"]
    assert "did not complete in every data store" in state["pageStatus"]
    assert state["user"]["personId"] == "person-retry-123"
    assert state["prefs"] == {"skills": ["Python"]}


def test_browser_profile_hydrates_and_persists_user_values():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            page.evaluate(
                """
                () => {
                  _user = {name: 'Ananya Rao', email: 'ananya@example.test', role: 'seeker'};
                  _prefs = {
                    currentTitle: 'Senior Backend Engineer',
                    experienceYears: '7',
                    skills: ['Python', 'FastAPI', 'PostgreSQL']
                  };
                  showPage('page-app');
                  navTo('profile');
                }
                """
            )

            assert page.locator("#prof-name").input_value() == "Ananya Rao"
            assert page.locator("#prof-email").input_value() == "ananya@example.test"
            assert page.locator("#prof-title").input_value() == "Senior Backend Engineer"
            assert page.locator("#prof-exp").input_value() == "7"
            assert page.locator("#prof-skills").input_value() == "Python, FastAPI, PostgreSQL"

            page.locator("#prof-title").fill("Staff Backend Engineer")
            page.locator("#prof-skills").fill("Python, FastAPI, PostgreSQL, Neo4j")
            page.get_by_role("button", name="Save Profile").click()
            saved = page.evaluate(
                """
                () => ({
                  user: JSON.parse(localStorage.getItem('jg_user') || '{}'),
                  prefs: JSON.parse(localStorage.getItem('jg_prefs') || '{}')
                })
                """
            )
            browser.close()

    assert saved["user"]["name"] == "Ananya Rao"
    assert saved["prefs"]["currentTitle"] == "Staff Backend Engineer"
    assert saved["prefs"]["skills"] == ["Python", "FastAPI", "PostgreSQL", "Neo4j"]


def test_browser_sign_out_clears_auth_fields_and_local_session():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            state = page.evaluate(
                """
                () => {
                  _user = {name: 'Private User', email: 'private@example.test', role: 'recruiter'};
                  _prefs = {company: 'Private Company'};
                  localStorage.setItem('jg_user', JSON.stringify(_user));
                  localStorage.setItem('jg_prefs', JSON.stringify(_prefs));
                  document.getElementById('auth-name').value = _user.name;
                  document.getElementById('auth-email').value = _user.email;
                  document.getElementById('auth-pass').value = 'PrivatePassword123!';
                  document.getElementById('resume-preview').style.display = 'flex';
                  document.getElementById('resume-fname').textContent = 'private-resume.pdf';
                  document.getElementById('resume-fsize').textContent = '42.0 KB';
                  _setResumeUploadStatus('ok', 'Private resume uploaded.');
                  setResumePageStatus('ok', 'Private Career DNA loaded.');
                  _setInsightMetric('insight-jobs-count', 'insight-jobs-source', '99', 'Private jobs');
                  _setInsightMetric('insight-applications-count', 'insight-applications-source', '88', 'Private applications');
                  _renderInsightsProfile({
                    roles:[{title:'Private Account Role', is_current:true}],
                    skills:[],
                    goals:[{target_role:'Private Goal', salary_floor_inr:9999999}]
                  });

                  signOutUser();
                  return {
                    name: document.getElementById('auth-name').value,
                    email: document.getElementById('auth-email').value,
                    password: document.getElementById('auth-pass').value,
                    user: localStorage.getItem('jg_user'),
                    prefs: localStorage.getItem('jg_prefs'),
                    resumePreview: document.getElementById('resume-preview').style.display,
                    resumeFilename: document.getElementById('resume-fname').textContent,
                    resumeSize: document.getElementById('resume-fsize').textContent,
                    uploadStatus: document.getElementById('resume-upload-status').textContent,
                    uploadStatusDisplay: document.getElementById('resume-upload-status').style.display,
                    pageStatus: document.getElementById('resume-page-status').textContent,
                    pageStatusDisplay: document.getElementById('resume-page-status').style.display,
                    insightJobs: document.getElementById('insight-jobs-count').textContent,
                    insightApplications: document.getElementById('insight-applications-count').textContent,
                    insightProfile: document.getElementById('insight-profile-summary').textContent,
                    insightSalary: document.getElementById('insight-salary-values').textContent
                  };
                }
                """
            )
            browser.close()

    assert state == {
        "name": "",
        "email": "",
        "password": "",
        "user": None,
        "prefs": None,
        "resumePreview": "none",
        "resumeFilename": "",
        "resumeSize": "",
        "uploadStatus": "",
        "uploadStatusDisplay": "none",
        "pageStatus": "",
        "pageStatusDisplay": "none",
        "insightJobs": "Unknown",
        "insightApplications": "Unknown",
        "insightProfile": "No active profile evidence is loaded.",
        "insightSalary": "No active compensation evidence is loaded.",
    }


def test_browser_coach_settings_and_availability_persist_exact_values():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")

            state = page.evaluate(
                """
                () => {
                  _user = {name: 'Kavya Coach', email: 'kavya@example.test', role: 'coach'};
                  _coachProfile = {};
                  localStorage.removeItem('jg_coach_profile');

                  renderCoachSettings();
                  document.getElementById('coach-setting-email').value = 'notify@example.test';
                  document.getElementById('coach-setting-email-bookings').checked = false;
                  document.getElementById('coach-setting-sms').checked = true;
                  document.getElementById('coach-setting-public').checked = false;
                  saveCoachSettings();

                  document.getElementById('coach-setting-email').value = '';
                  document.getElementById('coach-setting-email-bookings').checked = true;
                  document.getElementById('coach-setting-sms').checked = false;
                  document.getElementById('coach-setting-public').checked = true;
                  renderCoachSettings();

                  renderAvailability();
                  const firstSlot = document.querySelector('.avail-slot');
                  const firstKey = firstSlot.dataset.availabilityKey;
                  const wasSelected = firstSlot.classList.contains('sel');
                  firstSlot.click();
                  saveAvailability();
                  renderAvailability();
                  const restored = document.querySelector(`[data-availability-key="${firstKey}"]`);

                  return {
                    settings: {
                      email: document.getElementById('coach-setting-email').value,
                      emailBookings: document.getElementById('coach-setting-email-bookings').checked,
                      sms: document.getElementById('coach-setting-sms').checked,
                      publicProfile: document.getElementById('coach-setting-public').checked
                    },
                    firstSlotChanged: restored.classList.contains('sel') !== wasSelected,
                    stored: JSON.parse(localStorage.getItem('jg_coach_profile') || '{}')
                  };
                }
                """
            )
            browser.close()

    assert state["settings"] == {
        "email": "notify@example.test",
        "emailBookings": False,
        "sms": True,
        "publicProfile": False,
    }
    assert state["firstSlotChanged"] is True
    assert state["stored"]["settings"]["notificationEmail"] == "notify@example.test"
    assert state["stored"]["settings"]["sms"] is True
    assert isinstance(state["stored"]["availability"], list)
