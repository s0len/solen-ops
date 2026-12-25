#!/usr/bin/env bash
# Init step, runs as the hermes user (uid 10000): config, the exchange dirs shared with the worker, the gate script.
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-/opt/data}"
SRC_DIR="${SRC_DIR:-/opt/config-template}"

install -m 0640 "${SRC_DIR}/hermes-config.yaml" "${HERMES_HOME}/config.yaml"

env_file="${HERMES_HOME}/.env"
touch "${env_file}"
grep -v '^API_SERVER_KEY=' "${env_file}" > "${env_file}.new" || true
echo "API_SERVER_KEY=${API_SERVER_KEY:-disabled}" >> "${env_file}.new"
mv "${env_file}.new" "${env_file}"
chmod 0600 "${env_file}"

for d in exchange exchange/pending exchange/decisions exchange/done worker workspace scripts; do
    mkdir -p "${HERMES_HOME}/${d}"
done
chmod 2775 "${HERMES_HOME}/exchange" "${HERMES_HOME}/exchange/pending" "${HERMES_HOME}/exchange/decisions" \
    "${HERMES_HOME}/exchange/done" "${HERMES_HOME}/worker"

install -m 0755 "${SRC_DIR}/cardctl-gate.sh" "${HERMES_HOME}/scripts/cardctl-gate.sh"
install -m 0755 "${SRC_DIR}/hermes-heartbeat.sh" "${HERMES_HOME}/scripts/hermes-heartbeat.sh"
echo "[init] config, exchange dirs and scripts in place"
