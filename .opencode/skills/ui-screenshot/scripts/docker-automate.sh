#!/usr/bin/env bash
# docker-automate.sh — run a Node Playwright script in an ephemeral Docker container.
#
# Usage: docker-automate.sh <script.js> [artifact-dir]
#
#   PW_TIMEOUT   seconds for the script itself      (default 240)
#   PW_IMAGE     image to run                      (default mcr.microsoft.com/playwright:v1.52.0-noble)
#   PW_NETWORK   docker network                     (default host — so a localhost router is reachable)
#   PW_INSTALL_TIMEOUT  seconds for the npm install (default 240)
#
# Anything the script writes under `/tmp` inside the container is copied to <artifact-dir>
# (default `/tmp/pw-output`) whether the script succeeded, failed or timed out. Nothing is
# installed on the host, and the container is removed even when the run is interrupted.
set -uo pipefail

SCRIPT="${1:?Usage: $0 <script.js> [artifact-dir]}"
OUT="${2:-/tmp/pw-output}"
PW_TIMEOUT="${PW_TIMEOUT:-240}"
PW_INSTALL_TIMEOUT="${PW_INSTALL_TIMEOUT:-240}"
IMAGE="${PW_IMAGE:-mcr.microsoft.com/playwright:v1.52.0-noble}"
NETWORK="${PW_NETWORK:-host}"

# The package version must match the image's browsers, or `launch()` asks for a build that is not
# in /ms-playwright. Read it off the tag (`v1.52.0-noble` → `1.52.0`) so PW_IMAGE can be bumped
# without editing this file.
VERSION="${IMAGE#*:}"
VERSION="${VERSION%%-*}"
VERSION="${VERSION#v}"   # the tag is `v1.52.0-noble`; npm wants `1.52.0`

if [ ! -f "$SCRIPT" ]; then
  echo "not a file: $SCRIPT" >&2
  exit 2
fi

NAME="pw-automate-$$"
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT INT TERM
docker rm -f "$NAME" >/dev/null 2>&1 || true

CREATE=$(docker create --network "$NETWORK" --name "$NAME" "$IMAGE" sleep infinity 2>&1) || {
  echo "docker create failed: $CREATE" >&2
  echo "pull the image once with: docker pull $IMAGE" >&2
  exit 1
}

# `create` does not start: without this every `docker exec` answers "container is not running".
docker start "$NAME" >/dev/null || { echo "docker start failed for $NAME" >&2; exit 1; }

# The image ships browsers under /ms-playwright with PLAYWRIGHT_BROWSERS_PATH set, but NOT the
# playwright package, so the package has to come from the registry — about a second for two
# packages. Two things the original script got wrong: `playwright install chromium` re-fetches a
# browser the image already has and prints a box that reads like a failure, and installing into
# /tmp meant the artifact copy dragged ~50 MB of node_modules onto the host. Install into
# /pw-app and run the script from there: `require('playwright')` resolves from the script's own
# directory, so /tmp stays free for artifacts.
echo "== playwright@$VERSION (package only; browsers are already in the image) =="
docker exec "$NAME" sh -c "
  mkdir -p /pw-app && cd /pw-app
  npm init -y >/dev/null 2>&1
  timeout '$PW_INSTALL_TIMEOUT' npm install 'playwright@$VERSION' --no-save 2>&1 | tail -2
" || {
  echo "npm install failed — the container needs registry access" >&2
  exit 1
}

docker cp "$SCRIPT" "$NAME:/pw-app/automate.js"

echo "== running $(basename "$SCRIPT") (timeout ${PW_TIMEOUT}s) =="
docker exec "$NAME" sh -c "cd /pw-app && timeout \"$PW_TIMEOUT\" node /pw-app/automate.js" 2>&1
EXIT=$?
if [ "$EXIT" -eq 124 ]; then
  echo "timed out after ${PW_TIMEOUT}s. Raise PW_TIMEOUT, or set page.setDefaultTimeout(...) and" >&2
  echo "wrap each step in try/catch — an element inside a collapsed <details> is not actionable and" >&2
  echo "waits out the full action timeout, which is how a run disappears for 15 minutes." >&2
fi

# Copied even on failure: the screenshots taken before the crash are usually the whole point.
mkdir -p "$OUT"
docker cp "$NAME:/tmp/." "$OUT/" 2>/dev/null
# Browser scratch directories and node's compile cache are not evidence.
rm -rf "$OUT"/playwright-artifacts-* "$OUT"/playwright_chromiumdev_profile-* \
       "$OUT"/node-compile-cache "$OUT"/automate.js 2>/dev/null

echo "== artifacts in $OUT =="
ls -1 "$OUT" 2>/dev/null | head -20

exit "$EXIT"
