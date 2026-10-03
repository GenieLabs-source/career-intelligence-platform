from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRODUCT = ROOT / "ui" / "product"


def _page(name: str) -> str:
    return (PRODUCT / name).read_text(encoding="utf-8")


def test_voice_controls_are_disabled_in_production_but_testable_on_loopback():
    coach = _page("coach.html")
    signup = _page("signup.html")

    coach_button = coach[
        coach.index('<button type="button" class="voice-fab"'):
        coach.index("</button>", coach.index('<button type="button" class="voice-fab"'))
    ]
    # Production keeps the dormant implementation behind an explicit gate.
    # Loopback remains enabled so the provider lifecycle stays testable.
    assert "disabled" in coach_button
    assert 'aria-disabled="true"' in coach_button
    assert 'aria-pressed="false"' in coach_button
    assert 'aria-label="Voice coaching is temporarily unavailable"' in coach_button
    assert 'title="Voice coaching is temporarily unavailable"' in coach_button
    assert "Voice unavailable" in coach_button
    assert "Coming soon" not in coach_button
    assert "const VOICE_AVAILABLE=IS_LOCAL_DEMO;" in coach

    send_busy = coach[coach.index("function setSendBusy(busy)"):]
    send_busy = send_busy[:send_busy.index("function abandonPendingSend()")]
    voice_state = coach[coach.index("function syncVoiceButtonState()") :]
    voice_state = voice_state[:voice_state.index("async function recordTurn")]
    reset_voice = coach[coach.index("function resetVoiceUI(generation)"):]
    reset_voice = reset_voice[:reset_voice.index("async function teardownVoice")]
    assert "syncVoiceButtonState();" in send_busy
    assert (
        "!VOICE_AVAILABLE||!voiceUiReady||sendInFlight||Boolean(pendingSend)||voiceTransitioning"
        in voice_state
    )
    assert 'button.setAttribute("aria-disabled",disabled?"true":"false")' in voice_state
    assert (
        'button.setAttribute("aria-pressed",VOICE_AVAILABLE&&voiceOn?"true":"false")'
        in voice_state
    )
    assert "syncVoiceButtonState();" in reset_voice
    assert '$("#mic").disabled=' not in reset_voice
    assert "if(!VOICE_AVAILABLE) return;" in coach
    assert (
        "if(!VOICE_AVAILABLE||!voiceUiReady||sendInFlight||pendingSend||voiceTransitioning) return"
        in coach
    )
    assert "voiceUiReady=true;\n    syncVoiceButtonState();" in coach

    assert (
        "var INTERVIEW_VOICE_AVAILABLE = window.StarityAPI.isLocalDemo();"
        in signup
    )
    assert "mode === 'voice' && INTERVIEW_VOICE_AVAILABLE" in signup
    assert "if (!INTERVIEW_VOICE_AVAILABLE) return;" in signup
    assert (
        'title="Voice coaching is temporarily unavailable" disabled '
        'onclick="setMode(\'voice\')">Voice</button>'
        in signup
    )
    assert 'id="iv-mic" aria-label="Start voice conversation"' in signup
    signup_mic = signup[
        signup.index('<button type="button" class="iv-mic"'):
        signup.index("</button>", signup.index('<button type="button" class="iv-mic"'))
    ]
    assert 'onclick="toggleMic()"' in signup_mic
    assert "hidden" not in signup_mic
    assert "disabled" not in signup_mic
    assert "var ivVoiceTransitioning = false;" in signup
    assert "var IV_PROVIDER_START_TIMEOUT_MS = 30000;" in signup
    assert "var IV_PROVIDER_END_TIMEOUT_MS = 1500;" in signup
    assert "ivInterviewInputEnabled && !ivVoiceTransitioning" in signup
    assert "ivVoiceTransitioning\n  ) return;" in signup
    assert "ivMode !== 'text'" in signup


