#!/usr/bin/env bash
# Build locally on the host architecture. No registry login or publication.
set -euo pipefail
cd "$(dirname "$0")/.."
docker version >/dev/null

app=${APP_IMAGE:-smartlilac-app:local}
browser=${PLAYWRIGHT_IMAGE:-smartlilac-playwright:local}
revision=$(git rev-parse HEAD)
base="smartlilac-base:${revision:0:12}"
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
context=$scratch/source
mkdir "$context"

# COPY . in the existing Dockerfile must never collect local data or credentials.
git archive "$revision" | tar -xf - -C "$context"
node='node:22-alpine3.20@sha256:2289fb1fba0f4633b08ec47b94a89c7e20b829fc5679f9b7b298eaa2f1ed8b7e'
python='python:3.11-slim-bookworm@sha256:239247b4474bd06f64928957080b8b3f0e6b889288c1d1c9cbe77ad489628254'
frontend='docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183'
uv='ghcr.io/astral-sh/uv:0.12.10@sha256:2bb3ebca0a796a155094a27773d290c4b074572e6107f171d88d086682fd2500'
# Stamp the two outputs after installing dependencies, so each new commit can
# reuse npm ci. Match the CI heap limit for Vite, which exhausted 2 GiB locally.
sed -e 's|^RUN npm run build &&|RUN NODE_OPTIONS=--max-old-space-size=6144 npm run build \&\&|' \
    -e "s|^ENV APP_BUILD_HASH=.*$|ENV APP_BUILD_HASH=$revision|" \
    -e "s|^ENV WEBUI_BUILD_HASH=.*$|ENV WEBUI_BUILD_HASH=$revision|" \
    -e "s|^# syntax=docker/dockerfile:1$|# syntax=$frontend|" \
    -e "s|from=ghcr.io/astral-sh/uv:0\.12\.10,|from=$uv,|" \
    -e "s| node:22-alpine3\.20 AS build$| $node AS build|" \
    -e "s|^FROM python:3\.11-slim-bookworm AS base$|FROM $python AS base|" \
    "$context/Dockerfile" > "$context/Dockerfile.pinned"
if [[ $(grep -c '^FROM ' "$context/Dockerfile.pinned") != 2 ]] ||
    ! grep -Fqx "ENV APP_BUILD_HASH=$revision" "$context/Dockerfile.pinned" ||
    ! grep -Fqx "ENV WEBUI_BUILD_HASH=$revision" "$context/Dockerfile.pinned" ||
    ! grep -Fq 'RUN NODE_OPTIONS=--max-old-space-size=6144 npm run build &&' "$context/Dockerfile.pinned" ||
    ! grep -Fqx "# syntax=$frontend" "$context/Dockerfile.pinned" ||
    ! grep -Fq "RUN --mount=from=$uv," "$context/Dockerfile.pinned" ||
    ! grep -Fqx "FROM --platform=\$BUILDPLATFORM $node AS build" "$context/Dockerfile.pinned" ||
    ! grep -Fqx "FROM $python AS base" "$context/Dockerfile.pinned"; then
    echo 'Base image definitions changed. Review the pinned digests.' >&2
    exit 1
fi
mv "$context/Dockerfile.pinned" "$context/Dockerfile"
cat >> "$context/.dockerignore" <<'IGNORE'

**/.env
**/.env.*
**/.webui_secret_key
**/*.sqlite
**/*.sqlite3
**/*.db-*
**/*.pem
**/*.key
IGNORE

docker build -t "$browser" - < deploy/Dockerfile.playwright
# Pyodide uses several download hosts. Retry only an incomplete bundle, with
# a fresh failed layer each time. Never publish or reuse an incomplete build.
for attempt in 1 2 3; do
    if docker build --progress=plain -t "$base" "$context" 2>&1 | tee "$scratch/build.log"; then
        break
    fi
    if [[ $attempt -eq 3 ]] || ! grep -Fq 'No wheel bundled for:' "$scratch/build.log"; then
        exit 1
    fi
    echo "Pyodide bundle incomplete on attempt $attempt. Retrying." >&2
    sleep "$((attempt * 3))"
done
docker build --build-arg "APP_BASE=$base" --build-arg "PLAYWRIGHT_BASE=$browser" -t "$app" - < deploy/Dockerfile.app
docker image inspect --format '{{.Id}} {{.Architecture}} {{.Size}} bytes' "$app" "$browser"
printf 'Built %s and %s from %s in %ss\n' "$app" "$browser" "$revision" "$SECONDS"
