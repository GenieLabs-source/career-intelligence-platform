from __future__ import annotations

import ast
from pathlib import Path

import pytest

from settings import Settings


ROOT = Path(__file__).resolve().parents[1]


def test_ai_settings_preserve_current_provider_and_model_defaults():
    config = Settings.from_env({})

    assert config.ai_provider == "anthropic"
    assert config.ai_api_key == ""
    assert config.ai_base_url == ""
    assert config.ai_timeout_seconds == 60.0
    assert config.ai_max_retries == 2
    assert config.ai_retry_base_seconds == 0.25
    assert config.ai_retry_max_seconds == 2.0
    assert config.ai_max_tokens_field == "max_tokens"
    assert config.ai_instruction_role == "system"
    assert config.ai_model_default == "claude-sonnet-4-6"
    assert config.ai_model_triage == "claude-haiku-4-5-20251001"
    assert config.ai_model_reasoning == "claude-sonnet-4-6"
    assert config.ai_model_frontier == "claude-opus-4-8"
    assert config.ai_model_extraction == "claude-haiku-4-5-20251001"
    assert config.ai_model_matching == "claude-sonnet-4-6"
    assert config.ai_model_synthesis == "claude-sonnet-4-6"
    assert config.ai_model_audit == "claude-haiku-4-5-20251001"
    assert config.ai_model_recruiter == "claude-sonnet-4-6"
    assert config.ai_model_discovery == "claude-opus-4-8"
    assert config.ai_model_behavioral == "claude-haiku-4-5-20251001"
    assert config.ai_model_job_generation == "claude-haiku-4-5-20251001"
    assert config.embedding_provider == "openai"
    assert config.embedding_model == "text-embedding-3-large"
    assert config.embedding_dimensions == 1536
    assert config.embedding_input_cost_per_million == 0.13
    assert config.neo4j_vector_dimensions == 1536
    assert config.ai_input_cost_per_million == 3.0
    assert config.ai_output_cost_per_million == 3.0
    assert config.ai_max_invocation_cost_usd == 1.0
    assert config.ai_model_pricing == {
        "claude-haiku-4-5-20251001": (1.0, 5.0),
        "claude-sonnet-4-6": (3.0, 15.0),
        "claude-opus-4-8": (5.0, 25.0),
        "anthropic/claude-haiku-4.5": (1.0, 5.0),
        "anthropic/claude-sonnet-4.6": (3.0, 15.0),
        "anthropic/claude-opus-4.8": (5.0, 25.0),
    }
    assert config.estimate_cost(1_000_000, 1_000_000, config.ai_model_triage) == 6.0
    assert config.estimate_cost(1_000_000, 1_000_000, config.ai_model_reasoning) == 18.0
    assert config.estimate_cost(1_000_000, 1_000_000, config.ai_model_frontier) == 30.0
    assert config.estimate_cost(
        1_000_000,
        1_000_000,
        "anthropic/claude-opus-4.8",
    ) == 30.0
    assert config.estimate_cost(1_000_000, 1_000_000, "unknown-model") == 6.0
    assert config.estimate_embedding_cost(1_000_000) == 0.13
    assert config.ai_wire_protocol == "anthropic_messages"
    assert config.ai_adapter_source == "built_in"


