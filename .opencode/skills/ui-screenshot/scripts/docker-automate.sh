#!/bin/bash
# docker-automate.sh - Run a Node.js script with Playwright in Docker
# Usage: ./docker-automate.sh <script.js>

SCRIPT="${1:?Usage: $0 <script.js>}"
CONTAINER_NAME="pw-automate-$$"

docker rm -f "$CONTAINER_NAME" 2>/dev/null

CONTAINER=$(docker create --network host --name "$CONTAINER_NAME" mcr.microsoft.com/playwright:v1.52.0-noble sleep infinity)
docker start "$CONTAINER"
sleep 1

docker cp "$SCRIPT" "$CONTAINER:/tmp/automate.js"

# Install playwright npm package
echo "Installing playwright npm package..."
docker exec "$CONTAINER" npm init -y --prefix /tmp 2>/dev/null
docker exec "$CONTAINER" npm install playwright@1.52.0 --prefix /tmp --no-save 2>&1 | tail -3

# Install the matching browser binary
echo "Installing matching Chromium..."
docker exec "$CONTAINER" npx playwright@1.52.0 install chromium 2>&1 | tail -3

echo "Running automation..."
docker exec "$CONTAINER" node /tmp/automate.js 2>&1
EXIT=$?

mkdir -p /tmp/pw-output
docker cp "$CONTAINER:/tmp" /tmp/pw-output 2>/dev/null

docker rm -f "$CONTAINER" 2>/dev/null

exit $EXIT
