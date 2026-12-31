#!/usr/bin/env bash
# Builds one commit of Shoebox and replaces the three app instances one at a time behind the ALB:
# deregister, drain, replace, health check, register. Lambdas whose code changed get the new code.
set -euo pipefail
sha=$1
rel=/srv/releases/$sha
. /srv/deploy/shoebox.env.sh
mkdir -p "$rel"
git --git-dir=/srv/git/shoebox.git archive "$sha" | tar -x -C "$rel"
echo "--- building shoebox:$sha"
docker build -q -t "shoebox:${sha:0:12}" "$rel/app" >/dev/null
tg() { docker run --rm --network host --env-file /srv/deploy/shoebox.env -v /srv/deploy:/d -v /srv/releases:/srv/releases:ro "shoebox:${sha:0:12}" python /d/tg.py "$@"; }
for i in 1 2 3; do
  port=$((8100 + i))
  echo "--- instance $i (port $port)"
  tg deregister "$port"
  docker rm -f "shoebox-$i" >/dev/null 2>&1 || true
  docker run -d --name "shoebox-$i" --restart unless-stopped --env-file /srv/deploy/shoebox.env \
    -p "$port:8000" "shoebox:${sha:0:12}" >/dev/null
  for _ in $(seq 60); do curl -sf "http://127.0.0.1:$port/healthz" >/dev/null && break; sleep 1; done
  curl -sf "http://127.0.0.1:$port/healthz" >/dev/null || { echo "instance $i failed its health check"; docker logs --tail 30 "shoebox-$i"; exit 1; }
  tg register "$port"
done
for fn in thumbnailer notifier digest; do
  tg lambda "$fn" "/srv/releases/$sha/lambdas" || echo "lambda $fn not updated"
done
echo "--- deployed ${sha:0:12}"