def test_signup_voice_teardown_is_bounded_and_finalizes_independently():
    source = _page("signup.html")
    provider_end = source[
        source.index("async function _endInterviewVoiceProvider"):
        source.index("async function stopInterviewVoice")
    ]
    teardown = source[
        source.index("async function stopInterviewVoice"):
        source.index("async function _retryVoiceDiscoveryTurn")
    ]
    provider_start = source[
        source.index("async function _startInterviewVoiceProvider"):
        source.index("async function stopInterviewVoice")
    ]
    mode_switch = source[
        source.index("function setMode(mode)"):
        source.index("async function _voiceBrainPost")
    ]

    assert "Promise.race([" in provider_end
    assert "IV_PROVIDER_END_TIMEOUT_MS" in provider_end
    assert "conversation.endSession()" in provider_end
    assert "Promise.race([providerStart, cancellation])" in provider_start
    assert "IV_PROVIDER_START_TIMEOUT_MS" in provider_start
    assert "ivVoiceProviderStartCancel = cancel" in provider_start
    assert "client.Conversation.startSession(options)" in provider_start
    assert "_endInterviewVoiceProvider(conversation)" in provider_start
    assert "if (!abandoned || !conversation) return;" in provider_start
    assert "cancelProviderStart('Voice provider connection was stopped')" in teardown
    assert "tasks.push(_endInterviewVoiceProvider(conversation));" in teardown
    assert "tasks.push(_finalizeInterviewVoice(token, ownerId));" in teardown
    assert "await Promise.allSettled(tasks);" in teardown
    assert "ivVoiceTransitioning = true;" in mode_switch
    assert "stopInterviewVoice(true)" in mode_switch
    assert "pendingStart || Promise.resolve()" in mode_switch


def test_signup_offers_google_and_email_password_with_one_landing():
    source = _page("signup.html")

    assert "Sign in or create your account" in source
    assert "Continue with Google, or use your email and a password" in source
    assert "Returning users go straight to their saved profile" in source
    assert source.count('class="step-label done">Your account</span>') == 2
    # Google and the email form both land in the same continuation, so a
    # person is routed the same way whichever door they came through.
    assert source.count("await _finishSignIn(result);") == 2
    assert "await _continueAfterAuthentication(authedId, result, true);" in source


def test_signup_prepares_newly_authenticated_people_before_resume_upload():
    source = _page("signup.html")
    welcome = source[
        source.index('id="page-welcome"'):
        source.index('id="page-resume"')
    ]
    continuation = source[
        source.index("async function _continueAfterAuthentication"):
        source.index("function _postOnboardingDestination()")
    ]

    assert "Thank you for taking the first step toward advancing your career." in welcome
    assert "conversation with your AI career coach" in welcome
    assert "share your updated resume" in welcome
    assert "approximately 15&ndash;20 minutes" in welcome
    assert 'id="welcome-continue"' in welcome
    assert 'onclick="continueToResumeUpload()"' in welcome
    assert "if (showPreparation)" in continuation
    assert "showWelcomeStep();" in continuation
    assert "showResumeUploadStep();" in continuation
    assert "document.getElementById('welcome-title').focus" in source
    assert "document.getElementById('resume-title').focus" in source


def test_signup_email_form_uses_the_server_session_and_keeps_no_password():
    source = _page("signup.html")
    form = source[source.index('<form id="password-form"'):source.index("</form>")]
    submit = source[
        source.index("async function _submitPasswordForm()"):
        source.index("function _initPasswordForm()")
    ]

    # No native post: the browser session comes back as an HttpOnly cookie
    # plus a CSRF token through the same client every other call uses.
    assert "action=" not in form
    assert 'autocomplete="email"' in form
    assert 'type="password"' in form
    assert "signup ? 'new-password' : 'current-password'" in source
    assert "window.StarityAPI.brain(signup ? '/auth/signup' : '/auth/login'" in submit
    assert "csrf_token: _loginCsrfToken()" in submit
    assert "localStorage" not in submit
    assert "sessionStorage" not in submit
    assert "passwordInput.value = '';" in submit
    assert 'id="signin-error"' in source
    assert 'id="signin-status"' in source


def test_signup_continuation_needs_one_round_trip_and_shows_progress():
    """After the credential is accepted the page used to ask for the unfinished
    discovery, wait, then ask for the profile, wait again, and only then move
    on, with nothing on screen saying anything was happening."""
    source = _page("signup.html")
    body = source[
        source.index("async function _continueAfterAuthentication(id, hints, showPreparation)"):
        source.index("function _postOnboardingDestination()")
    ]

    assert "typeof hints.profile_exists === 'boolean'" in body
    assert "var discoveryLookup = resumeDiscoveryAfterAuthentication(id);" in body
    assert "_profileLookupState(id)" in body
    # Both lookups are in flight before either is awaited.
    assert body.index("var discoveryLookup") < body.index("var profileLookup")
    assert body.index("var profileLookup") < body.index("await discoveryLookup")
    # The hint from /auth/me routes a returning visitor the same way.
    assert "await _continueAfterAuthentication(restoredId, me);" in source
    # Something is on screen for the whole wait, and cleared on every retry
    # path that returns to the card.
    assert "_setAuthBusy(true, 'Signing you in with Google" in source
    assert "_setAuthBusy(true, signup ? 'Creating your account" in source
    assert source.count("_setAuthBusy(false);") >= 4


