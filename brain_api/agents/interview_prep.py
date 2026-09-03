from __future__ import annotations

"""
Interview Prep Agent — predictive question set, company intel, strategy, mock session.
Powers: Applied Jobs 'Prepare Interview' action, Interview War Room workspace.
Called via request_type = 'interview_prep'
"""

import json
import re
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .base import BaseAgent
from ..models.agent import AgentInput, AgentOutput, Step, TokenUsage
from .utils import parse_json_object

SYSTEM = """You are a senior interview coach. Produce a concise but precise interview prep package.

STRICT LIMITS — stay within these or the response will be truncated:
- technical: exactly 3 questions
- system_design: exactly 2 questions
- behavioral: exactly 3 questions
- role_specific: exactly 2 questions
- candidate_hot_spots: exactly 2 entries
- questions_to_ask: exactly 3 items
- prep_plan: 2 items per day max, 1 sentence each
- Keep all string values under 150 chars. Be specific, not exhaustive.

JSON schema (return this exactly):
{
  "company": "string",
  "role": "string",
  "interview_style": {
    "format": "string",
    "culture_emphasis": "string",
    "known_for": ["string", "string"],
    "red_flags_they_look_for": ["string", "string"]
  },
  "predicted_questions": {
    "technical": [{"question": "string", "why_asked": "string", "strong_answer_hints": "string"}],
    "system_design": [{"question": "string", "scope": "string", "key_components": ["string"]}],
    "behavioral": [{"question": "string", "competency": "string", "star_framework": "string"}],
    "role_specific": [{"question": "string", "context": "string"}]
  },
  "candidate_hot_spots": [
    {"area": "string", "likely_probe": "string", "prep_move": "string"}
  ],
  "questions_to_ask": ["string"],
  "prep_plan": {
    "day_minus_2": ["string", "string"],
    "day_minus_1": ["string", "string"],
    "day_of": ["string", "string"]
  },
  "confidence": 0.0
}"""

FEEDBACK_SYSTEM = """You are a senior interview answer evaluator. Evaluate one candidate answer
against the exact interview question and the candidate's Career DNA evidence.

Use the evidence in the answer. Do not reward claims the candidate did not make. Be specific,
constructive, and concise. Suggest a stronger structure without inventing experience.

Return JSON exactly in this shape:
{
  "feedback": "specific assessment of this answer",
  "strengths": ["evidence-backed strength"],
  "improvements": ["specific improvement"],
  "suggested_answer_structure": "a concise STAR or technical structure using only supplied facts",
  "score": 0,
  "confidence": 0.0
}"""


_ShortText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=150, strict=True),
]
_QuestionText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=8, max_length=150, strict=True),
]
_FeedbackText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=20, max_length=1200, strict=True),
]
_FeedbackItem = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=5, max_length=300, strict=True),
]
_Confidence = Annotated[
    float,
    Field(strict=True, ge=0.0, le=1.0, allow_inf_nan=False),
]
_Score = Annotated[int, Field(strict=True, ge=0, le=100)]


class _StrictResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _InterviewStyle(_StrictResponseModel):
    format: _ShortText
    culture_emphasis: _ShortText
    known_for: Annotated[list[_ShortText], Field(min_length=2, max_length=2)]
    red_flags_they_look_for: Annotated[
        list[_ShortText],
        Field(min_length=2, max_length=2),
    ]


class _TechnicalQuestion(_StrictResponseModel):
    question: _QuestionText
    why_asked: _ShortText
    strong_answer_hints: _ShortText


class _SystemDesignQuestion(_StrictResponseModel):
    question: _QuestionText
    scope: _ShortText
    key_components: Annotated[list[_ShortText], Field(min_length=1, max_length=8)]


class _BehavioralQuestion(_StrictResponseModel):
    question: _QuestionText
    competency: _ShortText
    star_framework: _ShortText


class _RoleSpecificQuestion(_StrictResponseModel):
    question: _QuestionText
    context: _ShortText


