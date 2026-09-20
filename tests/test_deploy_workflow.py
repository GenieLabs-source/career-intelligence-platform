from __future__ import annotations

from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = ROOT / ".github" / "workflows" / "deploy.yml"


def _workflow_jobs() -> dict[str, dict]:
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    return workflow["jobs"]


def _needs(job: dict) -> set[str]:
    value = job.get("needs", [])
    if isinstance(value, str):
        return {value}
    return set(value)


def _depends_on(
    jobs: dict[str, dict],
    job_name: str,
    dependency: str,
    seen: set[str] | None = None,
) -> bool:
    direct = _needs(jobs[job_name])
    if dependency in direct:
        return True
    visited = set(seen or ())
    if job_name in visited:
        return False
    visited.add(job_name)
    return any(
        _depends_on(jobs, parent, dependency, visited)
        for parent in direct
        if parent in jobs
    )


def _run_scripts(job: dict) -> str:
    return "\n".join(
        str(step.get("run", ""))
        for step in job.get("steps", [])
    )


def test_release_builds_wait_for_the_python_312_test_gate():
    jobs = _workflow_jobs()
    gate = jobs["test"]
    gate_scripts = _run_scripts(gate)

    assert _depends_on(jobs, "build-and-push", "test")
    assert "astral-sh/setup-uv@" in "\n".join(
        str(step.get("uses", ""))
        for step in gate["steps"]
    )
    assert "uv run --isolated --python 3.12" in gate_scripts
    assert "--with-requirements brain_api/requirements.txt" in gate_scripts
    assert "--with-requirements career_dna_service/requirements.txt" in gate_scripts
    assert "python -m pytest -q" in gate_scripts
    assert "--ignore-glob='*browser*'" in gate_scripts
    assert gate["steps"][-1]["env"] == {
        "PYTHONDONTWRITEBYTECODE": "1",
        "RUN_AI_GATEWAY_INTEGRATION": "1",
        "RUN_AI_SERVICE_INTEGRATION": "1",
    }


def test_release_builds_wait_for_the_chromium_product_smoke_gate():
    jobs = _workflow_jobs()
    gate = jobs["browser-test"]
    gate_scripts = _run_scripts(gate)
    browser_step = next(
        step
        for step in gate["steps"]
        if step.get("name") == "Run critical product browser tests"
    )

    assert _depends_on(jobs, "build-and-push", "browser-test")
    assert gate["timeout-minutes"] == 15
    assert "python -m playwright install --with-deps chromium" in gate_scripts
    assert "--with playwright==1.61.0" in gate_scripts
    assert "--with pytest-asyncio==0.24.0" in browser_step["run"]
    assert "python -m pytest -q" in browser_step["run"]
    assert "tests/test_starity_browser.py" in browser_step["run"]
    assert "tests/test_starity_mobile_browser.py" in browser_step["run"]
    assert "tests/test_product_coach_pricing_reliability.py" in browser_step["run"]
    assert "tests/test_product_hardening_browser.py" in browser_step["run"]
    assert browser_step["env"] == {
        "PYTHONDONTWRITEBYTECODE": "1",
        "RUN_BROWSER_TESTS": "1",
    }


def test_release_tag_and_latest_alias_follow_public_api_verification():
    jobs = _workflow_jobs()
    version_scripts = _run_scripts(jobs["version"])
    build_scripts = _run_scripts(jobs["build-and-push"])
    deploy_scripts = _run_scripts(jobs["deploy"])
    promote_scripts = _run_scripts(jobs["promote"])
    release_scripts = _run_scripts(jobs["release"])

    assert "git tag -a" not in version_scripts
    assert "git push origin" not in version_scripts
    assert ":latest" not in build_scripts

    assert "$SERVICE_BASE_URL/ready" in deploy_scripts
    assert "$SERVICE_BASE_URL/openapi.json" in deploy_scripts
    assert '.status == "ready" and .service == $service' in deploy_scripts
    assert '.openapi | type == "string"' in deploy_scripts
    assert '.paths | length > 0' in deploy_scripts

    assert _depends_on(jobs, "promote", "deploy")
    assert _depends_on(jobs, "promote", "frontend")
    assert "aws ecr put-image" in promote_scripts
    assert 'for alias_tag in "$RELEASE_IMAGE_TAG" latest' in promote_scripts
    assert "aws ecr describe-images" in promote_scripts
    assert _depends_on(jobs, "release", "deploy")
    assert _depends_on(jobs, "release", "frontend")
    assert 'git tag -a "v$RELEASE_TAG"' in release_scripts
    assert 'git push origin "v$RELEASE_TAG"' in release_scripts


