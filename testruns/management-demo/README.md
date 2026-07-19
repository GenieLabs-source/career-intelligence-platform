# Job Genie Management Demo

## Video

- `job-genie-management-demo.mp4`
- Duration: 58.5 seconds
- Format: H.264 MP4, 1280x720, 30 fps

The video is a concise management overview. The broader validation below was
performed separately so the presentation stays short.

## End-to-End Coverage

### Job seeker

- Account creation, role selection, and onboarding preferences
- Resume upload adapter and DOCX parser validation
- Job discovery, filters, match details, save, apply, referral, and coach actions
- Application tracker creation and stage movement
- Coach discovery, package selection, booking, and session visibility
- Career tools, resume view, profile persistence, insights, and sign-out privacy

### Recruiter

- Account creation and onboarding
- Job description creation, review, approval, and publication
- AI rewrite and shortlist unavailable-state handling
- Candidate and pipeline empty states

### Career coach

- Account creation, onboarding, and package setup
- Seeker booking visibility and session preparation state
- Sessions, earnings, availability, packages, profile, and settings persistence
- Public profile preview and sharing flow

## Validation Results

- Core test suite: 38 passed, 12 skipped by environment gates
- Browser and test-resume suite: 8 passed, 1 skipped by environment gate
- Live Neo4j profile/correlation integration: 1 passed
- API smoke suite: all checks passed
- Repeated JD create, approve, and publish lifecycle: 20 of 20 passed
- Docker services: UI, Brain API, Career DNA API, PostgreSQL, Redis, and Neo4j healthy
- PostgreSQL host port: 5435

## Demo Boundary

Deterministic demo jobs are enabled for this local run. No external AI provider
credential is configured, so successful live AI generation and live resume
extraction are not represented as completed in the video. Their API guards and
friendly UI failure states were verified. Payment and outbound email experiences
are local prototype flows rather than production integrations.
