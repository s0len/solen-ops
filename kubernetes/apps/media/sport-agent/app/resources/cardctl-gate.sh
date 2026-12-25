#!/usr/bin/env bash
# Cron pre-script of the review job: prints the waiting jobs, or {"wakeAgent": false} so no model call is made.
set -euo pipefail
export CARDS_EXCHANGE="${CARDS_EXCHANGE:-/opt/data/exchange}"
exec python3 /opt/cards/engine/cardctl.py gate