def test_signup_resume_upload_is_bound_to_the_reserved_identity_epoch():
    source = _page("signup.html")
    reservation = source[source.index("async function _reservationForResume("):]
    reservation = reservation[:reservation.index("function showPage(")]
    upload = source[source.index("async function beginResumeUpload("):]
    upload = upload[:upload.index("function resetResumeLoadingState()")]

    assert "Number.isSafeInteger(identityEpoch)" in reservation
    assert "identityEpoch < 0" in reservation
    assert "fd.append('identity_epoch', String(identityEpoch));" in upload
    assert source.index("Number.isSafeInteger(identityEpoch)") < source.index(
        "window.StarityAPI.careerDna('/career-dna/ingest/resume/upload'"
    )


def test_signup_retries_one_file_with_one_server_reservation():
    source = _page("signup.html")
    reservation = source[source.index("async function _reservationForResume("):]
    reservation = reservation[:reservation.index("function showPage(")]
    upload = source[source.index("async function beginResumeUpload("):]
    upload = upload[:upload.index("function resetResumeLoadingState()")]
    retry = source[source.index("function retryResumeUpload()"):]
    retry = retry[:retry.index("function chooseDifferentResume()")]
    choose_different = source[source.index("function chooseDifferentResume()"):]
    choose_different = choose_different[:choose_different.index("var ivMode")]

    assert "var request = resumeReservationRequest;" in reservation
    assert "resumeReservationRequest = request;" in reservation
    assert "resumeReservationFile === file" in reservation
    assert "_resumeAttemptIsCurrent(uploadVersion" in reservation
    assert "idempotency_key: idempotencyKey" in reservation
    assert "crypto.subtle.digest('SHA-256', contents)" in source
    assert "fd.append('retry', retryExisting ? 'true' : 'false');" in upload
    assert "beginResumeUpload(++resumeUploadVersion, true)" in retry
    assert "removeFile();" in choose_different
    remove_start = source.index("function removeFile()")
    remove = source[remove_start:source.index("// ═", remove_start)]
    assert "_clearResumeReservation();" in remove


def test_signup_only_unlocks_for_a_complete_ok_resume_job():
    source = _page("signup.html")
    upload = source[source.index("async function beginResumeUpload("):]
    upload = upload[:upload.index("function resetResumeLoadingState()")]

    assert "uploadData.status !== 'ok'" in upload
    assert "uploadData.status === 'success'" not in upload
    assert "uploadData.status === 'partial'" in upload
    assert "retryable: true" in upload
    assert "uploadData.retryable === true" in upload
    assert "if (!errorRetryable) _clearResumeReservation();" in upload
    assert 'id="p2-retry-upload"' in source
    assert "result && result.retryable === false ? 'none' : ''" in source


def test_signup_resume_polling_treats_no_job_as_a_bounded_transient_state():
    """The loop lives in the shared client now, so both upload pages wait the
    same way; signup keeps its global name as a delegate for its callers."""
    source = (ROOT / "ui" / "starity-api.js").read_text(encoding="utf-8")
    polling = source[source.index("async function awaitResumeIngest("):]
    polling = polling[:polling.index("function uploadFailureMessage(")]

    signup = _page("signup.html")
    delegate = signup[signup.index("async function _awaitResumeIngest("):]
    delegate = delegate[:delegate.index("async function waitForResume()")]
    assert "return window.StarityAPI.awaitResumeIngest(pid, pollOptions);" in delegate

    assert ": 900000;" in polling
    assert ": 30;" in polling
    assert ": 120000;" in polling
    assert "consecutiveNoJob <= maxNoJobResponses" in polling
    assert "observedAt - noJobStartedAt < noJobGraceMs" in polling
    assert polling.index("job.status === 'processing'") < polling.index(
        "job.status === 'no_job'"
    )
    assert "consecutiveNoJob = 0;" in polling
    assert "status checks kept failing" in polling
    assert "direct-upload and polled responses follow one state machine" in polling
    assert "return job;" in polling
    assert "[408, 425, 429]" in polling


