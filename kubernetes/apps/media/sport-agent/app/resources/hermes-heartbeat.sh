#!/usr/bin/env bash
# Run BY THE MODEL from the heartbeat cron prompt, so the file only changes when the login answers.
set -euo pipefail
HERMES_HOME="${HERMES_HOME:-/opt/data}"
date -u +%Y-%m-%dT%H:%M:%SZ > "${HERMES_HOME}/exchange/heartbeat"
echo "heartbeat written"
