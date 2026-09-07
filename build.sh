#!/bin/bash
# Busteerr Build & Deploy Script
# Baut das Image neu, startet den Container und räumt alte Images auf.
#
# Verwendung:  sudo bash /opt/busteerr/build.sh

set -e

echo "=== Busteerr Build & Deploy ==="

echo "1/4 - Baue neues Image..."
docker build -t busteerr:latest /opt/busteerr

echo "2/4 - Stoppe alten Container..."
docker stop busteerr 2>/dev/null || true
docker rm busteerr 2>/dev/null || true

echo "3/4 - Starte neuen Container..."
docker run -d \
  --name busteerr \
  --restart unless-stopped \
  --network host \
  -v /media/pi/Seagate/busteerr_config:/config \
  -e "SECRET_KEY=${SECRET_KEY}" \
  -e "TZ=Europe/Zurich" \
  busteerr:latest

echo "4/4 - Räume alte Images auf..."
docker image prune -f

echo ""
echo "=== Fertig! ==="
docker logs busteerr 2>&1 | grep -E "Listening|Scheduler" | head -5
