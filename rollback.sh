#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
repo="$(pwd -P)"
root="$repo/../nfc-tracker-backups"
backup="$(readlink -f "$root/latest")"
[[ -d "$backup/data" && -f "$backup/rollback.yaml" ]] || { echo 'No verified upgrade backup found.'; exit 1; }
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
preserved="$root/post-upgrade-$stamp"
umask 077
mkdir -p "$preserved"
echo "Restoring the pre-upgrade database. Changes since the upgrade will remain preserved in $preserved/data."
docker compose down --remove-orphans
mv data "$preserved/data"
if ! cp -a "$backup/data" data; then
  echo "Restore copy failed. The newer data remains at $preserved/data."
  exit 1
fi
docker compose --project-directory "$repo" -f "$backup/rollback.yaml" up -d --no-build --remove-orphans
echo "Previous Docker image and database restored. Keep the newer backup for later recovery."
