from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from settings import Settings


ROOT = Path(__file__).resolve().parents[1]
OVERRIDES = {
    "AI_PROVIDER": "openai_compatible",
    "AI_API_KEY": "integration-key",
    "AI_BASE_URL": "http://models.integration.test/v1",
    "AI_TIMEOUT_SECONDS": "19",
    "AI_MAX_INVOCATION_COST_USD": "0.75",
    "AI_MAX_RETRIES": "4",
    "AI_RETRY_BASE_SECONDS": "0.2",
    "AI_RETRY_MAX_SECONDS": "1.2",
    "AI_MAX_TOKENS_FIELD": "max_completion_tokens",
    "AI_INSTRUCTION_ROLE": "developer",
    "AI_INPUT_COST_PER_MILLION": "0.25",
    "AI_OUTPUT_COST_PER_MILLION": "1.5",
    "AI_MODEL_PRICING_JSON": '{"integration-matching-model":{"input":0.1,"output":0.7}}',
    "AI_MODEL_DEFAULT": "integration-default-model",
    "AI_MODEL_TRIAGE": "integration-triage-model",
    "AI_MODEL_REASONING": "integration-reasoning-model",
    "AI_MODEL_FRONTIER": "integration-frontier-model",
    "AI_MODEL_EXTRACTION": "integration-extraction-model",
    "AI_MODEL_MATCHING": "integration-matching-model",
    "AI_MODEL_SYNTHESIS": "integration-synthesis-model",
    "AI_MODEL_AUDIT": "integration-audit-model",
    "AI_MODEL_RECRUITER": "integration-recruiter-model",
    "AI_MODEL_DISCOVERY": "integration-discovery-model",
    "AI_MODEL_BEHAVIORAL": "integration-behavioral-model",
    "AI_MODEL_JOB_GENERATION": "integration-job-model",
    "EMBEDDING_PROVIDER": "openai_compatible",
    "EMBEDDING_API_KEY": "integration-embedding-key",
    "EMBEDDING_BASE_URL": "http://embeddings.integration.test/v1",
    "EMBEDDING_MODEL": "integration-embedding-model",
    "EMBEDDING_DIMENSIONS": "768",
    "EMBEDDING_TIMEOUT_SECONDS": "17",
    "EMBEDDING_INPUT_COST_PER_MILLION": "0.08",
    "NEO4J_VECTOR_DIMENSIONS": "768",
}


def test_ai_settings_load_environment_in_a_fresh_process():
    env = {**os.environ, **OVERRIDES}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import json; "
                "from settings import settings; "
                "print(json.dumps(settings.__dict__, sort_keys=True))"
            ),
        ],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )

    loaded = json.loads(result.stdout)
    assert loaded["ai_provider"] == OVERRIDES["AI_PROVIDER"]
    assert loaded["ai_api_key"] == OVERRIDES["AI_API_KEY"]
    assert loaded["ai_base_url"] == OVERRIDES["AI_BASE_URL"]
    assert loaded["ai_timeout_seconds"] == 19.0
    assert loaded["ai_max_invocation_cost_usd"] == 0.75
    assert loaded["ai_max_retries"] == 4
    assert loaded["ai_retry_base_seconds"] == 0.2
    assert loaded["ai_retry_max_seconds"] == 1.2
    assert loaded["ai_max_tokens_field"] == OVERRIDES["AI_MAX_TOKENS_FIELD"]
    assert loaded["ai_instruction_role"] == OVERRIDES["AI_INSTRUCTION_ROLE"]
    assert loaded["ai_input_cost_per_million"] == 0.25
    assert loaded["ai_output_cost_per_million"] == 1.5
    assert loaded["ai_model_pricing"]["integration-matching-model"] == [0.1, 0.7]
    assert loaded["ai_model_pricing"]["claude-haiku-4-5-20251001"] == [1.0, 5.0]
    assert loaded["ai_model_pricing"]["claude-sonnet-4-6"] == [3.0, 15.0]
    assert loaded["ai_model_pricing"]["claude-opus-4-8"] == [5.0, 25.0]
    assert loaded["ai_model_default"] == OVERRIDES["AI_MODEL_DEFAULT"]
    assert loaded["ai_model_triage"] == OVERRIDES["AI_MODEL_TRIAGE"]
    assert loaded["ai_model_reasoning"] == OVERRIDES["AI_MODEL_REASONING"]
    assert loaded["ai_model_frontier"] == OVERRIDES["AI_MODEL_FRONTIER"]
    assert loaded["ai_model_extraction"] == OVERRIDES["AI_MODEL_EXTRACTION"]
    assert loaded["ai_model_matching"] == OVERRIDES["AI_MODEL_MATCHING"]
    assert loaded["ai_model_synthesis"] == OVERRIDES["AI_MODEL_SYNTHESIS"]
    assert loaded["ai_model_audit"] == OVERRIDES["AI_MODEL_AUDIT"]
    assert loaded["ai_model_recruiter"] == OVERRIDES["AI_MODEL_RECRUITER"]
    assert loaded["ai_model_discovery"] == OVERRIDES["AI_MODEL_DISCOVERY"]
    assert loaded["ai_model_behavioral"] == OVERRIDES["AI_MODEL_BEHAVIORAL"]
    assert loaded["ai_model_job_generation"] == OVERRIDES["AI_MODEL_JOB_GENERATION"]
    assert loaded["embedding_provider"] == OVERRIDES["EMBEDDING_PROVIDER"]
    assert loaded["embedding_api_key"] == OVERRIDES["EMBEDDING_API_KEY"]
    assert loaded["embedding_base_url"] == OVERRIDES["EMBEDDING_BASE_URL"]
    assert loaded["embedding_model"] == OVERRIDES["EMBEDDING_MODEL"]
    assert loaded["embedding_dimensions"] == 768
    assert loaded["embedding_timeout_seconds"] == 17.0
    assert loaded["embedding_input_cost_per_million"] == 0.08
    assert loaded["neo4j_vector_dimensions"] == 768


