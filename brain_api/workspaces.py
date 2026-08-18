from __future__ import annotations

"""
Workspaces — persistent goal-oriented AI environments.
Each workspace is a named multi-step AI session with its own context, tools, and memory.

Workspaces available:
  1. offer_negotiation  — deep offer evaluation + negotiation strategy + email drafts
  2. interview_war_room — interview prep package + real-time mock session
  3. career_pivot       — rejection analysis + alternate paths + learning recommendations
  4. executive_track    — long-term career map + milestone tracking (partial)

Workspace lifecycle:
  POST /brain/workspace/create       → creates workspace, returns first AI output
  POST /brain/workspace/{id}/advance → add context, run next action
  GET  /brain/workspace/{id}         → get workspace state + all outputs
  POST /brain/workspace/{id}/close   → mark complete, write summary to Career DNA
"""

import asyncio
import os
import uuid
from typing import Any

import asyncpg
from fastapi import HTTPException
from pydantic import BaseModel

from .orchestrator.agent_coordinator import AgentCoordinator
from .orchestrator.decision_engine import DecisionEngine

_coordinator = AgentCoordinator()
_decision = DecisionEngine()

# ── In-memory store (Redis-backed in production) ──────────────────────────────

_workspaces: dict[str, dict] = {}
_workspace_lock = asyncio.Lock()

WORKSPACE_CONFIGS = {
    "offer_negotiation": {
        "title": "Offer Negotiation",
        "description": "Evaluate an offer, understand your leverage, craft your negotiation strategy",
        "initial_request_type": "offer_evaluation",
        "tools": ["salary_intelligence", "offer_evaluation", "mentor_session"],
        "phases": [
            "offer_analysis",        # What's in the offer, market comparison
            "leverage_assessment",   # How strong is your position?
            "negotiation_strategy",  # Floor, target, stretch, levers
            "email_drafts",          # Negotiation email ready to send
            "risk_signals",          # Offer stability, rescission risk, hiring urgency
        ],
    },
    "interview_war_room": {
        "title": "Interview War Room",
        "description": "Comprehensive interview prep — questions, company intel, mock session",
        "initial_request_type": "interview_prep",
        "tools": ["interview_prep", "mentor_session", "job_match"],
        "phases": [
            "company_intel",         # Interview style, culture, what they look for
            "question_bank",         # Predicted Q&A with answer frameworks
            "hot_spots",             # Candidate-specific weak areas to prep
            "mock_session",          # Role-play the interview with Brain
            "day_of_checklist",      # Final prep, logistics, mindset
        ],
    },
    "career_pivot": {
        "title": "Career Pivot",
        "description": "Turn a rejection or plateau into a structured pivot plan",
        "initial_request_type": "rejection_analysis",
        "tools": ["rejection_analysis", "alternate_path", "salary_intelligence", "mentor_session"],
        "phases": [
            "diagnosis",             # What's actually not working and why
            "alternate_paths",       # Non-linear options you haven't considered
            "skill_gap_plan",        # What to learn and in what order
            "pivot_roadmap",         # 30/60/90 day action plan
            "coach_match",           # Match to a career coach if needed
        ],
    },
    "executive_track": {
        "title": "Executive Career Track",
        "description": "Long-term career roadmap for senior IC and leadership path",
        "initial_request_type": "career_map",
        "tools": ["career_map", "mentor_session", "salary_intelligence"],
        "phases": [
            "trajectory_map",        # 1/3/5 year paths
            "milestone_roadmap",     # Concrete milestones with timelines
            "gap_analysis",          # What stands between you and the next level
            "progress_tracking",     # Ongoing check-ins
        ],
    },
}


# ── Models ─────────────────────────────────────────────────────────────────────

class WorkspaceCreateRequest(BaseModel):
    workspace_type: str
    user_id: str
    initial_context: dict = {}
    session_id: str | None = None


class WorkspaceAdvanceRequest(BaseModel):
    action: str  # "next_phase" | "ask" | "mock_interview" | "draft_email"
    user_message: str | None = None
    additional_context: dict = {}


# ── Public functions ───────────────────────────────────────────────────────────