def test_ai_settings_read_provider_transport_and_all_task_models():
    config = Settings.from_env({
        "AI_PROVIDER": "OPENAI_COMPATIBLE",
        "AI_API_KEY": "gateway-key",
        "AI_BASE_URL": "http://models.example/v1",
        "AI_TIMEOUT_SECONDS": "7.5",
        "AI_MAX_RETRIES": "4",
        "AI_RETRY_BASE_SECONDS": "0.1",
        "AI_RETRY_MAX_SECONDS": "0.8",
        "AI_MAX_TOKENS_FIELD": "max_completion_tokens",
        "AI_INSTRUCTION_ROLE": "developer",
        "AI_INPUT_COST_PER_MILLION": "0.25",
        "AI_OUTPUT_COST_PER_MILLION": "1.75",
        "AI_MAX_INVOCATION_COST_USD": "0.25",
        "AI_MODEL_PRICING_JSON": '{"match-model":{"input":0.1,"output":0.8}}',
        "AI_MODEL_DEFAULT": "default-model",
        "AI_MODEL_TRIAGE": "triage-model",
        "AI_MODEL_REASONING": "reasoning-model",
        "AI_MODEL_FRONTIER": "frontier-model",
        "AI_MODEL_EXTRACTION": "extract-model",
        "AI_MODEL_MATCHING": "match-model",
        "AI_MODEL_SYNTHESIS": "synthesis-model",
        "AI_MODEL_AUDIT": "audit-model",
        "AI_MODEL_RECRUITER": "recruiter-model",
        "AI_MODEL_DISCOVERY": "discovery-model",
        "AI_MODEL_BEHAVIORAL": "behavioral-model",
        "AI_MODEL_JOB_GENERATION": "job-model",
        "EMBEDDING_PROVIDER": "OPENAI_COMPATIBLE",
        "EMBEDDING_API_KEY": "embedding-key",
        "EMBEDDING_BASE_URL": "http://embeddings.example/v1",
        "EMBEDDING_MODEL": "embedding-model",
        "EMBEDDING_DIMENSIONS": "768",
        "EMBEDDING_TIMEOUT_SECONDS": "9",
        "EMBEDDING_INPUT_COST_PER_MILLION": "0.04",
        "NEO4J_VECTOR_DIMENSIONS": "768",
    })

    assert config.ai_provider == "openai_compatible"
    assert config.ai_api_key == "gateway-key"
    assert config.ai_base_url == "http://models.example/v1"
    assert config.ai_timeout_seconds == 7.5
    assert config.ai_max_retries == 4
    assert config.ai_retry_base_seconds == 0.1
    assert config.ai_retry_max_seconds == 0.8
    assert config.ai_max_tokens_field == "max_completion_tokens"
    assert config.ai_instruction_role == "developer"
    assert config.ai_wire_protocol == "openai_chat_completions"
    assert config.ai_adapter_source == "built_in"
    assert config.ai_max_invocation_cost_usd == 0.25
    assert config.model_for("default") == "default-model"
    assert config.model_for("triage") == "triage-model"
    assert config.model_for("reasoning") == "reasoning-model"
    assert config.model_for("frontier") == "frontier-model"
    assert config.model_for("extraction") == "extract-model"
    assert config.model_for("job_match") == "match-model"
    assert config.model_for("synthesis") == "synthesis-model"
    assert config.model_for("audit") == "audit-model"
    assert config.model_for("recruiter") == "recruiter-model"
    assert config.model_for("discovery") == "discovery-model"
    assert config.model_for("behavioral") == "behavioral-model"
    assert config.model_for("job-generation") == "job-model"
    assert config.model_for("unregistered-task") == "default-model"
    assert config.embedding_provider == "openai_compatible"
    assert config.embedding_api_key == "embedding-key"
    assert config.embedding_base_url == "http://embeddings.example/v1"
    assert config.embedding_model == "embedding-model"
    assert config.embedding_dimensions == 768
    assert config.embedding_timeout_seconds == 9.0
    assert config.embedding_input_cost_per_million == 0.04
    assert config.neo4j_vector_dimensions == 768
    assert config.estimate_cost(1_000_000, 1_000_000, "match-model") == pytest.approx(0.9)
    assert config.estimate_cost(1_000_000, 1_000_000, "other-model") == pytest.approx(2.0)


def test_model_pricing_override_wins_while_unknown_models_use_generic_rates():
    config = Settings.from_env({
        "AI_INPUT_COST_PER_MILLION": "7",
        "AI_OUTPUT_COST_PER_MILLION": "9",
        "AI_MODEL_PRICING_JSON": (
            '{"claude-sonnet-4-6":{"input":0.5,"output":2.5},'
            '"custom-priced":{"input":0.2,"output":0.8}}'
        ),
    })

    assert config.estimate_cost(1_000_000, 1_000_000, "claude-sonnet-4-6") == 3.0
    assert config.estimate_cost(1_000_000, 1_000_000, "custom-priced") == 1.0
    assert config.estimate_cost(1_000_000, 1_000_000, "unknown-model") == 16.0


