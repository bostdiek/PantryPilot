#!/usr/bin/env bash
set -euo pipefail

environment_name="${1:-dev}"

case "${CHAT_PROVIDER_OVERRIDE:-}" in
  "")
    ;;
  openai)
    if [[ -z "${OPENAI_API_KEY//[[:space:]]/}" ]]; then
      echo "::error::Set the ${environment_name} environment OPENAI_API_KEY secret before enabling direct OpenAI chat."
      exit 1
    fi
    case "${OPENAI_CHAT_REASONING_EFFORT:-low}" in
      none|low|medium|high|xhigh)
        ;;
      *)
        echo "::error::OPENAI_CHAT_REASONING_EFFORT must be one of none, low, medium, high, xhigh."
        exit 1
        ;;
    esac
    ;;
  *)
    echo "::error::CHAT_PROVIDER_OVERRIDE must be empty or openai."
    exit 1
    ;;
esac
