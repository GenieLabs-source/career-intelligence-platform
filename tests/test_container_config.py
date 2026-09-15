from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TASK_MODEL_NAMES = (
    "AI_MODEL_DEFAULT",
    "AI_MODEL_TRIAGE",
    "AI_MODEL_REASONING",
    "AI_MODEL_FRONTIER",
    "AI_MODEL_EXTRACTION",
    "AI_MODEL_EXTRACTION_REASONING",
    "AI_MODEL_MATCHING",
    "AI_MODEL_SYNTHESIS",
    "AI_MODEL_AUDIT",
    "AI_MODEL_RECRUITER",
    "AI_MODEL_DISCOVERY",
    "AI_MODEL_BEHAVIORAL",
    "AI_MODEL_JOB_GENERATION",
)
OPENROUTER_ENV_NAMES = (
    "OPENROUTER_HTTP_REFERER",
    "OPENROUTER_APP_TITLE",
    "OPENROUTER_DATA_COLLECTION",
    "OPENROUTER_ZDR",
    "OPENROUTER_PROVIDER_ORDER",
    "OPENROUTER_ALLOW_FALLBACKS",
    "OPENROUTER_REQUIRE_PARAMETERS",
)


def test_compose_uses_settings_model_fallbacks_and_loopback_demo_ports():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    for name in TASK_MODEL_NAMES:
        assert compose.count(f"{name}: ${{{name}:-}}") == 2
    assert compose.count("LLM_API_KEY: ${LLM_API_KEY:-}") == 2
    for name in OPENROUTER_ENV_NAMES:
        assert compose.count(f"{name}: ${{{name}") == 2
    assert "AI_MODEL_" not in "\n".join(
        line for line in compose.splitlines() if ":-claude" in line
    )

    assert '"127.0.0.1:8000:8000"' in compose
    assert '"127.0.0.1:8001:8001"' in compose
    assert '"127.0.0.1:3000:80"' in compose
    assert '"8000:8000"' not in compose
    assert '"8001:8001"' not in compose
    assert '"3000:80"' not in compose
    assert "AUTH_JWT_ALGORITHMS: ${AUTH_JWT_ALGORITHMS:-RS256}" in compose
    assert (
        "BRAIN_PRIVILEGED_ROLES: "
        "${BRAIN_PRIVILEGED_ROLES:-brain_admin,career_dna_admin,recruiter}"
    ) in compose


def test_career_dna_compose_auth_inherits_platform_environment_and_auto_selects_policy():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "CAREER_DNA_ENV: ${CAREER_DNA_ENV:-${BRAIN_ENV:-development}}" in compose
    assert "CAREER_DNA_AUTH_POLICY: ${CAREER_DNA_AUTH_POLICY:-}" in compose
    assert compose.count("GOOGLE_CLIENT_ID: ${GOOGLE_CLIENT_ID:-}") == 2


def test_api_images_are_self_contained_for_container_smokes():
    brain = (ROOT / "brain_api/Dockerfile").read_text(encoding="utf-8")
    career = (ROOT / "career_dna_service/Dockerfile").read_text(encoding="utf-8")
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    readme = (ROOT / "README.md").read_text(encoding="utf-8")

    assert "COPY test_support/ test_support/" in brain
    assert "COPY test_support/ test_support/" in career
    assert "COPY memory/ memory/" in brain
    assert "COPY memory/ memory/" in career
    assert "from brain_api.main import app; app.openapi()" in brain
    assert "import brain_api.coaching.memory" in brain
    assert "from career_dna_service.main import app; app.openapi()" in career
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
    assert "Content-Security-Policy " in nginx_config
    assert "frame-ancestors 'none'" in nginx_config
    assert "https://checkout.razorpay.com" in nginx_config
    assert "https://cdn.jsdelivr.net" in nginx_config
    assert "https://api.elevenlabs.io" in nginx_config
    assert "wss://api.elevenlabs.io" in nginx_config
    assert "frame-src https://*.razorpay.com" in nginx_config
    assert "X-Frame-Options \"DENY\"" in nginx_config
    assert "location /api/brain/" in nginx_config
    assert "location /api/career-dna/" in nginx_config
    assert "location /api/voice/" in nginx_config
    assert "voice_agent_service:" in ui_service
    assert "career_dna_service:" in ui_service
    assert "!ui/**" in dockerignore