def test_embedding_cost_uses_embedding_rate_not_generation_or_model_pricing():
    config = Settings.from_env({
        "AI_INPUT_COST_PER_MILLION": "99",
        "AI_MODEL_PRICING_JSON": (
            '{"text-embedding-3-large":{"input":77,"output":0}}'
        ),
        "EMBEDDING_INPUT_COST_PER_MILLION": "0.2",
    })

    assert config.estimate_embedding_cost(500_000) == pytest.approx(0.1)


def test_model_specific_transport_overrides_preserve_scalar_fallbacks():
    config = Settings.from_env({
        "AI_PROVIDER": "openai",
        "AI_MAX_TOKENS_FIELD": (
            '{"default":"max_completion_tokens","legacy-chat":"max_tokens",'
            '"ignored":"unsupported"}'
        ),
        "AI_INSTRUCTION_ROLE": (
            '{"default":"developer","legacy-chat":"system",'
            '"ignored":"unsupported"}'
        ),
    })

    assert config.ai_max_tokens_field == "max_completion_tokens"
    assert config.ai_instruction_role == "developer"
    assert config.ai_model_max_tokens_fields == {"legacy-chat": "max_tokens"}
    assert config.ai_model_instruction_roles == {"legacy-chat": "system"}
    assert config.max_tokens_field_for("legacy-chat") == "max_tokens"
    assert config.instruction_role_for("legacy-chat") == "system"
    assert config.max_tokens_field_for("reasoning-model") == "max_completion_tokens"
    assert config.instruction_role_for("reasoning-model") == "developer"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("AI_TIMEOUT_SECONDS", 60.0),
        ("AI_RETRY_BASE_SECONDS", 0.25),
        ("AI_RETRY_MAX_SECONDS", 2.0),
        ("AI_MAX_INVOCATION_COST_USD", 1.0),
        ("EMBEDDING_TIMEOUT_SECONDS", 15.0),
    ],
)
@pytest.mark.parametrize("invalid", ["NaN", "Infinity", "-Infinity", "1e1000000"])
def test_non_finite_float_settings_fall_back_to_safe_defaults(name, expected, invalid):
    config = Settings.from_env({name: invalid})

    field_name = name.lower()
    assert getattr(config, field_name) == expected


@pytest.mark.parametrize("invalid", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_retry_count_falls_back_to_default(invalid):
    assert Settings.from_env({"AI_MAX_RETRIES": invalid}).ai_max_retries == 2


def test_invocation_cost_ceiling_is_operator_configurable_and_bounded():
    assert Settings.from_env({
        "AI_MAX_INVOCATION_COST_USD": "0.2",
    }).ai_max_invocation_cost_usd == 0.2
    assert Settings.from_env({
        "AI_MAX_INVOCATION_COST_USD": "1000",
    }).ai_max_invocation_cost_usd == 100.0
    assert Settings.from_env({
        "AI_MAX_INVOCATION_COST_USD": "0",
    }).ai_max_invocation_cost_usd == 0.000001


@pytest.mark.parametrize(
    "name",
    [
        "AI_INPUT_COST_PER_MILLION",
        "AI_OUTPUT_COST_PER_MILLION",
        "EMBEDDING_INPUT_COST_PER_MILLION",
    ],
)
@pytest.mark.parametrize(
    "invalid",
    ["-0.01", "NaN", "Infinity", "-Infinity", "not-a-rate"],
)
def test_invalid_cost_rates_are_rejected(name, invalid):
    with pytest.raises(ValueError, match=name):
        Settings.from_env({name: invalid})


@pytest.mark.parametrize(
    "invalid",
    [
        "{",
        "[]",
        '{"model":{"input":1}}',
        '{"model":{"input":-1,"output":2}}',
        '{"model":{"input":NaN,"output":2}}',
        '{"model":"1/2"}',
        '{"":{"input":1,"output":2}}',
    ],
)
def test_malformed_model_pricing_is_rejected_atomically(invalid):
    with pytest.raises(ValueError, match="AI_MODEL_PRICING_JSON"):
        Settings.from_env({"AI_MODEL_PRICING_JSON": invalid})


def test_configured_model_tiers_do_not_fall_back_to_claude_task_models():
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_MODEL_DEFAULT": "portable-default",
        "AI_MODEL_REASONING": "portable-reasoning",
        "AI_MODEL_TRIAGE": "portable-triage",
    })

    assert config.ai_model_frontier == "portable-reasoning"
    assert config.ai_model_extraction == "portable-triage"
    assert config.ai_model_matching == "portable-reasoning"
    assert config.ai_model_synthesis == "portable-reasoning"
    assert config.ai_model_audit == "portable-triage"
    assert config.ai_model_recruiter == "portable-reasoning"
    assert config.ai_model_discovery == "portable-reasoning"
    assert config.ai_model_behavioral == "portable-triage"
    assert config.ai_model_job_generation == "portable-triage"


