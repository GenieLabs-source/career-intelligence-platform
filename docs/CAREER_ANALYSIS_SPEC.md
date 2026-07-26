# Career Analysis — Feature Specification

> Integration status: this is the imported product specification, not a claim
> that every screen is production-ready. The merged release keeps the Career DNA
> graph as the only profile authority. ElevenLabs is the browser voice default;
> Google Cloud is an optional server-managed STT/TTS adapter.

## Overview
Career Analysis is the onboarding experience that replaces the static questionnaire.
It runs after resume upload and builds the user's Career DNA through a mix of
gamified MCQs (fast categorical data) and AI voice/text interview (deep narrative data).

Flow: Landing → Signup → Resume Upload → **Career Analysis (Phase 1→2→3)** → Profile

---

## Phase 1: Quick Profile (MCQ/Gamified — ~2 min)
Covers: R1 warm-up + Discovery Chat basics.
Feels like a personality quiz, not a form.

### Cards
1. **Career Stage**: Early Stage / Growth Phase / Senior Leader / Executive / Exploring
2. **Top Motivators** (pick 2): Impact / Money / Autonomy / Learning / Stability / Building Teams
3. **Next Move**: Level Up (promotion) / Pivot (new domain) / Build (startup) / Scale (bigger company)
4. **Work Setup**: Remote / Hybrid / On-site / Doesn't Matter
5. **Risk Appetite**: Slider — Play Safe ← → Bet Big
6. **Salary Expectation**: Drag slider with market benchmark
7. **Location Preference**: Multi-select or type

### Data Written
| Card | Career DNA Node | Graph Relationship |
|------|----------------|-------------------|
| Career Stage | Person properties | — |
| Motivators | Motivator | HAS_MOTIVATOR |
| Next Move | Goal.target_role | HAS_GOAL |
| Work Setup | WorkStyle.remote_preference | HAS_WORK_STYLE |
| Risk Appetite | WorkStyle.risk_tolerance | HAS_WORK_STYLE |
| Salary | Goal.salary_floor_inr | HAS_GOAL |
| Location | Constraint.locations | HAS_CONSTRAINT |

---

## Phase 2: Achievement Deep Dive (Voice/Text — ~5-8 min)
Covers: R2 (bullet-by-bullet) + R3 (hidden strengths + evidence).

### How It Works
1. Resume bullets extracted by Pipeline 1 are shown as cards on screen
2. AI asks 2-3 questions per bullet via voice (or text toggle)
3. Questions go easy → hard per bullet:
   - Q1: "Walk me through what YOU personally did here"
   - Q2: "What was the before/after? What metric proves this?"
   - Q3: "What failed before this worked?" or "Who else was involved?"
4. After top 3-4 roles covered, shift to R3:
   - "I notice a pattern — you keep doing X. Is that deliberate?"
   - "What would a colleague say you're known for that's not on your resume?"
   - "What's one moment that changed how you approach work?"
5. Visual: Career DNA graph animation grows with each answer

### Data Written
| Question Type | Career DNA Node | Graph Relationship |
|--------------|----------------|-------------------|
| Personal contribution | Achievement (verified) | Role→HAS_ACHIEVEMENT |
| Before/after metrics | Achievement.metric_value/type | Role→HAS_ACHIEVEMENT |
| What failed | AdditionalEvidence (category: failure_learning) | HAS_ADDITIONAL_EVIDENCE |
| What YOU did vs team | Achievement.confidence (higher if personal) | Role→HAS_ACHIEVEMENT |
| Hidden strengths | HiddenStrength | HAS_HIDDEN_STRENGTH |
| Defining moment | DefiningStory | HAS_DEFINING_STORY |
| Career pattern | CareerNarrative (AI-generated) | — |

### Voice Provider
- Google Cloud TTS (Chirp 3 HD) for AI speech
- Google Cloud STT (v2 Standard) for user speech
- Text toggle available for users who prefer typing

---