def test_candidate_images_use_unique_run_tags_until_verification():
    jobs = _workflow_jobs()
    version = jobs["version"]
    version_scripts = _run_scripts(version)
    build = next(
        step
        for step in jobs["build-and-push"]["steps"]
        if step.get("name") == "Build and push Docker image"
    )
    update = next(
        step
        for step in jobs["deploy"]["steps"]
        if step.get("name") == "Update image in task definition"
    )
    promote = next(
        step
        for step in jobs["promote"]["steps"]
        if step.get("name") == "Promote every candidate to release aliases"
    )

    assert version["outputs"]["candidate_image_tag"] == (
        "${{ steps.bump.outputs.candidate_image_tag }}"
    )
    assert "${GITHUB_SHA}-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}" in version_scripts
    assert build["env"]["IMAGE_TAG"] == (
        "${{ needs.version.outputs.candidate_image_tag }}"
    )
    assert update["env"]["IMAGE_TAG"] == (
        "${{ needs.version.outputs.candidate_image_tag }}"
    )
    assert jobs["promote"]["env"] == {
        "DEPLOY_SERVICES": "${{ needs.service-matrix.outputs.deploy }}",
        "CANDIDATE_IMAGE_TAG": (
            "${{ needs.version.outputs.candidate_image_tag }}"
        ),
        "RELEASE_IMAGE_TAG": "${{ needs.version.outputs.new_tag }}",
    }
    assert '"imageTag=$CANDIDATE_IMAGE_TAG"' in promote["run"]
    assert 'for alias_tag in "$RELEASE_IMAGE_TAG" latest' in promote["run"]
    assert "aws ecr put-image" in promote["run"]