def test_build_context_excludes_environment_file_variants():
    ignored = set((ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines())
    git_ignored = set((ROOT / ".gitignore").read_text(encoding="utf-8").splitlines())

    assert {".env", ".env.*", "**/.env", "**/.env.*"} <= ignored
    assert "**/*.tfvars" in ignored
    assert "!**/*.tfvars.example" in ignored
    assert {
        "**/.terraform",
        "**/.terraform/**",
        "**/.aws",
        "**/.aws/**",
        "**/*.tfstate",
        "**/*.tfstate.*",
        "**/*.tfplan",
    } <= ignored
    assert {".env", ".env.*", "!.env.example"} <= git_ignored


def test_example_environment_has_safe_optional_keys_and_embedding_rate():
    example = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()

    assert "SERPAPI_KEY=" in example
    assert "LLM_API_KEY=" in example
    assert not any(line.startswith("SERPAPI_KEY=") and line != "SERPAPI_KEY=" for line in example)
    assert not any(line.startswith("LLM_API_KEY=") and line != "LLM_API_KEY=" for line in example)
    assert "EMBEDDING_INPUT_COST_PER_MILLION=0.13" in example
    assert "R2_ENDPOINT=" in example
    assert "R2_REGION=auto" in example
    assert "R2_USE_DEFAULT_CREDENTIAL_CHAIN=false" in example


def test_brain_document_storage_uses_task_role_with_browser_upload_guards():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    ecs = (ROOT / "iac/ecs.tf").read_text(encoding="utf-8")
    iam = (ROOT / "iac/iam.tf").read_text(encoding="utf-8")
    storage = (ROOT / "iac/storage.tf").read_text(encoding="utf-8")
    cloudfront = (ROOT / "iac/cloudfront.tf").read_text(encoding="utf-8")
    nginx = (ROOT / "ui/nginx.conf").read_text(encoding="utf-8")

    assert 'name  = "R2_USE_DEFAULT_CREDENTIAL_CHAIN"' in ecs
    assert 'name  = "R2_REGION"' in ecs
    assert 'value = var.aws_region' in ecs
    assert "R2_ACCESS_KEY_ID" not in ecs
    assert "R2_SECRET_ACCESS_KEY" not in ecs
    assert "R2_ENDPOINT: ${R2_ENDPOINT:-}" in compose
    assert "R2_REGION: ${R2_REGION:-auto}" in compose
    assert (
        "R2_USE_DEFAULT_CREDENTIAL_CHAIN: "
        "${R2_USE_DEFAULT_CREDENTIAL_CHAIN:-false}"
    ) in compose

    for action in (
        "s3:ListBucket",
        "s3:GetObject",
        "s3:PutObject",
        "s3:DeleteObject",
    ):
        assert action in iam

    assert 'resource "aws_s3_bucket_cors_configuration" "documents"' in storage
    assert 'allowed_headers = ["Content-Type"]' in storage
    assert 'allowed_methods = ["GET", "HEAD", "PUT"]' in storage
    assert "allowed_origins = [local.frontend_url]" in storage
    assert 'expose_headers  = ["ETag"]' in storage
    assert "https://s3.${var.aws_region}.amazonaws.com" in cloudfront
    assert "https://s3.ap-south-1.amazonaws.com" in nginx


def test_ecs_centralizes_provider_neutral_config_and_keeps_keys_in_secrets():
    ecs = (ROOT / "iac/ecs.tf").read_text(encoding="utf-8")
    locals_tf = (ROOT / "iac/locals.tf").read_text(encoding="utf-8")
    example = (ROOT / "iac/terraform.tfvars.example").read_text(encoding="utf-8")
    provider_secret = (
        ROOT / "iac/examples/providers-secret.json.example"
    ).read_text(encoding="utf-8")

    assert locals_tf.count('"LLM_API_KEY"') == 2
    assert "OPEN_ROUTER_API_KEY" not in locals_tf
    assert "OPENROUTER_API_KEY" not in locals_tf
    assert "local.ai_environment" in ecs
    for name in TASK_MODEL_NAMES:
        assert ecs.count(f'name  = "{name}"') == 1
    for name in OPENROUTER_ENV_NAMES:
        assert ecs.count(f'name  = "{name}"') == 1
    for name in (
        "AI_PROVIDER",
        "AI_BASE_URL",
        "AI_MODEL_PRICING_JSON",
        "EMBEDDING_PROVIDER",
        "EMBEDDING_BASE_URL",
        "EMBEDDING_MODEL",
        "EMBEDDING_DIMENSIONS",
        "NEO4J_VECTOR_DIMENSIONS",
    ):
        assert ecs.count(f'name  = "{name}"') == 1

    assert 'ai_provider = "openrouter"' in example
    assert 'embedding_provider               = "openrouter"' in example
    assert 'ai_model_triage    = "anthropic/claude-haiku-4.5"' in example
    assert 'ai_model_reasoning = "anthropic/claude-sonnet-4.6"' in example
    assert 'ai_model_frontier  = "anthropic/claude-opus-4.8"' in example
    assert '"LLM_API_KEY": "replace-me"' in provider_secret
    assert "sk-or-" not in example
    assert "sk-or-" not in provider_secret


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


def test_the_csp_header_lets_googles_sign_in_button_style_itself():
    """Two policies apply to this page and the strictest wins.

    signup.html carries a meta CSP that allows accounts.google.com in
    style-src; the CloudFront header did not, so the intersection blocked
    https://accounts.google.com/gsi/style and Google's button rendered
    unstyled on every visit.
    """
    import pathlib

    tf = (
        pathlib.Path(__file__).resolve().parents[1] / "iac" / "cloudfront.tf"
    ).read_text(encoding="utf-8")
    style_src = tf.split("style-src", 1)[1].split(";", 1)[0]

    assert "https://accounts.google.com" in style_src
