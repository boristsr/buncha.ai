#!/usr/bin/env bash
# docker-screenshot.sh — one anonymous screenshot, in an ephemeral Docker container.
#
# Usage: docker-screenshot.sh <url> [output.png] [viewport_width] [viewport_height]
#
#   PW_TIMEOUT  seconds for the page load and shot   (default 120)
#   PW_IMAGE    image to run                        (default mcr.microsoft.com/playwright:v1.52.0-noble)
#   PW_NETWORK  docker network                       (default host — so a localhost router is reachable)
#
# Use this for a page that needs no script. Anything that signs in, clicks, or shoots one card
# needs docker-automate.sh, which runs your own Node script.
set -uo pipefail

URL="${1:?Usage: $0 <url> [output.png] [width] [height]}"
OUTPUT="${2:-screenshot.png}"
WIDTH="${3:-1920}"
HEIGHT="${4:-1080}"
PW_TIMEOUT="${PW_TIMEOUT:-120}"
PW_INSTALL_TIMEOUT="${PW_INSTALL_TIMEOUT:-240}"
IMAGE="${PW_IMAGE:-mcr.microsoft.com/playwright:v1.52.0-noble}"
NETWORK="${PW_NETWORK:-host}"
VERSION="${IMAGE#*:}"
VERSION="${VERSION%%-*}"
VERSION="${VERSION#v}"   # the tag is `v1.52.0-noble`; npm wants `1.52.0`

NAME="pw-shot-$$"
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

# Same shape as docker-automate.sh: the image has the browsers, not the package. The CLI is the
# package's own binary — there is no global `playwright` on PATH in this image, so `npx
# playwright@x screenshot` used to fetch the package from the registry on every run.
echo "== playwright@$VERSION =="
docker exec "$NAME" sh -c "
  mkdir -p /pw-app && cd /pw-app
  npm init -y >/dev/null 2>&1
  timeout '$PW_INSTALL_TIMEOUT' npm install 'playwright@$VERSION' --no-save >/dev/null 2>&1
  test -x ./node_modules/.bin/playwright
" || {
  echo "npm install failed — the container needs registry access" >&2
  exit 1
}

echo "== screenshot $URL (${WIDTH}x${HEIGHT}) =="
# Always write to one fixed container path, then copy it to wherever the caller asked for: passing
# an absolute host path through as the container path produced `/tmp//tmp/...`.
docker exec "$NAME" sh -c "
  cd /pw-app
  timeout \"$PW_TIMEOUT\" ./node_modules/.bin/playwright screenshot \\
    --viewport-size=\"$WIDTH,$HEIGHT\" \"$URL\" /tmp/_pw-shot.png 2>&1 | tail -3
"

docker cp "$NAME:/tmp/_pw-shot.png" "$OUTPUT" 2>/dev/null
if [ -f "$OUTPUT" ]; then
  echo "Screenshot saved to: $OUTPUT ($(du -h "$OUTPUT" | cut -f1))"
else
  echo "ERROR: no screenshot produced for $URL" >&2
  exit 1
fi