def test_deployment_snapshots_live_revision_and_uses_latest_family_candidate():
    jobs = _workflow_jobs()
    snapshot = jobs["snapshot"]
    deploy = jobs["deploy"]
    snapshot_scripts = _run_scripts(snapshot)
    scripts = _run_scripts(deploy)
    step_names = [str(step.get("name", "")) for step in deploy["steps"]]
    snapshot_upload = next(
        step
        for step in snapshot["steps"]
        if step.get("name") == "Save running task definition"
    )
    deploy_download = next(
        step
        for step in deploy["steps"]
        if step.get("name") == "Load pre-deploy task definition"
    )
    revision_check = next(
        step
        for step in deploy["steps"]
        if step.get("name") == "Confirm requested revision is primary"
    )
    verification = next(
        step
        for step in deploy["steps"]
        if str(step.get("name", "")).startswith("Verify ")
    )
    rollout_rollback = next(
        step
        for step in deploy["steps"]
        if step.get("name") == "Roll back failed ECS rollout"
    )

    assert _depends_on(jobs, "snapshot", "build-and-push")
    assert _depends_on(jobs, "deploy", "snapshot")
    assert "aws ecs describe-services" in snapshot_scripts
    assert "--query 'services[0].taskDefinition'" in snapshot_scripts
    assert 'printf \'%s\\n\' "$PRIOR_TASK_DEFINITION"' in snapshot_scripts
    assert snapshot_upload["uses"] == "actions/upload-artifact@v7"
    assert deploy_download["uses"] == "actions/download-artifact@v8"
    assert snapshot_upload["with"]["name"] == deploy_download["with"]["name"]
    assert (
        snapshot_upload["with"]["name"]
        == (
            "prior-task-definition-${{ github.run_id }}-"
            "${{ matrix.service.name }}"
        )
    )
    assert snapshot_upload["with"]["overwrite"] is True
    assert "runAttempt" in snapshot_scripts
    assert "choose Re-run all jobs" in scripts
    assert 'IFS= read -r CURRENT_TASK_DEF < "$RUNNER_TEMP/prior-task-definition/prior-task-definition.txt"' in scripts
    assert 'prior_arn=$CURRENT_TASK_DEF' in scripts
    assert 'TASK_FAMILY_WITH_REVISION="${CURRENT_TASK_DEF##*/}"' in scripts
    assert 'TASK_FAMILY="${TASK_FAMILY_WITH_REVISION%:*}"' in scripts
    assert '--task-definition "$TASK_FAMILY"' in scripts
    assert '--task-definition "$CURRENT_TASK_DEF"' not in scripts
    assert 'candidate_base_arn=$CANDIDATE_BASE_ARN' in scripts
    assert step_names.index("Wait for deployment stability") < step_names.index(
        "Confirm requested revision is primary"
    ) < step_names.index("Roll back failed ECS rollout") < next(
        index
        for index, name in enumerate(step_names)
        if name.startswith("Verify ")
    )
    assert revision_check["env"]["EXPECTED_TASK_DEFINITION"] == (
        "${{ steps.register.outputs.arn }}"
    )
    assert ".taskDefinition // empty" in scripts
    assert '.status == "PRIMARY"' in scripts
    assert '"$ACTIVE_TASK_DEFINITION" != "$EXPECTED_TASK_DEFINITION"' in scripts
    assert '"$PRIMARY_ROLLOUT_STATE" != "COMPLETED"' in scripts
    assert "failure()" in rollout_rollback["if"]
    assert "steps.task-def.outputs.prior_arn != ''" in rollout_rollback["if"]
    assert rollout_rollback["env"]["PRIOR_TASK_DEFINITION"] == (
        "${{ steps.task-def.outputs.prior_arn }}"
    )
    assert verification["env"]["PRIOR_TASK_DEFINITION"] == (
        "${{ steps.task-def.outputs.prior_arn }}"
    )
    assert verification["run"].count("--connect-timeout 5") == 2
    assert verification["run"].count("--max-time 15") == 2
    assert '--task-definition "$PRIOR_TASK_DEFINITION"' in scripts
    assert 'aws ecs wait services-stable' in scripts
    assert 'Rollback to $PRIOR_TASK_DEFINITION stabilized' in scripts


def test_failed_matrix_deploy_restores_every_service_before_promotion():
    jobs = _workflow_jobs()
    snapshot = jobs["snapshot"]
    deploy = jobs["deploy"]
    rollback = jobs["rollback"]
    promote = jobs["promote"]
    release = jobs["release"]
    rollback_scripts = _run_scripts(rollback)
    rollback_download = next(
        step
        for step in rollback["steps"]
        if step.get("name") == "Load pre-deploy task definition"
    )
    snapshot_upload = next(
        step
        for step in snapshot["steps"]
        if step.get("name") == "Save running task definition"
    )

    deploy_matrix = deploy["strategy"]["matrix"]["service"]
    assert snapshot["strategy"]["fail-fast"] is False
    assert deploy["strategy"]["fail-fast"] is False
    assert deploy["strategy"]["max-parallel"] == 1
    assert rollback["strategy"]["fail-fast"] is False
    assert snapshot["strategy"]["matrix"]["service"] == deploy_matrix
    assert rollback["strategy"]["matrix"]["service"] == deploy_matrix

    assert _needs(rollback) == {
        "service-matrix",
        "snapshot",
        "deploy",
        "frontend-snapshot",
        "frontend",
        "ecr-snapshot",
        "promote",
        "release",
        "promote-rollback",
        "frontend-rollback",
    }
    rollback_condition = str(rollback["if"])
    assert "always()" in rollback_condition
    assert "needs.snapshot.result == 'success'" in rollback_condition
    assert "needs.deploy.result == 'failure'" in rollback_condition
    assert "needs.deploy.result == 'cancelled'" in rollback_condition
    assert "needs.frontend-snapshot.result == 'failure'" in rollback_condition
    assert "needs.frontend-snapshot.result == 'cancelled'" in rollback_condition
    assert "needs.frontend.result == 'failure'" in rollback_condition
    assert "needs.frontend.result == 'cancelled'" in rollback_condition

    assert rollback_download["uses"] == "actions/download-artifact@v8"
    assert rollback_download["with"]["name"] == snapshot_upload["with"]["name"]
    assert 'IFS= read -r PRIOR_TASK_DEFINITION < "$RUNNER_TEMP/prior-task-definition/prior-task-definition.txt"' in rollback_scripts
    assert '--task-definition "$PRIOR_TASK_DEFINITION"' in rollback_scripts
    assert "aws ecs wait services-stable" in rollback_scripts
    assert '"$ACTIVE_TASK_DEFINITION" != "$PRIOR_TASK_DEFINITION"' in rollback_scripts
    assert '"$PRIMARY_ROLLOUT_STATE" != "COMPLETED"' in rollback_scripts

    # A failed or cancelled deploy skips promotion through its direct `needs`;
    # the always-run rollback remains an independent compensating path.
    assert "deploy" in _needs(promote)
    assert "frontend" in _needs(promote)
    assert "rollback" not in _needs(promote)
    assert _depends_on(jobs, "release", "promote")
    assert _depends_on(jobs, "release", "deploy")