class _PredictedQuestions(_StrictResponseModel):
    technical: Annotated[list[_TechnicalQuestion], Field(min_length=3, max_length=3)]
    system_design: Annotated[
        list[_SystemDesignQuestion],
        Field(min_length=2, max_length=2),
    ]
    behavioral: Annotated[
        list[_BehavioralQuestion],
        Field(min_length=3, max_length=3),
    ]
    role_specific: Annotated[
        list[_RoleSpecificQuestion],
        Field(min_length=2, max_length=2),
    ]


class _CandidateHotSpot(_StrictResponseModel):
    area: _ShortText
    likely_probe: _ShortText
    prep_move: _ShortText


class _PrepPlan(_StrictResponseModel):
    day_minus_2: Annotated[list[_ShortText], Field(min_length=1, max_length=2)]
    day_minus_1: Annotated[list[_ShortText], Field(min_length=1, max_length=2)]
    day_of: Annotated[list[_ShortText], Field(min_length=1, max_length=2)]


class _InterviewPackage(_StrictResponseModel):
    company: _ShortText
    role: _ShortText
    interview_style: _InterviewStyle
    predicted_questions: _PredictedQuestions
    candidate_hot_spots: Annotated[
        list[_CandidateHotSpot],
        Field(min_length=2, max_length=2),
    ]
    questions_to_ask: Annotated[list[_QuestionText], Field(min_length=3, max_length=3)]
    prep_plan: _PrepPlan
    confidence: _Confidence

    @model_validator(mode="after")
    def reject_duplicate_content(self):
        questions = [
            item.question
            for group in (
                self.predicted_questions.technical,
                self.predicted_questions.system_design,
                self.predicted_questions.behavioral,
                self.predicted_questions.role_specific,
            )
            for item in group
        ]
        _require_unique(questions, "predicted interview questions")
        _require_unique(self.questions_to_ask, "candidate questions")
        _require_unique(
            [item.area for item in self.candidate_hot_spots],
            "candidate hot spots",
        )
        return self


class _AnswerFeedback(_StrictResponseModel):
    feedback: _FeedbackText
    strengths: Annotated[list[_FeedbackItem], Field(min_length=1, max_length=5)]
    improvements: Annotated[list[_FeedbackItem], Field(min_length=1, max_length=5)]
    suggested_answer_structure: _FeedbackText
    score: _Score
    confidence: _Confidence

    @model_validator(mode="after")
    def reject_contradictory_feedback(self):
        _require_unique(self.strengths, "feedback strengths")
        _require_unique(self.improvements, "feedback improvements")
        strengths = {_normalize_text(item) for item in self.strengths}
        improvements = {_normalize_text(item) for item in self.improvements}
        if strengths & improvements:
            raise ValueError(
                "Interview feedback cannot describe the same evidence as both a strength "
                "and an improvement"
            )
        return self


_PLACEHOLDER_TEXT = {
    "...",
    "good",
    "n/a",
    "na",
    "none",
    "not available",
    "ok",
    "okay",
    "string",
    "tbd",
    "todo",
    "unknown",
}
_CAREER_DNA_CONTEXT_MAX_CHARS = 12_000
_CAREER_DNA_PRIORITY_TERMS = (
    "additional",
    "evidence",
    "misc",
    "other",
    "raw",
    "source",
    "unmapped",
)


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip().casefold()


def _require_unique(values: list[str], label: str) -> None:
    normalized = [_normalize_text(value) for value in values]
    if len(normalized) != len(set(normalized)):
        raise ValueError(f"Interview response contains duplicate {label}")


