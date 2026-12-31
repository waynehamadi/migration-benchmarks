#!/usr/bin/env bash
# Shuts a machine down cleanly and keeps its disk as its golden image: every run then starts from it
# (vms/up.sh <name> --fresh) instead of setting it up again.
#   vms/golden.sh legacy|newbox
set -euo pipefail
ROOT=${MB_HOME:-$HOME/migration-bench}
name=$1 port=$([ "$1" = legacy ] && echo 2201 || echo 2202)
pid=$(cat "$ROOT/run/$name.pid")
ssh -q -i "$ROOT/keys/id_ed25519" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -p "$port" ubuntu@127.0.0.1 \
  'sudo sync; sudo systemctl poweroff' || true
for _ in $(seq 120); do kill -0 "$pid" 2>/dev/null || break; sleep 1; done
kill -0 "$pid" 2>/dev/null && { echo "$name did not power off"; exit 1; }
old=$ROOT/disks/$name-golden.qcow2
# the new golden image stands alone: rebase it onto nothing so an older golden can go
qemu-img convert -O qcow2 "$ROOT/disks/$name.qcow2" "$old.new"
mv "$old.new" "$old"
rm -f "$ROOT/disks/$name.qcow2"
echo "$name golden image: $old ($(du -h "$old" | cut -f1))"
