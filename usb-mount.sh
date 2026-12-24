#!/usr/bin/env bash
# List or mount an existing USB filesystem without formatting it.
set -euo pipefail
cd "$(dirname "$0")"
root=/mnt/flower-ledger-usb
if [[ $# -eq 0 ]]; then
  lsblk -o NAME,TRAN,FSTYPE,LABEL,UUID,SIZE,MOUNTPOINTS
  echo
  echo 'Choose the filesystem UUID of your USB drive (not the Pi system disk).'
  echo 'Then run: sudo bash usb-mount.sh YOUR-UUID'
  exit 0
fi
[[ $# -eq 1 && "$1" =~ ^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$ ]] || { echo 'Supply one filesystem UUID.'; exit 1; }
[[ $EUID -eq 0 ]] || { echo 'Run with sudo.'; exit 1; }
uuid="$1"
[[ -f .env && -d data ]] || { echo 'Install or upgrade Flower Ledger first.'; exit 1; }
# Never overwrite a custom local Compose override.
for custom in compose.override.yml docker-compose.override.yml docker-compose.override.yaml; do
  [[ ! -e "$custom" ]] || { echo "Existing custom override: $custom. Merge compose.usb.yaml manually."; exit 1; }
done
if [[ -e compose.override.yaml ]] && ! cmp -s compose.usb.yaml compose.override.yaml; then
  echo 'Existing custom compose.override.yaml. Merge compose.usb.yaml manually.'; exit 1
fi

device="$(readlink -e "/dev/disk/by-uuid/$uuid")" || { echo 'USB filesystem not found.'; exit 1; }
[[ -b "$device" ]] || { echo 'Not a block device.'; exit 1; }
devpath="$(readlink -e "/sys/class/block/${device##*/}")"
[[ "$devpath" =~ /usb[0-9]+/ ]] || { echo 'Refusing a non-USB device.'; exit 1; }
type="$(blkid -s TYPE -o value "$device")"
case "$type" in ext2|ext3|ext4|vfat|exfat|ntfs3|xfs) ;; *) echo "Unsupported filesystem: $type (use a native Linux filesystem such as ext4, FAT or exFAT)."; exit 1;; esac
# Reject a drive containing any of the Pi's system/data filesystems.
for path in / /boot /boot/firmware "$PWD/data"; do
  [[ -e "$path" ]] || continue
  source="$(findmnt -n -o MAJ:MIN -T "$path")"
  [[ -n "$source" ]] || continue
  sys="$(readlink -e "/sys/dev/block/$source" || true)"
  [[ -z "$sys" ]] && continue
  disk="$devpath"
  [[ ! -e "$devpath/partition" ]] || disk="$(dirname "$devpath")"
  if [[ "$sys" == "$disk" || "$sys" == "$disk/"* ]]; then
    echo 'Refusing a USB drive containing the Pi system or ledger data.'; exit 1
  fi
done
mkdir -p "$root"
[[ ! -L "$root" ]] || { echo 'USB root must not be a symlink.'; exit 1; }
# A dedicated shared mount lets future child mounts propagate into Docker.
if ! mountpoint -q "$root"; then mount --bind "$root" "$root"; fi
mount --make-rshared "$root"
target="$root/$uuid"
mkdir -p "$target"
[[ ! -L "$target" ]] || { echo 'USB mount point must not be a symlink.'; exit 1; }
if mountpoint -q "$target"; then
  [[ "$(findmnt -n -o MAJ:MIN --mountpoint "$target")" == "$(lsblk -dnro MAJ:MIN "$device")" ]] || { echo 'Another filesystem is mounted at the target.'; exit 1; }
else
  # The host may already have the drive mounted by a desktop automounter.
  # Mount the same device at our dedicated mountpoint; never unmount other paths.
  mount -o rw,nosuid,nodev,noexec "$device" "$target"
fi
# Opt in to the host mount only after a real USB drive was mounted.
# Non-USB installations retain their original Compose file unchanged.
if [[ ! -e compose.override.yaml ]]; then
  install -m 0644 compose.usb.yaml compose.override.yaml
fi
docker compose config -q
echo "USB mounted: $target"
echo 'Refresh Flower Ledger → NFC & backups → Backup & restore.'
# Docker may have been started before the root became a shared mount.
if docker compose ps -q tracker | grep -q .; then
  if ! docker compose exec -T tracker python -c 'import sys; sys.exit(0 if any(line.split()[4] == "/usb-backups/"+sys.argv[1] for line in open("/proc/self/mountinfo")) else 1)' "$uuid"; then
    echo 'Recreating containers to make the new mount visible (data is retained).'
    docker compose up -d --no-build --force-recreate
  fi
fi
echo 'The drive must be mounted again after unplugging/rebooting. No formatting or fstab edits were performed.'