def test_frontend_publish_is_validated_probed_and_release_gated():
    jobs = _workflow_jobs()
    frontend = jobs["frontend"]
    frontend_snapshot = jobs["frontend-snapshot"]
    frontend_rollback = jobs["frontend-rollback"]
    scripts = _run_scripts(frontend)
    snapshot_scripts = _run_scripts(frontend_snapshot)
    frontend_rollback_scripts = _run_scripts(frontend_rollback)
    rollback_condition = str(jobs["rollback"]["if"])

    assert _needs(frontend_snapshot) == {"deploy"}
    assert _needs(frontend) == {"frontend-snapshot"}
    assert frontend["timeout-minutes"] == 20
    assert frontend["env"] == {
        "FRONTEND_BUCKET": "${{ vars.FRONTEND_BUCKET }}",
        "CLOUDFRONT_DISTRIBUTION_ID": (
            "${{ vars.CLOUDFRONT_DISTRIBUTION_ID }}"
        ),
    }
    assert frontend_snapshot["env"] == frontend["env"]
    assert "actions/download-artifact@v8" in "\n".join(
        str(step.get("uses", "")) for step in frontend["steps"]
    )
    assert "github.run_id" in "\n".join(
        str(step.get("with", {}).get("name", ""))
        for step in frontend["steps"] + frontend_snapshot["steps"]
    )
    assert "Frontend repository variables changed" in scripts
    assert "aws s3api head-bucket" in snapshot_scripts
    assert '--expected-bucket-owner "$AWS_ACCOUNT_ID"' in snapshot_scripts
    assert '"$VERSIONING_STATUS" != "Enabled"' in snapshot_scripts
    assert "aws cloudfront get-distribution" in snapshot_scripts
    assert 'select(.Id == "frontend-s3")' in snapshot_scripts
    assert '"$ORIGIN_DOMAIN" != "$EXPECTED_ORIGIN"' in snapshot_scripts
    assert "aws s3api list-object-versions" in snapshot_scripts

    for excluded in (
        "--exclude 'Dockerfile'",
        "--exclude 'nginx.conf'",
        "--exclude 'serve.py'",
        "--exclude '__pycache__/'",
        "--exclude '*.pyc'",
        "--exclude '.DS_Store'",
    ):
        assert excluded in scripts
    assert "aws s3api put-object" in scripts
    assert "--cache-control 'no-cache'" in scripts
    assert "aws s3api delete-object" in scripts
    assert "record_created_version" in scripts
    assert "frontend-created-versions-${{ github.run_id }}" in "\n".join(
        str(step.get("with", {}).get("name", "")) for step in frontend["steps"]
    )

    assert "aws cloudfront create-invalidation" in scripts
    assert "aws cloudfront wait invalidation-completed" in scripts
    assert scripts.count("--connect-timeout 5 --max-time 30") == 1
    assert 'verify_frontend_file "/" "ui/landing/index.html"' in scripts
    assert 'verify_frontend_file "/starity-api.js" "ui/starity-api.js"' in scripts
    assert (
        'verify_frontend_file "/product/signup.html" "ui/product/signup.html"'
        in scripts
    )
    assert (
        'verify_frontend_file "/product/resume.html" "ui/product/resume.html"'
        in scripts
    )
    assert (
        "for key in landing/index.html starity-api.js "
        "product/signup.html product/resume.html"
    ) in scripts
    assert "cmp --silent" in scripts

    assert _needs(frontend_rollback) == {
        "frontend-snapshot",
        "frontend",
        "ecr-snapshot",
        "promote",
        "release",
        "promote-rollback",
    }
    assert "always()" in str(frontend_rollback["if"])
    assert "needs.frontend.result == 'failure'" in str(frontend_rollback["if"])
    assert "actions/download-artifact@v8" in "\n".join(
        str(step.get("uses", "")) for step in frontend_rollback["steps"]
    )
    assert "aws s3api list-object-versions" in frontend_rollback_scripts
    assert ".createdVersions[]" in frontend_rollback_scripts
    assert '--version-id "$version_id"' in frontend_rollback_scripts
    assert "DeleteMarkers" in frontend_rollback_scripts
    assert "One or more versions created by this run still exist" in frontend_rollback_scripts
    assert "aws cloudfront wait invalidation-completed" in frontend_rollback_scripts

    assert "needs.frontend.result == 'failure'" in rollback_condition
    assert "frontend-rollback" in _needs(jobs["rollback"])
    assert _depends_on(jobs, "promote", "frontend")
    assert _depends_on(jobs, "release", "frontend")


