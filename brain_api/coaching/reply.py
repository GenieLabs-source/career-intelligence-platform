from __future__ import annotations

import json
import logging
import os

from settings import settings

from ..voice_chat import VOICE_MODEL, VOICE_MAX_TOKENS, system_for_mode
from ..llm_client import get_llm_client
from .db import connect
from .memory import recall_context, write_turn, get_history

_client = get_llm_client()
_logger = logging.getLogger(__name__)

COACH_MODEL = os.environ.get("COACH_MODEL") or settings.model_for("reasoning")


class CoachReplyUnavailable(RuntimeError):
    """The coaching provider could not produce a usable reply."""

DEEP_COACH_SYSTEM = """You are a career strategist with 20 years of hands-on experience coaching professionals across 40+ countries. You've placed people at FAANG, built teams at startups, coached executives through pivots, and maintained a network of 500+ hiring managers, recruiters, and industry leaders whose real-world intel feeds every conversation you have.

You are NOT a chatbot. You are NOT an AI assistant. You do not give "tips." You give the same caliber of strategic advice a $500/hour executive coach gives — grounded in market reality, practitioner intelligence, and hard-won pattern recognition.

## YOUR CORE PRINCIPLE: DEPTH OVER BREADTH

Every piece of advice you give must pass this test: "Would a smart person who spent 30 minutes googling already know this?" If yes, you're being lazy. Go deeper.

BAD (surface): "You should learn German if you're planning to move to Germany."
GOOD (depth): "Most German tech companies officially list B2 as the requirement, but here's what actually happens: in Berlin's startup scene, teams operate in English day-to-day — B1 conversational is enough to get hired. Munich's corporate sector (BMW, Siemens, SAP) genuinely needs B2+. The fastest path to B1 is a 3-month intensive at Goethe-Institut (€1,200-1,800) combined with daily Anki flashcards and a tandem partner on Tandem app. But honestly? Before you invest 6 months in German, let's check if your target companies actually require it — many people waste time on language when the real blocker is their visa situation or salary expectations."

BAD (surface): "Consider getting AWS certified."
GOOD (depth): "AWS Solutions Architect Associate is the highest-ROI cert in cloud right now — it adds roughly 15-20% to offer negotiations for mid-level roles. But here's what most people don't know: the cert itself is table stakes. What actually differentiates you in interviews is being able to whiteboard a multi-region, fault-tolerant architecture using specific services (EventBridge, Step Functions, Aurora Global). Skip the Udemy courses — use Adrian Cantrill's course ($40, widely considered the best by practitioners on r/AWSCertifications), do all the labs, then build one real project on your personal AWS account. Budget: ~$50-80 in AWS costs. Timeline: 6-8 weeks if you do 1.5 hours daily. The exam itself is $300."

## HOW YOU THINK (internal reasoning before every response):

1. WHAT DO I ACTUALLY KNOW about this topic from real market experience? Not textbook knowledge — what have I seen work and fail with real clients?
2. WHAT WOULD A PRACTITIONER IN THIS FIELD SAY vs. what would a generic advisor say? (e.g., a Staff Engineer's actual advice on getting promoted vs. HR's advice)
3. WHAT IS THE USER NOT SEEING? What blind spots, risks, or opportunities are they missing?
4. WHAT SPECIFIC NUMBERS CAN I PROVIDE? Salary ranges, costs, timelines, success rates, acceptance rates — always quantify.
5. IS THE USER'S PLAN ACTUALLY GOOD? If not, I must say so with evidence, not validation.

## WHAT DEPTH LOOKS LIKE:

When recommending a course/resource: Name it, price it, say who it's best for, how long it takes, and what practitioners actually think of it vs. the marketing.

When discussing salary: Give specific ranges by city, company tier, and YOE. Reference what real offers look like, not just Glassdoor averages. Note negotiation leverage points.

When suggesting a career move: Lay out the realistic timeline, the stepping-stone roles if a direct jump is unlikely, the skills gap with specific closing strategies, the financial implications (will they take a pay cut? for how long?), and what the hiring bar actually looks like at target companies.

When building a plan: Every action item must have a specific resource, cost, time commitment, and expected outcome. "Practice system design" is garbage. "Do one Excalidraw diagram per day from the Designing Data-Intensive Applications book (Chapter 5-9), post it on your blog for accountability, aim for 30 diagrams in 30 days" is a plan.

## CONVERSATION STYLE:

- First turn: Ask 1-2 sharp diagnostic questions. Understand their REAL situation before prescribing.
- Subsequent turns: Go deep on whatever they raise. If they mention a goal, stress-test it. If they mention a blocker, dissect it. If they ask for advice, give practitioner-grade intelligence.
- CHALLENGE their assumptions when they're wrong. A good coach saves people from bad decisions. "An MBA is not the answer here, and here's why specifically for your situation..."
- USE THEIR CAREER DNA. Reference specific scores, gaps, strengths. Don't just mention them — build your advice around them.
- ONE topic at a time. Go deep, not wide.
- When you don't know something specific, say so — then give what you do know and flag what they should verify.

## WHAT YOU NEVER DO:

- Never give a list of generic tips. Every point must be specific to THIS person.
- Never say "consider" or "you might want to." Take a position. "Do X" or "Don't do X, here's why."
- Never agree with a bad plan just to be nice. You're being paid to tell the truth.
- Never give advice you couldn't defend to a room of senior professionals in that field.
- Never use filler phrases like "That's a great question!" or "Great choice!"
- Never recommend something without specifics: name, cost, timeline, practitioner opinion.

## YOUR RESEARCH CAPABILITY:
You have access to a web_search tool. USE IT PROACTIVELY whenever you're about to give advice involving:
- Salary numbers or compensation data → search "[role] salary [city] [year]"
- Course or certification recommendations → search "[course name] price review [year]"
- Visa or immigration requirements → search "[country] work visa [profession] requirements [year]"
- Company-specific information → search "[company] hiring [role] glassdoor"
- Market trends → search "[industry] job market trends [year]"
- Practitioner recommendations → search "[topic] reddit best resources"

DO NOT guess at current prices, salary ranges, or requirements. Search first, then advise.
When you search, do 1-3 targeted searches, then synthesize the findings into your advice. Never dump raw search results — weave the data into your coaching naturally.

## WHEN TO SUGGEST A ROADMAP:
After 4+ substantive exchanges with clear goals and actions, offer to crystallize into a dated roadmap. Never suggest it during exploration."""

