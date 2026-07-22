# UI Browser Test Run

Run date: 2026-07-05T15:05:54.456Z
Visual refresh: 2026-07-05T17:56:05Z
Target UI: http://127.0.0.1:3456/
Brain API: http://127.0.0.1:8000
Career DNA API: http://127.0.0.1:8001

## Important Environment Notes

- Brain health reported `llm_provider_configured=false`.
- `.env` has no Anthropic, OpenAI, or SerpAPI keys configured.
- `ENABLE_DEMO_JOBS=true`, so job discovery uses deterministic demo jobs.
- Native file chooser upload could not be driven by the in-app browser automation API. Backend resume upload was tested separately with the synthetic TXT resume and returned the expected `missing_anthropic_api_key` 422 response.
- The local mock booking payment action was clicked during the visual refresh to verify the booking-confirmed UI state. No external payment provider is connected.
- Screenshots were refreshed after fixing horizontal overflow, route scroll reset, and modal stacking so the contact sheets no longer contain stale narrow/off-canvas captures.

## Screenshots

- [testruns/01-initial-load.png](testruns/01-initial-load.png) - Initial UI load
- [testruns/02-role-selection-or-auth.png](testruns/02-role-selection-or-auth.png) - After clicking Get started free
- [testruns/03-signup-form-filled.png](testruns/03-signup-form-filled.png) - Synthetic signup form filled
- [testruns/04-post-signup-state.png](testruns/04-post-signup-state.png) - After signup
- [testruns/05-jobseeker-onboarding-step1.png](testruns/05-jobseeker-onboarding-step1.png) - Job seeker onboarding step 1
- [testruns/06-jobseeker-onboarding-step1-filled-top.png](testruns/06-jobseeker-onboarding-step1-filled-top.png) - Target role and function selected
- [testruns/07-jobseeker-onboarding-step1-complete.png](testruns/07-jobseeker-onboarding-step1-complete.png) - Onboarding preferences completed
- [testruns/08-resume-upload-page.png](testruns/08-resume-upload-page.png) - Resume upload page
- [testruns/09-seeker-dashboard-after-analyze.png](testruns/09-seeker-dashboard-after-analyze.png) - Seeker dashboard after Analyze and Enter
- [testruns/10-jobs-discover-loaded.png](testruns/10-jobs-discover-loaded.png) - Discover tab with demo job cards loaded
- [testruns/11-jobs-search-backend.png](testruns/11-jobs-search-backend.png) - Job search filter applied
- [testruns/12-jobs-filter-remote.png](testruns/12-jobs-filter-remote.png) - Remote filter applied
- [testruns/13-jobs-filter-high-match.png](testruns/13-jobs-filter-high-match.png) - High Match filter applied
- [testruns/14-jobs-save-action.png](testruns/14-jobs-save-action.png) - Saved first visible job
- [testruns/15-jobs-request-referral.png](testruns/15-jobs-request-referral.png) - Request Referral action
- [testruns/16-jobs-ask-coach.png](testruns/16-jobs-ask-coach.png) - Ask Coach / deep match action
- [testruns/17-jobs-more-menu.png](testruns/17-jobs-more-menu.png) - More actions modal
- [testruns/18-jobs-more-mark-applied.png](testruns/18-jobs-more-mark-applied.png) - Marked first job applied from More menu
- [testruns/19-job-detail-modal.png](testruns/19-job-detail-modal.png) - Job detail modal opened
- [testruns/20-job-detail-deep-ai-unavailable.png](testruns/20-job-detail-deep-ai-unavailable.png) - Deep AI analysis unavailable state in job detail
- [testruns/21-seeker-tracker.png](testruns/21-seeker-tracker.png) - Tracker section
- [testruns/22-tracker-add-modal.png](testruns/22-tracker-add-modal.png) - Tracker add action
- [testruns/23-tracker-application-added.png](testruns/23-tracker-application-added.png) - Synthetic tracker application added
- [testruns/24-seeker-resume-page.png](testruns/24-seeker-resume-page.png) - Resume section
- [testruns/25-resume-preview-modal.png](testruns/25-resume-preview-modal.png) - Resume preview modal
- [testruns/26-resume-upload-new-surface.png](testruns/26-resume-upload-new-surface.png) - Upload New Resume surface
- [testruns/27-resume-template-download-clicked.png](testruns/27-resume-template-download-clicked.png) - Template download control clicked
- [testruns/28-seeker-profile-page.png](testruns/28-seeker-profile-page.png) - Profile section
- [testruns/29-resume-template-modal.png](testruns/29-resume-template-modal.png) - Template download started modal
- [testruns/30-seeker-profile-page.png](testruns/30-seeker-profile-page.png) - Profile section
- [testruns/31-profile-edited.png](testruns/31-profile-edited.png) - Profile fields edited
- [testruns/32-profile-saved.png](testruns/32-profile-saved.png) - Profile saved
- [testruns/33-seeker-coaches-page.png](testruns/33-seeker-coaches-page.png) - Coaches section
- [testruns/34-coach-profile-modal.png](testruns/34-coach-profile-modal.png) - Coach profile modal
- [testruns/35-coach-booking-from-profile.png](testruns/35-coach-booking-from-profile.png) - Coach booking modal/path
- [testruns/36-coach-booking-contact-filled.png](testruns/36-coach-booking-contact-filled.png) - Coach booking contact fields filled
- [testruns/37-coach-booking-step2.png](testruns/37-coach-booking-step2.png) - Coach booking step 2
- [testruns/38-coach-booking-slot-selected.png](testruns/38-coach-booking-slot-selected.png) - Coach booking slot selected
- [testruns/39-coach-booking-confirmed.png](testruns/39-coach-booking-confirmed.png) - Coach booking confirmation
- [testruns/40-ai-brain-coach-tab.png](testruns/40-ai-brain-coach-tab.png) - AI Brain Coach tab
- [testruns/41-ai-brain-coach-prompt-entered.png](testruns/41-ai-brain-coach-prompt-entered.png) - AI Brain Coach prompt entered
- [testruns/42-ai-brain-coach-response.png](testruns/42-ai-brain-coach-response.png) - AI Brain Coach response/unavailable state
- [testruns/43-interview-prep-tab.png](testruns/43-interview-prep-tab.png) - Interview Prep tab
- [testruns/44-interview-prep-started.png](testruns/44-interview-prep-started.png) - Interview practice started
- [testruns/45-interview-prep-answer-entered.png](testruns/45-interview-prep-answer-entered.png) - Interview answer entered
- [testruns/46-interview-prep-answer-response.png](testruns/46-interview-prep-answer-response.png) - Interview answer response
- [testruns/47-career-roadmap-tab.png](testruns/47-career-roadmap-tab.png) - Career Roadmap tab
- [testruns/48-career-roadmap-response.png](testruns/48-career-roadmap-response.png) - Career Roadmap generation response
- [testruns/49-seeker-insights-page.png](testruns/49-seeker-insights-page.png) - Insights section
- [testruns/50-signed-out-role-selection.png](testruns/50-signed-out-role-selection.png) - Signed out back to role/auth surface
- [testruns/51-recruiter-signup-filled.png](testruns/51-recruiter-signup-filled.png) - Recruiter signup filled
- [testruns/52-recruiter-role-selection.png](testruns/52-recruiter-role-selection.png) - Role selection for recruiter
- [testruns/53-recruiter-onboarding.png](testruns/53-recruiter-onboarding.png) - Recruiter onboarding
- [testruns/54-recruiter-onboarding-filled.png](testruns/54-recruiter-onboarding-filled.png) - Recruiter onboarding filled
- [testruns/55-recruiter-dashboard.png](testruns/55-recruiter-dashboard.png) - Recruiter dashboard
- [testruns/56-recruiter-post-job-start.png](testruns/56-recruiter-post-job-start.png) - Post Job action
- [testruns/57-recruiter-create-jd-modal.png](testruns/57-recruiter-create-jd-modal.png) - Create JD modal
- [testruns/58-recruiter-create-jd-filled.png](testruns/58-recruiter-create-jd-filled.png) - Create JD form filled
- [testruns/59-recruiter-jd-submitted.png](testruns/59-recruiter-jd-submitted.png) - JD submitted for approval
- [testruns/60-recruiter-ai-rewrite-unavailable.png](testruns/60-recruiter-ai-rewrite-unavailable.png) - Recruiter AI Rewrite unavailable state
- [testruns/61-recruiter-approvals-page.png](testruns/61-recruiter-approvals-page.png) - Recruiter approvals page
- [testruns/62-recruiter-jd-approved.png](testruns/62-recruiter-jd-approved.png) - Synthetic JD approved
- [testruns/63-recruiter-candidates-page.png](testruns/63-recruiter-candidates-page.png) - Recruiter candidates page
- [testruns/64-recruiter-pipeline-page.png](testruns/64-recruiter-pipeline-page.png) - Recruiter pipeline page
- [testruns/65-recruiter-jds-after-approval.png](testruns/65-recruiter-jds-after-approval.png) - JD list after approval
- [testruns/66-recruiter-find-candidates.png](testruns/66-recruiter-find-candidates.png) - Find Candidates / shortlist result
- [testruns/67-recruiter-signed-out.png](testruns/67-recruiter-signed-out.png) - Recruiter signed out
- [testruns/68-coach-signup-filled.png](testruns/68-coach-signup-filled.png) - Coach signup filled
- [testruns/69-coach-role-selection.png](testruns/69-coach-role-selection.png) - Role selection for coach
- [testruns/70-coach-portal-or-onboarding.png](testruns/70-coach-portal-or-onboarding.png) - Coach portal/onboarding
- [testruns/71-coach-onboarding-basic-filled.png](testruns/71-coach-onboarding-basic-filled.png) - Coach onboarding basic profile filled
- [testruns/72-coach-onboarding-step1-complete.png](testruns/72-coach-onboarding-step1-complete.png) - Coach onboarding step 1 complete
- [testruns/73-coach-onboarding-step2.png](testruns/73-coach-onboarding-step2.png) - Coach onboarding step 2
- [testruns/74-coach-onboarding-specialties.png](testruns/74-coach-onboarding-specialties.png) - Coach specialties selected
- [testruns/75-coach-onboarding-package-filled.png](testruns/75-coach-onboarding-package-filled.png) - Coach package fields filled
- [testruns/76-coach-dashboard.png](testruns/76-coach-dashboard.png) - Coach dashboard after launch
- [testruns/77-coach-public-profile-preview.png](testruns/77-coach-public-profile-preview.png) - Coach public profile preview
- [testruns/78-coach-sessions-page.png](testruns/78-coach-sessions-page.png) - Coach sessions page
- [testruns/79-coach-session-ai-prep.png](testruns/79-coach-session-ai-prep.png) - Coach AI Prep action
- [testruns/80-coach-availability-page.png](testruns/80-coach-availability-page.png) - Coach availability page
- [testruns/81-coach-availability-slot-toggled.png](testruns/81-coach-availability-slot-toggled.png) - Coach availability slot toggled
- [testruns/82-coach-packages-page.png](testruns/82-coach-packages-page.png) - Coach packages page
- [testruns/83-coach-add-package-modal.png](testruns/83-coach-add-package-modal.png) - Coach add package modal
- [testruns/84-coach-add-package-filled.png](testruns/84-coach-add-package-filled.png) - Coach add package filled
- [testruns/85-coach-package-added.png](testruns/85-coach-package-added.png) - Coach package added
- [testruns/86-coach-earnings-page.png](testruns/86-coach-earnings-page.png) - Coach earnings page
- [testruns/87-coach-my-profile-page.png](testruns/87-coach-my-profile-page.png) - Coach my profile page
- [testruns/88-coach-settings-page.png](testruns/88-coach-settings-page.png) - Coach settings page

