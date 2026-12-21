#!/usr/bin/env bash
# Run from the checked-out analytics branch. Existing credentials are never modified.
set -euo pipefail
cd "$(dirname "$0")"
repo="$(pwd -P)"
[[ -f .env && -d data ]] || { echo "Existing installation not found. For a new installation use install.sh."; exit 1; }
docker compose version >/dev/null
umask 077
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
root="$repo/../nfc-tracker-backups"
backup="$root/$stamp"
mkdir -p "$backup"
cid="$(docker compose ps -q tracker)"
[[ -n "$cid" ]] || { echo "Start the existing tracker before running this script, or back up data manually."; exit 1; }
old_image="$(docker inspect --format '{{.Image}}' "$cid")"
rollback_image="nfc-medication-tracker:rollback-$stamp"
docker image tag "$old_image" "$rollback_image"
cat > "$backup/rollback.yaml" <<EOF
services:
  tracker:
    image: $rollback_image
    pull_policy: never
    ports:
      - '8088:8080'
    env_file: .env
    volumes:
      - ./data:/data
    restart: unless-stopped
EOF
printf 'Building new image (old tracker continues running)...\n'
docker compose build tracker
printf 'Stopping tracker and taking consistent backup...\n'
docker compose stop tracker maintenance
if ! cp -a data "$backup/data"; then
  echo "Backup failed. Restarting the previous image."
  docker compose --project-directory "$repo" -f "$backup/rollback.yaml" up -d --no-build --remove-orphans
  exit 1
fi
ln -sfn "$backup" "$root/latest"
printf 'Backup saved: %s\n' "$backup"
docker compose up -d --no-build --force-recreate
for attempt in $(seq 1 30); do
  if docker compose exec -T tracker python -c 'import os,urllib.request,base64; a=base64.b64encode(("admin:"+os.environ["ADMIN_PASSWORD"]).encode()).decode(); r=urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8080/",headers={"Authorization":"Basic "+a}),timeout=3); assert r.status==200 and b"Flower Ledger" in r.read()' >/dev/null 2>&1; then
    printf 'Dashboard is responding. Open http://%s:8088\n' "$(hostname -I | awk '{print $1}')"
    docker compose ps
    printf 'To restore the prior version if necessary: sudo bash rollback.sh\n'
    exit 0
  fi
  sleep 2
done
echo "Dashboard health check failed. Run sudo bash rollback.sh to restore the previous image and data."
docker compose logs --tail=40 tracker
exit 1