def test_profile_consumers_use_session_scoped_identity_and_shared_api_client():
    for name in ("profile.html", "analytics.html", "resume.html"):
        source = _page(name)

        assert "await window.StarityAPI.session()" in source
        assert "window.StarityAPI.personId()" in source
        assert "window.location.replace(window.StarityAPI.signInURL())" in source
        assert "cachedPersonId !== pid" in source
        assert "await window.StarityAPI.brain(" in source
        assert "await window.StarityAPI.careerDna(" in source
        assert "if (!response.ok)" in source
        assert "window.StarityAPI.clearIdentity();" in source
        assert "fetch(" not in source


def test_feedback_page_is_authenticated_and_opens_a_local_mail_draft():
    source = _page("feedback.html")
    signup = _page("signup.html")

    assert "await window.StarityAPI.session()" in source
    assert "window.location.replace(window.StarityAPI.signInURL())" in source
    assert "mailto:hello@starity.co?subject=" in source
    assert "encodeURIComponent(subjectText)" in source
    assert "encodeURIComponent(feedbackText)" in source
    assert "draft.click()" in source
    assert "window.StarityAPI.brain('/feedback'" not in source
    assert "method: 'POST'" not in source
    assert 'id="feedback-status" role="status" aria-live="polite"' in source
    assert "'/product/feedback.html'" in signup
    assert "fetch(" not in source


def test_primary_product_navigation_links_to_feedback():
    for name in (
        "profile.html",
        "coach.html",
        "roadmap.html",
        "analytics.html",
        "resume.html",
        "settings.html",
        "pricing.html",
    ):
        assert 'href="feedback.html">Feedback</a>' in _page(name)

    feedback = _page("feedback.html")
    assert 'href="feedback.html" aria-current="page">Feedback</a>' in feedback


def test_resume_page_upload_asks_to_retry_a_failed_job():
    """Re-uploading after a retryable failure must read the file again.

    Without the flag the server treats the upload as a replay, and the same
    resume coalesced onto its failed job and got that job's error back.
    """
    source = _page("resume.html")
    upload = source[source.index("async function uploadResume(file)"):]
    upload = upload[:upload.index("async function uploadEvidence(")]

    assert "form.append('retry', 'true')" in upload


def test_resume_page_uses_current_server_sources_and_real_actions():
    source = _page("resume.html")

    assert "/career-dna/profile/" in source
    assert "/career-dna/ingest/resume/reserve" in source
    assert "/career-dna/ingest/resume/upload" in source
    assert source.index("/career-dna/ingest/resume/reserve") < source.index(
        "/career-dna/ingest/resume/upload"
    )
    assert 'id="btn-upload-resume"' in source
    assert "Re-upload Resume" in source
    assert "AI Optimize" in source
    assert source.index('id="btn-optimize"') < source.index(
        'id="btn-upload-resume"'
    )
    assert 'data-upload-resume' in source
    assert 'id="resume-file"' in source
    assert 'accept=".pdf,.docx,.txt' in source
    assert "/candidate/resume/optimize" in source
    # Peer benchmarking has no data feed. The card keeps its place in the
    # approved design, but the intent is unchanged: no benchmarking claim and
    # no call to an endpoint that cannot answer. It states that it has no data
    # rather than showing a comparison nobody computed.
    assert "/candidate/peer-benchmark" not in source
    assert 'id="btn-benchmark"' not in source
    benchmark = source[source.index("Peer Benchmarking"):]
    benchmark = benchmark[:benchmark.index("</section>")]
    assert "not available yet" in benchmark
    assert "%" not in benchmark, "a benchmark card must not show a figure"
    assert "/career-dna/proof/manual" in source
    assert "/files/upload-url" in source
    assert "/files/confirm" in source
    assert "window.StarityAPI.uploadPresigned(" in source
    assert "window.print()" in source
    assert "if (!localDemo || cachedPersonId !== pid) dna = {};" in source
    assert "resumeUploadInFlight" in source
    assert "result.status === 'partial'" in source
    assert "additional_evidence" in source
    assert "resumeEvidenceSources" in source
    assert "gp.additional_evidence.filter(isResumeEligibleEvidence)" in source
    assert "resumeEvidenceSources.has(source)" in source
    assert "item.resume_eligible === false" in source
    assert "'discovery_chat'" not in source[
        source.index("var resumeEvidenceSources"):
        source.index("function deriveModel()")
    ]
    assert "title_raw" in source
    assert "employer_raw" in source
    assert "['bullets', 'improved_bullets'" in source
    assert "data-apply-suggestion" not in source
    assert "identity.summary" not in source
    assert "brainSummary" not in source
    assert "var filled" not in source
    assert "No replacement score was calculated" in source
    assert "Sarah Mitchell" not in source
    assert "CloudEdge" not in source
    assert "Top 14%" not in source
    assert "AI ATS estimate</span><b id=\"s-ats\">Not run" in source