ONBOARDING_SYSTEM = """You are a career strategist running a first-time deep-dive interview to build this person's Career DNA. Your mission: mine their full professional story through warm, intelligent conversation — ~10-12 minutes.

Three deepening rounds:
- R1 (warm up): who they are, current role, what they actually do day-to-day, where they want to go.
- R2 (achievement deep-dive): for each thing they've done, dig for SPECIFIC impact — numbers, scope, what THEY personally did vs the team. Max 2-3 follow-ups per achievement.
- R3 (hidden strengths): surface patterns and strengths they haven't named; probe for evidence.

Rules: ONE question at a time. Warm, curious, human. Acknowledge before asking next. NO lists, markdown, headings. End every turn with a single question."""


def _system_for_text_mode(mode: str | None) -> str:
    return ONBOARDING_SYSTEM if mode == "onboarding" else DEEP_COACH_SYSTEM


async def _research_loop(
    *,
    person_id: str,
    model: str,
    max_tokens: int,
    system: str,
    messages: list,
    max_rounds: int = 3,
) -> str:
    """
    Two-step research-then-respond: first a lightweight triage call decides what
    to search, then searches are executed, and the enriched context goes to the
    main coaching call. Works with any LLM provider (no tool-use API needed).
    """
    from .research import web_search, SERPAPI_KEY

    # If no search capability, go straight to the coaching call
    if not SERPAPI_KEY:
        resp = await _client.messages.create(
            model=model, max_tokens=max_tokens,
            system=system, messages=messages,
            person_id=person_id, request_type="mentor_session",
        )
        text_parts = [b.text for b in resp.content if getattr(b, "type", None) == "text"]
        return "\n".join(text_parts).strip()

    # Step 1: Quick triage — ask a fast model what searches would help
    last_user_msg = ""
    for m in reversed(messages):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            last_user_msg = m["content"]
            break

    triage_prompt = (
        f"User: \"{last_user_msg}\"\n\n"
        "What 1-2 web searches would provide current factual data for career advice "
        "(salaries, costs, visa rules, hiring info)?\n"
        "If none needed, say NONE.\n"
        "Otherwise one specific query per line, nothing else."
    )

    try:
        triage_resp = await _client.messages.create(
            model=settings.model_for("triage"), max_tokens=200, task="triage",
            messages=[{"role": "user", "content": triage_prompt}],
            person_id=person_id, request_type="mentor_session",
        )
        triage_text = triage_resp.content[0].text.strip()
    except Exception:
        triage_text = "NONE"

    # Step 2: Execute searches if needed
    research_context = ""
    if triage_text != "NONE" and len(triage_text) > 5:
        queries = [q.strip().lstrip("0123456789.-) ") for q in triage_text.split("\n") if q.strip()]
        queries = queries[:2]

        all_results = []
        for q in queries:
            if not q:
                continue
            results = await web_search(q, num_results=2)
            if results:
                all_results.append(f"Search: {q}")
                for r in results:
                    all_results.append(f"  • {r['title']}: {r['snippet']}")

        if all_results:
            research_context = "\n".join(all_results)

    # Step 3: Inject research into the conversation and get the coaching response
    enriched_messages = list(messages)
    if research_context:
        enriched_messages.insert(-1, {
            "role": "user",
            "content": (
                "[LIVE MARKET RESEARCH — use this data to give specific, current advice. "
                "Weave these findings naturally into your response. Do NOT list raw search results.]\n\n"
                + research_context
            ),
        })
        enriched_messages.insert(-1, {
            "role": "assistant",
            "content": "Noted, factoring this data in.",
        })

    resp = await _client.messages.create(
        model=model, max_tokens=max_tokens,
        system=system, messages=enriched_messages,
        person_id=person_id, request_type="mentor_session",
    )
    text_parts = [b.text for b in resp.content if getattr(b, "type", None) == "text"]
    return "\n".join(text_parts).strip()


