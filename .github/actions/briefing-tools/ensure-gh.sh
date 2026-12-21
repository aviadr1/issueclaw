#!/usr/bin/env bash
# Use the runner's GitHub CLI when it is new enough, otherwise a pinned release.
set -euo pipefail
have=$(gh --version 2>/dev/null | awk 'NR == 1 {print $3}' || true)
if [ -n "$have" ] && printf '%s\n%s\n' 2.99.0 "$have" | sort -V -C; then
  echo "gh $have is new enough"
  exit 0
fi
version=2.102.0
sha=bb766f710eef8ede859c18578c72c327597cd4c8a85b06001b1f3843c6019386
name="gh_${version}_linux_amd64"
target="${RUNNER_TEMP:-/tmp}"
if curl -fsSL --retry 3 -o "$target/gh.tgz" \
    "https://github.com/cli/cli/releases/download/v$version/$name.tar.gz" &&
  echo "$sha  $target/gh.tgz" | sha256sum -c - &&
  tar -xzf "$target/gh.tgz" -C "$target"; then
  echo "$target/$name/bin" >> "$GITHUB_PATH"
elif [ -n "$have" ]; then
  # Only video in PR comments needs the newer one; never lose a briefing over it.
  echo "::warning::Could not install gh $version; keeping gh $have, which cannot attach video to PR comments"
else
  echo "::error::This runner has no GitHub CLI and gh $version could not be installed"
  exit 1
fi
