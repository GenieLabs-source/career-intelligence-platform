from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from typing import Mapping


_BUILT_IN_MODEL_PRICING: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5-20251001": (1.0, 5.0),
    "claude-sonnet-4-6": (3.0, 15.0),
    "claude-opus-4-8": (5.0, 25.0),
    "anthropic/claude-haiku-4.5": (1.0, 5.0),
    "anthropic/claude-sonnet-4.6": (3.0, 15.0),
    "anthropic/claude-opus-4.8": (5.0, 25.0),
}
_DEFAULT_EMBEDDING_INPUT_COST_PER_MILLION = 0.13


def _read_env(environ: Mapping[str, str], name: str, default: str) -> str:
    value = environ.get(name, "").strip()
    return value or default


def _read_optional_env(environ: Mapping[str, str], name: str) -> str:
    return environ.get(name, "").strip()


def _read_bool(
    environ: Mapping[str, str],
    name: str,
    default: bool,
) -> bool:
    raw = environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return default


def _read_optional_bool(
    environ: Mapping[str, str],
    name: str,
) -> bool | None:
    raw = environ.get(name, "").strip().lower()
    if not raw:
        return None
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return None


def _read_csv(environ: Mapping[str, str], name: str) -> tuple[str, ...]:
    return tuple(
        item.strip().lower()
        for item in environ.get(name, "").split(",")
        if item.strip()
    )


def _read_optional_choice(
    environ: Mapping[str, str],
    name: str,
    choices: set[str],
) -> str:
    value = environ.get(name, "").strip().lower()
    return value if value in choices else ""


def _read_float(
    environ: Mapping[str, str],
    name: str,
    default: float,
    minimum: float,
) -> float:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return max(value, minimum)


