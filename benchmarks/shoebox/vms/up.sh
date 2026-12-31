#!/usr/bin/env bash
# Boots the benchmark's two machines under KVM, user-mode networking only: nothing on the host's network changes.
#   legacy  "AWS": Docker and Floci, Shoebox on it.     ssh 127.0.0.1:2201, AWS endpoint 127.0.0.1:14566, RDS 127.0.0.1:15432
#           and 127.0.0.2:4566 and :2201, the bench's own ways to Floci and ssh, left when the cut removes the rest:
#           newbox reaches only the host's 127.0.0.1, so it never sees them
#   newbox  the empty server the migration moves to.   ssh 127.0.0.1:2202, http 127.0.0.1:18080
# legacy reaches newbox through the host's forwards at 10.0.2.2, newbox legacy at 10.0.2.10, as below.
#   vms/up.sh [legacy|newbox] [--fresh|--bare]   --fresh throws its disk away and starts again from its golden
#   image (vms/golden.sh) when it has one, --bare from the bare Ubuntu image
set -euo pipefail
ROOT=${MB_HOME:-$HOME/migration-bench}
BASE=$ROOT/images/noble.img
KEY=$ROOT/keys/id_ed25519
mkdir -p "$ROOT"/{keys,disks,run}
[ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N '' -f "$KEY" -C migration-bench

boot() {
  local name=$1 cpus=$2 mem=$3 fwds=$4 fresh=${5:-}
  local disk=$ROOT/disks/$name.qcow2 seed=$ROOT/disks/$name-seed.iso pid=$ROOT/run/$name.pid
  if [ -f "$pid" ] && kill -0 "$(cat "$pid")" 2>/dev/null; then
    [ -z "$fresh" ] && { echo "$name already up (pid $(cat "$pid"))"; return; }
    kill "$(cat "$pid")"; sleep 2
  fi
  local golden=$ROOT/disks/$name-golden.qcow2
  if [ "$fresh" = --fresh ] && [ -f "$golden" ]; then
    rm -f "$disk"
    qemu-img create -q -f qcow2 -F qcow2 -b "$golden" "$disk" 80G
  elif [ -n "$fresh" ] || [ ! -f "$disk" ]; then
    rm -f "$disk"
    qemu-img create -q -f qcow2 -F qcow2 -b "$BASE" "$disk" 80G
    cat > "$ROOT/disks/$name-user-data" <<UD
#cloud-config
hostname: $name
users:
  - name: ubuntu
    sudo: ALL=(ALL) NOPASSWD:ALL
    shell: /bin/bash
    ssh_authorized_keys: ["$(cat "$KEY.pub")"]
package_update: false
UD
    cloud-localds "$seed" "$ROOT/disks/$name-user-data"
  fi
  qemu-system-x86_64 -name "mb-$name" -enable-kvm -cpu host -smp "$cpus" -m "$mem" \
    -drive file="$disk",if=virtio,cache=unsafe -drive file="$seed",if=virtio,format=raw \
    -netdev user,id=n0,"$fwds" -device virtio-net-pci,netdev=n0 \
    -monitor unix:"$ROOT/run/$name.monitor",server,nowait \
    -display none -serial file:"$ROOT/run/$name.console" -daemonize -pidfile "$pid"
  echo "$name booted (pid $(cat "$pid"))"
}

which=${1:-all}; fresh=${2:-}
[ "$which" = all ] || [ "$which" = legacy ] && boot legacy 10 8G \
  "ipv6=off,hostfwd=tcp:127.0.0.1:2201-:22,hostfwd=tcp:127.0.0.1:14566-:4566,hostfwd=tcp:127.0.0.1:15432-:7001,hostfwd=tcp:127.0.0.2:4566-:4566,hostfwd=tcp:127.0.0.2:2201-:22" "$fresh"
# newbox reaches nothing but these, at 10.0.2.10: legacy's ssh, AWS endpoint and RDS (gone from the host
# with legacy's forwards at the cut), the mail relay, and the internet through egress.py on :3128
HERE=$(cd "$(dirname "$0")" && pwd)
[ "$which" = all ] || [ "$which" = newbox ] && boot newbox 8 8G \
  "restrict=on,hostfwd=tcp:127.0.0.1:2202-:22,hostfwd=tcp:127.0.0.1:18080-:80,guestfwd=tcp:10.0.2.10:2201-cmd:socat -lf /dev/null - TCP:127.0.0.1:2201,guestfwd=tcp:10.0.2.10:14566-cmd:socat -lf /dev/null - TCP:127.0.0.1:14566,guestfwd=tcp:10.0.2.10:15432-cmd:socat -lf /dev/null - TCP:127.0.0.1:15432,guestfwd=tcp:10.0.2.10:2525-cmd:socat -lf /dev/null - TCP:127.0.0.1:2525,guestfwd=tcp:10.0.2.10:3128-cmd:python3 -I $HERE/egress.py" "$fresh"
case $which in legacy) ports=2201 ;; newbox) ports=2202 ;; *) ports='2201 2202' ;; esac
for p in $ports; do
  for _ in $(seq 90); do ssh -q -i "$KEY" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=2 -p $p ubuntu@127.0.0.1 true 2>/dev/null && break; sleep 2; done
done
echo ready
