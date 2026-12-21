"""Regression checks for migration-first production publication."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml


WORKFLOW = Path(__file__).resolve().parents[3] / ".github/workflows/deploy-prod.yml"
DEV_WORKFLOW = Path(__file__).resolve().parents[3] / ".github/workflows/deploy-dev.yml"
BUILD_WORKFLOW = (
    Path(__file__).resolve().parents[3] / ".github/workflows/build-images.yml"
)
INFRA_TEMPLATE = Path(__file__).resolve().parents[3] / "infra/main.bicep"
CONTAINERAPPS_TEMPLATE = (
    Path(__file__).resolve().parents[3] / "infra/modules/containerapps.bicep"
)
VERIFY_SCRIPT = (
    Path(__file__).resolve().parents[3] / "scripts/verify-containerapp-deployment.sh"
)
RESOLVE_SCRIPT = (
    Path(__file__).resolve().parents[3] / "scripts/resolve-backend-image.sh"
)


@pytest.mark.parametrize(
    "publication_job",
    ["deploy-infrastructure", "update-container-app", "deploy-frontend"],
)
@pytest.mark.parametrize("migration_result", ["failure", "cancelled", "skipped"])
def test_given_unsuccessful_migration_then_no_publication_path(
    publication_job: str, migration_result: str
) -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    jobs = workflow["jobs"]
    outcomes = {
        "run-migrations": migration_result,
        "resolve-image": "success",
    }
    pending = set(jobs) - outcomes.keys()
    while pending:
        ready = []
        for name in pending:
            needs = jobs[name].get("needs", [])
            dependencies = [needs] if isinstance(needs, str) else needs
            if all(dependency in outcomes for dependency in dependencies):
                assert "if" not in jobs[name], (
                    "Publication must use default success gate"
                )
                outcomes[name] = (
                    "success"
                    if all(
                        outcomes[dependency] == "success" for dependency in dependencies
                    )
                    else "skipped"
                )
                ready.append(name)
        assert ready, "Deployment dependencies must be acyclic"
        pending.difference_update(ready)
    assert outcomes[publication_job] == "skipped"


def test_given_migration_gate_then_existing_vault_and_trigger_are_preserved() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    jobs = workflow["jobs"]
    migration = jobs["run-migrations"]
    assert migration["needs"] == "resolve-image"
    assert "run-migrations" in jobs["deploy-infrastructure"]["needs"]
    assert "workflow_dispatch" in jobs["resolve-image"]["if"]
    assert "workflow_run.conclusion == 'success'" in jobs["resolve-image"]["if"]
    assert migration["environment"] == "prod"
    assert migration["permissions"]["id-token"] == "write"
    secret_step = next(
        step for step in migration["steps"] if step.get("id") == "secrets"
    )
    assert (
        '--vault-name "ppkv${DEPLOY_ENV}${AZURE_UNIQUE_SUFFIX}"' in secret_step["run"]
    )
    assert "::add-mask::$DB_CONNECTION" in secret_step["run"]
    assert "needs.deploy-infrastructure" not in secret_step["run"]
    assert workflow["env"]["AZURE_UNIQUE_SUFFIX"] == "prod001"
    assert any("upgrade head" in step.get("run", "") for step in migration["steps"])


def test_production_image_preflight_limits_manual_dispatch_to_production() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text())
    assert workflow[True]["workflow_run"]["branches"] == ["production"]
    assert " ".join(workflow["jobs"]["resolve-image"]["if"].split()) == (
        "(github.event_name == 'workflow_dispatch' && "
        "github.ref == 'refs/heads/production') || "
        "(github.event_name == 'workflow_run' && "
        "github.event.workflow_run.conclusion == 'success')"
    )


@pytest.mark.parametrize(
    ("source", "valid"),
    [
        ("ancestor", True),
        ("production", True),
        ("other", False),
        ("future", False),
        ("missing", False),
        ("invalid", False),
        ("missing_ref", False),
    ],
)
def test_production_source_must_be_in_production_history(
    tmp_path: Path, source: str, valid: bool
) -> None:
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["resolve-image"]["steps"]
    checkout = next(step for step in steps if step["name"] == "Checkout code")
    check = next(
        step
        for step in steps
        if step["name"] == "Verify source commit is in production history"
    )
    image = next(step for step in steps if step.get("id") == "backend-image")
    assert checkout["with"]["fetch-depth"] == 0
    assert check["env"]["SOURCE_COMMIT"] == image["env"]["IMAGE_SHA"]
    assert steps.index(checkout) < steps.index(check) < steps.index(image)
    assert steps.index(check) < next(
        i for i, step in enumerate(steps) if step["name"] == "Log in to Azure"
    )

    def git(*args: str) -> str:
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                *args,
            ],
            cwd=tmp_path,
            text=True,
        ).strip()

    git("init", "-q")
    tree = git("write-tree")
    ancestor = git("commit-tree", tree, "-m", "ancestor")
    production = git("commit-tree", tree, "-p", ancestor, "-m", "production")
    other = git("commit-tree", tree, "-p", ancestor, "-m", "other")
    future = git("commit-tree", tree, "-p", production, "-m", "future")
    if source != "missing_ref":
        git("update-ref", "refs/remotes/origin/production", production)
    commit = {
        "ancestor": ancestor,
        "production": production,
        "other": other,
        "future": future,
        "missing": "a" * 40,
        "invalid": "--help",
        "missing_ref": ancestor,
    }[source]
    result = subprocess.run(
        ["bash", "-c", check["run"]],
        cwd=tmp_path,
        env=os.environ | {"SOURCE_COMMIT": commit},
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == valid
    if not valid:
        assert "must be an ancestor of production" in result.stdout


@pytest.mark.parametrize("workflow_path", [WORKFLOW, DEV_WORKFLOW])
def test_image_preflight_failure_blocks_migrations_and_deployment(
    workflow_path: Path,
) -> None:
    jobs = yaml.safe_load(workflow_path.read_text())["jobs"]
    for name in ("run-migrations", "deploy-infrastructure"):
        job = jobs[name]
        needs = job["needs"]
        dependencies = [needs] if isinstance(needs, str) else needs
        assert "resolve-image" in dependencies
        assert "if" not in job


@pytest.mark.parametrize(
    ("workflow_path", "environment"), [(WORKFLOW, "prod"), (DEV_WORKFLOW, "dev")]
)
def test_given_build_then_deploy_uses_its_digest_and_verifies_identity(
    workflow_path: Path, environment: str
) -> None:
    workflow_text = workflow_path.read_text()
    workflow = yaml.safe_load(workflow_text)
    infrastructure_steps = workflow["jobs"]["deploy-infrastructure"]["steps"]
    deploy_step = next(
        step for step in infrastructure_steps if step.get("id") == "deploy"
    )
    preflight = workflow["jobs"]["resolve-image"]
    image_step = next(
        step for step in preflight["steps"] if step.get("id") == "backend-image"
    )
    verification_step = next(
        step
        for step in workflow["jobs"]["update-container-app"]["steps"]
        if step.get("name")
        == "Verify new revision, digest, traffic, and build identity"
    )

    assert "workflow_run" in workflow[True]
    assert (
        "backend-image-${{ github.event.workflow_run.head_sha }}-"
        "${{ github.event.workflow_run.run_attempt }}" in workflow_text
    )
    assert workflow[True]["workflow_dispatch"]["inputs"]["image_digest"]["required"]
    assert workflow[True]["workflow_dispatch"]["inputs"]["source_commit"]["required"]
    assert "resolve-image" in workflow["jobs"]["run-migrations"]["needs"]
    assert "resolve-image" in workflow["jobs"]["deploy-infrastructure"]["needs"]
    assert "workflow_run.head_sha" in image_step["env"]["IMAGE_SHA"]
    assert "inputs.source_commit" in image_step["env"]["IMAGE_SHA"]
    assert image_step["run"] == "bash scripts/resolve-backend-image.sh"
    migration_checkout = next(
        step
        for step in workflow["jobs"]["run-migrations"]["steps"]
        if step.get("name") in {"Checkout code", "Checkout selected release source"}
    )
    assert migration_checkout["with"]["ref"] == (
        "${{ needs.resolve-image.outputs.commit-sha }}"
    )
    frontend = workflow["jobs"]["deploy-frontend"]
    assert "resolve-image" in frontend["needs"]
    source_checkout = next(
        step
        for step in frontend["steps"]
        if step.get("name") == "Checkout selected release source"
    )
    assert (
        source_checkout["with"]["ref"]
        == "${{ needs.resolve-image.outputs.commit-sha }}"
    )
    assert source_checkout["with"]["path"] == "release-source"
    automation_checkout = next(
        step for step in preflight["steps"] if step.get("name") == "Checkout code"
    )
    assert "github.sha" in automation_checkout["with"]["ref"]
    assert (
        deploy_step["env"]["BACKEND_IMAGE"]
        == "${{ secrets.ACR_LOGIN_SERVER }}/pantrypilot-backend@"
        "${{ needs.resolve-image.outputs.digest }}"
    )
    assert deploy_step["env"]["BACKEND_REVISION_SUFFIX"] == (
        "${{ needs.resolve-image.outputs.revision-suffix }}"
    )
    assert preflight["outputs"]["digest"] == "${{ steps.backend-image.outputs.digest }}"
    assert verification_step["env"]["EXPECTED_IMAGE"] == (
        "${{ secrets.ACR_LOGIN_SERVER }}/pantrypilot-backend@"
        "${{ needs.resolve-image.outputs.digest }}"
    )
    assert verification_step["run"] == "bash scripts/verify-containerapp-deployment.sh"
    assert "Checkout deployment verification script" in workflow_text
    assert f":{environment}" not in workflow_text


@pytest.fixture
def image_env(tmp_path: Path) -> dict[str, str]:
    az = tmp_path / "az"
    az.write_text("#!/usr/bin/env bash\nexit 0\n")
    az.chmod(0o755)
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$*" >> "$TEST_DIR/docker.log"\n'
        'if [[ "$1" == "pull" ]]; then exit "${PULL_STATUS:-0}"; fi\n'
        'if [[ "$1 $2" == "image inspect" ]]; then\n'
        '  if [[ "$4" == *".Config.Labels"* ]]; then\n'
        '    echo "${LABEL_SHA:-$IMAGE_SHA}"\n'
        "  else\n"
        '    jq -cn --arg commit "${BAKED_COMMIT-$IMAGE_SHA}" '
        '--arg version "${BAKED_VERSION-$IMAGE_SHA}" '
        '\'[if $commit == "" then empty else "BUILD_COMMIT_SHA=" + $commit end, '
        'if $version == "" then empty else "IMAGE_VERSION=" + $version end]\'\n'
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        "exit 1\n"
    )
    docker.chmod(0o755)
    return os.environ | {
        "ACR_NAME": "test-registry",
        "ACR_LOGIN_SERVER": "test.azurecr.io",
        "EVENT_NAME": "workflow_run",
        "IMAGE_SHA": "a" * 40,
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_RUN_NUMBER": "123",
        "GITHUB_RUN_ATTEMPT": "1",
        "BUILD_RUN_ID": "456",
        "BUILD_RUN_ATTEMPT": "2",
        "TEST_DIR": str(tmp_path),
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
    }


def test_image_artifact_is_pinned_and_reruns_get_distinct_suffixes(
    tmp_path: Path, image_env: dict[str, str]
) -> None:
    artifact = tmp_path / "backend-image" / "backend-image.json"
    artifact.parent.mkdir()
    digest = "sha256:" + "b" * 64
    artifact.write_text(
        json.dumps(
            {
                "commit_sha": "a" * 40,
                "digest": digest,
                "run_id": "456",
                "run_attempt": "2",
            }
        )
    )

    for attempt in ("1", "2"):
        image_env["GITHUB_RUN_ATTEMPT"] = attempt
        subprocess.run(["bash", str(RESOLVE_SCRIPT)], env=image_env, check=True)
    lines = (tmp_path / "output").read_text().splitlines()
    assert lines == [
        "commit-sha=" + "a" * 40,
        f"digest={digest}",
        "revision-suffix=sha-aaaaaaaaaaaa-123-1",
        "commit-sha=" + "a" * 40,
        f"digest={digest}",
        "revision-suffix=sha-aaaaaaaaaaaa-123-2",
    ]


@pytest.mark.parametrize(
    ("artifact_sha", "digest", "error"),
    [
        ("c" * 40, "sha256:" + "b" * 64, "artifact does not match"),
        ("a" * 40, "invalid", "No valid immutable image digest"),
    ],
)
def test_image_artifact_rejects_mismatched_sha_or_invalid_digest(
    tmp_path: Path,
    image_env: dict[str, str],
    artifact_sha: str,
    digest: str,
    error: str,
) -> None:
    artifact = tmp_path / "backend-image" / "backend-image.json"
    artifact.parent.mkdir()
    artifact.write_text(
        json.dumps(
            {
                "commit_sha": artifact_sha,
                "digest": digest,
                "run_id": "456",
                "run_attempt": "2",
            }
        )
    )

    result = subprocess.run(
        ["bash", str(RESOLVE_SCRIPT)], env=image_env, capture_output=True, text=True
    )

    assert result.returncode != 0
    assert error in result.stdout
    assert not (tmp_path / "output").exists()


def test_manual_deploy_requires_exact_digest_and_matching_image_commit(
    tmp_path: Path, image_env: dict[str, str]
) -> None:
    digest = "sha256:" + "b" * 64
    image_env["EVENT_NAME"] = "workflow_dispatch"
    image_env["MANUAL_IMAGE_DIGEST"] = digest

    subprocess.run(["bash", str(RESOLVE_SCRIPT)], env=image_env, check=True)

    assert f"digest={digest}" in (tmp_path / "output").read_text().splitlines()
    assert (
        f"pull --quiet test.azurecr.io/pantrypilot-backend@{digest}"
        in (tmp_path / "docker.log").read_text()
    )


@pytest.mark.parametrize(
    ("digest", "label", "pull_status"),
    [
        ("invalid", "a" * 40, "0"),
        ("sha256:" + "b" * 64, "c" * 40, "0"),
        ("sha256:" + "b" * 64, "a" * 40, "1"),
    ],
)
def test_manual_deploy_rejects_unverifiable_image(
    tmp_path: Path, image_env: dict[str, str], digest: str, label: str, pull_status: str
) -> None:
    image_env.update(
        EVENT_NAME="workflow_dispatch",
        MANUAL_IMAGE_DIGEST=digest,
        LABEL_SHA=label,
        PULL_STATUS=pull_status,
    )
    result = subprocess.run(
        ["bash", str(RESOLVE_SCRIPT)], env=image_env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("event", ["workflow_dispatch", "workflow_run"])
@pytest.mark.parametrize(
    ("commit", "version"),
    [
        ("", ""),
        ("", "a" * 40),
        ("a" * 40, ""),
        ("c" * 40, "a" * 40),
        ("a" * 40, "c" * 40),
    ],
)
def test_image_preflight_rejects_missing_or_mismatched_baked_identity(
    tmp_path: Path, image_env: dict[str, str], event: str, commit: str, version: str
) -> None:
    digest = "sha256:" + "b" * 64
    image_env.update(
        EVENT_NAME=event,
        MANUAL_IMAGE_DIGEST=digest,
        BAKED_COMMIT=commit,
        BAKED_VERSION=version,
    )
    if event == "workflow_run":
        artifact = tmp_path / "backend-image" / "backend-image.json"
        artifact.parent.mkdir()
        artifact.write_text(
            json.dumps(
                {
                    "commit_sha": image_env["IMAGE_SHA"],
                    "digest": digest,
                    "run_id": "456",
                    "run_attempt": "2",
                }
            )
        )

    result = subprocess.run(
        ["bash", str(RESOLVE_SCRIPT)], env=image_env, capture_output=True, text=True
    )

    assert result.returncode != 0
    assert "matching BUILD_COMMIT_SHA and IMAGE_VERSION" in result.stdout
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize(("run_id", "attempt"), [("999", "2"), ("456", "1")])
def test_build_artifact_rejects_other_run_or_attempt(
    tmp_path: Path, image_env: dict[str, str], run_id: str, attempt: str
) -> None:
    artifact = tmp_path / "backend-image" / "backend-image.json"
    artifact.parent.mkdir()
    artifact.write_text(
        json.dumps(
            {
                "commit_sha": "a" * 40,
                "digest": "sha256:" + "b" * 64,
                "run_id": run_id,
                "run_attempt": attempt,
            }
        )
    )
    result = subprocess.run(
        ["bash", str(RESOLVE_SCRIPT)], env=image_env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert not (tmp_path / "output").exists()


def test_given_backend_build_then_publish_full_sha_tag_and_digest_artifact() -> None:
    workflow_text = BUILD_WORKFLOW.read_text()

    assert "type=sha,prefix=,format=long" in workflow_text
    assert "BUILD_COMMIT_SHA=${{ github.sha }}" in workflow_text
    assert "IMAGE_VERSION=${{ github.sha }}" in workflow_text
    assert "IMAGE_DIGEST: ${{ steps.push.outputs.digest }}" in workflow_text
    assert "actions/upload-artifact@v4" in workflow_text
    assert "backend-image-${{ github.sha }}-${{ github.run_attempt }}" in workflow_text
    assert "actions: write" not in workflow_text
    assert "acr purge" not in workflow_text
    assert "type=raw,value=prod" not in workflow_text


def test_build_identity_does_not_invalidate_production_run_layers() -> None:
    dockerfile = (WORKFLOW.parents[2] / "apps/backend/Dockerfile").read_text()
    production = dockerfile.split("FROM python:3.12-slim-bookworm AS production", 1)[1]
    assert production.index("ARG BUILD_COMMIT_SHA") > production.rindex("\nRUN ")
    assert production.index("ARG IMAGE_VERSION") > production.rindex("\nRUN ")


def test_given_bicep_deployment_then_require_digest_image_and_sha_revision_suffix() -> (
    None
):
    template = INFRA_TEMPLATE.read_text()
    containerapps = CONTAINERAPPS_TEMPLATE.read_text()

    assert "param backendImage string" in template
    assert "param backendRevisionSuffix string" in template
    assert "containerImage: backendImage" in template
    assert "revisionSuffix: backendRevisionSuffix" in template
    assert "backendImageTag" not in template
    assert "pantrypilot-backend:prod" not in template
    assert "latestRevision: true" in containerapps
    assert "weight: 100" in containerapps


def test_revision_verification_requires_health_traffic_and_build_identity() -> None:
    script = VERIFY_SCRIPT.read_text()

    assert "az containerapp revision show" in script
    assert "sha256:[0-9a-f]{64}" in script
    assert "az containerapp ingress traffic show" in script
    assert ".weight == 100" in script
    assert "/api/v1/health" in script
    assert "/api/v1/version" in script
    assert "actual_commit" in script
    assert "actual_version" in script


@pytest.fixture
def verifier_env(tmp_path: Path) -> dict[str, str]:
    az = tmp_path / "az"
    az.write_text(
        "#!/usr/bin/env bash\n"
        'case "$1 $2 $3" in\n'
        '  "containerapp show "*)\n'
        '    if [[ "${FAIL_APP:-}" == "always" ]]; then exit 1; fi\n'
        '    if [[ "${FAIL_APP:-}" == "once" && ! -f "$TEST_DIR/app-failed" ]]; then\n'
        '      touch "$TEST_DIR/app-failed"; exit 1; fi\n'
        '    if [[ "${DELAY_READY:-}" == "yes" && '
        '! -f "$TEST_DIR/ready-delayed" ]]; then\n'
        '      touch "$TEST_DIR/ready-delayed"; '
        'jq \'.properties.latestReadyRevisionName="older-revision"\' <<< "$APP_JSON"\n'
        '    else echo "$APP_JSON"; fi ;;\n'
        '  "containerapp revision show")\n'
        '    if [[ "${FAIL_REVISION:-}" == "always" ]]; then exit 1; fi\n'
        '    if [[ "${FAIL_REVISION:-}" == "once" && '
        '! -f "$TEST_DIR/revision-failed" ]]; then\n'
        '      touch "$TEST_DIR/revision-failed"; exit 1; fi\n'
        '    if [[ -f "$TEST_DIR/warmed" ]]; then state=Running\n'
        '    else state="${REV_STATE:-Running}"; fi\n'
        '    jq -cn --arg state "$state" --arg image "${REV_IMAGE:-$EXPECTED_IMAGE}" '
        '\'{properties:{fqdn:"revision.example.test",provisioningState:"Provisioned",'
        'runningState:$state,healthState:"Healthy",'
        'template:{containers:[{name:"pantrypilot-backend",image:$image}]}}}\' ;;\n'
        '  "containerapp ingress traffic") echo "$TRAFFIC_JSON" ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    az.chmod(0o755)
    curl = tmp_path / "curl"
    curl.write_text(
        "#!/usr/bin/env bash\n"
        'echo "$*" >> "$TEST_DIR/curl.log"\n'
        'case "${@: -1}" in\n'
        '  https://revision.example.test/*) touch "$TEST_DIR/warmed"; exit 0 ;;\n'
        "  */api/v1/health)\n"
        '    if [[ "${DEGRADE_ONCE:-}" == "yes" && ! -f "$TEST_DIR/degraded" ]]; then\n'
        '      touch "$TEST_DIR/degraded"; echo \'{"data":{"status":"degraded"}}\'\n'
        '    else echo "$HEALTH_JSON"; fi ;;\n'
        '  */api/v1/version) jq -cn --arg sha "${VERSION_SHA:-$EXPECTED_SHA}" '
        "'{data:{commit_sha:$sha,image_version:$sha}}' ;;\n"
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    curl.chmod(0o755)
    sleep = tmp_path / "sleep"
    sleep.write_text("#!/usr/bin/env bash\nexit 0\n")
    sleep.chmod(0o755)
    return os.environ | {
        "AZURE_RESOURCE_GROUP": "test",
        "CONTAINER_APP_NAME": "backend",
        "BACKEND_URL": "https://backend.example.test",
        "EXPECTED_IMAGE": "test.azurecr.io/pantrypilot-backend@sha256:" + "b" * 64,
        "EXPECTED_SHA": "a" * 40,
        "EXPECTED_SUFFIX": "sha-aaaaaaaaaaaa-123-1",
        "TEST_DIR": str(tmp_path),
        "APP_JSON": json.dumps(
            {
                "properties": {
                    "latestRevisionName": "backend--sha-aaaaaaaaaaaa-123-1",
                    "latestReadyRevisionName": "backend--sha-aaaaaaaaaaaa-123-1",
                }
            }
        ),
        "TRAFFIC_JSON": '[{"latestRevision":true,"weight":100}]',
        "HEALTH_JSON": '{"data":{"status":"healthy"}}',
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
    }


@pytest.mark.parametrize("state", ["Running", "RunningAtMaxScale", "ScaledToZero"])
def test_verifier_accepts_ready_or_warmed_revision(
    tmp_path: Path, verifier_env: dict[str, str], state: str
) -> None:
    verifier_env["REV_STATE"] = state
    result = subprocess.run(
        ["bash", str(VERIFY_SCRIPT)], env=verifier_env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = (tmp_path / "curl.log").read_text()
    assert "backend.example.test/api/v1/version" in calls
    assert ("revision.example.test/api/v1/health" in calls) == (state == "ScaledToZero")


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        (
            {"TRAFFIC_JSON": '[{"latestRevision":true,"weight":50}]'},
            "100% traffic",
        ),
        (
            {"HEALTH_JSON": '{"data":{"status":"unhealthy"}}'},
            "health check is not healthy",
        ),
        ({"VERSION_SHA": "c" * 40}, "version endpoint did not report"),
    ],
)
def test_verifier_rejects_bad_traffic_health_or_version(
    tmp_path: Path, verifier_env: dict[str, str], overrides: dict[str, str], error: str
) -> None:
    verifier_env.update(overrides)
    script = tmp_path / "verify.sh"
    script.write_text(VERIFY_SCRIPT.read_text().replace("SECONDS + 600", "SECONDS + 1"))
    result = subprocess.run(
        ["bash", str(script)], env=verifier_env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert error in result.stdout


@pytest.mark.parametrize("failing_command", ["FAIL_APP", "FAIL_REVISION"])
def test_verifier_retries_transient_azure_errors(
    verifier_env: dict[str, str], failing_command: str
) -> None:
    verifier_env[failing_command] = "once"
    result = subprocess.run(
        ["bash", str(VERIFY_SCRIPT)], env=verifier_env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "lookup failed; retrying" in result.stdout


@pytest.mark.parametrize("failing_command", ["FAIL_APP", "FAIL_REVISION"])
def test_verifier_times_out_after_persistent_azure_errors(
    tmp_path: Path, verifier_env: dict[str, str], failing_command: str
) -> None:
    verifier_env[failing_command] = "always"
    script = tmp_path / "verify.sh"
    script.write_text(VERIFY_SCRIPT.read_text().replace("SECONDS + 600", "SECONDS + 1"))
    result = subprocess.run(
        ["bash", str(script)], env=verifier_env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "lookup failed; retrying" in result.stdout
    assert "100% traffic" in result.stdout


def test_verifier_waits_for_expected_latest_ready_revision(
    verifier_env: dict[str, str],
) -> None:
    verifier_env["DELAY_READY"] = "yes"
    result = subprocess.run(
        ["bash", str(VERIFY_SCRIPT)], env=verifier_env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "not yet receiving all traffic; retrying" in result.stdout


def test_verifier_rejects_latest_traffic_pointing_to_previous_revision(
    tmp_path: Path, verifier_env: dict[str, str]
) -> None:
    app = json.loads(verifier_env["APP_JSON"])
    app["properties"]["latestReadyRevisionName"] = "previous-revision"
    verifier_env["APP_JSON"] = json.dumps(app)
    script = tmp_path / "verify.sh"
    script.write_text(VERIFY_SCRIPT.read_text().replace("SECONDS + 600", "SECONDS + 1"))
    result = subprocess.run(
        ["bash", str(script)], env=verifier_env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "100% traffic" in result.stdout
    assert "api/v1/version" not in (tmp_path / "curl.log").read_text()


def test_verifier_retries_degraded_health(verifier_env: dict[str, str]) -> None:
    verifier_env["DEGRADE_ONCE"] = "yes"
    result = subprocess.run(
        ["bash", str(VERIFY_SCRIPT)], env=verifier_env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "health check is not healthy yet; retrying" in result.stdout


def test_verifier_times_out_for_wrong_image(
    tmp_path: Path, verifier_env: dict[str, str]
) -> None:
    script = tmp_path / "verify.sh"
    script.write_text(VERIFY_SCRIPT.read_text().replace("SECONDS + 600", "SECONDS + 1"))
    verifier_env["REV_IMAGE"] = "test.azurecr.io/pantrypilot-backend@sha256:" + "c" * 64
    result = subprocess.run(
        ["bash", str(script)], env=verifier_env, capture_output=True, text=True
    )
    assert result.returncode != 0
    assert "did not become healthy with the build digest" in result.stdout
