#!/usr/bin/env bash
# Runs Glasshouse on this Mac for a test day, step by step. It works in a folder of its own, with
# its own database and keys, and changes nothing in other checkouts. macOS ships bash 3.2: keep to it.
#
#   setup      check this Mac, ask for the Anthropic key, download everything. Free.
#   check      one small paid call to each model, on made-up text. Stops at 0.50 USD.
#   practice   open the app as a made-up person, for the made-up export.
#   real       open the app as you, for your own export.
#   spent      what the model calls have cost so far.
#   key        replace the Anthropic key.
#   logs       save a report to send when something fails (no keys, none of your text).
#   stop       stop everything, keep the data.
#   wipe       delete everything this test stored, after asking.
set -euo pipefail

FRONTEND_COMMIT=105e8a10b5ce704ff4be7c8ca2032ad25ac2aaef  # the frontend this backend was tested with
FRONTEND_BRANCH=claude/live-switch-7e9bc3
BACKEND="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ROOT="$(dirname "$BACKEND")"
FRONTEND="$ROOT/glasshouse-frontend"
EXPORT_ZIP="$ROOT/made-up-reddit-export.zip"
REPORT="$ROOT/glasshouse-report.txt"
PORTS="3000 4000 5432 6379 8000 8333"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ok() { printf '  \033[32m✓\033[0m %s\n' "$*"; }
die() {
  printf '\n\033[31mStopped:\033[0m %s\n' "$1" >&2
  shift
  for line in "$@"; do printf '  %s\n' "$line" >&2; done
  exit 1
}
yes_to() {
  local answer
  read -r -p "$1 [y/N] " answer
  [[ "$answer" == [yY]* ]]
}
compose() { (cd "$BACKEND" && docker compose --profile claude "$@"); }
in_container() { compose exec -T "$@" </dev/null; }  # else it would swallow what is typed next

# --- checks ------------------------------------------------------------------------------------

check_tools() {
  local missing="" tool
  for tool in git curl openssl zip docker node pnpm; do
    command -v "$tool" >/dev/null || missing="$missing $tool"
  done
  [[ -z "$missing" ]] || die "this Mac is missing:$missing" "Send Claude this line."
  docker info >/dev/null 2>&1 || die "Docker isn't running." "Open the OrbStack app, wait until it says it is running, and run this again."
  # A new download needs about 5 GB. macOS says less than Finder does, which counts purgeable space.
  if [[ ! -d "$FRONTEND/node_modules" && "$(df -Pk "$ROOT" | awk 'NR==2 {print $4}')" -lt 5242880 ]]; then
    die "less than 5 GB is free on this disk." "Free some space, then run this again."
  fi
  ok "The tools are installed and Docker is running"
}

check_ports() {
  # Containers of this test are ours. Anything else on these ports has to go first.
  local port owner others=""
  for port in $PORTS; do
    owner="$(docker ps --filter "publish=$port" --format '{{.Names}}' | grep -v '^glasshouse-test-' || true)"
    [[ -z "$owner" ]] || others="$others $owner"
  done
  others="$(printf '%s\n' $others | sort -u | tr '\n' ' ')"
  if [[ -n "${others// /}" ]]; then
    echo "  These containers use the same ports: $others"
    yes_to "  Stop them? Their data is kept." || die "the ports are in use." "Stop those containers, then run this again."
    # shellcheck disable=SC2086
    docker stop $others >/dev/null
  fi
  for port in $PORTS; do
    [[ -z "$(docker ps -q --filter "publish=$port")" ]] || continue
    if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
      die "another program on this Mac uses port $port." "To see which: lsof -nP -iTCP:$port -sTCP:LISTEN" "Quit it, then run this again."
    fi
  done
  ok "The ports are free"
}

need_setup() {
  [[ -f "$BACKEND/.env" && -f "$BACKEND/gateway/.env" && -d "$FRONTEND/node_modules" ]] &&
    grep -q '^LITELLM_VIRTUAL_KEY=sk-' "$BACKEND/.env" || die "setup hasn't finished." "Run: ./go setup"
}

# --- keys --------------------------------------------------------------------------------------