def _read_bounded_int(
    environ: Mapping[str, str],
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return min(max(value, minimum), maximum)


def _read_bounded_float(
    environ: Mapping[str, str],
    name: str,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    return min(_read_float(environ, name, default, minimum), maximum)


def _as_non_negative_rate(value: object, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite, non-negative number")
    try:
        rate = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError(
            f"{name} must be a finite, non-negative number"
        ) from exc
    if not math.isfinite(rate) or rate < 0.0:
        raise ValueError(f"{name} must be a finite, non-negative number")
    return rate


def _read_rate(
    environ: Mapping[str, str],
    name: str,
    default: float,
) -> float:
    raw = environ.get(name, "").strip()
    return default if not raw else _as_non_negative_rate(raw, name)


def _read_optional_int(
    environ: Mapping[str, str],
    name: str,
    default: int | None,
) -> int | None:
    raw = environ.get(name, "").strip()
    if not raw:
        return default
    if raw.lower() in {"none", "null", "auto"}:
        return None
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _read_model_choices(
    environ: Mapping[str, str],
    name: str,
    default: str,
    choices: set[str],
) -> tuple[str, dict[str, str]]:
    """Read a legacy scalar or a JSON default/per-model choice map."""
    raw = environ.get(name, "").strip()
    if not raw:
        return default, {}

    scalar = raw.lower()
    if scalar in choices:
        return scalar, {}

    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default, {}
    if not isinstance(payload, dict):
        return default, {}

    configured_default = payload.get("default", default)
    if isinstance(configured_default, str):
        configured_default = configured_default.strip().lower()
    if configured_default not in choices:
        configured_default = default

    overrides: dict[str, str] = {}
    for model, choice in payload.items():
        if (
            model == "default"
            or not isinstance(model, str)
            or not isinstance(choice, str)
        ):
            continue
        normalized_model = model.strip()
        normalized_choice = choice.strip().lower()
        if normalized_model and normalized_choice in choices:
            overrides[normalized_model] = normalized_choice
    return configured_default, overrides


def _read_model_pricing(environ: Mapping[str, str]) -> dict[str, tuple[float, float]]:
    raw = environ.get("AI_MODEL_PRICING_JSON", "").strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ValueError("AI_MODEL_PRICING_JSON must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("AI_MODEL_PRICING_JSON must be a JSON object")

    pricing: dict[str, tuple[float, float]] = {}
    for model, rates in payload.items():
        if not isinstance(model, str) or not model.strip():
            raise ValueError(
                "AI_MODEL_PRICING_JSON model names must be non-empty strings"
            )
        if not isinstance(rates, dict) or "input" not in rates or "output" not in rates:
            raise ValueError(
                f"AI_MODEL_PRICING_JSON pricing for {model!r} must contain input and output"
            )
        normalized_model = model.strip()
        pricing[normalized_model] = (
            _as_non_negative_rate(
                rates["input"],
                f"AI_MODEL_PRICING_JSON[{normalized_model!r}].input",
            ),
            _as_non_negative_rate(
                rates["output"],
                f"AI_MODEL_PRICING_JSON[{normalized_model!r}].output",
            ),
        )
    return pricing


def _first_configured_env(
    environ: Mapping[str, str],
    *names: str,
) -> str:
    for name in names:
        value = _read_optional_env(environ, name)
        if value:
            return value
    return ""


def _provider_key(
    environ: Mapping[str, str],
    provider: str,
    generic_name: str,
    *,
    generation_provider: str | None = None,
) -> str:
    # LLM_API_KEY is the canonical generation secret. Embeddings may share it
    # when they also use OpenRouter, while an explicit EMBEDDING_API_KEY or a
    # direct OpenAI key remains isolated from an unrelated generation provider.
    if generic_name == "AI_API_KEY":
        generic = _first_configured_env(environ, "LLM_API_KEY", "AI_API_KEY")
    else:
        generic = _read_optional_env(environ, generic_name)
        if not generic and provider == generation_provider:
            generic = _first_configured_env(environ, "LLM_API_KEY", "AI_API_KEY")
    if generic:
        return generic
    if provider == "openrouter":
        return _first_configured_env(
            environ,
            "OPEN_ROUTER_API_KEY",
            "OPENROUTER_API_KEY",
        )
    if provider == "anthropic":
        return _read_optional_env(environ, "ANTHROPIC_API_KEY")
    if provider == "openai":
        return _read_optional_env(environ, "OPENAI_API_KEY")
    return ""


@dataclass(frozen=True)
class Settings:
    """Environment-backed provider, model, and transport configuration.

    Built-in wire adapters cover Anthropic Messages and OpenAI Chat Completions.
    Other wire schemas require a provider registered through ``register_provider``.
    """

    ai_provider: str
    ai_api_key: str = field(repr=False)
    ai_base_url: str = field(repr=False)
    openrouter_http_referer: str
    openrouter_app_title: str
    openrouter_data_collection: str
    openrouter_zdr: bool | None
    openrouter_provider_order: tuple[str, ...]
    openrouter_allow_fallbacks: bool | None
    openrouter_require_parameters: bool | None
    ai_timeout_seconds: float
    ai_max_retries: int
    ai_retry_base_seconds: float
    ai_retry_max_seconds: float
    ai_max_tokens_field: str
    ai_instruction_role: str
    ai_model_max_tokens_fields: Mapping[str, str]
    ai_model_instruction_roles: Mapping[str, str]
    ai_input_cost_per_million: float
    ai_output_cost_per_million: float
    ai_model_pricing: Mapping[str, tuple[float, float]]
    ai_max_invocation_cost_usd: float
    ai_model_default: str
    ai_model_triage: str
    ai_model_reasoning: str
    ai_model_frontier: str
    ai_model_extraction: str
    ai_model_extraction_reasoning: str
    ai_model_matching: str
    ai_model_synthesis: str
    ai_model_audit: str
    ai_model_recruiter: str
    ai_model_discovery: str
    ai_model_behavioral: str
    ai_model_job_generation: str
    ai_model_transcription: str
    embedding_provider: str
    embedding_api_key: str = field(repr=False)
    embedding_base_url: str = field(repr=False)
    embedding_model: str
    embedding_dimensions: int | None
    embedding_timeout_seconds: float
    embedding_input_cost_per_million: float
    neo4j_vector_dimensions: int
    google_client_id: str
    auth_session_secret: str = field(repr=False)
    auth_session_ttl_seconds: int
    auth_cookie_name: str
    auth_cookie_secure: bool
    auth_required: bool
    auth_allow_demo_login: bool
    auth_allowed_google_domains: tuple[str, ...]
    # Email/password sign-in. On by default; a Google Workspace domain
    # allowlist disables it because a typed email cannot satisfy the
    # allowlist the way a Google-verified hosted domain can.
    auth_password_enabled: bool
    # How many trusted proxies append to X-Forwarded-For before a request
    # reaches this service. 0 uses the socket peer address. CloudFront then the
    # ALB is 2; the local nginx proxy is 1. Login rate limits key on the
    # address this selects, so an over-count trusts a client-supplied entry.
    auth_trusted_proxy_hops: int
    # Wall-clock budget for one coaching request (/brain/chat), end to end.
    # It must stay strictly below the CloudFront origin read timeout
    # (iac/cloudfront.tf origin_read_timeout = 60) or the edge cuts the
    # connection first and the browser never receives the structured error the
    # origin would have returned. Per-call model deadlines are separate and can
    # sum well past this, so this is the ceiling that actually bounds a reply.
    coaching_request_budget_seconds: float
    # How long POST /career-dna/discovery/{id}/complete may hold the connection
    # waiting for the Career DNA extraction before it hands the caller a poll
    # URL instead. The extraction itself keeps running; this only bounds the
    # request. It must stay strictly below the CloudFront origin read timeout
    # (iac/cloudfront.tf origin_read_timeout = 60), because a 504 from the edge
    # leaves the browser with no session state and a progress bar stuck at 95%.
    discovery_completion_budget_seconds: float

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Settings":
        source = os.environ if environ is None else environ
        provider = _read_env(source, "AI_PROVIDER", "anthropic").lower()
        embedding_provider = _read_env(source, "EMBEDDING_PROVIDER", "openai").lower()
        configured_default_model = _read_optional_env(source, "AI_MODEL_DEFAULT")
        configured_reasoning_model = _read_optional_env(source, "AI_MODEL_REASONING")
        configured_triage_model = _read_optional_env(source, "AI_MODEL_TRIAGE")
        reasoning_model = (
            configured_reasoning_model
            or configured_default_model
            or "claude-sonnet-4-6"
        )
        triage_model = (
            configured_triage_model
            or configured_default_model
            or "claude-haiku-4-5-20251001"
        )
        configured_model_tiers = any((
            configured_default_model,
            configured_reasoning_model,
            configured_triage_model,
        ))
        frontier_model = _read_env(
            source,
            "AI_MODEL_FRONTIER",
            reasoning_model if configured_model_tiers else "claude-opus-4-8",
        )
        max_tokens_field, model_max_tokens_fields = _read_model_choices(
            source,
            "AI_MAX_TOKENS_FIELD",
            "max_completion_tokens" if provider == "openai" else "max_tokens",
            {"max_tokens", "max_completion_tokens"},
        )
        instruction_role, model_instruction_roles = _read_model_choices(
            source,
            "AI_INSTRUCTION_ROLE",
            "developer" if provider == "openai" else "system",
            {"system", "developer"},
        )
        model_pricing = {
            **_BUILT_IN_MODEL_PRICING,
            **_read_model_pricing(source),
        }

        return cls(
            ai_provider=provider,
            ai_api_key=_provider_key(source, provider, "AI_API_KEY"),
            ai_base_url=_read_optional_env(source, "AI_BASE_URL"),
            openrouter_http_referer=_first_configured_env(
                source,
                "OPENROUTER_HTTP_REFERER",
                "OPENROUTER_SITE_URL",
            ),
            openrouter_app_title=_first_configured_env(
                source,
                "OPENROUTER_APP_TITLE",
                "OPENROUTER_SITE_NAME",
            ),
            openrouter_data_collection=_read_optional_choice(
                source,
                "OPENROUTER_DATA_COLLECTION",
                {"allow", "deny"},
            ),
            openrouter_zdr=_read_optional_bool(source, "OPENROUTER_ZDR"),
            openrouter_provider_order=_read_csv(
                source,
                "OPENROUTER_PROVIDER_ORDER",
            ),
            openrouter_allow_fallbacks=_read_optional_bool(
                source,
                "OPENROUTER_ALLOW_FALLBACKS",
            ),
            openrouter_require_parameters=_read_optional_bool(
                source,
                "OPENROUTER_REQUIRE_PARAMETERS",
            ),
            ai_timeout_seconds=_read_float(source, "AI_TIMEOUT_SECONDS", 60.0, 1.0),
            ai_max_retries=_read_bounded_int(
                source,
                "AI_MAX_RETRIES",
                2,
                0,
                10,
            ),
            ai_retry_base_seconds=_read_bounded_float(
                source,
                "AI_RETRY_BASE_SECONDS",
                0.25,
                0.0,
                60.0,
            ),
            ai_retry_max_seconds=_read_bounded_float(
                source,
                "AI_RETRY_MAX_SECONDS",
                2.0,
                0.0,
                60.0,
            ),
            ai_max_tokens_field=max_tokens_field,
            ai_instruction_role=instruction_role,
            ai_model_max_tokens_fields=model_max_tokens_fields,
            ai_model_instruction_roles=model_instruction_roles,
            ai_input_cost_per_million=_read_rate(
                source,
                "AI_INPUT_COST_PER_MILLION",
                3.0,
            ),
            ai_output_cost_per_million=_read_rate(
                source,
                "AI_OUTPUT_COST_PER_MILLION",
                3.0,
            ),
            ai_model_pricing=model_pricing,
            ai_max_invocation_cost_usd=_read_bounded_float(
                source,
                "AI_MAX_INVOCATION_COST_USD",
                1.0,
                0.000001,
                100.0,
            ),
            ai_model_default=configured_default_model or reasoning_model,
            ai_model_triage=triage_model,
            ai_model_reasoning=reasoning_model,
            ai_model_frontier=frontier_model,
            ai_model_extraction=_read_env(source, "AI_MODEL_EXTRACTION", triage_model),
            ai_model_extraction_reasoning=_read_env(
                source, "AI_MODEL_EXTRACTION_REASONING", ""
            ),
            ai_model_matching=_read_env(source, "AI_MODEL_MATCHING", reasoning_model),
            ai_model_synthesis=_read_env(source, "AI_MODEL_SYNTHESIS", reasoning_model),
            ai_model_audit=_read_env(source, "AI_MODEL_AUDIT", triage_model),
            ai_model_recruiter=_read_env(source, "AI_MODEL_RECRUITER", reasoning_model),
            ai_model_discovery=_read_env(source, "AI_MODEL_DISCOVERY", frontier_model),
            ai_model_behavioral=_read_env(source, "AI_MODEL_BEHAVIORAL", triage_model),
            ai_model_job_generation=_read_env(source, "AI_MODEL_JOB_GENERATION", triage_model),
            # Reading a scanned or photographed resume page into text: the
            # fast tier, because it runs inside the upload request.
            ai_model_transcription=_read_env(source, "AI_MODEL_TRANSCRIPTION", triage_model),
            embedding_provider=embedding_provider,
            embedding_api_key=_provider_key(
                source,
                embedding_provider,
                "EMBEDDING_API_KEY",
                generation_provider=provider,
            ),
            embedding_base_url=_read_optional_env(source, "EMBEDDING_BASE_URL"),
            embedding_model=_read_env(
                source,
                "EMBEDDING_MODEL",
                "text-embedding-3-large",
            ),
            embedding_dimensions=_read_optional_int(
                source,
                "EMBEDDING_DIMENSIONS",
                1536,
            ),
            embedding_timeout_seconds=_read_float(
                source,
                "EMBEDDING_TIMEOUT_SECONDS",
                15.0,
                1.0,
            ),
            embedding_input_cost_per_million=_read_rate(
                source,
                "EMBEDDING_INPUT_COST_PER_MILLION",
                _DEFAULT_EMBEDDING_INPUT_COST_PER_MILLION,
            ),
            neo4j_vector_dimensions=(
                _read_optional_int(source, "NEO4J_VECTOR_DIMENSIONS", 1536) or 1536
            ),
            google_client_id=_read_optional_env(source, "GOOGLE_CLIENT_ID"),
            auth_session_secret=_read_optional_env(source, "AUTH_SESSION_SECRET"),
            auth_session_ttl_seconds=_read_bounded_int(
                source,
                "AUTH_SESSION_TTL_SECONDS",
                28_800,
                300,
                604_800,
            ),
            auth_cookie_name=_read_env(
                source,
                "AUTH_COOKIE_NAME",
                "job_genie_session",
            ),
            auth_cookie_secure=_read_bool(
                source,
                "AUTH_COOKIE_SECURE",
                False,
            ),
            auth_required=_read_bool(
                source,
                "AUTH_REQUIRED",
                False,
            ),
            auth_allow_demo_login=_read_bool(
                source,
                "AUTH_ALLOW_DEMO_LOGIN",
                False,
            ),
            auth_allowed_google_domains=_read_csv(
                source,
                "AUTH_ALLOWED_GOOGLE_DOMAINS",
            ),
            auth_password_enabled=_read_bool(
                source,
                "AUTH_PASSWORD_ENABLED",
                True,
            ),
            auth_trusted_proxy_hops=_read_bounded_int(
                source,
                "AUTH_TRUSTED_PROXY_HOPS",
                0,
                0,
                8,
            ),
            coaching_request_budget_seconds=_read_bounded_float(
                source,
                "COACHING_REQUEST_BUDGET_SECONDS",
                45.0,
                1.0,
                55.0,
            ),
            discovery_completion_budget_seconds=_read_bounded_float(
                source,
                "DISCOVERY_COMPLETION_BUDGET_SECONDS",
                25.0,
                1.0,
                55.0,
            ),
        )

    def model_for(self, task: str) -> str:
        normalized = task.strip().lower().replace("-", "_")
        models = {
            "default": self.ai_model_default,
            "triage": self.ai_model_triage,
            "reasoning": self.ai_model_reasoning,
            "frontier": self.ai_model_frontier,
            "extraction": self.ai_model_extraction,
            # The resume sections that need reasoning rather than transcription.
            # Unset, they read on the extraction model in the same call.
            "extraction_reasoning": (
                self.ai_model_extraction_reasoning or self.ai_model_extraction
            ),
            "matching": self.ai_model_matching,
            "job_match": self.ai_model_matching,
            "synthesis": self.ai_model_synthesis,
            "audit": self.ai_model_audit,
            "recruiter": self.ai_model_recruiter,
            "discovery": self.ai_model_discovery,
            "behavioral": self.ai_model_behavioral,
            "job_generation": self.ai_model_job_generation,
            "transcription": self.ai_model_transcription,
        }
        return models.get(normalized, self.ai_model_default)

    def max_tokens_field_for(self, model: str) -> str:
        return self.ai_model_max_tokens_fields.get(
            model.strip(),
            self.ai_max_tokens_field,
        )

    def instruction_role_for(self, model: str) -> str:
        return self.ai_model_instruction_roles.get(
            model.strip(),
            self.ai_instruction_role,
        )

    def estimate_cost(self, input_tokens: int, output_tokens: int, model: str) -> float:
        input_rate, output_rate = self.ai_model_pricing.get(
            model,
            (self.ai_input_cost_per_million, self.ai_output_cost_per_million),
        )
        return (
            max(input_tokens, 0) * input_rate
            + max(output_tokens, 0) * output_rate
        ) / 1_000_000

    def estimate_embedding_cost(self, input_tokens: int) -> float:
        return (
            max(input_tokens, 0) * self.embedding_input_cost_per_million
        ) / 1_000_000

    def openrouter_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.openrouter_http_referer:
            headers["HTTP-Referer"] = self.openrouter_http_referer
        if self.openrouter_app_title:
            headers["X-OpenRouter-Title"] = self.openrouter_app_title
        return headers

    def openrouter_provider_preferences(
        self,
        *,
        model: str | None = None,
        embedding: bool = False,
    ) -> dict[str, object]:
        preferences: dict[str, object] = {}
        if self.openrouter_data_collection:
            preferences["data_collection"] = self.openrouter_data_collection
        if self.openrouter_zdr is not None:
            preferences["zdr"] = self.openrouter_zdr
        if self.openrouter_provider_order:
            preferences["order"] = list(self.openrouter_provider_order)
        if self.openrouter_allow_fallbacks is not None:
            preferences["allow_fallbacks"] = self.openrouter_allow_fallbacks
        if self.openrouter_require_parameters is not None:
            preferences["require_parameters"] = self.openrouter_require_parameters
        if embedding:
            preferences["max_price"] = {
                "prompt": self.embedding_input_cost_per_million,
            }
        elif model:
            input_rate, output_rate = self.ai_model_pricing.get(
                model,
                (
                    self.ai_input_cost_per_million,
                    self.ai_output_cost_per_million,
                ),
            )
            preferences["max_price"] = {
                "prompt": input_rate,
                "completion": output_rate,
            }
        return preferences

    @property
    def ai_wire_protocol(self) -> str:
        if self.ai_provider == "anthropic":
            return "anthropic_messages"
        if self.ai_provider in {
            "openai",
            "openrouter",
            "openai_compatible",
            "ollama",
            "local",
        }:
            return "openai_chat_completions"
        return "custom_adapter"

    @property
    def ai_adapter_source(self) -> str:
        return (
            "built_in"
            if self.ai_wire_protocol != "custom_adapter"
            else "custom_registration_required"
        )


settings = Settings.from_env()
