#!/bin/bash
# docker-screenshot.sh - Take a screenshot using Playwright in Docker
# Usage: ./docker-screenshot.sh <url> [output_filename] [viewport_width] [viewport_height]

URL="${1:?Usage: $0 <url> [output_filename] [width] [height]}"
OUTPUT="${2:-screenshot.png}"
WIDTH="${3:-1920}"
HEIGHT="${4:-1080}"

CONTAINER=$(docker create --network host mcr.microsoft.com/playwright:v1.52.0-noble \
  npx playwright@1.52.0 screenshot \
  --viewport-size="${WIDTH},${HEIGHT}" \
  "$URL" /tmp/screenshot.png 2>&1)

docker start -a "$CONTAINER" 2>&1 | tail -2

docker cp "$CONTAINER:/tmp/screenshot.png" "$OUTPUT" 2>/dev/null
docker rm "$CONTAINER" 2>/dev/null

if [ -f "$OUTPUT" ]; then
  echo "Screenshot saved to: $OUTPUT ($(du -h "$OUTPUT" | cut -f1))"
else
  echo "ERROR: Screenshot failed"
  exit 1
fi
