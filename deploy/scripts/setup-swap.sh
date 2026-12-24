#!/usr/bin/env bash
# =============================================================================
# Create a swap file on the VPS, so a short RAM spike (traffic, docker pull)
# slows the server down a little instead of triggering the OOM killer.
#
# Install:  sudo install -m 750 setup-swap.sh /usr/local/sbin/setup-swap.sh
# Check:    sudo /usr/local/sbin/setup-swap.sh --check    (changes nothing)
# Run:      sudo /usr/local/sbin/setup-swap.sh            (2 GB)
#           sudo /usr/local/sbin/setup-swap.sh 1          (1 GB)
#
# Safety:
#   - Does nothing if any swap is already active, so it is safe to re-run.
#   - Never overwrites an existing /swapfile.
#   - Refuses if the disk would be left with less than 5 GB free.
#   - /etc/fstab is changed last, validated first, and backed up.
#   - If any step fails, everything this run created is removed again.
# =============================================================================
set -euo pipefail
umask 077                  # the swap file can contain secrets from RAM: root-only

SWAPFILE="/swapfile"
FSTAB="/etc/fstab"
MIN_FREE_MB=5120           # disk space that must remain after creating the file

die() { echo "ERROR: $*" >&2; exit 1; }

# ---- 1. Arguments ------------------------------------------------------------
CHECK_ONLY=0
SIZE_GB=2
for arg in "$@"; do
  case "$arg" in
    --check) CHECK_ONLY=1 ;;
    1|2)     SIZE_GB="$arg" ;;
    *)       echo "usage: $0 [--check] [1|2]   (size in GB, default 2)" >&2; exit 2 ;;
  esac
done
SIZE_MB=$(( SIZE_GB * 1024 ))

# ---- 2. Preflight: nothing is changed in this section ------------------------
[[ "$(uname -s)" == "Linux" ]] || die "Run this on the VPS (Linux), not on your laptop."
[[ $EUID -eq 0 ]] || die "Run as root (sudo)."
for cmd in dd df findmnt mkswap swapon swapoff systemd-detect-virt; do
  command -v "$cmd" >/dev/null || die "Required command not found: $cmd"
done

# OpenVZ/LXC servers share the host's kernel; swap is controlled by the provider.
if systemd-detect-virt --container --quiet; then
  die "This server is a container (OpenVZ/LXC). Ask your provider about swap."
fi

active="$(swapon --show=NAME,SIZE,USED --noheadings)"
if [[ -n "$active" ]]; then
  echo "Swap is already active. Nothing changed:"
  echo "$active"
  if ! grep -qE '^[^#[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]+swap([[:space:]]|$)' "$FSTAB"; then
    echo "NOTE: no swap entry in $FSTAB, so it may not come back after a reboot." >&2
  fi
  exit 0
fi

# -L also catches a dangling symlink, which -e misses.
if [[ -e "$SWAPFILE" || -L "$SWAPFILE" ]]; then
  die "$SWAPFILE exists but is not active. Inspect it yourself; refusing to touch it."
fi
if grep -qE '^[^#[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]+swap([[:space:]]|$)' "$FSTAB"; then
  die "$FSTAB already has a swap entry, but no swap is active. Fix that first."
fi

# Swap files need special handling on btrfs/zfs/overlay, so only allow these two.
fstype="$(findmnt -n -o FSTYPE --target "$(dirname "$SWAPFILE")")"
case "$fstype" in
  ext4|xfs) ;;
  *) die "Unsupported filesystem for a swap file: $fstype (need ext4 or xfs)" ;;
esac

free_mb="$(df --output=avail -B1M "$(dirname "$SWAPFILE")" | tail -n1 | tr -d ' ')"
[[ "$free_mb" =~ ^[0-9]+$ ]] || die "Could not read free disk space."
if (( free_mb - SIZE_MB < MIN_FREE_MB )); then
  die "Only ${free_mb} MB free; need $(( SIZE_MB + MIN_FREE_MB )) MB (swap + 5 GB reserve)."
fi

findmnt --verify --tab-file "$FSTAB" >/dev/null 2>&1 \
  || die "$FSTAB already has errors. Run 'findmnt --verify' and fix them first."

echo "Preflight OK: ${SIZE_GB} GB swap at $SWAPFILE ($fstype, ${free_mb} MB free)."
if (( CHECK_ONLY )); then echo "--check: nothing changed."; exit 0; fi

# ---- 3. Undo everything if a later step fails or the SSH session drops -------
created=0
finished=0
fstab_new=""
cleanup() {
  local code=$?
  trap - EXIT
  trap '' INT TERM HUP
  if (( ! finished )); then
    if [[ -n "$fstab_new" ]]; then rm -f "$fstab_new"; fi
    if (( created )); then
      echo "Setup did not finish; undoing." >&2
      # Never delete a swap file the kernel is still using.
      if swapon --show=NAME --noheadings | grep -qxF "$SWAPFILE" && ! swapoff "$SWAPFILE"; then
        echo "WARNING: could not disable $SWAPFILE; left in place." >&2
      else
        rm -f "$SWAPFILE"
      fi
    fi
  fi
  exit "$code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# ---- 4. Create and enable the swap file --------------------------------------
# noclobber: fail if the file appeared since the check above.
( set -o noclobber; : > "$SWAPFILE" ) || die "Could not create $SWAPFILE"
created=1
chmod 600 "$SWAPFILE"
echo "Writing ${SIZE_GB} GB (can take a minute)..."
# dd instead of fallocate: guarantees a file without holes, which swapon needs.
dd if=/dev/zero of="$SWAPFILE" bs=1M count="$SIZE_MB" conv=notrunc,fsync status=none
mkswap "$SWAPFILE" >/dev/null
swapon "$SWAPFILE"

# ---- 5. Persist across reboots (last, because a bad fstab can break boot) ----
fstab_new="$(mktemp "$FSTAB.XXXXXX")"
cp -p "$FSTAB" "$fstab_new"
# Add a final newline if missing, so our entry can't merge with the last line.
if [[ -s "$fstab_new" && -n "$(tail -c1 "$fstab_new")" ]]; then echo >> "$fstab_new"; fi
# nofail: the server still boots normally if the swap file is ever missing.
echo "$SWAPFILE none swap sw,nofail 0 0" >> "$fstab_new"
findmnt --verify --tab-file "$fstab_new" >/dev/null 2>&1 \
  || die "The new fstab failed validation; $FSTAB was not changed."
backup="$FSTAB.bak-$(date -u +%Y%m%dT%H%M%SZ)"
cp -p "$FSTAB" "$backup"

trap '' INT TERM HUP       # don't get interrupted between these two lines
mv "$fstab_new" "$FSTAB"   # atomic: fstab is always either the old or new file
finished=1

echo "Swap enabled. Previous fstab saved as $backup"
swapon --show
