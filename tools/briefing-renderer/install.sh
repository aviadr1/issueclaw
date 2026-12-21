#!/usr/bin/env bash
# Prepare a video kit checkout to render, adding only what the runner image lacks.
set -euo pipefail
kit=$1
test -f "$kit/src/learnings/AGENT.md"

apt_install() {
  local sudo=()
  if [ "$(id -u)" != 0 ]; then sudo=(sudo); fi
  "${sudo[@]}" apt-get update -qq
  "${sudo[@]}" apt-get install -y -qq --no-install-recommends "$@"
}

if ! command -v ffmpeg > /dev/null; then apt_install ffmpeg; fi
cd "$kit"
npm ci --no-audit --no-fund
npx remotion browser ensure
browser=$(find node_modules/.remotion -type f -name chrome-headless-shell -print -quit)
# Hosted images already carry these for their own Chrome; smaller images may not.
if [ -n "$browser" ] && ldd "$browser" | grep -q 'not found'; then
  apt_install libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libcairo2 \
    libcups2t64 libdbus-1-3 libgbm1 libnss3 libpango-1.0-0 libxcomposite1 \
    libxdamage1 libxfixes3 libxkbcommon0 libxrandr2
fi
