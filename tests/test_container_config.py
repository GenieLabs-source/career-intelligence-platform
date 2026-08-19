from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TASK_MODEL_NAMES = (
    "AI_MODEL_DEFAULT",
    "AI_MODEL_TRIAGE",
    "AI_MODEL_REASONING",
    "AI_MODEL_FRONTIER",
    "AI_MODEL_EXTRACTION",
    "AI_MODEL_MATCHING",
    "AI_MODEL_SYNTHESIS",
    "AI_MODEL_AUDIT",
    "AI_MODEL_RECRUITER",
    "AI_MODEL_DISCOVERY",
    "AI_MODEL_BEHAVIORAL",
    "AI_MODEL_JOB_GENERATION",
)


def test_compose_uses_settings_model_fallbacks_and_loopback_demo_ports():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    for name in TASK_MODEL_NAMES:
        assert compose.count(f"{name}: ${{{name}:-}}") == 2
    assert "AI_MODEL_" not in "\n".join(
        line for line in compose.splitlines() if ":-claude" in line
    )

    assert '"127.0.0.1:8000:8000"' in compose
    assert '"127.0.0.1:8001:8001"' in compose
    assert '"127.0.0.1:3000:80"' in compose
    assert '"8000:8000"' not in compose
    assert '"8001:8001"' not in compose
    assert '"3000:80"' not in compose


def test_api_images_are_self_contained_for_container_smokes():
    brain = (ROOT / "brain_api/Dockerfile").read_text(encoding="utf-8")
    career = (ROOT / "career_dna_service/Dockerfile").read_text(encoding="utf-8")
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "COPY test_support/ test_support/" in brain
    assert "COPY test_support/ test_support/" in career
    assert "COPY infra/neo4j/init.cypher infra/neo4j/init.cypher" in career
    assert "./infra/neo4j/init.cypher:/app/infra/neo4j/init.cypher" not in compose
    assert '-v "$PWD:/app:ro"' not in readme


def test_ui_is_built_as_an_immutable_container_artifact():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile = (ROOT / "ui/Dockerfile").read_text(encoding="utf-8")
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")

    ui_service = compose.split("  brain_ui:", 1)[1].split("\nvolumes:", 1)[0]
    assert "dockerfile: ui/Dockerfile" in ui_service
    assert "./ui:/usr/share/nginx/html" not in ui_service
    assert "COPY ui/ /usr/share/nginx/html/" in dockerfile
    assert "COPY ui/nginx.conf /etc/nginx/conf.d/default.conf" in dockerfile
    nginx_config = (ROOT / "ui/nginx.conf").read_text(encoding="utf-8")
    assert "Content-Security-Policy \"frame-ancestors 'none'\"" in nginx_config
    assert "X-Frame-Options \"DENY\"" in nginx_config
    assert "!ui/**" in dockerignore


def test_build_context_excludes_environment_file_variants():
    ignored = set((ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines())
    git_ignored = set((ROOT / ".gitignore").read_text(encoding="utf-8").splitlines())

    assert {".env", ".env.*", "**/.env", "**/.env.*"} <= ignored
    assert {".env", ".env.*", "!.env.example"} <= git_ignored


def test_example_environment_has_safe_optional_keys_and_embedding_rate():
    example = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()

    assert "SERPAPI_KEY=" in example
    assert not any(line.startswith("SERPAPI_KEY=") and line != "SERPAPI_KEY=" for line in example)
    assert "EMBEDDING_INPUT_COST_PER_MILLION=0.13" in example


def test_python_312_test_commands_install_both_application_requirements():
    for relative_path in ("README.md", "docs/quickstart.md"):
        contents = (ROOT / relative_path).read_text(encoding="utf-8")
        assert contents.count("uv run --isolated --python 3.12") >= 2
        assert contents.count(
            "--with-requirements brain_api/requirements.txt"
        ) >= 2
        assert contents.count(
            "--with-requirements career_dna_service/requirements.txt"
        ) >= 2
