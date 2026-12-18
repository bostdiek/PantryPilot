#!/usr/bin/env bash
set -euo pipefail

case "${CHAT_PROVIDER_OVERRIDE:-}" in
  "")
    ;;
  openai)
    if [[ -z "${OPENAI_API_KEY//[[:space:]]/}" ]]; then
      echo "::error::Set the dev environment OPENAI_API_KEY secret before enabling direct OpenAI chat."
      exit 1
    fi
    ;;
  *)
    echo "::error::CHAT_PROVIDER_OVERRIDE must be empty or openai."
    exit 1
    ;;
esac
