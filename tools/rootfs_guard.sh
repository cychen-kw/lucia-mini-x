#!/bin/sh
# Keeps the stock kernel's boot-time signature check of system_a happy after an edit.
# Run as root in the STOCK system on the speaker (adb shell), not in the Alpine chroot.
#   rootfs_guard.sh save     before the first edit: store the checked regions and their hash
#   rootfs_guard.sh check    compare now against the saved hash; exit 0 = safe to reboot
#   rootfs_guard.sh restore  after the edit, with / read-only again: put the checked regions back
# The kernel hashes 10 regions of 1 MiB (0, 2, ... 18 MiB) plus 50 bytes of the "EXTC" header behind
# the file system. Edits elsewhere survive; one read-write mount already changes region 0.
# DEV and KEEP can be overridden, e.g. to try it on an image file.
set -e
DEV=${DEV:-/dev/mmcblk0p8}
KEEP=${KEEP:-/data/rootfs_guard}
REGIONS="0 2 4 6 8 10 12 14 16 18"

die() { echo "rootfs_guard: $*" >&2; exit 1; }
bytes() { dd if="$DEV" bs=1 skip="$1" count="$2" 2>/dev/null | hexdump -v -e '1/1 "%02x"'; }

le=$(bytes 1028 4)                                  # ext4 block count, little endian
END=$((0x$(echo "$le" | sed 's/\(..\)\(..\)\(..\)\(..\)/\4\3\2\1/')))
HEAD=$(dd if="$DEV" bs=4096 skip="$END" count=1 2>/dev/null | dd bs=18 count=1 2>/dev/null | hexdump -v -e '1/1 "%02x"')
[ "$HEAD" = "45585443000000100000001000000000000a" ] ||
    die "signature header not as expected on $DEV ($HEAD): other firmware? Do not edit system_a."

digest() {
    { for m in $REGIONS; do dd if="$DEV" bs=1048576 skip="$m" count=1 2>/dev/null; done
      dd if="$DEV" bs=4096 skip="$END" count=1 2>/dev/null | dd bs=50 count=1 2>/dev/null; } | sha256sum | cut -c1-64
}

case "$1" in
save)
    [ ! -e "$KEEP/hash" ] || die "already saved in $KEEP"
    mkdir -p "$KEEP"
    for m in $REGIONS; do dd if="$DEV" of="$KEEP/$m" bs=1048576 skip="$m" count=1 2>/dev/null; done
    h=$(digest)
    s=$({ for m in $REGIONS; do cat "$KEEP/$m"; done
          dd if="$DEV" bs=4096 skip="$END" count=1 2>/dev/null | dd bs=50 count=1 2>/dev/null; } | sha256sum | cut -c1-64)
    [ "$h" = "$s" ] || die "saved copy does not match the partition"
    echo "$h" > "$KEEP/hash"
    sync
    echo "saved $h" ;;
check)
    [ -s "$KEEP/hash" ] || die "nothing saved"
    [ "$(digest)" = "$(cat "$KEEP/hash")" ] || die "CHANGED: do NOT reboot; run restore"
    echo "unchanged: safe to reboot" ;;
restore)
    [ -s "$KEEP/hash" ] || die "nothing saved"
    if [ -b "$DEV" ]; then
        awk '$2 == "/" && $4 ~ /(^|,)rw(,|$)/ { bad = 1 } END { exit bad }' /proc/mounts ||
            die "/ is still writable: mount -o remount,ro / first"
        blockdev --setrw "$DEV"
    fi
    sync
    for m in $REGIONS; do dd if="$KEEP/$m" of="$DEV" bs=1048576 seek="$m" conv=notrunc 2>/dev/null; done
    sync
    [ ! -b "$DEV" ] || blockdev --setro "$DEV"
    echo 3 2>/dev/null > /proc/sys/vm/drop_caches || true
    sh "$0" check ;;
*) die "usage: $0 save|check|restore" ;;
esac