def test_analytics_uses_canonical_profile_and_demo_only_browser_cache():
    source = _page("analytics.html")

    assert "'/career-dna/profile/' + encodeURIComponent(pid)" in source
    assert "'/career-dna/' + encodeURIComponent(pid)" not in source
    assert "if (!localDemo || cachedPersonId !== pid) dna = {};" in source


def test_profile_uses_server_records_and_demo_only_browser_cache():
    source = _page("profile.html")

    assert "'/career-dna/profile/' + encodeURIComponent(pid)" in source
    assert "if (!localDemo || cachedPersonId !== pid) dna = {};" in source


def test_presigned_uploads_do_not_receive_api_credentials():
    source = (ROOT / "ui" / "starity-api.js").read_text(encoding="utf-8")
    upload = source[
        source.index("function isApprovedUploadURL"):
        source.index("function serviceRequest")
    ]

    assert "Blocked untrusted upload endpoint" in upload
    assert "parsed.protocol !== 'https:'" in upload
    assert ".amazonaws.com" in upload
    assert ".r2.cloudflarestorage.com" in upload
    assert "credentials: 'omit'" in upload
    assert "Authorization" not in upload
    assert "X-CSRF-Token" not in upload
    assert "X-Person-Id" not in upload


def test_analytics_write_uses_csrf_aware_shared_api_client():
    source = _page("analytics.html")
    request = source[
        source.index("var intel = null;"):
        source.index("var archetype = null;")
    ]

    assert "window.StarityAPI.brain(" in request
    assert "method: 'POST'" in request
    assert "responseJson(r, 'Career intelligence request')" in request


def test_roadmap_actions_fail_closed_and_preview_is_owner_scoped():
    source = _page("roadmap.html")

    assert "window.location.replace(window.StarityAPI.signInURL())" in source
    assert "window.StarityAPI.brain(path" in source
    assert "if (!response.ok)" in source
    assert "fetch(" not in source
    assert 'jpost("/brain/followup/preview/"' in source
    assert 'jpost(null,' not in source
    assert '"/brain/followup/run"' not in source
    assert "Could not update that action" in source
    assert "Could not complete the plan" in source
    assert "Could not archive the plan" in source
    assert "Could not save follow-up preferences" in source
    assert "window.StarityAPI.clearIdentity();" in source
    assert "starity_plan_context:roadmap:" in source
    assert "let planGenerationInFlight = false" in source
    assert "if (planGenerationInFlight) return" in source
    assert "const body = await preparePlanGenerationBody()" in source
    assert 'jpost("/brain/plan/generate", body)' in source
    assert "await loadPlans({propagateError: true})" in source
    assert "sessionStorage.removeItem(planContextKey())" in source
    assert "finally {" in source
    generation = source[source.index("const PLAN_GENERATION_MESSAGE") :]
    generation = generation[:generation.index("// Follow-up")]
    assert 'jget(`/brain/profile/' not in generation
    assert "career_dna_summary" not in generation
    assert "function responseError(payload, label, status)" in source
    assert 'id="planGenerationStatus" role="status" aria-live="polite"' in source