ask_anthropic_key() {
  local key status
  while true; do
    echo "  Paste the Anthropic key and press Return. Nothing shows while you paste; that is normal."
    read -r -s -p "  Key: " key
    echo
    key="${key//[[:space:]]/}"
    if [[ "$key" != sk-ant-* ]]; then
      echo "  That doesn't look like an Anthropic key: it should begin with sk-ant-. Try again."
      continue
    fi
    # Lists the models: free, and enough to show that the key works. Via stdin, so that the key is
    # never in the process list.
    status="$(printf 'header = "x-api-key: %s"\n' "$key" | curl -s -o /dev/null -w '%{http_code}' --max-time 20 \
      -K - -H 'anthropic-version: 2023-06-01' https://api.anthropic.com/v1/models || true)"
    case "$status" in
      200) break ;;
      401 | 403) echo "  Anthropic refused that key ($status). Copy it again, or create a new one." ;;
      *) die "Anthropic could not be reached (answer: $status)." "Check the internet connection, then run this again." ;;
    esac
  done
  ANTHROPIC_KEY="$key"
  ok "Anthropic accepts the key"
}

write_gateway_env() {  # keeps the proxy's own two keys if there are any: they open what it stored
  local file="$BACKEND/gateway/.env" master salt
  master="$(sed -n 's/^LITELLM_MASTER_KEY=//p' "$file" 2>/dev/null || true)"
  salt="$(sed -n 's/^LITELLM_SALT_KEY=//p' "$file" 2>/dev/null || true)"
  (
    umask 077
    printf 'ANTHROPIC_API_KEY=%s\nLITELLM_MASTER_KEY=%s\nLITELLM_SALT_KEY=%s\n' "$ANTHROPIC_KEY" \
      "${master:-sk-master-$(openssl rand -hex 24)}" "${salt:-$(openssl rand -hex 24)}" >"$file"
  )
}

write_app_env() {
  [[ ! -f "$BACKEND/.env" ]] || return 0
  (
    umask 077
    cat >"$BACKEND/.env" <<ENV
COMPOSE_PROJECT_NAME=glasshouse-test
ENVIRONMENT=local
MASTER_KEY=$(openssl rand -hex 32)
DELETED_LOGIN_HASH_KEY=$(openssl rand -hex 32)
GATEWAY_PROFILE=claude
ENV
  )
}

issue_app_key() {
  ! grep -q '^LITELLM_VIRTUAL_KEY=sk-' "$BACKEND/.env" || return 0
  local line
  line="$(in_container litellm-claude python /app/issue_key.py | tr -d '\r' | grep '^LITELLM_VIRTUAL_KEY=sk-')" ||
    die "the app's key could not be created." "Run ./go logs and send Claude the report."
  printf '%s\n' "$line" >>"$BACKEND/.env"
}

# --- commands ----------------------------------------------------------------------------------

start_backend() {
  compose up -d --wait litellm-claude
  issue_app_key
  compose up -d --build
  local tries=0
  until curl -fsS --max-time 3 -o /dev/null http://localhost:8000/healthz 2>/dev/null; do
    tries=$((tries + 1))
    [[ $tries -lt 60 ]] || die "the backend didn't start." "Run ./go logs and send Claude the report."
    sleep 2
  done
  in_container api alembic upgrade head >/dev/null 2>&1 ||
    die "the database could not be prepared." "Run ./go logs and send Claude the report."
}

cmd_setup() {
  say "1 of 4  Checking this Mac"
  check_tools
  check_ports
  say "2 of 4  Your Anthropic key"
  if [[ -f "$BACKEND/gateway/.env" ]]; then
    ok "Already saved (to replace it: ./go key)"
  else
    ask_anthropic_key
    write_gateway_env
  fi
  write_app_env
  say "3 of 4  Downloading the app. This can take 10 minutes or more; you can leave it alone."
  if [[ ! -d "$FRONTEND" ]]; then
    git clone -q -b "$FRONTEND_BRANCH" \
      "$(git -C "$BACKEND" remote get-url origin | sed 's/glasshouse-backend/glasshouse-frontend/')" "$FRONTEND"
    git -C "$FRONTEND" -c advice.detachedHead=false checkout -q "$FRONTEND_COMMIT"
  fi
  (cd "$FRONTEND" && COREPACK_ENABLE_DOWNLOAD_PROMPT=0 pnpm install --frozen-lockfile)
  rm -f "$EXPORT_ZIP"
  (cd "$BACKEND/scripts/test_day/made_up_export" && zip -q "$EXPORT_ZIP" comments.csv posts.csv)
  printf '#!/bin/sh\nexec "%s/scripts/test_day/test_day.sh" "$@"\n' "$BACKEND" >"$ROOT/go"
  chmod +x "$ROOT/go"
  say "4 of 4  Starting the backend"
  start_backend
  say "Setup is done. Nothing has been spent."
  echo "  Next, the small paid check:  cd $ROOT && ./go check"
}