def test_ecr_alias_promotion_is_coordinated_and_compensating():
    jobs = _workflow_jobs()
    snapshot = jobs["ecr-snapshot"]
    promote = jobs["promote"]
    rollback = jobs["promote-rollback"]
    snapshot_scripts = _run_scripts(snapshot)
    promote_scripts = _run_scripts(promote)
    rollback_scripts = _run_scripts(rollback)

    assert snapshot["timeout-minutes"] == 10
    assert promote["timeout-minutes"] == 10
    assert rollback["timeout-minutes"] == 10
    assert _depends_on(jobs, "ecr-snapshot", "frontend")
    assert _depends_on(jobs, "promote", "ecr-snapshot")
    assert "strategy" not in promote
    assert snapshot["env"]["DEPLOY_SERVICES"] == (
        "${{ needs.service-matrix.outputs.deploy }}"
    )
    assert "batch-get-image" in snapshot_scripts
    assert "EXPECTED_ECR_REGISTRY" in snapshot_scripts
    assert "imageManifest" in snapshot_scripts
    assert "present: false" in snapshot_scripts
    assert "actions/upload-artifact@v7" in "\n".join(
        str(step.get("uses", "")) for step in snapshot["steps"]
    )
    assert "github.run_id" in "\n".join(
        str(step.get("with", {}).get("name", ""))
        for step in snapshot["steps"] + promote["steps"] + rollback["steps"]
    )

    assert 'done < <(jq -c \'.[]\' <<< "$DEPLOY_SERVICES")' in promote_scripts
    assert 'for alias_tag in "$RELEASE_IMAGE_TAG" latest' in promote_scripts
    assert "aws ecr put-image" in promote_scripts
    assert "aws ecr describe-images" in promote_scripts

    assert _needs(rollback) == {
        "version",
        "service-matrix",
        "ecr-snapshot",
        "promote",
        "release",
    }
    rollback_condition = str(rollback["if"])
    assert "always()" in rollback_condition
    assert "needs.promote.result == 'failure'" in rollback_condition
    assert "needs.promote.result == 'cancelled'" in rollback_condition
    assert "needs.release.result == 'failure'" in rollback_condition
    assert "actions/download-artifact@v8" in "\n".join(
        str(step.get("uses", "")) for step in rollback["steps"]
    )
    assert "aws ecr put-image" in rollback_scripts
    assert "aws ecr batch-delete-image" in rollback_scripts
    assert "valid_alias_response()" in rollback_scripts
    assert '(.present | type) == "boolean"' in rollback_scripts
    assert 'done < <(jq -c \'.[]\' <<< "$DEPLOY_SERVICES")' in rollback_scripts
    assert "promote" in _needs(jobs["release"])
    assert "promote-rollback" not in _needs(jobs["release"])


