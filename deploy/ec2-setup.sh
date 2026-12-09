#!/bin/bash
# Oppain Optimizer - AWS EC2 setup script (Ubuntu)
# Run AFTER cloning the repo to /opt/rtx-local
#
# ffmpeg powers the HEVC clean remux and the optional HEVC -> H.264 conversion.
# certbot issues the Let's Encrypt certificate used by nginx/rtx-local.conf.

set -e

sudo apt update
sudo apt install -y nginx python3 git ffmpeg certbot python3-certbot-nginx

sudo cp rtx-local.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rtx-local

sudo ln -sf /opt/rtx-local/nginx/rtx-local.conf /etc/nginx/sites-available/rtx-local
sudo ln -sf /etc/nginx/sites-available/rtx-local /etc/nginx/sites-enabled/rtx-local
sudo nginx -t && sudo systemctl reload nginx

ffmpeg -version | head -n 1

sudo certbot --nginx -d "${1:-yourdomain.com}"
