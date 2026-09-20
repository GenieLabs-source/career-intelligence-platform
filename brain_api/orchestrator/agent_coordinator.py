from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import httpx

from ..models.agent import AgentBudget, AgentInput, AgentOutput, MemoryHandle, TokenUsage
from ..agents.registry import AGENT_REGISTRY
from ..agents.base import BaseAgent, CostBudgetExceeded
from ..career_context import (
    CAREER_DNA_PROFILE_CATEGORIES,
    CAREER_DNA_PROVENANCE_KEY,
    NO_CAREER_DNA_SUMMARY,
    graph_career_dna_provenance,
    merge_career_dna_context,
)
from ..career_dna_client import internal_headers

_DNA_URL = os.environ.get("CAREER_DNA_SERVICE_URL", "http://career_dna_service:8001")

MODEL_TIER_BY_AGENT = {
    "mentor":                  "frontier",
    "career_forecasting":      "reasoning",
    "planner":                 "triage",
    "research":                "reasoning",
    "execution":               "reasoning",
    "critic":                  "reasoning",
    "behavioral_intelligence":  "reasoning",
    "prediction":              "reasoning",
    "simulation":              "reasoning",
}

COST_CEILING_BY_TIER = {
    "triage":    0.0001,
    "reasoning": 0.003,
    "frontier":  0.03,
}
DEFAULT_INVOCATION_COST_CEILING_USD = 0.05


class OrchestrationLimitExceeded(RuntimeError):
    """Carries the observable usage accumulated before an invocation is stopped."""

    def __init__(
        self,
        *,
        kind: str,
        stage: str,
        cost_usd: float,
        tokens: TokenUsage,
        agents_invoked: list[str],
    ):
        super().__init__(f"Invocation {kind} limit exceeded during {stage}")
        self.kind = kind
        self.stage = stage
        self.cost_usd = cost_usd
        self.tokens = tokens
        self.agents_invoked = agents_invoked


def _profile_to_context(person_id: str, data: dict[str, Any]) -> dict[str, Any]:
    skills = data.get("skills", [])
    achievements = data.get("achievements", [])
    additional = data.get("additional_evidence", [])

    from ..work_history import positions, projects

    # Two blocks, not one: every agent reads this summary, and one list that
    # counted a resume's projects as jobs told the recruiter pitch, interview
    # prep and mentor prompts about a seven-job history with phantom
    # employers - a project has none, and "at ?" invites the model to invent
    # one. The line carries only what the row actually says.
    def role_line(role: dict[str, Any]) -> str:
        parts = [str(role.get("title") or role.get("title_raw") or "").strip()]
        employer = str(role.get("employer") or role.get("company") or "").strip()
        if employer:
            parts.append(f"at {employer}")
        line = " ".join(part for part in parts if part)
        seniority = str(role.get("seniority") or "").strip()
        if seniority:
            line = f"{line}, {seniority}"
        if not line:
            return ""
        return f"  - {line}{' (current)' if role.get('is_current') else ''}"

    held = positions(data)
    delivered = projects(data)
    held_lines = [line for role in held if (line := role_line(role))]
    role_lines = [f"Employment ({len(held_lines)}):", *held_lines]
    project_lines = [line for role in delivered if (line := role_line(role))]
    if project_lines:
        role_lines += [
            f"Projects and engagements ({len(project_lines)}):", *project_lines,
        ]
    top_skills = [
        str(
            skill.get("name")
            or skill.get("display_name")
            or skill.get("skill_id", "").replace("skill:", "")
        )
        for skill in skills
        if skill.get("name") or skill.get("display_name") or skill.get("skill_id")
    ]
    achievement_lines = [
        str(item.get("description") or item.get("text") or "")
        for item in achievements
        if item.get("description") or item.get("text")
    ]
    additional_lines = [
        str(item.get("text") or item.get("data") or "")
        for item in additional
        if item.get("text") or item.get("data")
    ]
    lines = [
        f"Career DNA for {person_id}:",
        *role_lines,
        f"Skills: {', '.join(filter(None, top_skills)) or 'none ingested yet'}",
    ]
    if achievement_lines:
        lines.append("Achievements: " + "; ".join(achievement_lines))
    if additional_lines:
        lines.append("Additional evidence: " + "; ".join(additional_lines))

    context = {
        field: data.get(field, [])
        for field in CAREER_DNA_PROFILE_CATEGORIES
    }
    context.update({
        "career_dna_summary": "\n".join(lines),
        "career_dna_profile": json.dumps(
            data,
            default=str,
            separators=(",", ":"),
        ),
    })
    context[CAREER_DNA_PROVENANCE_KEY] = graph_career_dna_provenance(
        person_id,
        context,
    )
    return context


