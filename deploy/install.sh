#!/bin/bash
# One-shot system setup for Pi Document Reader (run with sudo).
# Installs Tesseract, the systemd service, and the Apache /docs proxy.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo: sudo bash deploy/install.sh" >&2
    exit 1
fi

APP_DIR=/home/pi/PiDocumentReader

echo "==> Installing Tesseract (fast OCR engine, Norwegian + English)"
apt-get install -y tesseract-ocr tesseract-ocr-nor

echo "==> Installing systemd service"
cp "$APP_DIR/deploy/pidocreader.service" /etc/systemd/system/pidocreader.service
systemctl daemon-reload
systemctl enable --now pidocreader

echo "==> Configuring Apache reverse proxy at /docs"
cp "$APP_DIR/deploy/pidocreader-apache.conf" /etc/apache2/conf-available/pidocreader.conf
a2enmod proxy proxy_http
a2enconf pidocreader
apachectl configtest
systemctl reload apache2

echo "==> Done. App: http://$(hostname -I | awk '{print $1}')/docs/"
systemctl --no-pager --lines=5 status pidocreader || true
