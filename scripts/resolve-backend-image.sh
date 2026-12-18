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
  if [[ "$ARTIFACT_SHA" != "$IMAGE_SHA" ]]; then
    echo "::error::The image artifact commit does not match the triggering workflow run."
    exit 1
  fi
else
  az acr login --name "$ACR_NAME"
  IMAGE_DIGEST=$(az acr manifest show-metadata \
    --registry "$ACR_NAME" \
    --name "pantrypilot-backend:$IMAGE_SHA" \
    --query digest -o tsv)
fi

if [[ ! "$IMAGE_DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "::error::No valid immutable image digest was found for commit $IMAGE_SHA."
  exit 1
fi

echo "commit-sha=$IMAGE_SHA" >> "$GITHUB_OUTPUT"
echo "image=$ACR_LOGIN_SERVER/pantrypilot-backend@$IMAGE_DIGEST" >> "$GITHUB_OUTPUT"
echo "digest=$IMAGE_DIGEST" >> "$GITHUB_OUTPUT"
echo "revision-suffix=sha-${IMAGE_SHA:0:12}-${GITHUB_RUN_NUMBER}-${GITHUB_RUN_ATTEMPT}" >> "$GITHUB_OUTPUT"
