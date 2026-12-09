#!/usr/bin/env bash
# Declares the two cron jobs and reconciles them on every pod start: a job whose schedule, pins, script or prompt
# differ from this file is removed and created again (cron/jobs.py matches by id, so the id comes from jobs.json).
set -euo pipefail

HERMES_HOME="${HERMES_HOME:-/opt/data}"
SRC_DIR="${SRC_DIR:-/opt/config-template}"
REVIEW_SCHEDULE="${REVIEW_SCHEDULE:-*/30 * * * *}"
REVIEW_MODEL="${REVIEW_MODEL:-gpt-6-astra}"
REVIEW_PROVIDER="${REVIEW_PROVIDER:-openai-codex}"
REVIEW_EFFORT="${REVIEW_EFFORT:-medium}"
HEARTBEAT_SCHEDULE="${HEARTBEAT_SCHEDULE:-30 4 * * *}"
HEARTBEAT_EFFORT="${HEARTBEAT_EFFORT:-low}"
HEARTBEAT_PROMPT="Run this one command with the terminal tool, then reply with the single word ok and stop: bash ${HERMES_HOME}/scripts/hermes-heartbeat.sh"
REVIEW_PROMPT="$(cat "${SRC_DIR}/hermes-review-prompt.md")"

mkdir -p "${HERMES_HOME}/cron"

# Prints "missing", "ok <id>" or "recreate <id> <why>".
job_state() {
    JOBS_FILE="${HERMES_HOME}/cron/jobs.json" HERMES_HOME="${HERMES_HOME}" JOB_NAME="$1" WANT_SCHEDULE="$2" \
    WANT_MODEL="$3" WANT_PROVIDER="$4" WANT_EFFORT="$5" WANT_SCRIPT="$6" WANT_PROMPT="$7" python3 - <<'PY'
import json, os, sys


def norm(v):
    return v.strip().lower() if isinstance(v, str) and v.strip() else ""


try:
    jobs = json.load(open(os.environ["JOBS_FILE"], encoding="utf-8-sig"))
except Exception:
    jobs = []
if isinstance(jobs, dict):
    jobs = jobs.get("jobs", [])
job = next((j for j in jobs if isinstance(j, dict) and j.get("name") == os.environ["JOB_NAME"]), None)
if job is None:
    print("missing")
    raise SystemExit(0)
sched = job.get("schedule") if isinstance(job.get("schedule"), dict) else {}
have = {"schedule": norm(sched.get("expr")), "model": norm(job.get("model")), "provider": norm(job.get("provider")),
        "effort": norm(job.get("reasoning_effort")), "script": norm(os.path.basename(job.get("script") or "")),
        "prompt": (job.get("prompt") or "").strip()}
want = {"schedule": norm(os.environ["WANT_SCHEDULE"]), "model": norm(os.environ["WANT_MODEL"]),
        "provider": norm(os.environ["WANT_PROVIDER"]), "effort": norm(os.environ["WANT_EFFORT"]),
        "script": norm(os.environ["WANT_SCRIPT"]), "prompt": os.environ["WANT_PROMPT"].strip()}
diff = sorted(k for k in want if want[k] != have[k])
stale = ""
if not want["model"] and not job.get("no_agent"):
    try:
        sys.path.insert(0, "/opt/hermes")
        from cron.jobs import _resolve_default_model_snapshot
        cur = norm(_resolve_default_model_snapshot())
        if norm(job.get("model_snapshot")) and cur and norm(job.get("model_snapshot")) != cur:
            stale = "model_snapshot"
    except Exception:
        pass
why = ",".join(diff + ([stale] if stale else []))
print(f"recreate {job.get('id')} {why}" if why else f"ok {job.get('id')}")
PY
}

create_review() {
    hermes cron create "${REVIEW_SCHEDULE}" "${REVIEW_PROMPT}" --name review --script cardctl-gate.sh \
        --model "${REVIEW_MODEL}" --provider "${REVIEW_PROVIDER}" --reasoning-effort "${REVIEW_EFFORT}" --deliver local
}

create_heartbeat() {
    hermes cron create "${HEARTBEAT_SCHEDULE}" "${HEARTBEAT_PROMPT}" --name heartbeat \
        --reasoning-effort "${HEARTBEAT_EFFORT}" --deliver local
}

reconcile_review() {
    local state
    state="$(job_state review "${REVIEW_SCHEDULE}" "${REVIEW_MODEL}" "${REVIEW_PROVIDER}" "${REVIEW_EFFORT}" cardctl-gate.sh "${REVIEW_PROMPT}" | tail -1)"
    apply review create_review "${state}"
}

reconcile_heartbeat() {
    local state
    state="$(job_state heartbeat "${HEARTBEAT_SCHEDULE}" "" "" "${HEARTBEAT_EFFORT}" "" "${HEARTBEAT_PROMPT}" | tail -1)"
    apply heartbeat create_heartbeat "${state}"
}

apply() {
    local name="$1" fn="$2" state="$3"
    case "${state%% *}" in
        missing) echo "[bootstrap] creating ${name}"; "${fn}" ;;
        ok) echo "[bootstrap] ${name} in step" ;;
        recreate)
            echo "[bootstrap] recreating ${name} (${state##* })"
            hermes cron remove "$(echo "${state}" | cut -d' ' -f2)"
            "${fn}"
            ;;
        *) echo "[bootstrap] unreadable state for ${name}: ${state}" >&2; return 1 ;;
    esac
}

reconcile_heartbeat
reconcile_review