def _iter_text(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_text(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_text(item)


def _reject_placeholders(value: dict[str, Any]) -> None:
    for text in _iter_text(value):
        if _normalize_text(text) in _PLACEHOLDER_TEXT:
            raise ValueError("Interview response contains generic placeholder content")


def _validate_interview_package(
    value: Any,
    params: dict[str, Any],
) -> dict[str, Any]:
    package = _InterviewPackage.model_validate(value)
    result = package.model_dump()
    _reject_placeholders(result)

    expected_company = str(params.get("company") or "target company")
    expected_role = str(params.get("job_title") or "role")
    if _normalize_text(package.company) != _normalize_text(expected_company):
        raise ValueError("Interview response company contradicts the requested company")
    if _normalize_text(package.role) != _normalize_text(expected_role):
        raise ValueError("Interview response role contradicts the requested role")
    return result


def _validate_answer_feedback(value: Any) -> dict[str, Any]:
    feedback = _AnswerFeedback.model_validate(value)
    result = feedback.model_dump()
    _reject_placeholders(result)
    return result


class InterviewPrepAgent(BaseAgent):
    name = "interview_prep"
    version = "1.0"
    tier = "reasoning"

    async def execute(self, input: AgentInput, context: dict[str, Any]) -> AgentOutput:
        params = input.parameters

        if params.get("mode") == "mock_feedback":
            return await self._evaluate_answer(input, params)

        # Pull research findings if research agent ran first
        research = ""
        for prior in context.get("prior_outputs", []):
            if hasattr(prior, "result") and "findings" in prior.result:
                research = prior.result.get("findings", "")
                break

        user_prompt = _build_prompt(params, research)
        text, tokens = await self._llm(SYSTEM, user_prompt, max_tokens=4096)

        try:
            parsed = _validate_interview_package(parse_json_object(text), params)
        except ValueError as exc:
            parsed = {
                "error": "invalid_ai_response",
                "message": "The AI interview response did not match the required contract.",
                "raw": text[:500],
                "parse_error": str(exc),
                "confidence": 0.0,
            }

        confidence = float(parsed.get("confidence", 0.0))

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Interview prep for {params.get('company','company')} — {params.get('job_title','role')}",
                output={
                    "questions_generated": sum(
                        len(parsed.get("predicted_questions", {}).get(k, []))
                        for k in ["technical", "system_design", "behavioral", "role_specific"]
                    ) if isinstance(parsed.get("predicted_questions"), dict) else 0,
                    "hot_spots": len(parsed.get("candidate_hot_spots", [])),
                },
                confidence=confidence,
            )],
            citations=[],
            cost_usd=self._cost(tokens),
            tokens=tokens,
        )

    async def _evaluate_answer(
        self,
        input: AgentInput,
        params: dict[str, Any],
    ) -> AgentOutput:
        question = str(params.get("question") or "").strip()
        answer = str(params.get("answer") or "").strip()
        if not question or not answer:
            return AgentOutput(
                result={
                    "error": "missing_interview_evidence",
                    "message": "Both the interview question and candidate answer are required.",
                },
                confidence=0.0,
                reasoning_trace=[Step(
                    description="Interview answer feedback skipped because evidence was incomplete",
                    output=None,
                    confidence=0.0,
                )],
                citations=[],
                cost_usd=0.0,
                tokens=TokenUsage(),
            )

        user_prompt = _build_feedback_prompt(params, input.goal)
        text, tokens = await self._llm(
            FEEDBACK_SYSTEM,
            user_prompt,
            max_tokens=1200,
        )
        try:
            parsed = _validate_answer_feedback(parse_json_object(text))
        except ValueError as exc:
            parsed = {
                "error": "invalid_ai_response",
                "message": "The interview feedback response was not valid.",
                "raw": text[:500],
                "parse_error": str(exc),
                "confidence": 0.0,
            }

        confidence = float(parsed.get("confidence", 0.0))

        return AgentOutput(
            result=parsed,
            confidence=confidence,
            reasoning_trace=[Step(
                description=f"Evaluated answer to interview question for {params.get('job_title', 'role')}",
                output={
                    "question": question[:120],
                    "answer_length": len(answer),
                    "score": parsed.get("score"),
                },
                confidence=confidence,
            )],
            citations=[],
            cost_usd=self._cost(tokens),
            tokens=tokens,
        )


