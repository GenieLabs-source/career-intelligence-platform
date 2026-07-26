from __future__ import annotations

import json
import os
from typing import Any

import httpx
from ai_gateway import AIResponse, ProviderResponseError, gateway

from .base import BaseAgent
from ..career_dna_client import internal_headers
from ..models.agent import AgentInput, AgentOutput, Step, Citation, TokenUsage

_DNA_URL = os.environ.get("CAREER_DNA_SERVICE_URL", "http://career_dna_service:8001")

SYSTEM = """You are the Research Agent for Job Genie's Brain — a career intelligence system.

The application has already gathered the relevant Career DNA, trajectory, and skill-gap evidence.
Use only the supplied evidence, distinguish missing data from negative evidence, and do not invent facts.
Be specific and evidence-based. Produce a structured JSON summary:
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
        total_tokens = TokenUsage()
        citations: list[Citation] = []
        tool_results_summary: list[dict] = []
        evidence: list[dict[str, Any]] = []
        steps: list[Step] = []
        total_cost = 0.0

        async def gather(tool_name: str, tool_input: dict[str, Any]) -> Any:
            result = await self._call_tool(tool_name, tool_input, person_id)
            tool_results_summary.append({"tool": tool_name, "input": tool_input})
            evidence.append({"tool": tool_name, "input": tool_input, "result": result})
            citations.append(Citation(
                source="graph_node",
                reference=f"{tool_name}({json.dumps(tool_input)[:80]})",
                excerpt=str(result)[:300],
            ))
            steps.append(Step(
                description=f"Called {tool_name} with {tool_input}",
                output=result,
                confidence=0.9,
            ))
            return result

        career_dna = await gather("get_career_dna", {"person_id": person_id})
        target_role = str(
            input.parameters.get("target_role")
            or input.parameters.get("job_title")
            or ""
        ).strip()
        current_role, current_seniority = self._current_role_context(
            input.parameters,
            career_dna,
        )

        if target_role and current_role:
            await gather("query_trajectory", {
                "current_role": current_role,
                "current_seniority": current_seniority,
                "target_role": target_role,
                "max_years": input.parameters.get("max_years", 5),
            })
        if target_role:
            await gather("query_skill_gap", {
                "candidate_id": person_id,
                "target_role": target_role,
            })

        prompt = self._build_prompt(input, person_id)
        evidence_json = json.dumps(evidence, default=str)[:12000]
        llm_user = f"{prompt}\n\nGraph evidence:\n{evidence_json}"
        if not hasattr(self, "_cost_budget"):
            self.set_cost_budget(input.budget.max_cost_usd)
        budget = self._cost_budget
        reservation = await budget.reserve(
            task=self.tier,
            model=self.model(),
            system=SYSTEM,
            user=llm_user,
            max_tokens=2048,
            minimum_tokens=64,
        )
        spent_before = budget.spent_usd
        response: AIResponse | None = None
        try:
            parsed, response = await gateway.generate_json(
                task=self.tier,
                system=SYSTEM,
                user=llm_user,
                max_tokens=reservation.max_tokens,
            )
            if not isinstance(parsed, dict):
                raise ValueError("Research synthesis must return a JSON object")
        except ProviderResponseError as exc:
            response = exc.response
            parsed = self._fallback_summary(evidence)
        except Exception:
            parsed = self._fallback_summary(evidence)
        finally:
            if response is None:
                await budget.consume(reservation)
            else:
                await budget.settle(
                    reservation,
                    float(response.metadata.get(
                        "estimated_cost_usd",
                        self._cost(TokenUsage(
                            input=response.input_tokens,
                            output=response.output_tokens,
                        )),
                    )),
                )

        if response is not None:
            total_tokens.input += response.input_tokens
            total_tokens.output += response.output_tokens
            tracked_tokens = getattr(self, "_tracked_tokens", None)
            if tracked_tokens is not None:
                tracked_tokens.input += response.input_tokens
                tracked_tokens.output += response.output_tokens
        total_cost += budget.spent_usd - spent_before

        try:
            confidence = max(0.0, min(1.0, float(parsed.get("confidence", 0.6))))
        except (TypeError, ValueError):
            confidence = 0.6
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
            cost_usd=total_cost,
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
            "\nSynthesize the supplied graph evidence into the requested JSON. "
            "Call out sparse or unavailable evidence explicitly."
        )
        return "\n".join(lines)

    @staticmethod
    def _current_role_context(
        params: dict[str, Any],
        career_dna: Any,
    ) -> tuple[str, str]:
        current_role = str(params.get("current_role") or "").strip()
        current_seniority = str(params.get("current_seniority") or "").strip()

        roles = career_dna.get("roles", []) if isinstance(career_dna, dict) else []
        if isinstance(roles, list):
            valid_roles = [role for role in roles if isinstance(role, dict)]
            profile_role = next(
                (role for role in valid_roles if role.get("is_current")),
                valid_roles[0] if valid_roles else {},
            )
            current_role = current_role or str(profile_role.get("title") or "").strip()
            current_seniority = (
                current_seniority
                or str(profile_role.get("seniority") or "").strip()
            )

        return current_role, current_seniority or "mid"

    @staticmethod
    def _fallback_summary(evidence: list[dict[str, Any]]) -> dict[str, Any]:
        successful = [
            item["tool"]
            for item in evidence
            if not (
                isinstance(item.get("result"), dict)
                and item["result"].get("error")
            )
        ]
        return {
            "findings": (
                f"Gathered {len(successful)} of {len(evidence)} requested Career DNA "
                "evidence sources, but the final research synthesis was unavailable. "
                "The underlying evidence remains available in the citations and reasoning trace."
            ),
            "key_insights": [],
            "data_points": [
                {"label": "Evidence sources queried", "value": str(len(evidence))},
                {"label": "Evidence sources available", "value": str(len(successful))},
            ],
            "confidence": 0.6,
            "data_quality": "low",
            "caveats": ["Provider JSON synthesis failed; deterministic fallback used"],
        }

    async def _call_tool(self, name: str, tool_input: dict, person_id: str) -> Any:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                if name == "get_career_dna":
                    pid = tool_input.get("person_id", person_id)
                    resp = await client.get(
                        f"{_DNA_URL}/career-dna/{pid}",
                        headers=internal_headers(),
                    )
                    return resp.json() if resp.status_code == 200 else {"error": f"HTTP {resp.status_code}"}

                elif name == "query_trajectory":
                    resp = await client.post(
                        f"{_DNA_URL}/career-dna/trajectory",
                        headers=internal_headers(),
                        json={
                            "current_role": tool_input.get("current_role", ""),
                            "current_seniority": tool_input.get("current_seniority", "mid"),
                            "target_role": tool_input.get("target_role", ""),
                            "max_years": tool_input.get("max_years", 5),
                        },
                    )
                    return resp.json() if resp.status_code == 200 else {"error": f"HTTP {resp.status_code}"}

                elif name == "query_skill_gap":
                    cid = tool_input.get("candidate_id", person_id)
                    target = tool_input.get("target_role", "")
                    resp = await client.get(
                        f"{_DNA_URL}/career-dna/skill-gap",
                        headers=internal_headers(),
                        params={"candidate_id": cid, "target_role": target},
                    )
                    return resp.json() if resp.status_code == 200 else {"error": f"HTTP {resp.status_code}"}

        except Exception as e:
            return {"error": str(e)}
