#!/usr/bin/env bash
set -euo pipefail

: "${AZURE_RESOURCE_GROUP:?AZURE_RESOURCE_GROUP is required}"
: "${CONTAINER_APP_NAME:?CONTAINER_APP_NAME is required}"
: "${BACKEND_URL:?BACKEND_URL is required}"
: "${EXPECTED_IMAGE:?EXPECTED_IMAGE is required}"
: "${EXPECTED_SHA:?EXPECTED_SHA is required}"
: "${EXPECTED_SUFFIX:?EXPECTED_SUFFIX is required}"

if [[ ! "$EXPECTED_SHA" =~ ^[0-9a-f]{40}$ ]] ||
  [[ ! "$EXPECTED_IMAGE" =~ ^.+@sha256:[0-9a-f]{64}$ ]] ||
  [[ "$EXPECTED_SUFFIX" != *"sha-${EXPECTED_SHA:0:12}-"* ]]; then
  echo "::error::Deployment expectations must contain a full commit SHA, digest image, and matching revision suffix."
  exit 1
fi

deadline=$((SECONDS + 600))
revision=""
revision_json=""
ready=false
while (( SECONDS < deadline )); do
  app_json=$(az containerapp show \
    --name "$CONTAINER_APP_NAME" \
    --resource-group "$AZURE_RESOURCE_GROUP" \
    -o json)
  revision=$(jq -r '.properties.latestRevisionName // empty' <<< "$app_json")
  if [[ "$revision" == *-"$EXPECTED_SUFFIX" ]]; then
    revision_json=$(az containerapp revision show \
      --name "$CONTAINER_APP_NAME" \
      --resource-group "$AZURE_RESOURCE_GROUP" \
      --revision "$revision" \
      -o json)
    if jq -e --arg image "$EXPECTED_IMAGE" '
      .properties.provisioningState == "Provisioned"
      and (.properties.runningState == "Running" or .properties.runningState == "RunningAtMaxScale")
      and .properties.healthState == "Healthy"
      and any(.properties.template.containers[]?;
        .name == "pantrypilot-backend" and .image == $image)
    ' <<< "$revision_json" >/dev/null; then
      ready=true
      break
    fi
    revision_fqdn=$(jq -r '.properties.fqdn // empty' <<< "$revision_json")
    if [[ -n "$revision_fqdn" ]]; then
      if ! curl --fail --silent --show-error --connect-timeout 3 --max-time 5 \
        "https://${revision_fqdn}/api/v1/health" >/dev/null; then
        echo "Revision warm-up request failed; continuing readiness checks."
      fi
    else
      echo "Revision FQDN is not available yet; continuing readiness checks."
    fi
  fi
  sleep 10
done

if [[ "$ready" != true ]]; then
  echo "::error::The expected Container App revision did not become healthy with the build digest."
  exit 1
fi

traffic=$(az containerapp ingress traffic show \
  --name "$CONTAINER_APP_NAME" \
  --resource-group "$AZURE_RESOURCE_GROUP" \
  -o json)
if ! jq -e --arg revision "$revision" '
  any(.[]; .weight == 100 and
    (.revisionName == $revision or .latestRevision == true))
' <<< "$traffic" >/dev/null; then
  echo "::error::The latest Container App revision does not receive 100% of ingress traffic."
  exit 1
fi

health=$(curl --fail --silent --show-error --retry 5 --retry-delay 5 \
  --connect-timeout 10 --max-time 30 "$BACKEND_URL/api/v1/health")
if [[ "$(jq -r '.data.status // empty' <<< "$health")" != "healthy" ]]; then
  echo "::error::The deployed backend health check is not healthy."
  exit 1
fi

version=""
actual_commit=""
actual_version=""
for attempt in {1..12}; do
  if version=$(curl --fail --silent --show-error --connect-timeout 10 --max-time 30 \
    "$BACKEND_URL/api/v1/version"); then
    actual_commit=$(jq -r '.data.commit_sha // empty' <<< "$version")
    actual_version=$(jq -r '.data.image_version // empty' <<< "$version")
    if [[ "$actual_commit" == "$EXPECTED_SHA" && "$actual_version" == "$EXPECTED_SHA" ]]; then
      break
    fi
  fi
  sleep 5
done
if [[ "$actual_commit" != "$EXPECTED_SHA" || "$actual_version" != "$EXPECTED_SHA" ]]; then
  echo "::error::The version endpoint did not report expected commit $EXPECTED_SHA."
  exit 1
fi
