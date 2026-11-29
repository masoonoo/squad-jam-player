#!/bin/bash
set -e
DOMAIN="squadjam.duckdns.org"

if [ ! -f /swapfile ]; then
  fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

apt update && apt install -y python3-venv python3-pip ffmpeg caddy

mkdir -p /opt/jam-player
tar -xzf /root/jam-player.tar.gz -C /opt/jam-player
cd /opt/jam-player
sed -i 's/CACHE_MAX_GB=.*/CACHE_MAX_GB=4.0/' .env || echo "CACHE_MAX_GB=4.0" >> .env

python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install fastapi "uvicorn[standard]" ytmusicapi yt-dlp python-dotenv httpx mutagen aiofiles

cat <<EOF > /etc/systemd/system/squadjam.service
[Unit]
Description=Squad Jam Player
After=network.target

[Service]
WorkingDirectory=/opt/jam-player
ExecStart=/opt/jam-player/venv/bin/uvicorn main:app --host 127.0.0.1 --port 8000
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now squadjam

cat <<EOF > /etc/caddy/Caddyfile
$DOMAIN {
    reverse_proxy 127.0.0.1:8000
}
EOF

systemctl restart caddy
systemctl status squadjam --no-pager