def test_api_images_include_shared_settings_and_gateway_modules():
    for dockerfile in ("brain_api/Dockerfile", "career_dna_service/Dockerfile"):
        contents = (ROOT / dockerfile).read_text(encoding="utf-8")
        assert "COPY settings.py settings.py" in contents
        assert "COPY ai_gateway/ ai_gateway/" in contents
        assert "COPY test_support/ test_support/" in contents

    career_image = (ROOT / "career_dna_service/Dockerfile").read_text(
        encoding="utf-8"
    )
    brain_image = (ROOT / "brain_api/Dockerfile").read_text(encoding="utf-8")
    assert "COPY memory/ memory/" in brain_image
    assert "COPY infra/neo4j/init.cypher infra/neo4j/init.cypher" in career_image


def test_compose_propagates_ai_settings_to_both_api_services():
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker CLI is required for the Compose configuration integration test")

    result = subprocess.run(
        [docker, "compose", "config", "--format", "json"],
        cwd=ROOT,
        env={**os.environ, **OVERRIDES},
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr

    services = json.loads(result.stdout)["services"]
    for service_name in ("brain_api", "career_dna_service"):
        environment = services[service_name]["environment"]
        for name, value in OVERRIDES.items():
            assert str(environment[name]) == value
        assert "host.docker.internal=host-gateway" in services[service_name]["extra_hosts"]

    for service_name in ("neo4j", "postgres", "redis"):
        assert "@sha256:" in services[service_name]["image"]
    assert services["brain_ui"]["build"]["dockerfile"] == "ui/Dockerfile"


def test_compose_career_dna_auth_defaults_follow_production_brain_environment():
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker CLI is required for the Compose configuration integration test")

    result = subprocess.run(
        [docker, "compose", "config", "--format", "json"],
        cwd=ROOT,
        env={
            **os.environ,
            "BRAIN_ENV": "production",
            "CAREER_DNA_ENV": "",
            "CAREER_DNA_AUTH_POLICY": "",
        },
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr

    environment = json.loads(result.stdout)["services"]["career_dna_service"][
        "environment"
    ]
    assert environment["CAREER_DNA_ENV"] == "production"
    assert environment["CAREER_DNA_AUTH_POLICY"] == ""


def test_compose_leaves_unconfigured_task_models_to_settings_fallback(tmp_path):
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("Docker CLI is required for the Compose configuration integration test")

    env_file = tmp_path / "compose.env"
    env_file.write_text(
        "\n".join([
            "NEO4J_PASSWORD=test-password",
            "POSTGRES_USER=test-user",
            "POSTGRES_PASSWORD=test-password",
            "POSTGRES_DB=test-db",
            "REDIS_PASSWORD=test-password",
            "ANTHROPIC_API_KEY=",
            "OPENAI_API_KEY=",
            "SERPAPI_KEY=",
            "AI_PROVIDER=openai_compatible",
            "AI_MODEL_DEFAULT=portable-default",
            "AI_MODEL_REASONING=portable-reasoning",
            "AI_MODEL_TRIAGE=portable-triage",
        ]) + "\n",
        encoding="utf-8",
    )
    clean_env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("AI_", "EMBEDDING_"))
    }
    result = subprocess.run(
        [docker, "compose", "--env-file", str(env_file), "config", "--format", "json"],
        cwd=ROOT,
        env=clean_env,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr

    services = json.loads(result.stdout)["services"]
    for service_name in ("brain_api", "career_dna_service"):
        environment = {
            name: str(value)
            for name, value in services[service_name]["environment"].items()
        }
        assert environment["AI_MODEL_FRONTIER"] == ""
        assert environment["AI_MODEL_MATCHING"] == ""
        assert environment["AI_MODEL_DISCOVERY"] == ""

        config = Settings.from_env(environment)
        assert config.ai_model_frontier == "portable-reasoning"
        assert config.ai_model_matching == "portable-reasoning"
        assert config.ai_model_discovery == "portable-reasoning"
        assert config.ai_model_extraction == "portable-triage"
