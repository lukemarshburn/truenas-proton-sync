#!/bin/sh
# Smoke test run inside the built image (CI). Exercises the entrypoint's
# credential-store setup, the real Proton CLI, and the e2e suite (fake CLI).
set -eu
IMAGE="$1"
WORK=$(mktemp -d)
trap 'docker rm -f ps-smoke >/dev/null 2>&1 || true; sudo rm -rf "$WORK"' EXIT
mkdir -p "$WORK/config" "$WORK/data" "$WORK/restore"
echo "hello" > "$WORK/data/hello.txt"

echo "== real CLI + pass store: expect 'need to login'"
out=$(docker run --rm -v "$WORK/config:/config" "$IMAGE" proton-drive filesystem list / --json 2>&1 || true)
echo "$out"
echo "$out" | grep -qi "need to login" || { echo "unexpected output"; exit 1; }

echo "== pass round trip with the generated key"
docker run --rm -v "$WORK/config:/config" "$IMAGE" sh -c \
  'printf "secret-123" | pass insert -m -f smoke/test >/dev/null && pass show smoke/test | grep -q secret-123 && pass rm -f smoke/test >/dev/null && echo ok'

echo "== unit tests"
docker run --rm "$IMAGE" python tests/test_batches.py

echo "== e2e suite inside the image (fake Proton backend)"
docker run --rm "$IMAGE" python tests/e2e.py | grep -v "INFO:"

echo "== server boots and is healthy"
docker run -d --name ps-smoke -p 18080:8080 -v "$WORK/config:/config" -v "$WORK/data:/mnt/data:ro" "$IMAGE"
for i in $(seq 1 40); do
  if curl -fsS http://127.0.0.1:18080/api/health; then echo; break; fi
  sleep 1
done
curl -fsS http://127.0.0.1:18080/ | grep -q "ProtonSync"
curl -fsS http://127.0.0.1:18080/api/session | grep -q '"setup_needed":true'
docker logs ps-smoke 2>&1 | tail -5
echo "SMOKE TEST PASSED"