def test_single_default_model_cascades_to_every_unspecified_task():
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_MODEL_DEFAULT": "portable-single-model",
    })

    assert config.ai_model_default == "portable-single-model"
    assert config.ai_model_triage == "portable-single-model"
    assert config.ai_model_reasoning == "portable-single-model"
    assert config.ai_model_frontier == "portable-single-model"
    assert config.ai_model_extraction == "portable-single-model"
    assert config.ai_model_matching == "portable-single-model"
    assert config.ai_model_synthesis == "portable-single-model"
    assert config.ai_model_audit == "portable-single-model"
    assert config.ai_model_recruiter == "portable-single-model"
    assert config.ai_model_discovery == "portable-single-model"
    assert config.ai_model_behavioral == "portable-single-model"
    assert config.ai_model_job_generation == "portable-single-model"


def test_task_model_override_wins_over_single_default_model():
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_MODEL_DEFAULT": "portable-single-model",
        "AI_MODEL_MATCHING": "specialized-match-model",
    })

    assert config.ai_model_matching == "specialized-match-model"
    assert config.ai_model_synthesis == "portable-single-model"


def test_invalid_transport_override_maps_fall_back_without_partial_corruption():
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_MAX_TOKENS_FIELD": '{"default":"invalid","valid":"max_tokens"}',
        "AI_INSTRUCTION_ROLE": "[]",
    })

    assert config.ai_max_tokens_field == "max_tokens"
    assert config.max_tokens_field_for("valid") == "max_tokens"
    assert config.ai_instruction_role == "system"
    assert config.ai_model_instruction_roles == {}


def test_legacy_provider_keys_remain_backward_compatible():
    anthropic = Settings.from_env({
        "AI_PROVIDER": "anthropic",
        "ANTHROPIC_API_KEY": "legacy-anthropic-key",
    })
    openai = Settings.from_env({
        "AI_PROVIDER": "openai",
        "OPENAI_API_KEY": "legacy-openai-key",
        "EMBEDDING_PROVIDER": "openai",
    })

    assert anthropic.ai_api_key == "legacy-anthropic-key"
    assert openai.ai_api_key == "legacy-openai-key"
    assert openai.embedding_api_key == "legacy-openai-key"
    assert openai.ai_max_tokens_field == "max_completion_tokens"
    assert openai.ai_instruction_role == "developer"


def test_openrouter_uses_canonical_shared_key_and_compatibility_aliases():
    canonical = Settings.from_env({
        "AI_PROVIDER": "openrouter",
        "EMBEDDING_PROVIDER": "openrouter",
        "LLM_API_KEY": "canonical-shared-key",
        "AI_API_KEY": "legacy-generic-key",
        "OPEN_ROUTER_API_KEY": "legacy-openrouter-key",
    })
    underscored_alias = Settings.from_env({
        "AI_PROVIDER": "openrouter",
        "EMBEDDING_PROVIDER": "openrouter",
        "OPEN_ROUTER_API_KEY": "underscored-alias-key",
    })
    compact_alias = Settings.from_env({
        "AI_PROVIDER": "openrouter",
        "EMBEDDING_PROVIDER": "openrouter",
        "OPENROUTER_API_KEY": "compact-alias-key",
    })

    assert canonical.ai_api_key == "canonical-shared-key"
    assert canonical.embedding_api_key == "canonical-shared-key"
    assert underscored_alias.ai_api_key == "underscored-alias-key"
    assert underscored_alias.embedding_api_key == "underscored-alias-key"
    assert compact_alias.ai_api_key == "compact-alias-key"
    assert compact_alias.embedding_api_key == "compact-alias-key"