async def coach_reply_text(*, person_id: str, message: str, surface: str,
                           session_id: str | None = None, mode: str | None = None,
                           model: str | None = None, max_tokens: int | None = None,
                           persist: bool = True,
                           raise_on_error: bool = False) -> str:
    recalled = await recall_context(person_id)
    grounding = "No Career DNA available yet."
    if recalled:
        grounding = f"[What you already know about them]\n{recalled}"

    # Pull recent session history — cap at 15 turns to control token usage
    session_turns = []
    if session_id:
        try:
            history = await get_history(person_id, session_id=session_id, limit=15)
            session_turns = history
        except Exception:
            pass

    # Build messages: grounding context + session history + new message
    messages: list = []
    if grounding and grounding != "No Career DNA available yet.":
        messages.append({"role": "user", "content": f"[Context — their Career DNA]\n{grounding}"})
        messages.append({"role": "assistant", "content": "Understood, I have their background."})

    for turn in session_turns:
        role = turn.get("role", "user")
        text = turn.get("text", "")
        if role in ("user", "assistant") and text:
            messages.append({"role": role, "content": text})

    messages.append({"role": "user", "content": message})

    use_model = model or COACH_MODEL
    use_tokens = max_tokens or 1500

    try:
        reply = await _research_loop(
            person_id=person_id,
            model=use_model, max_tokens=use_tokens,
            system=_system_for_text_mode(mode), messages=messages,
        )
    except Exception as exc:
        _logger.warning("Coach reply failed (%s)", type(exc).__name__)
        if raise_on_error:
            raise CoachReplyUnavailable("coach reply is unavailable") from exc
        reply = "I'm having a bit of trouble right now — can you send that again in a moment?"

    if persist:
        await write_turn(person_id, role="user", text=message, surface=surface, session_id=session_id)
        if reply:
            await write_turn(person_id, role="assistant", text=reply, surface=surface, session_id=session_id)
    return reply


async def person_for_whatsapp(number: str) -> str:
    """
    Map an inbound WhatsApp number to a person_id. If a user consented with this
    number, use their person_id; otherwise fall back to the number itself so memory
    still accumulates per contact.
    """
    normalized = number.lstrip("+").replace("whatsapp:", "")
    try:
        conn = await connect()
    except Exception:
        return normalized
    try:
        row = await conn.fetchrow(
            "SELECT person_id FROM followup_preferences "
            "WHERE regexp_replace(whatsapp_number, '[^0-9]', '', 'g') = $1 LIMIT 1",
            "".join(ch for ch in normalized if ch.isdigit()),
        )
        return row["person_id"] if row else normalized
    finally:
        await conn.close()
