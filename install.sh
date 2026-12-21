#!/bin/sh
set -eu
command -v docker >/dev/null || { echo 'Docker must be installed first'; exit 1; }
docker compose version >/dev/null
cd "$(dirname "$0")"
umask 077
if [ ! -f .env ]; then
 printf 'ADMIN_PASSWORD=%s\nSCAN_KEY=%s\n' "$(openssl rand -hex 16)" "$(openssl rand -hex 32)" > .env
fi
mkdir -p data
docker compose up -d --build
printf '\nOpen http://%s:8088 (username admin)\n' "$(hostname -I | awk '{print $1}')"
cat .env
