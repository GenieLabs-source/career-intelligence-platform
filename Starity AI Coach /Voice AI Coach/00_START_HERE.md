# 🎙️ Voice AI Coach — Project Command Center

> **This folder is the single source of truth for the Voice AI Coach sub-product of Job Genie.**
> Whenever we start work, we read `02_MEMORY_STATE.md` first to know exactly where we stand.

**Product:** A human-sounding AI voice career coach ("Genie Coach"), plugged into the Job Genie SaaS.
**Owner:** Rajesh (meshramprajesh@gmail.com)
**Started:** 2026-07-08
**Status:** 🟡 Planning complete → about to start Phase 1 build

---

## 📌 THE STRICT RULE — read this every session

> **Every file in this folder MUST be updated twice a day, or at minimum once at day-end.**
> - 🕐 **Midday check-in (~13:00)** — log morning progress, update memory state.
> - 🌙 **Day-end wrap (~21:00)** — log the full day, update milestones, set tomorrow's first task.
>
> **No work is "done" until the log reflects it.** If it isn't written here, it didn't happen.
> The purpose: any person (or any AI session) can open this folder cold and know exactly where we are.

### The update ritual (do this at each check-in)
1. `06_DAILY_WORK_LOG.md` — add a timestamped entry (what was done, what's blocked).
2. `02_MEMORY_STATE.md` — refresh "Current Position" + "Next Action" so it's always live.
3. `04_CHANGES_LOG.md` — record any concrete change made (file/config/decision).
4. `05_IMPROVEMENTS.md` — record any optimization or add to backlog.
5. `07_MILESTONES.md` — tick progress if a milestone advanced.
6. `08_DECISIONS.md` — record any new decision + its reasoning.

---

## 📂 File map

| File | What it holds | When to update |
|------|---------------|----------------|
| `00_START_HERE.md` | This index + the update rule | Rarely (only if process changes) |
| `01_IDEATION.md` | Vision, concept, options explored (ElevenLabs vs others) | When thinking shifts |
| `02_MEMORY_STATE.md` | **Live snapshot: where we stand right now** | **Every check-in** |
| `03_ARCHITECTURE.md` | The decided technical architecture | When design changes |
| `04_CHANGES_LOG.md` | Chronological record of concrete changes | Every check-in |
| `05_IMPROVEMENTS.md` | Improvements made + optimization backlog | Every check-in |
| `06_DAILY_WORK_LOG.md` | Daily / twice-daily work journal | **Every check-in** |
| `07_MILESTONES.md` | Milestone tracker with status | Every check-in |
| `08_DECISIONS.md` | Decision log with reasoning | When a decision is made |
| `WORKFLOW.html` | Visual user-flow + system/coding-flow (swimlane) + CTO seams | When the flow changes |
| `CTO_HANDOFF.md` | **Full CTO handoff** — origin, what's built, the 3 seams, file-by-file guide, env, deploy | When architecture/files change |

---

## 🔗 Related source material (read-only reference)
- `../Document/Job_Genie_Genie_Coach_PRD_v0.2.pdf` — the PRD
- `../Document/Mindmap_1_AI_Architecture.mermaid` — AI substrate map
- `../Document/Mindmap_3_Voice_Agent.mermaid` — voice agent spec (latency, gates, persona)
- `../AI Career Coach/Knowledge Bank/` — coaching corpus (community material + session recordings)
- Codebase: `/Users/apple/Desktop/Extension/Brain` (`brain_api`, `career_dna_service`)
