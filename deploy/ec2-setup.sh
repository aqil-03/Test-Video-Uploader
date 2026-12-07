#!/bin/bash
# RTX Local - AWS EC2 setup script (Ubuntu)
# Run AFTER cloning the repo to /opt/rtx-local

sudo apt update && sudo apt install -y nginx python3 git
sudo cp rtx-local.service /etc/systemd/system/
sudo systemctl enable --now rtx-local
sudo ln -s /opt/rtx-local/nginx/rtx-local.conf /etc/nginx/sites-available/rtx-local
sudo ln -s /etc/nginx/sites-available/rtx-local /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
sudo certbot --nginx -d "${1:-yourdomain.com}"
