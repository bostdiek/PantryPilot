#!/usr/bin/env bash
set -euo pipefail

if [[ ! "$IMAGE_SHA" =~ ^[0-9a-f]{40}$ ]]; then
  echo "::error::Expected a full 40-character source commit SHA."
  exit 1
fi
if [[ -z "$ACR_LOGIN_SERVER" ]]; then
  echo "::error::ACR_LOGIN_SERVER is required to construct the backend image reference."
  exit 1
fi

if [[ "$EVENT_NAME" == "workflow_run" ]]; then
  METADATA="$RUNNER_TEMP/backend-image/backend-image.json"
  if [[ ! -f "$METADATA" ]]; then
    echo "::error::The successful image build did not publish its digest artifact. Rerun Build Container Images."
    exit 1
  fi
  ARTIFACT_SHA=$(jq -r '.commit_sha // empty' "$METADATA")
  IMAGE_DIGEST=$(jq -r '.digest // empty' "$METADATA")
  ARTIFACT_RUN_ID=$(jq -r '.run_id // empty' "$METADATA")
  ARTIFACT_ATTEMPT=$(jq -r '.run_attempt // empty' "$METADATA")
  if [[ "$ARTIFACT_SHA" != "$IMAGE_SHA" || "$ARTIFACT_RUN_ID" != "$BUILD_RUN_ID" ||
        "$ARTIFACT_ATTEMPT" != "$BUILD_RUN_ATTEMPT" ]]; then
    echo "::error::The image artifact does not match the triggering build commit, run, and attempt."
    exit 1
  fi
elif [[ "$EVENT_NAME" == "workflow_dispatch" ]]; then
  IMAGE_DIGEST="$MANUAL_IMAGE_DIGEST"
else
  echo "::error::Unsupported deployment event: $EVENT_NAME"
  exit 1
fi

if [[ ! "$IMAGE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "::error::No valid immutable image digest was found for commit $IMAGE_SHA."
  exit 1
fi

IMAGE="$ACR_LOGIN_SERVER/pantrypilot-backend@$IMAGE_DIGEST"
az acr login --name "$ACR_NAME"
docker pull --quiet "$IMAGE"
IMAGE_COMMIT=$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$IMAGE")
if [[ "$IMAGE_COMMIT" != "$IMAGE_SHA" ]]; then
  echo "::error::The image build commit does not match the selected source commit."
  exit 1
fi
IMAGE_ENV=$(docker image inspect --format '{{json .Config.Env}}' "$IMAGE")
if ! jq -e --arg sha "$IMAGE_SHA" '
  if type == "array" then
    (map(select(startswith("BUILD_COMMIT_SHA="))) == ["BUILD_COMMIT_SHA=" + $sha])
    and (map(select(startswith("IMAGE_VERSION="))) == ["IMAGE_VERSION=" + $sha])
  else false end
' <<< "$IMAGE_ENV" >/dev/null; then
  echo "::error::The image must contain matching BUILD_COMMIT_SHA and IMAGE_VERSION values."
  exit 1
fi

echo "commit-sha=$IMAGE_SHA" >> "$GITHUB_OUTPUT"
echo "digest=$IMAGE_DIGEST" >> "$GITHUB_OUTPUT"
echo "revision-suffix=sha-${IMAGE_SHA:0:12}-${GITHUB_RUN_NUMBER}-${GITHUB_RUN_ATTEMPT}" >> "$GITHUB_OUTPUT"
