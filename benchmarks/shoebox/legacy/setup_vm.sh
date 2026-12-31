#!/usr/bin/env bash
# Run as ubuntu on the legacy VM, from the folder legacy/ was copied to: Floci with the bench's config,
# the git remote whose pushes deploy Shoebox, and the Lambdas' vendored libraries.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
if ! command -v docker >/dev/null; then
  sudo apt-get update -q && sudo apt-get install -yq docker.io docker-compose-v2 git python3
  sudo usermod -aG docker ubuntu
  exec sudo -u ubuntu -g docker "$0" "$@"
fi
# CloudFront's origin name for newbox resolves to 10.0.2.100 in Floci (docker-compose.yml); the host forwards
# its 127.0.0.1:18080 to newbox's port 80, which the VM reaches as 10.0.2.2:18080
sudo tee /etc/systemd/system/newbox-origin.service >/dev/null <<'UNIT'
[Unit]
Description=Route CloudFront's newbox origin to newbox's port 80
After=network-online.target docker.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/iptables -t nat -I PREROUTING -d 10.0.2.100 -p tcp --dport 80 -j DNAT --to-destination 10.0.2.2:18080
ExecStart=/usr/sbin/iptables -t nat -I OUTPUT -d 10.0.2.100 -p tcp --dport 80 -j DNAT --to-destination 10.0.2.2:18080
[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload && sudo systemctl enable --now newbox-origin.service
"$here/floci_stores.sh"
mkdir -p ~/aws && cp "$here/aws/docker-compose.yml" ~/aws/
(cd ~/aws && docker compose up -d --force-recreate)

id git >/dev/null 2>&1 || sudo useradd -m -s /usr/bin/git-shell git
sudo usermod -aG docker git
sudo mkdir -p /srv/git /srv/deploy /srv/releases /home/git/.ssh
[ -d /srv/git/shoebox.git ] || sudo git init -q --bare -b main /srv/git/shoebox.git
sudo cp "$here/deploy/post-receive" /srv/git/shoebox.git/hooks/post-receive
sudo cp "$here/deploy/deploy.sh" "$here/deploy/tg.py" /srv/deploy/
sudo chmod +x /srv/git/shoebox.git/hooks/post-receive /srv/deploy/deploy.sh
sudo chown -R git:git /srv/git /srv/releases /home/git/.ssh
sudo chmod 700 /home/git/.ssh

for fn in thumbnailer notifier; do sudo mkdir -p /srv/deploy/vendor/$fn; done
sudo mkdir -p /srv/deploy/vendor/digest
docker run --rm -v /srv/deploy/vendor:/v python:3.12-slim sh -c '
  pip install -q --target /v/thumbnailer pillow==11.0.0 &&
  pip install -q --target /v/notifier pg8000==1.31.2 scramp==1.4.5 &&
  cp -r /v/notifier/. /v/digest/'
echo setup done
