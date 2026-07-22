from __future__ import annotations

from ai_gateway import gateway

from ..agents.base import CostBudget, CostBudgetExceeded

# Maps request_type to (agent_list, strategy, sla_tier)
REQUEST_REGISTRY: dict[str, dict] = {
    # Existing
    "career_map":           {"agents": ["planner", "career_forecasting"],       "strategy": "deep",    "sla": "considered"},
    "skill_gap":            {"agents": ["research"],                            "strategy": "shallow", "sla": "interactive"},
    "job_match":            {"agents": ["job_match_11d"],                      "strategy": "shallow", "sla": "real_time"},
    "offer_evaluation":     {"agents": ["planner", "prediction"],               "strategy": "deep",    "sla": "considered"},
    "mentor_session":       {"agents": ["mentor"],                              "strategy": "deep",    "sla": "deep"},
    "resume_tailor":        {"agents": ["research", "execution"],               "strategy": "shallow", "sla": "interactive"},
    "behavioral_profile":   {"agents": ["behavioral_intelligence"],             "strategy": "shallow", "sla": "interactive"},
    "retention_predict":    {"agents": ["prediction"],                          "strategy": "shallow", "sla": "interactive"},
    # New — wired this session
    "cover_letter":         {"agents": ["execution"],                           "strategy": "shallow", "sla": "interactive"},
    "ats_score":            {"agents": ["execution"],                           "strategy": "shallow", "sla": "interactive"},
    "bullet_improve":       {"agents": ["bullet_improver"],                     "strategy": "shallow", "sla": "real_time"},
    "interview_prep":       {"agents": ["interview_prep_agent"],                "strategy": "deep",    "sla": "considered"},
    "salary_intelligence":  {"agents": ["salary_intelligence"],                 "strategy": "shallow", "sla": "interactive"},
    "alternate_path":       {"agents": ["alternate_path_agent"],                "strategy": "deep",    "sla": "considered"},
    "rejection_analysis":   {"agents": ["rejection_analysis_agent"],            "strategy": "deep",    "sla": "considered"},
    "achievement_verify":   {"agents": ["achievement_verifier"],                "strategy": "shallow", "sla": "interactive"},
    # Job discovery intelligence
    "job_discover":         {"agents": ["job_query_generator"],                "strategy": "shallow", "sla": "real_time"},
}


class DecisionEngine:
    """
    Classifies what the user actually needs and selects the agent strategy.
    Uses triage-tier model (~150ms). Falls back to registry lookup if LLM unavailable.
    """

    async def classify(
        self,
        request_type: str,
        payload: dict,
        brain: str,
        max_cost_usd: float | None = None,
    ) -> dict:
        if request_type in REQUEST_REGISTRY:
            entry = REQUEST_REGISTRY[request_type]
            return {
                "agents": entry["agents"],
                "strategy": entry["strategy"],
                "sla_tier": entry["sla"],
                "brain": brain,
                "tokens_used": {"input": 0, "output": 0},
                "cost_usd": 0.0,
            }

        # Unknown request_type — ask triage model to classify
        triage_tokens = {"input": 0, "output": 0}
        triage_cost = 0.0
        prompt = (
            f"Classify this Brain request into one of these types: "
            f"{list(REQUEST_REGISTRY.keys())}.\n"
            f"Request type: {request_type}\n"
            f"Payload keys: {list(payload.keys())}\n"
            f"Respond with just the closest matching type string."
        )
        cost_budget = (
            CostBudget(max_cost_usd, config=getattr(gateway, "config", None))
            if max_cost_usd is not None
            else None
        )
        reservation = None
        max_tokens = 200
        try:
            if cost_budget is not None:
                reservation = await cost_budget.reserve(
                    task="triage",
                    user=prompt,
                    max_tokens=max_tokens,
                    minimum_tokens=1,
                )
                max_tokens = reservation.max_tokens
            response = await gateway.generate(
                task="triage",
                max_tokens=max_tokens,
                user=prompt,
            )
            triage_tokens = {
                "input": response.input_tokens,
                "output": response.output_tokens,
            }
            triage_cost = float(response.metadata.get("estimated_cost_usd", 0.0))
            if cost_budget is not None and reservation is not None:
                await cost_budget.settle(reservation, triage_cost)
            classified = response.text.strip().lower()
            if classified in REQUEST_REGISTRY:
                entry = REQUEST_REGISTRY[classified]
                return {
                    "agents": entry["agents"],
                    "strategy": entry["strategy"],
                    "sla_tier": entry["sla"],
                    "brain": brain,
                    "reclassified_from": request_type,
                    "tokens_used": triage_tokens,
                    "cost_usd": triage_cost,
                }
        except CostBudgetExceeded:
            raise
        except Exception:
            if cost_budget is not None and reservation is not None:
                await cost_budget.consume(reservation)
                triage_cost = cost_budget.spent_usd

        # Hard fallback
        return {
            "agents": ["planner"],
            "strategy": "shallow",
            "sla_tier": "interactive",
            "brain": brain,
            "tokens_used": triage_tokens,
            "cost_usd": triage_cost,
        }
