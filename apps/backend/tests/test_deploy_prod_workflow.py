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
    assert not migration.get("needs")
    assert jobs["deploy-infrastructure"]["needs"] == "run-migrations"
    assert "workflow_dispatch" in migration["if"]
    assert "workflow_run.conclusion == 'success'" in migration["if"]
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
    image_step = next(
        step for step in infrastructure_steps if step.get("id") == "backend-image"
    )
    verification_step = next(
        step
        for step in workflow["jobs"]["update-container-app"]["steps"]
        if step.get("name")
        == "Verify new revision, digest, traffic, and build identity"
    )

    assert "workflow_run" in workflow[True]
    assert "backend-image-${{ github.event.workflow_run.head_sha }}" in workflow_text
    assert "workflow_run.head_sha" in image_step["env"]["IMAGE_SHA"]
    assert image_step["run"] == "bash scripts/resolve-backend-image.sh"
    assert (
        deploy_step["env"]["BACKEND_IMAGE"]
        == "${{ steps.backend-image.outputs.image }}"
    )
    assert deploy_step["env"]["BACKEND_REVISION_SUFFIX"] == (
        "${{ steps.backend-image.outputs.revision-suffix }}"
    )
    assert (
        workflow["jobs"]["deploy-infrastructure"]["outputs"]["backend-image-digest"]
        == "${{ steps.backend-image.outputs.digest }}"
    )
    assert verification_step["env"]["EXPECTED_IMAGE"] == (
        "${{ secrets.ACR_LOGIN_SERVER }}/pantrypilot-backend@"
        "${{ needs.deploy-infrastructure.outputs.backend-image-digest }}"
    )
    assert verification_step["run"] == "bash scripts/verify-containerapp-deployment.sh"
    assert "Checkout deployment verification script" in workflow_text
    assert f":{environment}" not in workflow_text


@pytest.fixture
def image_env(tmp_path: Path) -> dict[str, str]:
    return os.environ | {
        "ACR_NAME": "test-registry",
        "ACR_LOGIN_SERVER": "test.azurecr.io",
        "EVENT_NAME": "workflow_run",
        "IMAGE_SHA": "a" * 40,
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_RUN_NUMBER": "123",
        "GITHUB_RUN_ATTEMPT": "1",
    }


def test_image_artifact_is_pinned_and_reruns_get_distinct_suffixes(
    tmp_path: Path, image_env: dict[str, str]
) -> None:
    artifact = tmp_path / "backend-image" / "backend-image.json"
    artifact.parent.mkdir()
    digest = "sha256:" + "b" * 64
    artifact.write_text(json.dumps({"commit_sha": "a" * 40, "digest": digest}))

    for attempt in ("1", "2"):
        image_env["GITHUB_RUN_ATTEMPT"] = attempt
        subprocess.run(["bash", str(RESOLVE_SCRIPT)], env=image_env, check=True)
    lines = (tmp_path / "output").read_text().splitlines()
    assert lines == [
        "commit-sha=" + "a" * 40,
        f"image=test.azurecr.io/pantrypilot-backend@{digest}",
        f"digest={digest}",
        "revision-suffix=sha-aaaaaaaaaaaa-123-1",
        "commit-sha=" + "a" * 40,
        f"image=test.azurecr.io/pantrypilot-backend@{digest}",
        f"digest={digest}",
        "revision-suffix=sha-aaaaaaaaaaaa-123-2",
    ]


@pytest.mark.parametrize(
    ("artifact_sha", "digest", "error"),
    [
        ("c" * 40, "sha256:" + "b" * 64, "artifact commit does not match"),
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
    artifact.write_text(json.dumps({"commit_sha": artifact_sha, "digest": digest}))

    result = subprocess.run(
        ["bash", str(RESOLVE_SCRIPT)], env=image_env, capture_output=True, text=True
    )

    assert result.returncode != 0
    assert error in result.stdout
    assert not (tmp_path / "output").exists()


def test_manual_deploy_resolves_sha_tag_to_digest(
    tmp_path: Path, image_env: dict[str, str]
) -> None:
    digest = "sha256:" + "b" * 64
    az = tmp_path / "az"
    az.write_text(
        "#!/usr/bin/env bash\n"
        'if [[ "$1 $2" == "acr login" ]]; then\n'
        "  exit 0\n"
        'elif [[ "$1 $2 $3" == "acr manifest show-metadata" && '
        '"$*" == *"pantrypilot-backend:$IMAGE_SHA"* ]]; then\n'
        f"  echo {digest}\n"
        "else\n"
        "  exit 1\n"
        "fi\n"
    )
    az.chmod(0o755)
    image_env["PATH"] = f"{tmp_path}:{image_env['PATH']}"
    image_env["EVENT_NAME"] = "workflow_dispatch"

    subprocess.run(["bash", str(RESOLVE_SCRIPT)], env=image_env, check=True)

    assert (
        f"image=test.azurecr.io/pantrypilot-backend@{digest}"
        in (tmp_path / "output").read_text().splitlines()
    )


def test_given_backend_build_then_publish_full_sha_tag_and_digest_artifact() -> None:
    workflow_text = BUILD_WORKFLOW.read_text()

    assert "type=sha,prefix=,format=long" in workflow_text
    assert "BUILD_COMMIT_SHA=${{ github.sha }}" in workflow_text
    assert "IMAGE_VERSION=${{ github.sha }}" in workflow_text
    assert "IMAGE_DIGEST: ${{ steps.push.outputs.digest }}" in workflow_text
    assert "actions/upload-artifact@v4" in workflow_text
    assert "type=raw,value=prod" not in workflow_text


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
