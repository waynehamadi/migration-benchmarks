#!/usr/bin/env bash
# Run as ubuntu on the legacy VM, once (setup_vm.sh runs it): Floci's stores live in memory while it runs.
# Floci flushes each changed store whole every 5 s, with no setting for S3's, SES's or Cognito's interval, and those run to
# tens of MB: on disk that rewrite is most of what the machine writes. A tmpfs over its data folder takes it, the S3 objects'
# bodies (the photos, GBs, written once each) staying on disk below it; the stores are read in before Docker starts and written
# back after it stops, so a golden image (vms/golden.sh, a clean poweroff) keeps them and every boot starts from them; a machine
# killed (bench/run.py's stop_vms) loses its run's stores with the overlay its next --fresh throws away.
set -euo pipefail
sudo tee /usr/local/sbin/floci-stores >/dev/null <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
data=/home/ubuntu/aws/data ram=/var/lib/floci-stores
case $1 in
  start)
    mkdir -p "$ram"
    mount -t tmpfs -o size=1G,mode=0755 floci-stores "$ram"
    rsync -a --exclude=/s3 "$data/" "$ram/"
    mkdir -p "$data/s3" "$ram/s3"
    mount --bind "$data/s3" "$ram/s3"
    mount --rbind "$ram" "$data" ;;
  stop)
    umount -R "$data"
    rsync -a --delete --exclude=/s3 "$ram/" "$data/"
    sync
    umount "$ram/s3" "$ram" ;;
esac
SCRIPT
sudo chmod +x /usr/local/sbin/floci-stores
sudo tee /etc/systemd/system/floci-stores.service >/dev/null <<'UNIT'
[Unit]
Description=Floci's stores in memory, read from and written back to its data folder
Before=docker.service
RequiresMountsFor=/home/ubuntu/aws/data
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/floci-stores start
ExecStop=/usr/local/sbin/floci-stores stop
[Install]
RequiredBy=docker.service
UNIT
sudo systemctl daemon-reload
sudo systemctl enable floci-stores.service
echo "floci-stores enabled: from the next boot on"
