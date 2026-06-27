from __future__ import annotations

import os
from anthropic import AsyncAnthropic

_client = AsyncAnthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))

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
    ) -> dict:
        if request_type in REQUEST_REGISTRY:
            entry = REQUEST_REGISTRY[request_type]
            return {
                "agents": entry["agents"],
                "strategy": entry["strategy"],
                "sla_tier": entry["sla"],
                "brain": brain,
            }

        # Unknown request_type — ask triage model to classify
        try:
            msg = await _client.messages.create(
                model="claude-haiku-4-5-20251001",
                max_tokens=200,
                messages=[{
                    "role": "user",
                    "content": (
                        f"Classify this Brain request into one of these types: "
                        f"{list(REQUEST_REGISTRY.keys())}.\n"
                        f"Request type: {request_type}\n"
                        f"Payload keys: {list(payload.keys())}\n"
                        f"Respond with just the closest matching type string."
                    ),
                }],
            )
            classified = msg.content[0].text.strip().lower()
            if classified in REQUEST_REGISTRY:
                entry = REQUEST_REGISTRY[classified]
                return {
                    "agents": entry["agents"],
                    "strategy": entry["strategy"],
                    "sla_tier": entry["sla"],
                    "brain": brain,
                    "reclassified_from": request_type,
                }
        except Exception:
            pass

        # Hard fallback
        return {
            "agents": ["planner"],
            "strategy": "shallow",
            "sla_tier": "interactive",
            "brain": brain,
        }