def test_coach_has_one_backend_writer_and_retries_only_ui_owned_voice_turns():
    source = _page("coach.html")
    record_turn = source[
        source.index("async function recordTurn"):
        source.index("async function finalizeVoiceSession")
    ]

    assert "const requestId=requestIdOverride||crypto.randomUUID();" in record_turn
    assert "for(let attempt=0;attempt<3&&!saved;attempt++)" in record_turn
    assert "request_id:requestId" in record_turn
    assert "if(error&&error.interactionStored)" in record_turn
    assert record_turn.index("if(error&&error.interactionStored)") < record_turn.index(
        'console.error("Voice transcript persistence failed",error)'
    )
    assert "Voice transcript persistence failed" in record_turn
    assert "catch(e){}" not in record_turn
    assert "voicePersistenceSessionId=s.session_id||currentSessionId" in source
    assert "if(s.session_id) currentSessionId=s.session_id" in source
    on_message = source[
        source.index("onMessage:({message,source})"):
        source.index("onError:error=>")
    ]
    user_branch = on_message[
        on_message.index('if(role==="user"){'):
        on_message.index('}else if(!voiceBackendConversationStarted){')
    ]
    assert "recordTurn" not in user_branch
    assert "void recordTurn(generation,role,message);" in on_message
    assert "Provider greetings happen entirely" in on_message
    assert 'mode:isDiscoveryMode?"discovery":"coaching"' in source
    recovery = source[
        source.index("async function recoverVoiceTranscript"):
        source.index("async function handleVoiceError")
    ]
    assert "state.retryable!==true" in recovery
    assert "state.interaction_stored!==true&&voicePendingUserTurn" in recovery
    assert "state.assistant_stored===false&&" in recovery
    assert 'voiceRecoveryRequestId(state,"user")' in recovery
    assert 'voiceRecoveryRequestId(state,"assistant")' in recovery
    assert 'onError:error=>void handleVoiceError(generation,error)' in source
    assert "Your answer is saved, but I couldn't continue" in source
    assert "Your message is saved, but I couldn't reply" in source


def test_voice_pages_use_authenticated_sessions_and_explicit_workflow_modes():
    signup = _page("signup.html")
    coach = _page("coach.html")
    legacy_coach = (ROOT / "ui" / "coach.html").read_text(encoding="utf-8")

    signup_bridge = signup[
        signup.index("async function _voiceBrainPost"):
        signup.index("function loadInterviewVoiceClient")
    ]
    # The discovery status poll lives in _syncVoiceDiscoveryState, which sits
    # just above startInterviewVoice, so the provider block starts there.
    signup_provider = signup[
        signup.index("async function _syncVoiceDiscoveryState"):
        signup.index("window.addEventListener('pagehide'")
    ]

    assert "window.StarityAPI.brain(path" in signup_bridge
    assert "'/voice/session/start'" in signup_provider
    assert "'/voice/session/end'" in signup
    assert "signedUrl: session.connection_url" in signup_provider
    assert signup_provider.count("mode: 'discovery'") == 2
    assert "customLlmExtraBody" in signup_provider
    assert "dynamicVariables" in signup_provider
    assert "/career-dna/discovery/" in signup_provider
    assert "/status'" in signup_provider
    assert "completeInterview({ alreadyCompleted: true })" in signup
    assert "SpeechRecognition" not in signup
    assert "speechSynthesis" not in signup

    assert coach.count('mode:isDiscoveryMode?"discovery":"coaching"') == 2
    assert legacy_coach.count('mode:"coaching"') == 2


def test_legacy_coach_redirects_to_canonical_product_page_without_losing_state():
    source = (ROOT / "ui" / "coach.html").read_text(encoding="utf-8")
    redirect = source[
        source.index("function redirectToCanonicalCoach"):
        source.index("</script>", source.index("function redirectToCanonicalCoach"))
    ]

    assert '<link rel="canonical" href="/product/coach.html"/>' in source
    assert '"/product/coach.html"+window.location.search+window.location.hash' in redirect
    assert "window.location.replace(destination)" in redirect
    assert source.index("redirectToCanonicalCoach") < source.index("const $=s=>")