cmd_check() {
  need_setup
  check_tools
  check_ports
  say "Starting the backend"
  start_backend
  say "One small call to each model, on made-up text"
  echo "  This costs a few cents and stops at 0.50 USD."
  yes_to "  Spend it?" || die "nothing was spent."
  echo
  if in_container api python -m scripts.gateway_smoke --spend-real-money; then
    say "Every model answered."
    echo "  Next:  ./go practice"
  else
    die "a model call failed." \
      "If every line failed: the key has no credit, or its workspace limit is 0. Check" \
      "https://platform.claude.com/settings/billing, then run ./go check again." \
      "Otherwise copy the lines above and send them to Claude."
  fi
}

# Two users, so that the made-up export never mixes with yours.
open_app() {
  local login="$1" id
  need_setup
  check_tools
  check_ports
  say "Starting the backend"
  start_backend
  id="$(in_container db psql -U glasshouse -d glasshouse -qtA -v ON_ERROR_STOP=1 -c \
    "INSERT INTO users (clerk_user_id) VALUES ('$login') ON CONFLICT (clerk_user_id) DO UPDATE SET clerk_user_id = EXCLUDED.clerk_user_id RETURNING id" | tr -d '\r')"
  ok "The backend is running"
  say "Opening http://localhost:3000/dashboard"
  echo "  Keep this window open while you use the app. To finish, press Control and C here."
  (
    tries=0
    until curl -fsS --max-time 60 -o /dev/null http://localhost:3000/onboarding 2>/dev/null; do
      tries=$((tries + 1))
      [[ $tries -lt 60 ]] || exit 0
      sleep 1
    done
    if command -v open >/dev/null; then open http://localhost:3000/dashboard; fi
  ) &
  cd "$FRONTEND"
  DEV_USER_ID="$id" exec pnpm dev:local
}

cmd_spent() {
  need_setup
  # Asked inside the proxy's container, where the admin key already is.
  compose exec -T litellm-claude python - "$(sed -n 's/^LITELLM_VIRTUAL_KEY=//p' "$BACKEND/.env")" <<'PY'
import json, os, sys, urllib.request
request = urllib.request.Request(
    "http://localhost:4000/key/info?key=" + sys.argv[1],
    headers={"Authorization": "Bearer " + os.environ["LITELLM_MASTER_KEY"]},
)
info = json.load(urllib.request.urlopen(request, timeout=30))["info"]
print(f"Spent so far: ${info['spend']:.2f} of ${info['max_budget']:.2f}")
PY
}

cmd_key() {
  [[ -f "$BACKEND/gateway/.env" ]] || die "setup hasn't run yet." "Run: ./go setup"
  ask_anthropic_key
  write_gateway_env
  compose up -d --wait --force-recreate litellm-claude
  say "The new key is in use."
}

cmd_logs() {
  {
    date
    sw_vers 2>/dev/null || uname -a
    git -C "$BACKEND" log --oneline -1
    git -C "$FRONTEND" log --oneline -1 2>/dev/null || echo "no frontend"
    echo "node $(node -v 2>&1), pnpm $(cd "$FRONTEND" 2>/dev/null && pnpm -v 2>&1), docker $(docker -v 2>&1)"
    compose ps -a 2>&1 || true
    compose logs --no-color --tail 150 api worker litellm-claude 2>&1 || true
  } | sed -E 's/sk-[A-Za-z0-9_-]{6,}/[key removed]/g' >"$REPORT"
  say "Saved $REPORT"
  echo "  Look through it, then attach it to a message to Claude."
}

cmd_stop() {
  compose stop
  say "Everything is stopped. Your data is still here."
}

cmd_wipe() {
  echo "  This deletes what you uploaded in this test, the findings and the record of what was spent."
  yes_to "  Delete it?" || die "nothing was deleted."
  compose down -v
  # The app's key was stored in what was just deleted, and the old master key opens nothing now.
  rm -f "$BACKEND/.env"
  say "Deleted. Your Anthropic key is still in $BACKEND/gateway/.env."
  echo "  To start again: ./go setup. To remove the rest, delete the folder $ROOT."
}

case "${1:-}" in
  setup | check | spent | key | logs | stop | wipe) "cmd_$1" ;;
  practice) open_app local-practice ;;
  real) open_app local-real ;;
  *)
    sed -n '5,13p' "${BASH_SOURCE[0]}" | sed 's/^# *//'
    exit 1
    ;;
esac