class AgentCoordinator:
    """
    Dispatches agents, injects Career DNA context, assembles final output.
    Shallow: sequential. Deep: planner → parallel workers → critic.
    """

    async def run(
        self,
        agents: list[str],
        strategy: str,
        goal: str,
        payload: dict[str, Any],
        person_id: str,
        session_id: str | None,
        budget: dict,
    ) -> dict[str, Any]:

        try:
            max_cost_usd = max(
                float(
                    budget.get(
                        "max_cost_usd",
                        DEFAULT_INVOCATION_COST_CEILING_USD,
                    )
                ),
                0.0,
            )
        except (TypeError, ValueError):
            max_cost_usd = 0.0
        try:
            max_latency_ms = max(int(budget.get("max_latency_ms", 5000)), 1)
        except (TypeError, ValueError):
            max_latency_ms = 5000
        deadline = time.monotonic() + (max_latency_ms / 1000)

        outputs: list[AgentOutput] = []
        agents_invoked: list[str] = []
        total_cost = 0.0
        total_tokens = TokenUsage()

        def limit(kind: str, stage: str) -> OrchestrationLimitExceeded:
            return OrchestrationLimitExceeded(
                kind=kind,
                stage=stage,
                cost_usd=total_cost,
                tokens=TokenUsage(input=total_tokens.input, output=total_tokens.output),
                agents_invoked=list(agents_invoked),
            )

        def ensure_cost(stage: str) -> None:
            if total_cost > max_cost_usd + 1e-12:
                raise limit("cost", stage)

        async def within_deadline(awaitable: Any, stage: str) -> Any:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if hasattr(awaitable, "cancel"):
                    awaitable.cancel()
                elif hasattr(awaitable, "close"):
                    awaitable.close()
                raise limit("latency", stage)
            try:
                return await asyncio.wait_for(awaitable, timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise limit("latency", stage) from exc

        def record(name: str, output: AgentOutput) -> None:
            nonlocal total_cost
            outputs.append(output)
            agents_invoked.append(name)
            usage = output.tokens or TokenUsage()
            total_cost += max(float(output.cost_usd or 0.0), 0.0)
            total_tokens.input += max(int(usage.input or 0), 0)
            total_tokens.output += max(int(usage.output or 0), 0)

        def agent_budget(available_cost: float) -> dict[str, Any]:
            remaining_ms = max(int((deadline - time.monotonic()) * 1000), 1)
            return {
                **budget,
                "max_cost_usd": max(available_cost, 0.0),
                "max_latency_ms": min(max_latency_ms, remaining_ms),
            }

        async def call_agent(
            agent_name: str,
            available_cost: float,
            context: list[AgentOutput],
        ) -> AgentOutput:
            if available_cost <= 1e-12:
                raise limit("cost", agent_name)
            try:
                return await self._run_agent(
                    agent_name,
                    goal,
                    enriched_payload,
                    memory_handle,
                    agent_budget(available_cost),
                    context=context,
                )
            except CostBudgetExceeded as exc:
                raise limit("cost", agent_name) from exc

        async def gather_workers(awaitables: list[Any]) -> list[AgentOutput]:
            tasks = [asyncio.create_task(awaitable) for awaitable in awaitables]
            try:
                return await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

        # Fetch Career DNA once and merge it across an explicit trust boundary.
        # Caller profile fields are fallback-only when no graph profile exists.
        fetched_context = await within_deadline(
            self._fetch_career_dna_context(person_id),
            "career_dna",
        )
        enriched_payload = merge_career_dna_context(
            payload,
            fetched_context,
            person_id=person_id,
        )

        memory_handle = MemoryHandle(person_id=person_id, session_id=session_id)
        if strategy == "shallow":
            for agent_name in agents:
                if total_cost >= max_cost_usd:
                    raise limit("cost", agent_name)
                output = await within_deadline(
                    call_agent(
                        agent_name,
                        max_cost_usd - total_cost,
                        context=outputs,
                    ),
                    agent_name,
                )
                record(agent_name, output)
                ensure_cost(agent_name)

        else:
            # Deep: planner first → parallel workers → critic
            if "planner" in agents:
                if total_cost >= max_cost_usd:
                    raise limit("cost", "planner")
                planner_out = await within_deadline(
                    call_agent(
                        "planner",
                        max_cost_usd - total_cost,
                        context=[],
                    ),
                    "planner",
                )
                record("planner", planner_out)
                ensure_cost("planner")

            worker_agents = [a for a in agents if a not in ("planner", "critic")]
            if worker_agents:
                remaining_cost = max_cost_usd - total_cost
                if remaining_cost <= 0:
                    raise limit("cost", "workers")
                per_worker_cost = remaining_cost / len(worker_agents)
                worker_outputs = await within_deadline(
                    gather_workers([
                        call_agent(a, per_worker_cost, context=outputs)
                        for a in worker_agents
                    ]),
                    "workers",
                )
                for name, out in zip(worker_agents, worker_outputs):
                    record(name, out)
                ensure_cost("workers")

            if "critic" in agents:
                if total_cost >= max_cost_usd:
                    raise limit("cost", "critic")
                critic_out = await within_deadline(
                    call_agent(
                        "critic",
                        max_cost_usd - total_cost,
                        context=outputs,
                    ),
                    "critic",
                )
                record("critic", critic_out)
                ensure_cost("critic")

        final = outputs[-1] if outputs else None
        return {
            "result": final.result if final else {},
            "confidence": min(o.confidence for o in outputs) if outputs else 0.0,
            "reasoning_trace": [step for o in outputs for step in o.reasoning_trace],
            "citations": [c for o in outputs for c in o.citations],
            "agents_invoked": agents_invoked,
            "cost_usd": total_cost,
            "tokens": total_tokens,
            "warnings": [w for o in outputs for w in o.warnings],
        }

    async def _run_agent(
        self,
        agent_name: str,
        goal: str,
        payload: dict[str, Any],
        memory_handle: MemoryHandle,
        budget: dict,
        context: list[AgentOutput],
    ) -> AgentOutput:
        agent_class = AGENT_REGISTRY.get(agent_name)
        if agent_class is None:
            from ..agents.base import StubAgent
            agent = StubAgent(name=agent_name)
        else:
            agent = agent_class()

        tier = MODEL_TIER_BY_AGENT.get(agent_name, "reasoning")
        try:
            caller_cost_ceiling = max(
                float(budget.get("max_cost_usd", COST_CEILING_BY_TIER[tier])),
                0.0,
            )
        except (TypeError, ValueError):
            caller_cost_ceiling = 0.0
        agent_budget = AgentBudget(
            max_cost_usd=caller_cost_ceiling,
            max_latency_ms=budget.get("max_latency_ms", 5000),
            model_tier=tier,
        )
        agent_input = AgentInput(
            goal=goal,
            parameters=payload,
            memory_handle=memory_handle,
            tools=[],
            budget=agent_budget,
        )
        if isinstance(agent, BaseAgent):
            agent.set_cost_budget(caller_cost_ceiling)
        try:
            return await agent.execute(agent_input, {"prior_outputs": context})
        except CostBudgetExceeded:
            raise
        except Exception as exc:
            from ..models.agent import Step

            message = f"Agent '{agent_name}' failed: {exc}"
            failed_cost = 0.0
            failed_tokens = TokenUsage()
            if isinstance(agent, BaseAgent):
                failed_cost = agent._cost_budget.spent_usd
                tracked = getattr(agent, "_tracked_tokens", None)
                if tracked is not None:
                    failed_tokens = TokenUsage(
                        input=tracked.input,
                        output=tracked.output,
                    )
            return AgentOutput(
                result={
                    "error": "agent_failed",
                    "agent": agent_name,
                    "message": str(exc),
                },
                confidence=0.0,
                reasoning_trace=[Step(
                    description=message,
                    output=None,
                    confidence=0.0,
                )],
                citations=[],
                cost_usd=failed_cost,
                tokens=failed_tokens,
                warnings=[message],
            )

    async def _fetch_career_dna_context(self, person_id: str) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                resp = await client.get(
                    f"{_DNA_URL}/career-dna/profile/{person_id}",
                    headers=internal_headers(),
                )
                if resp.status_code == 404:
                    resp = await client.get(
                        f"{_DNA_URL}/career-dna/{person_id}",
                        headers=internal_headers(),
                    )
                if resp.status_code != 200:
                    return {"career_dna_summary": NO_CAREER_DNA_SUMMARY}
                return _profile_to_context(person_id, resp.json())

        except Exception:
            return {"career_dna_summary": NO_CAREER_DNA_SUMMARY}

    async def _fetch_career_dna_summary(self, person_id: str) -> str:
        context = await self._fetch_career_dna_context(person_id)
        return str(context.get("career_dna_summary") or NO_CAREER_DNA_SUMMARY)