async def create_workspace(req: WorkspaceCreateRequest) -> dict[str, Any]:
    if req.workspace_type not in WORKSPACE_CONFIGS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown workspace type '{req.workspace_type}'. "
                   f"Valid types: {list(WORKSPACE_CONFIGS.keys())}",
        )

    config = WORKSPACE_CONFIGS[req.workspace_type]
    workspace_id = str(uuid.uuid4())

    # Run the initial action
    classification = await _decision.classify(
        request_type=config["initial_request_type"],
        payload=req.initial_context,
        brain="candidate",
    )

    from .models import OrchestratorRequest
    fake_request = OrchestratorRequest(
        request_type=config["initial_request_type"],
        user_id=req.user_id,
        brain="candidate",
        surface="web_app",
        payload=req.initial_context,
        session_id=workspace_id,
    )

    agent_output = await _coordinator.run(
        agents=classification["agents"],
        strategy=classification["strategy"],
        goal=f"[{config['title']}] Initial analysis",
        payload={**req.initial_context, "brain": "candidate", "surface": "web_app"},
        person_id=req.user_id,
        session_id=workspace_id,
        budget={"max_iterations": 3, "max_tokens_per_agent": 3000},
    )

    raw_result = agent_output.result if hasattr(agent_output, "result") else agent_output
    if isinstance(raw_result, dict) and "result" in raw_result and "reasoning_trace" in raw_result:
        raw_result = raw_result["result"]

    workspace = {
        "workspace_id": workspace_id,
        "workspace_type": req.workspace_type,
        "title": config["title"],
        "user_id": req.user_id,
        "current_phase": config["phases"][0],
        "phases_completed": [],
        "phases_remaining": config["phases"][1:],
        "status": "active",
        "context": req.initial_context,
        "outputs": [
            {
                "phase": config["phases"][0],
                "action": config["initial_request_type"],
                "result": raw_result,
                "confidence": agent_output.confidence if hasattr(agent_output, "confidence") else 0.7,
            }
        ],
    }
    async with _workspace_lock:
        _workspaces[workspace_id] = workspace

    return {
        "workspace_id": workspace_id,
        "workspace_type": req.workspace_type,
        "title": config["title"],
        "current_phase": workspace["current_phase"],
        "status": "active",
        "phases": config["phases"],
        "initial_output": workspace["outputs"][0],
        "next_actions": _get_next_actions(req.workspace_type, config["phases"][0]),
    }


async def advance_workspace(workspace_id: str, req: WorkspaceAdvanceRequest) -> dict[str, Any]:
    async with _workspace_lock:
        workspace = _workspaces.get(workspace_id)
    if not workspace:
        raise HTTPException(status_code=404, detail=f"Workspace {workspace_id} not found")
    if workspace["status"] == "closed":
        raise HTTPException(status_code=400, detail="Workspace is closed")

    config = WORKSPACE_CONFIGS[workspace["workspace_type"]]

    # Determine next request type based on action
    next_request_type = _map_action_to_request_type(
        req.action, workspace["workspace_type"], workspace["current_phase"]
    )

    merged_context = {**workspace["context"], **req.additional_context}
    if req.user_message:
        merged_context["message"] = req.user_message

    classification = await _decision.classify(
        request_type=next_request_type,
        payload=merged_context,
        brain="candidate",
    )

    agent_output = await _coordinator.run(
        agents=classification["agents"],
        strategy=classification["strategy"],
        goal=f"[{config['title']} / {req.action}] {req.user_message or 'advance workspace'}",
        payload={**merged_context, "brain": "candidate", "surface": "web_app"},
        person_id=workspace["user_id"],
        session_id=workspace_id,
        budget={"max_iterations": 3, "max_tokens_per_agent": 3000},
    )

    # Advance phase
    phases_remaining = workspace["phases_remaining"]
    next_phase = phases_remaining[0] if phases_remaining else "complete"
    workspace["phases_completed"].append(workspace["current_phase"])
    workspace["current_phase"] = next_phase
    workspace["phases_remaining"] = phases_remaining[1:] if phases_remaining else []
    workspace["context"] = merged_context

    raw_result = agent_output.result if hasattr(agent_output, "result") else agent_output
    # Unwrap double-nesting if coordinator returned full AgentOutput dict
    if isinstance(raw_result, dict) and "result" in raw_result and "reasoning_trace" in raw_result:
        raw_result = raw_result["result"]

    output_entry = {
        "phase": next_phase,
        "action": req.action,
        "result": raw_result,
        "confidence": agent_output.confidence if hasattr(agent_output, "confidence") else 0.7,
    }
    workspace["outputs"].append(output_entry)

    if not workspace["phases_remaining"]:
        workspace["status"] = "ready_to_close"

    async with _workspace_lock:
        if workspace_id not in _workspaces:
            raise HTTPException(
                status_code=410,
                detail="Workspace is unavailable because its owner was erased",
            )
        _workspaces[workspace_id] = workspace

    return {
        "workspace_id": workspace_id,
        "current_phase": next_phase,
        "status": workspace["status"],
        "output": output_entry,
        "phases_completed": workspace["phases_completed"],
        "phases_remaining": workspace["phases_remaining"],
        "next_actions": _get_next_actions(workspace["workspace_type"], next_phase),
    }