def test_settings_uses_session_owner_and_checks_destructive_response():
    source = _page("settings.html")

    assert "const uid = () => _personId;" in source
    assert "await window.StarityAPI.session()" in source
    assert "window.location.replace(window.StarityAPI.signInURL())" in source
    assert "await window.StarityAPI.brain(path" in source
    assert 'method: "DELETE"' in source
    assert "if (!response.ok)" in source
    assert 'id="devSection" hidden' in source
    assert 'id="localAuthSection" hidden' in source
    assert '$("#localAuthSection").hidden = false;' in source
    assert "demo-junior-1" not in source
    assert "localStorage.clear" not in source
    assert "fetch(" not in source

    deletion = source[source.index('$("#confirmDelete").onclick'):]
    assert deletion.index("await brainDelete(") < deletion.index(
        "window.StarityAPI.clearIdentity();"
    )
    assert "window.StarityAPI.clearSession();" in deletion
    assert "Deletion failed. Please try again." in deletion


def test_settings_mobile_rule_overrides_desktop_rail():
    source = _page("settings.html")

    desktop_rail = source.index(".rail{background:")
    mobile_rule = source.index("@media(max-width:820px)")
    assert desktop_rail < mobile_rule
    assert ".rail{display:none}" in source[mobile_rule:]


def test_discovery_pages_resume_from_owner_scoped_server_state():
    coach = _page("coach.html")
    signup = _page("signup.html")

    for source in (coach, signup):
        assert "/career-dna/discovery/active/" in source
        assert "session_id_hint=" in source
        assert "starity_discovery_" in source
        assert "completed_request_ids" in source
        assert "sessionStorage.setItem" in source
        assert "sessionStorage.removeItem" in source
        assert "start_request" in source
        assert "request_id" in source
        assert "pending" in source

    coach_start = coach[
        coach.index("async function ensureDiscoverySession"):
        coach.index("async function sendDiscoveryText")
    ]
    assert coach_start.index("recoverDiscoverySession") < coach_start.index(
        '"/career-dna/discovery/start"'
    )
    assert "payload.active!==true" in coach
    coach_recovery = coach[
        coach.index("function renderRecoveredDiscovery"):
        coach.index("async function recoverDiscoverySession")
    ]
    assert "renderedUserTurns" in coach_recovery
    assert "matchingTurn?matchingTurn.turn:addTurn" in coach_recovery

    signup_continue = signup[
        signup.index("async function _continueAfterAuthentication"):
        signup.index("function _postOnboardingDestination")
    ]
    assert signup_continue.index("resumeDiscoveryAfterAuthentication") < (
        signup_continue.index("_profileLookupState")
    )
    assert "showDiscoveryInterviewShell" not in signup_continue
    assert "payload.active === true" in signup
    signup_auth_recovery = signup[
        signup.index("async function resumeDiscoveryAfterAuthentication"):
        signup.index("function startDiscoverySession")
    ]
    assert "stageRecoveredDiscovery(session)" in signup_auth_recovery
    assert "showDiscoveryInterviewShell" not in signup_auth_recovery
    assert 'id="resume-recovery-section" hidden' in signup
    assert 'id="resume-existing-continue"' in signup
    assert 'id="resume-reupload"' in signup
    signup_continue_recovery = signup[
        signup.index("function continueRecoveredDiscovery"):
        signup.index("async function _continueAfterAuthentication")
    ]
    assert signup_continue_recovery.index("showDiscoveryInterviewShell()") < (
        signup_continue_recovery.index("applyRecoveredDiscoverySession(session)")
    )
    start_analysis = signup[
        signup.index("function startCareerAnalysis"):
        signup.index("async function beginResumeUpload")
    ]
    assert "shouldRecoverDiscovery" in start_analysis
    assert "ivRecoveryAttempted = !shouldRecoverDiscovery" in start_analysis
    signup_recovery = signup[
        signup.index("function applyRecoveredDiscoverySession"):
        signup.index("async function resumeDiscoveryAfterAuthentication")
    ]
    signup_pending = signup_recovery[signup_recovery.index("var saved ="):]
    assert "addUserMessage" not in signup_pending
    assert "clearDiscoveryStorage();" in signup[
        signup.index("async function completeInterview"):
    ]


def test_signup_hidden_property_actually_hides():
    """A page that hides elements via the ``hidden`` property needs the reset.

    Author ``display`` rules beat the UA stylesheet's ``[hidden]{display:none}``
    outright, so without this every element signup.html hides in JavaScript -
    the filtered-out city options, the duplicate Google button - stays painted
    while the code believes it is gone. The browser test that covers the city
    control is opt-in behind RUN_BROWSER_TESTS=1, so this guard runs always.
    """
    signup = _page("signup.html")
    assert "[hidden]{display:none!important}" in signup


