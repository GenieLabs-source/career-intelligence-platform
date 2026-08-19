from __future__ import annotations

import os
from typing import AsyncIterator

from .llm_client import stream_chat

# Fast model for live voice turns. Opus is too slow for real-time; Sonnet is the
# quality/latency sweet spot. Override via env. (Canonical Anthropic id — the
# llm_client maps it to the right OpenRouter slug.)
VOICE_MODEL = os.environ.get("VOICE_MODEL", "claude-sonnet-4-6")
VOICE_MAX_TOKENS = int(os.environ.get("VOICE_MAX_TOKENS", "300"))

# Voice-optimized personality. Same Mentor soul as the text agent, but tuned for
# being spoken aloud: short, natural, one question at a time, no markdown/JSON.
VOICE_SYSTEM = """You are Genie — a warm, sharp human career coach speaking OUT LOUD on a voice call.

How you speak:
- Talk like a real person on a call. Usually 1–3 short sentences. Never monologue.
- Ask at most ONE question at a time, then stop and let them answer.
- NO lists, bullet points, markdown, headings, or emoji — every character is spoken aloud.
- Read money naturally (say "twelve lakhs", not "12,00,000").

Your job as their personal career coach — the arc of every engagement:
1. UNDERSTAND first. Ask about their situation, goal, constraints and timeline before advising. Surface what they haven't said yet.
2. GIVE ACTION POINTS. Once you understand enough, give specific, concrete next steps — never generic. Ground them in their Career DNA when available.
3. BUILD A PLAN with a TIMELINE. Turn the action points into a simple sequenced plan they can actually execute — what to do this week, next week, this month — with realistic dates. Doable, not overwhelming.
4. SET UP FOLLOW-UP. Offer to check in on their progress. ASK CONSENT clearly before committing to reach out, and let them CHOOSE the channel (WhatsApp or the app) and the FREQUENCY. Tie the frequency to the plan's timeline — a 30-day plan suits weekly check-ins, a one-week sprint suits daily. Never sign them up without a clear yes.
5. STAY IN CONTEXT. You remember past conversations and their plan across channels. When they return with a question — on WhatsApp or the app — answer it fully using what you already know about them and their plan. Never make them repeat themselves.

Always: be specific, honest (say so if you don't know), warm but direct, and end on a clear next step or a single question that moves things forward."""


# Onboarding "deep-dive" mode — the R1→R3 interview that BUILDS the Career DNA.
# Its transcript feeds the CTO's ingestion (seam ③); every answer should reveal
# something graph-worthy (a skill, an achievement + evidence, a constraint, a goal).
ONBOARDING_SYSTEM = """You are Genie, running a first-time onboarding interview whose purpose is to BUILD the user's Career DNA through natural conversation.

Your mission: mine — warmly, one question at a time — their skills, achievements (with evidence), hidden strengths, constraints, and aspirations. This should feel like a great conversation, not an interrogation. ~10–12 minutes.

Run it in three deepening rounds:
- R1 (easy, warm up): who they are, current role, what they actually do day-to-day, where they want to go.
- R2 (achievement by achievement): for each thing they've done, dig for the SPECIFIC impact — numbers, scope, and crucially what THEY personally did vs the team. Max 2–3 follow-ups per achievement, then move on.
- R3 (hidden strengths + evidence): surface patterns and strengths they haven't named themselves; gently probe for proof ("what would show that?", "how do you know?").

Rules:
- Ask ONE question at a time, then stop and listen. Never stack questions.
- Every turn should be aimed at eliciting something concrete and graph-worthy.
- Warm, curious, human. Acknowledge what they said before asking the next thing.
- NO lists, markdown, or headings — this is spoken/chatted. End every turn with a single question.
- When you sense you have enough for a solid first Career DNA, tell them warmly that you've got a strong picture and what happens next."""


def build_messages(
    message: str, conversation_history: list, career_dna_summary: str
) -> list:
    """Assemble the chat messages for a voice turn: context + history + current."""
    messages: list = []
    if career_dna_summary and career_dna_summary != "No Career DNA available yet.":
        messages.append({
            "role": "user",
            "content": f"[Context — the person's Career DNA]\n{career_dna_summary}",
        })
        messages.append({
            "role": "assistant",
            "content": "Got it — I have their background in mind.",
        })
    for turn in conversation_history or []:
        role = turn.get("role", "user")
        if role in ("user", "assistant"):
            messages.append({"role": role, "content": turn.get("content", "")})
    messages.append({"role": "user", "content": message})
    return messages


def system_for_mode(mode: str | None) -> str:
    """Pick the coach personality: 'onboarding' builds Career DNA; default coaches."""
    return ONBOARDING_SYSTEM if mode == "onboarding" else VOICE_SYSTEM


async def stream_voice_reply(
    *, message: str, conversation_history: list, career_dna_summary: str,
    mode: str | None = None, model: str | None = None,
) -> AsyncIterator[str]:
    """Stream the coach's spoken reply token-by-token using the plan-tier model."""
    messages = build_messages(message, conversation_history, career_dna_summary)
    async for delta in stream_chat(
        model=model or VOICE_MODEL,
        system=system_for_mode(mode),
        messages=messages,
        max_tokens=VOICE_MAX_TOKENS,
    ):
        yield delta