def test_direct_openai_embeddings_do_not_inherit_unrelated_generation_key():
    config = Settings.from_env({
        "AI_PROVIDER": "anthropic",
        "LLM_API_KEY": "anthropic-generation-key",
        "EMBEDDING_PROVIDER": "openai",
        "OPENAI_API_KEY": "direct-openai-embedding-key",
    })

    assert config.ai_api_key == "anthropic-generation-key"
    assert config.embedding_api_key == "direct-openai-embedding-key"


def test_direct_openai_can_share_the_canonical_key_when_both_channels_match():
    config = Settings.from_env({
        "AI_PROVIDER": "openai",
        "EMBEDDING_PROVIDER": "openai",
        "LLM_API_KEY": "shared-direct-openai-key",
        "OPENAI_API_KEY": "legacy-openai-key",
    })

    assert config.ai_api_key == "shared-direct-openai-key"
    assert config.embedding_api_key == "shared-direct-openai-key"


def test_mixed_openrouter_embeddings_do_not_inherit_another_provider_key():
    config = Settings.from_env({
        "AI_PROVIDER": "anthropic",
        "EMBEDDING_PROVIDER": "openrouter",
        "LLM_API_KEY": "anthropic-generation-key",
        "OPEN_ROUTER_API_KEY": "openrouter-embedding-key",
    })

    assert config.ai_api_key == "anthropic-generation-key"
    assert config.embedding_api_key == "openrouter-embedding-key"


def test_explicit_embedding_key_overrides_shared_openrouter_key():
    config = Settings.from_env({
        "AI_PROVIDER": "openrouter",
        "EMBEDDING_PROVIDER": "openrouter",
        "LLM_API_KEY": "shared-generation-key",
        "EMBEDDING_API_KEY": "dedicated-embedding-key",
    })

    assert config.ai_api_key == "shared-generation-key"
    assert config.embedding_api_key == "dedicated-embedding-key"


def test_openrouter_transport_metadata_and_private_routing_are_configurable():
    config = Settings.from_env({
        "AI_PROVIDER": "openrouter",
        "OPENROUTER_HTTP_REFERER": "https://coach.starity.co",
        "OPENROUTER_APP_TITLE": "Starity Career Coach",
        "OPENROUTER_DATA_COLLECTION": "DENY",
        "OPENROUTER_ZDR": "true",
        "OPENROUTER_PROVIDER_ORDER": "Anthropic, Google",
        "OPENROUTER_ALLOW_FALLBACKS": "false",
        "OPENROUTER_REQUIRE_PARAMETERS": "true",
    })

    assert config.ai_wire_protocol == "openai_chat_completions"
    assert config.ai_adapter_source == "built_in"
    assert config.openrouter_headers() == {
        "HTTP-Referer": "https://coach.starity.co",
        "X-OpenRouter-Title": "Starity Career Coach",
    }
    assert config.openrouter_provider_preferences() == {
        "data_collection": "deny",
        "zdr": True,
        "order": ["anthropic", "google"],
        "allow_fallbacks": False,
        "require_parameters": True,
    }
    assert config.openrouter_provider_preferences(
        model="anthropic/claude-opus-4.8",
    )["max_price"] == {"prompt": 5.0, "completion": 25.0}
    assert config.openrouter_provider_preferences(
        embedding=True,
    )["max_price"] == {"prompt": 0.13}


def test_compatible_endpoints_do_not_inherit_unrelated_openai_secret():
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_BASE_URL": "http://local-model.test/v1",
        "OPENAI_API_KEY": "paid-provider-secret",
        "EMBEDDING_PROVIDER": "openai_compatible",
        "EMBEDDING_BASE_URL": "http://local-embedding.test/v1",
    })

    assert config.ai_api_key == ""
    assert config.embedding_api_key == ""


def test_settings_repr_redacts_provider_secrets_and_endpoints():
    config = Settings.from_env({
        "AI_PROVIDER": "openai_compatible",
        "AI_API_KEY": "generation-secret-sentinel",
        "AI_BASE_URL": "https://user:password@generation.example/v1",
        "EMBEDDING_PROVIDER": "openai_compatible",
        "EMBEDDING_API_KEY": "embedding-secret-sentinel",
        "EMBEDDING_BASE_URL": "https://user:password@embedding.example/v1",
    })

    rendered = repr(config)
    assert "generation-secret-sentinel" not in rendered
    assert "embedding-secret-sentinel" not in rendered
    assert "user:password" not in rendered