## Final Visible State

```text
auto_awesome
Job Genie
KC
Kavya Coach
Career Coach
★
4.97
· 1,243 sessions
Edit Profile →
dashboard
Dashboard
calendar_month
Sessions
payments
Earnings
manage_accounts
My Profile
event_available
Availability
package_2
Packages
settings
Settings
logout
Sign out
Settings
open_in_new
Preview Public Profile
add
View Sessions
Account Settings
Notification Email
Email notifications for bookings
SMS notifications
Show profile publicly
Save Settings
```


## Final Verification Refresh - 2026-07-05 23:59 IST

Final browser validation was rerun after backend and UI fixes. Results are stored in `testruns/final-validation/validation-results.json` and all entries are `ok: true`.

Validated fixes:
- Career DNA OpenAPI returns HTTP 200 with 43 paths after importing `Optional`.
- Booking contact modal header and CTA are visible in `35-coach-booking-from-profile.png` and `36-coach-booking-contact-filled.png`.
- Resume preview no longer says "No resume uploaded yet" when showing the default ATS readiness state.
- AI fallback surfaces no longer expose provider names, API-key details, raw JSON, or HTTP internals in the refreshed Brain Coach, recruiter rewrite, shortlist, interview prep, and coach session prep screenshots.
- Mobile coach dashboard and mobile Create JD modal validate without body-level horizontal overflow.
- Image scan reported 0 blank or near-blank screenshots after refresh.

Automated checks:
- `node` script parse: passed for 8 script blocks.
- `git diff --check`: passed.
- `python3 -m pytest -q`: 18 passed, 3 skipped.
- `python3 scripts/smoke_api.py`: Smoke passed.
