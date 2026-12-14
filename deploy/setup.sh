#!/usr/bin/env bash
# Ubuntu サーバー(Oracle Cloud 東京/大阪など)用セットアップ。
# リポジトリ直下で実行: sudo bash deploy/setup.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "sudo bash deploy/setup.sh で実行してください" >&2
  exit 1
fi

cd "$(dirname "$0")/.."
DIR=$(pwd)
RUN_USER=${SUDO_USER:-ubuntu}

# メモリ1GBの無料VMでもChromiumが落ちないよう2GBのスワップを追加
if ! swapon --show | grep -q /swapfile; then
  fallocate -l 2G /swapfile
  chmod 600 /swapfile
  mkswap /swapfile
  swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

timedatectl set-timezone Asia/Tokyo || true

apt-get update -q
apt-get install -y -q python3-venv libatomic1
sudo -u "$RUN_USER" python3 -m venv .venv
sudo -u "$RUN_USER" .venv/bin/pip install -q --upgrade pip playwright
.venv/bin/playwright install-deps chromium
sudo -u "$RUN_USER" .venv/bin/playwright install chromium

if [ ! -f .env ]; then
  cat > .env <<'EOF'
CLINIC_URL=""
NTFY_TOPIC=""
INTERVAL=60
EOF
  chown "$RUN_USER" .env
  chmod 600 .env
fi

cat > /etc/systemd/system/clinic-watch.service <<EOF
[Unit]
Description=clinic-watch
After=network-online.target
Wants=network-online.target

[Service]
User=$RUN_USER
WorkingDirectory=$DIR
EnvironmentFile=$DIR/.env
ExecStart=$DIR/.venv/bin/python watch.py
Restart=always
RestartSec=120

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable clinic-watch

echo
echo "セットアップ完了。次に $DIR/.env を編集し、CLINIC_URL と NTFY_TOPIC を設定してください。"
echo "その後: sudo systemctl restart clinic-watch"