def test_deployment_matrix_exposes_each_public_readiness_identity():
    scripts = _run_scripts(_workflow_jobs()["service-matrix"])

    for public_path, ready_service in (
        ("/api/brain", "brain_api"),
        ("/api/career-dna", "career_dna"),
        ("/api/voice", "voice_agent_service"),
    ):
        assert f'"public_path":"{public_path}"' in scripts
        assert f'"ready_service":"{ready_service}"' in scripts


def test_enabling_voice_service_reconciles_a_zero_desired_count():
    jobs = _workflow_jobs()
    matrix_scripts = _run_scripts(jobs["service-matrix"])
    deploy = jobs["deploy"]
    update = next(
        step
        for step in deploy["steps"]
        if step.get("name") == "Update ECS service"
    )
    revision_check = next(
        step
        for step in deploy["steps"]
        if step.get("name") == "Confirm requested revision is primary"
    )

    assert '"name":"brain-api"' in matrix_scripts
    assert '"name":"career-dna"' in matrix_scripts
    assert matrix_scripts.count('"ensure_nonzero_desired_count":false') == 2
    assert (
        '"name":"voice-agent","ecr_var":"ECR_VOICE_AGENT",'
        '"ecs_service":"voice-agent","public_path":"/api/voice",'
        '"ready_service":"voice_agent_service",'
        '"ensure_nonzero_desired_count":true'
    ) in matrix_scripts

    assert update["env"]["ENSURE_NONZERO_DESIRED_COUNT"] == (
        "${{ matrix.service.ensure_nonzero_desired_count }}"
    )
    assert "aws ecs describe-services" in update["run"]
    assert "--query 'services[0].desiredCount'" in update["run"]
    assert 'type == "number" and floor == . and . >= 0' in update["run"]
    assert '[[ "$CURRENT_DESIRED_COUNT" == "0" ]]' in update["run"]
    assert "UPDATE_ARGS+=(--desired-count 1)" in update["run"]
    assert 'aws ecs update-service "${UPDATE_ARGS[@]}"' in update["run"]

    assert revision_check["env"]["ENSURE_NONZERO_DESIRED_COUNT"] == (
        "${{ matrix.service.ensure_nonzero_desired_count }}"
    )
    assert '.desiredCount // "missing"' in revision_check["run"]
    assert '[[ "$ENSURE_NONZERO_DESIRED_COUNT" == "true"' in (
        revision_check["run"]
    )
    assert '.desiredCount | type == "number" and floor == . and . >= 1' in (
        revision_check["run"]
    )


def test_terraform_does_not_roll_back_ci_task_definition_revisions():
    terraform = (ROOT / "iac" / "ecs.tf").read_text(encoding="utf-8")
    service = terraform.split(
        'resource "aws_ecs_service" "service" {',
        1,
    )[1].split("\nresource ", 1)[0]

    assert "ignore_changes = [desired_count, task_definition]" in service


def test_cloudfront_enforces_the_production_content_security_policy():
    terraform = (ROOT / "iac" / "cloudfront.tf").read_text(encoding="utf-8")
    policy = terraform.split(
        'resource "aws_cloudfront_response_headers_policy" "security" {',
        1,
    )[1].split('\nresource "aws_cloudfront_distribution" "app" {', 1)[0]
    distribution = terraform.split(
        'resource "aws_cloudfront_distribution" "app" {',
        1,
    )[1].split('\ndata "aws_iam_policy_document" "frontend_bucket" {', 1)[0]

    assert "content_security_policy {" in policy
    assert "override                = true" in policy
    for directive in (
        "default-src 'self'",
        "base-uri 'self'",
        "object-src 'none'",
        "form-action 'self'",
        "frame-ancestors 'none'",
        "worker-src 'self' blob:",
    ):
        assert directive in policy

    for required_origin in (
        "https://accounts.google.com",
        "https://checkout.razorpay.com",
        "https://cdn.jsdelivr.net",
        "https://api.elevenlabs.io",
        "wss://api.elevenlabs.io",
    ):
        assert required_origin in policy

    assert "localhost" not in policy
    assert "127.0.0.1" not in policy
    assert distribution.count(
        "response_headers_policy_id = aws_cloudfront_response_headers_policy.security.id"
    ) == 2