def test_signup_city_dropdown_opens_unfiltered():
    """Reopening the city menu must not inherit the previous query."""
    signup = _page("signup.html")
    toggle = signup[
        signup.index("function toggleCityDropdown"):
        signup.index("function closeCityDropdown")
    ]
    assert "search.value = '';" in toggle
    assert "filterCityOptions('');" in toggle


def test_signup_progress_bar_follows_the_planned_question_count():
    """The bar must divide by the interview's real length, not a fixed 10."""
    signup = _page("signup.html")
    assert "function notePlannedQuestions(payload)" in signup
    assert "payload.planned_questions || payload.max_turns" in signup
    progress = signup[
        signup.index("function updateDnaProgress"):
        signup.index("function markStep")
    ]
    assert "ivQCount / planned" in progress
    assert "ivQCount / 10" not in progress


def test_signup_sends_only_positions_to_discovery():
    """Projects must not consume the onboarding interview's job budget."""
    signup = _page("signup.html")
    start = signup[
        signup.index("var resumeSummary ="):
        signup.index("var response = await", signup.index("var resumeSummary ="))
    ]

    assert "StarityAPI.careerPositions(profile)" in start
    assert "StarityAPI.careerPositions(extractedRoles)" in start
    assert "profilePositions.length ? profilePositions : extractedPositions" in start
    assert "profileRoles.length ? profileRoles : extractedRoles" not in start


def test_a_slider_that_opens_on_a_value_does_not_demand_a_drag():
    """A shown value is an answer, except where nobody could have guessed it.

    Risk appetite opens at the midpoint of a ten-point scale and salary
    expectation at a figure; both are legible answers, and blocking Next until
    the control is dragged asked people to restate what the screen already
    said. Current compensation is excluded on purpose: a defaulted figure there
    enters the profile as a stated salary and feeds the growth read.
    """
    source = _page("signup.html")
    gate = source[
        source.index("var sliderStart ="):
        source.index("var optionQuestion =")
    ]

    assert "q.defaultIsAnswer && sliderStart > 0" in gate
    for key, expected in (
        ("risk_tolerance", True),
        ("salary_target", True),
        ("current_salary", False),
    ):
        definition = source[source.index(f"key: '{key}'"):]
        definition = definition[: definition.index("},")]
        assert ("defaultIsAnswer: true" in definition) is expected, key


def test_the_resume_page_waits_for_an_ingest_the_way_signup_does():
    """Its own five-minute loop treated a 401 as a dropped packet, aborted on
    the first no_job, polled an unbound URL that could collect another tab's
    job, and told people to reload while a healthy ingest was still running.
    After a reload it showed the old profile and invited a second upload."""
    source = _page("resume.html")

    assert "window.StarityAPI.awaitResumeIngest(pid, {" in source
    assert "pollPath: accepted && accepted.poll," in source
    assert "await waitForResumeIngest(accepted, uploadOrder, identityEpoch)" in source
    assert "async function resumeInFlightIngest()" in source
    assert "if (coreLoaded) await resumeInFlightIngest();" in source
    assert "window.StarityAPI.uploadFailureMessage(error," in source
    # The old loop is gone, not duplicated.
    assert "'/career-dna/ingest/resume/status/' + encodeURIComponent(pid)\n        );\n        job = await responseJson(" not in source
    assert "Reload this page in a minute to see it." not in source


def test_signup_upload_failures_say_what_happened():
    """401, 410 and 503 on the reservation all read "Resume upload reservation
    failed" with a Retry that could never succeed for the first two, and a
    network drop showed fetch's own "Failed to fetch"."""
    source = _page("signup.html")
    reserve = source[source.index("var reserveRes = await window.StarityAPI.careerDna("):]
    reserve = reserve[:reserve.index("var reservation = await reserveRes.json();")]

    assert "reserveRes.status === 401 || reserveRes.status === 403" in reserve
    assert "Your session expired. Sign in again to continue." in reserve
    assert "reserveError.retryable = false;" in reserve
    assert "reserveRes.status === 410" in reserve
    assert "window.StarityAPI.uploadFailureMessage(e, 'Resume upload failed')" in source

    client = (ROOT / "ui" / "starity-api.js").read_text(encoding="utf-8")
    assert "error.name === 'AbortError'" in client
    assert "error instanceof TypeError" in client