async def get_workspace(workspace_id: str) -> dict[str, Any]:
    async with _workspace_lock:
        workspace = _workspaces.get(workspace_id)
    if not workspace:
        raise HTTPException(status_code=404, detail=f"Workspace {workspace_id} not found")
    return workspace


async def close_workspace(workspace_id: str) -> dict[str, Any]:
    async with _workspace_lock:
        workspace = _workspaces.get(workspace_id)
        if not workspace:
            raise HTTPException(status_code=404, detail=f"Workspace {workspace_id} not found")
        workspace["status"] = "closed"
        _workspaces[workspace_id] = workspace
    return {"workspace_id": workspace_id, "status": "closed", "phases_completed": workspace["phases_completed"]}


async def discard_workspace(
    workspace_id: str,
    *,
    person_id: str | None = None,
) -> bool:
    """Remove a workspace created or changed across an erasure race."""
    async with _workspace_lock:
        workspace = _workspaces.get(workspace_id)
        if workspace is None:
            return False
        if person_id is not None and str(workspace.get("user_id")) != person_id:
            return False
        del _workspaces[workspace_id]
        return True


async def erase_person_workspaces(person_id: str) -> int:
    """Purge all process-local workspace context for one person."""
    async with _workspace_lock:
        workspace_ids = [
            workspace_id
            for workspace_id, workspace in _workspaces.items()
            if str(workspace.get("user_id")) == person_id
        ]
        for workspace_id in workspace_ids:
            del _workspaces[workspace_id]
        return len(workspace_ids)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _map_action_to_request_type(action: str, workspace_type: str, phase: str) -> str:
    action_map = {
        "salary_check":       "salary_intelligence",
        "mock_interview":     "mentor_session",
        "ask":                "mentor_session",
        "alternate_paths":    "alternate_path",
        "skill_plan":         "skill_gap",
        "offer_evaluation":   "offer_evaluation",
        "rejection_deep_dive":"rejection_analysis",
        "career_map":         "career_map",
        "next_phase":         _phase_to_request_type(workspace_type, phase),
    }
    return action_map.get(action, "mentor_session")


def _phase_to_request_type(workspace_type: str, phase: str) -> str:
    phase_map = {
        "offer_analysis":       "offer_evaluation",
        "leverage_assessment":  "salary_intelligence",
        "negotiation_strategy": "salary_intelligence",
        "email_drafts":         "cover_letter",
        "company_intel":        "interview_prep",
        "question_bank":        "interview_prep",
        "mock_session":         "mentor_session",
        "diagnosis":            "rejection_analysis",
        "alternate_paths":      "alternate_path",
        "skill_gap_plan":       "skill_gap",
        "trajectory_map":       "career_map",
    }
    return phase_map.get(phase, "mentor_session")


def _get_next_actions(workspace_type: str, current_phase: str) -> list[str]:
    actions_by_type = {
        "offer_negotiation":  ["next_phase", "salary_check", "ask"],
        "interview_war_room": ["next_phase", "mock_interview", "ask"],
        "career_pivot":       ["next_phase", "alternate_paths", "ask"],
        "executive_track":    ["next_phase", "career_map", "ask"],
    }
    return actions_by_type.get(workspace_type, ["next_phase", "ask"])
