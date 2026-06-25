from __future__ import annotations

import json
import os
from typing import Any

import httpx
from anthropic import AsyncAnthropic

from .base import BaseAgent
from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage

_client = AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
_DNA_URL = os.environ.get("CAREER_DNA_SERVICE_URL", "http://career_dna_service:8001")

TOOLS = [
    {
        "name": "get_career_dna",
        "description": "Get the full Career DNA profile for a person — roles, skills, employers, seniority progression.",
        "input_schema": {
            "type": "object",
            "properties": {
                "person_id": {"type": "string", "description": "The person's unique ID"}
            },
            "required": ["person_id"],
        },
    },
    {
        "name": "query_trajectory",
        "description": "Find real people who made the same career transition. Returns comparable cases with days-to-transition and skills used.",
        "input_schema": {
            "type": "object",
            "properties": {
                "current_role": {"type": "string"},
                "current_seniority": {"type": "string", "enum": ["junior", "mid", "senior", "principal", "exec"]},
                "target_role": {"type": "string"},
                "max_years": {"type": "integer", "default": 5},
            },
            "required": ["current_role", "target_role"],
        },
    },
    {
        "name": "query_skill_gap",
        "description": "Find which skills the person is missing compared to people already in the target role.",
        "input_schema": {
            "type": "object",
            "properties": {
                "candidate_id": {"type": "string"},
                "target_role": {"type": "string"},
            },
            "required": ["candidate_id", "target_role"],
        },
    },
]

SYSTEM = """You are the Research Agent for Job Genie's Brain — a career intelligence system.

Your job is to research career questions using real Career DNA graph data. You have three tools:
- get_career_dna: retrieve a person's full career profile
- query_trajectory: find real people who made similar career transitions
- query_skill_gap: identify skills the person needs to acquire

Research rigorously before drawing conclusions. Use all relevant tools. Be specific and evidence-based.
After researching, produce a structured JSON summary:
{
  "findings": "2-3 paragraph evidence-based research summary",
  "key_insights": ["insight 1", "insight 2", "insight 3"],
  "data_points": [{"label": "...", "value": "..."}],
  "confidence": 0.0-1.0,
  "data_quality": "high|medium|low",
  "caveats": ["caveat if data is sparse"]
}

If the graph has insufficient data, say so explicitly and set data_quality to "low"."""


class ResearchAgent(BaseAgent):
    name = "research"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        person_id = input.memory_handle.person_id
        messages = [{"role": "user", "content": self._build_prompt(input, person_id)}]

        total_tokens = TokenUsage()
        citations: list[Citation] = []
        tool_results_summary: list[dict] = []
        steps: list[Step] = []

        # ── Agentic tool-use loop ────────────────────────────────────────────
        for _ in range(6):  # max 6 tool calls
            response = await _client.messages.create(
                model=self.model(),
                max_tokens=2048,
                system=SYSTEM,
                tools=TOOLS,
                messages=messages,
            )
            total_tokens.input += response.usage.input_tokens
            total_tokens.output += response.usage.output_tokens

            if response.stop_reason == "end_turn":
                break

            if response.stop_reason == "tool_use":
                tool_calls = [b for b in response.content if b.type == "tool_use"]
                tool_results = []

                for tc in tool_calls:
                    result = await self._call_tool(tc.name, tc.input, person_id)
                    tool_results_summary.append({"tool": tc.name, "input": tc.input})
                    citations.append(Citation(
                        source="graph_node",
                        reference=f"{tc.name}({json.dumps(tc.input)[:80]})",
                        excerpt=str(result)[:300],
                    ))
                    steps.append(Step(
                        description=f"Called {tc.name} with {tc.input}",
                        output=result,
                        confidence=0.9,
                    ))
                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": tc.id,
                        "content": json.dumps(result, default=str)[:4000],
                    })

                messages.append({"role": "assistant", "content": response.content})
                messages.append({"role": "user", "content": tool_results})
            else:
                break

        # ── Parse final response ─────────────────────────────────────────────
        final_text = next((b.text for b in response.content if hasattr(b, "text")), "")
        try:
            parsed = json.loads(final_text)
        except (json.JSONDecodeError, AttributeError):
            parsed = {
                "findings": final_text,
                "key_insights": [],
                "data_points": [],
                "confidence": 0.6,
                "data_quality": "low",
                "caveats": ["JSON parse failed — raw response used"],
            }

        confidence = float(parsed.get("confidence", 0.6))
        steps.append(Step(
            description=f"Research complete — {len(tool_results_summary)} tool calls, {len(citations)} citations",
            output=parsed.get("key_insights", []),
            confidence=confidence,
        ))

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=steps,
            citations=citations,
            cost_usd=total_tokens.total * 0.000003,
            tokens=total_tokens,
        )

    def _build_prompt(self, input: AgentInput, person_id: str) -> str:
        params = input.parameters
        lines = [
            f"Goal: {input.goal}",
            f"Person ID: {person_id}",
        ]
        if params.get("target_role"):
            lines.append(f"Target role: {params['target_role']}")
        if params.get("job_description"):
            lines.append(f"Job description: {params['job_description'][:500]}")
        if params.get("career_dna_summary"):
            lines.append(f"Career DNA summary: {params['career_dna_summary']}")
        lines.append(
            "\nResearch this thoroughly using the available tools. "
            "Start with get_career_dna to understand the person, then use other tools as needed."
        )
        return "\n".join(lines)

    async def _call_tool(self, name: str, tool_input: dict, person_id: str) -> Any:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                if name == "get_career_dna":
                    pid = tool_input.get("person_id", person_id)
                    resp = await client.get(f"{_DNA_URL}/career-dna/{pid}")
                    return resp.json() if resp.status_code == 200 else {"error": f"HTTP {resp.status_code}"}

                elif name == "query_trajectory":
                    resp = await client.post(f"{_DNA_URL}/career-dna/trajectory", json={
                        "current_role": tool_input.get("current_role", ""),
                        "current_seniority": tool_input.get("current_seniority", "mid"),
                        "target_role": tool_input.get("target_role", ""),
                        "max_years": tool_input.get("max_years", 5),
                    })
                    return resp.json() if resp.status_code == 200 else {"error": f"HTTP {resp.status_code}"}

                elif name == "query_skill_gap":
                    cid = tool_input.get("candidate_id", person_id)
                    target = tool_input.get("target_role", "")
                    resp = await client.get(
                        f"{_DNA_URL}/career-dna/skill-gap",
                        params={"candidate_id": cid, "target_role": target},
                    )
                    return resp.json() if resp.status_code == 200 else {"error": f"HTTP {resp.status_code}"}

        except Exception as e:
            return {"error": str(e)}