def _coerce_profile(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except (json.JSONDecodeError, TypeError):
        return value


def _flatten_context(value: Any, path: tuple[Any, ...] = ()):
    if isinstance(value, dict):
        if not value:
            yield path, {}
            return
        for key, item in value.items():
            yield from _flatten_context(item, (*path, str(key)))
        return
    if isinstance(value, list):
        if not value:
            yield path, []
            return
        for index, item in enumerate(value):
            yield from _flatten_context(item, (*path, index))
        return
    yield path, value


def _context_priority(path: tuple[Any, ...]) -> int:
    normalized = ".".join(str(item).casefold() for item in path)
    if any(term in normalized for term in _CAREER_DNA_PRIORITY_TERMS):
        return 0
    if path and path[0] != "profile":
        return 1
    return 2


def _json_dump(value: Any) -> str:
    return json.dumps(
        value,
        default=str,
        ensure_ascii=True,
        separators=(",", ":"),
    )


def _career_dna_context_json(params: dict[str, Any]) -> str:
    context: dict[str, Any] = {
        "summary": params.get("career_dna_summary") or "not available",
        "goals": params.get("goals", []),
        "motivators": params.get("motivators", []),
        "work_style": params.get("work_style", []),
        "constraints": params.get("constraints", []),
        "hidden_strengths": params.get("hidden_strengths", []),
    }
    profile = _coerce_profile(params.get("career_dna_profile"))
    if profile is not None:
        context["profile"] = profile

    complete = _json_dump(context)
    if len(complete) <= _CAREER_DNA_CONTEXT_MAX_CHARS:
        return complete

    # A fixed-size prompt cannot contain an arbitrarily large source losslessly.
    # Keep selected leaf values intact, prioritize extension/evidence fields, and
    # disclose omissions instead of returning a silently truncated JSON prefix.
    leaves = list(_flatten_context(context))
    prioritized = sorted(
        enumerate(leaves),
        key=lambda item: (_context_priority(item[1][0]), item[0]),
    )
    projection: dict[str, Any] = {
        "format": "career_dna_path_value_v1",
        "is_complete": False,
        "entries": [],
        "omitted_entry_count": len(leaves),
    }
    for _, (path, value) in prioritized:
        entry = {"path": list(path), "value": value}
        candidate = dict(projection)
        candidate["entries"] = [*projection["entries"], entry]
        candidate["omitted_entry_count"] = len(leaves) - len(candidate["entries"])
        if len(_json_dump(candidate)) <= _CAREER_DNA_CONTEXT_MAX_CHARS:
            projection = candidate

    return _json_dump(projection)


def _build_prompt(params: dict, research: str) -> str:
    lines = [
        f"Company: {params.get('company', 'target company')}",
        f"Role: {params.get('job_title', 'role')}",
        f"Seniority: {params.get('seniority', 'senior')}",
        f"Interview type: {params.get('interview_type', 'balanced')}",
    ]
    if params.get("interview_date"):
        lines.append(f"Interview date: {params['interview_date']}")
    lines.append(
        "\nCareer DNA context (complete JSON or bounded whole-value path/value projection):\n"
        + _career_dna_context_json(params)
    )
    if params.get("job_description"):
        lines.append(f"\nJob description:\n{params['job_description'][:800]}")
    if research:
        lines.append(f"\nResearch findings:\n{research[:600]}")
    lines.append("\nProduce the full interview prep package JSON now.")
    return "\n".join(lines)


def _build_feedback_prompt(params: dict[str, Any], goal: str) -> str:
    return "\n".join([
        f"Role: {params.get('job_title', 'target role')}",
        f"Company: {params.get('company', 'target company')}",
        f"Interview type: {params.get('interview_type', 'balanced')}",
        f"Interview question: {params.get('question', '')}",
        f"Candidate answer: {params.get('answer', '')}",
        "Career DNA context (complete JSON or bounded whole-value path/value projection):",
        _career_dna_context_json(params),
        f"Requested coaching goal: {goal}",
        "Evaluate this answer now. Return only the required JSON.",
    ])