def test_ai_settings_ignore_blank_or_invalid_values():
    config = Settings.from_env({
        "AI_PROVIDER": "   ",
        "AI_MODEL_MATCHING": "",
        "AI_TIMEOUT_SECONDS": "invalid",
        "AI_MAX_RETRIES": "999",
        "AI_RETRY_BASE_SECONDS": "invalid",
        "AI_RETRY_MAX_SECONDS": "-1",
        "AI_MAX_TOKENS_FIELD": "invalid",
        "AI_INSTRUCTION_ROLE": "invalid",
        "EMBEDDING_MODEL": "  ",
        "EMBEDDING_DIMENSIONS": "auto",
    })

    assert config.ai_provider == "anthropic"
    assert config.ai_model_matching == "claude-sonnet-4-6"
    assert config.ai_timeout_seconds == 60.0
    assert config.ai_max_retries == 10
    assert config.ai_retry_base_seconds == 0.25
    assert config.ai_retry_max_seconds == 0.0
    assert config.ai_max_tokens_field == "max_tokens"
    assert config.ai_instruction_role == "system"
    assert config.embedding_model == "text-embedding-3-large"
    assert config.embedding_dimensions is None


def test_unknown_wire_schema_requires_registered_adapter_metadata():
    config = Settings.from_env({"AI_PROVIDER": "responses_api_vendor"})

    assert config.ai_wire_protocol == "custom_adapter"
    assert config.ai_adapter_source == "custom_registration_required"


def test_retry_configuration_has_practical_upper_bounds():
    config = Settings.from_env({
        "AI_MAX_RETRIES": "100",
        "AI_RETRY_BASE_SECONDS": "1000",
        "AI_RETRY_MAX_SECONDS": "1000",
    })

    assert config.ai_max_retries == 10
    assert config.ai_retry_base_seconds == 60.0
    assert config.ai_retry_max_seconds == 60.0


def test_production_ai_calls_do_not_bypass_shared_gateway():
    production_roots = [ROOT / "brain_api", ROOT / "career_dna_service"]
    violations: list[str] = []

    for production_root in production_roots:
        for path in production_root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".", 1)[0] in {"anthropic", "openai"}:
                            violations.append(
                                f"{path.relative_to(ROOT)} imports {alias.name}"
                            )
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module
                    and node.module.split(".", 1)[0] in {"anthropic", "openai"}
                ):
                    violations.append(
                        f"{path.relative_to(ROOT)} imports from {node.module}"
                    )
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if node.value.startswith((
                        "claude-haiku",
                        "claude-sonnet",
                        "claude-opus",
                        "gpt-",
                        "o1",
                        "o3",
                        "o4",
                    )):
                        violations.append(f"{path.relative_to(ROOT)} hard-codes {node.value}")
                    if "api.openai.com" in node.value or "api.anthropic.com" in node.value:
                        violations.append(
                            f"{path.relative_to(ROOT)} hard-codes a provider endpoint"
                        )

    assert violations == []


def test_task_model_settings_are_connected_to_runtime_call_sites():
    expected_bindings = {
        "brain_api/agents/base.py": "model_for",
        "brain_api/agents/job_match_11d.py": "ai_model_matching",
        "brain_api/main.py": "ai_model_recruiter",
        "career_dna_service/main.py": "ai_model_discovery",
    }

    for relative_path, setting_name in expected_bindings.items():
        source = (ROOT / relative_path).read_text(encoding="utf-8")
        assert setting_name in source, f"{relative_path} no longer routes {setting_name}"


def test_default_embedding_dimensions_match_provisioned_neo4j_indexes():
    config = Settings.from_env({})
    init_cypher = (ROOT / "infra/neo4j/init.cypher").read_text(encoding="utf-8")
    dimensions_token = "{{NEO4J_VECTOR_DIMENSIONS}}"
    rendered = init_cypher.replace(
        dimensions_token,
        str(config.neo4j_vector_dimensions),
    )

    assert config.embedding_dimensions == config.neo4j_vector_dimensions
    assert init_cypher.count(dimensions_token) == 3
    assert rendered.count(
        f"`vector.dimensions`: {config.neo4j_vector_dimensions}"
    ) == 3
