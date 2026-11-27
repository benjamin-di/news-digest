#!/usr/bin/env bash
# Build local source and exercise it with network access disabled. Never publish.
set -euo pipefail
cd "$(dirname "$0")/.."
image="news-digest-check:$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
cleanup() { docker image rm "$image" >/dev/null 2>&1 || true; }
trap cleanup EXIT
revision="$(git rev-parse HEAD)"
docker compose config --quiet
docker build --build-arg "VCS_REF=$revision" -t "$image" .
docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges --tmpfs /tmp:uid=1000,gid=1000,mode=0700 \
  --entrypoint /bin/sh "$image" -ec '
    test "$(id -u)" = 1000
    umask 077
    mkdir -p /tmp/config/secrets
    cp /app/examples/digest.toml /app/examples/targets.yaml /tmp/config/
    printf "%s\n" synthetic-token > /tmp/config/secrets/newsclip-token
    printf "%s\n" synthetic-key > /tmp/config/secrets/model-key
    news-digest --version
    news-digest doctor --config /tmp/config/digest.toml
    test ! -e /tmp/config/state
    news-digest replay --capture /app/examples/replay.json --out /tmp/replay
    test -s /tmp/replay/replay.html
    test -s /tmp/replay/replay.md
  '