## Phase 3: DNA Synthesis (Automated — ~15 sec)
1. Extraction → Canonicalization → Graph write
2. Embeddings generation
3. Achievement verification (cross-check claims)
4. Completeness validation
5. Score computation
6. Redirect to Profile page with real data

---

## Completeness Checklist
The system validates these before marking Career DNA as "complete".
If any are missing after Phase 2, AI asks one more targeted question.

- [ ] At least 1 role with before/after metrics
- [ ] Personal contribution vs team for top 3 achievements
- [ ] At least 1 honest gap / failure acknowledged
- [ ] Target role + timeline
- [ ] Top 3 motivators
- [ ] Risk tolerance
- [ ] Salary expectation
- [ ] Work setup preference
- [ ] Location constraint
- [ ] At least 2 hidden strengths with evidence
- [ ] At least 1 defining career moment

---

## Profile Page Data Mapping
What each section of profile.html needs and where it comes from.

| Profile Section | Data Source | Pipeline |
|----------------|------------|----------|
| Identity (name, title, company, sector, CTC) | Resume + Phase 1 | Pipeline 1 |
| Metrics (Growth Health, Market Value, Leadership, Execution Risk, Velocity) | Computed from achievements + skills + role progression | Post Phase 2 scoring |
| Career Forecast (Growth Speed, Fit, Readiness, Projection) | Trajectory query + goals + skill gap | Pipeline 1 + Discovery |
| Why You Stand Out (top achievements) | R2 verified achievements with numbers | Phase 2 + Achievement Verifier |
| Executive Intelligence Summary | Composite scoring across all DNA | All pipelines |
| Career Narrative | AI-generated career pattern story | R3 interview |
| Career History Timeline | Work history with context | Pipeline 1 + R2 depth |
| How Recruiters See You (matching roles, concerns) | Skill gap + trajectory + honest gaps | Phase 2 gaps + queries |
| Skills Intelligence (proficiency bars) | Resume skills + R2 depth probing | Pipeline 1 + Phase 2 |
| Development Areas (gaps with current vs target) | Gap analysis against target role | Phase 1 goal + skill gap query |
| Career Evidence Vault (verified claims) | Achievement verifier results | Post Phase 2 |
| Career Map (node graph) | Full graph nodes | All pipelines |
| Work Style & Personality | Phase 1 MCQ + Discovery + ongoing | Phase 1 + Phase 2 + behavioral |
| Future Career Intelligence (target path, goals) | Phase 1 MCQ + Discovery Chat | Phase 1 + Discovery |

---

## API Endpoints Used

### Phase 1 (MCQ results written)
- `POST /career-dna/discovery/start` — start session with resume summary
- Canonical questionnaire data must be written through Career DNA ingestion;
  fields that do not fit the typed model belong in additional/miscellaneous data.

### Phase 2 (Voice/Text interview)
- `POST /voice/session/start` — start voice session (if voice mode)
- `POST /career-dna/discovery/{session_id}/message` — each Q&A turn
- `POST /career-dna/discovery/{session_id}/complete` — extract + write to graph

### Phase 3 (Synthesis)
- `POST /career-dna/ingest/resume` — if not already done
- `GET /career-dna/profile/{person_id}` — full profile read
- `GET /career-dna/narrative/{person_id}` — AI narrative
- `GET /career-dna/skill-gap?candidate_id=X&target_role=Y` — gap analysis
- `POST /career-dna/trajectory` — career path prediction

---

## Optional Voice Provider: Google Cloud

### Pricing (per 8-min Career Analysis session)
- TTS (AI speaking): ~$0.15/session (Chirp 3 HD @ $30/1M chars)
- STT (User speaking): ~$0.13/session (Standard @ $0.016/min)
- Total: ~$0.28/session (~₹23)

### Free Tier
- TTS: 1M characters/month (~500 sessions)
- STT: 60 min/month (~7 sessions)

### Implementation
- The Google provider is available in `voice_agent_service/providers/`
- It follows the existing `base.py` interface
- Config via env: `VOICE_PROVIDER=google`
- A browser transport is not bundled for Google; the release browser flow uses
  ElevenLabs unless a server-managed Google transport is supplied.
