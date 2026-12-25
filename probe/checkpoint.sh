#!/usr/bin/env bash
# Which checkpoint macOS mounts when an object the newest one reaches fails its
# checksum: the containers under checkpoint/, each a copy of one container the
# kernel wrote, with one byte of one or two objects inverted. images.json says
# which objects, and `control` has none damaged. The volume's file `victim` is in
# checkpoints 6 and 7, and not in 8 or 9, the newest.
#
# Each container goes through one batch:
#
#   sent    restored, held to images.json's digest, and checked by
#           fsck_apfs -n -W
#   ro      attached and listed by diskutil apfs list; its volume mounted
#           read-only and its files listed, each read; detached, and the image
#           dumped as that left it
#   rw      attached again, the volume mounted read-write, one file written and
#           synced, and the volume unmounted; checked by fsck_apfs again and
#           dumped, so the image shows which checkpoint the kernel went on from
#
# times/NAME holds when each batch began and ended, and the kernel's APFS
# messages during the run are kept in system-log.ndjson.
#
# Usage: checkpoint.sh OUTDIR [NAME...]

. "$(dirname "$0")/lib.sh" "$1"
shift
CK="$ROOT/checkpoint"
mnt="$WORK/mnt"
mkdir -p "$mnt" "$OUT/times"

now() {
    "$PY" -c 'import datetime; print(datetime.datetime.now(datetime.timezone.utc).isoformat())' \
        >>"$OUT/times/$1"
}

# volume_on NAME DEV : list the container on DEV and set VDEV to its volume.
volume_on() {
    list_named "$1" "$2" && VDEV=$(first_volume "$LIST" "$CONT") && [ -n "$VDEV" ]
}

section env
step sw_vers 30 sw_vers
step runner-env 30 sh -c 'env | grep -E "^(ImageOS|ImageVersion|RUNNER_ARCH|RUNNER_LABEL)=" | sort'
step apfs-kext-plist 30 plutil -p /System/Library/Extensions/apfs.kext/Contents/Info.plist
started=$(date '+%Y-%m-%d %H:%M:%S')

"$PY" -c 'import json, sys
wanted = sys.argv[2:]
for image in json.load(open(sys.argv[1]))["images"]:
    if not wanted or image["name"] in wanted:
        print(image["name"], image["image_sha256"])' "$CK/images.json" "$@" >"$OUT/selected"

while read -r n digest; do
    section "$n"
    now "$n"
    img="$WORK/$n.img"
    if step "$n-restore" 300 "$PY" "$ROOT/tools/blockdump.py" restore "$CK/$n.bd" "$img" &&
        step "$n-sha256" 120 sh -c 'echo "$1  $2" | shasum -a 256 -c -' sh "$digest" "$img"; then
        step "$n-fsck" 300 fsck_apfs -n -W "$img"
        if dev=$(attach_raw "$n-ro" "$img"); then
            if volume_on "$n-ro" "$dev" &&
                sstep "$n-ro-mount" 120 diskutil mount readOnly nobrowse -mountPoint "$mnt" "$VDEV"; then
                sstep "$n-ro-files" 120 sh -c 'cd "$1" && find . -xdev -exec stat -f "%N %z" {} + | sort' sh "$mnt"
                sstep "$n-ro-read" 120 sh -c 'cd "$1" && find . -xdev -type f -exec shasum -a 256 {} + | sort -k 2' sh "$mnt"
                unmount_vol "$n-ro" "$VDEV"
            fi
            detach "$n-ro" "$dev"
        fi
        dump "$n-ro" "$img"
        if dev=$(attach_raw "$n-rw" "$img"); then
            if volume_on "$n-rw" "$dev" && mount_vol "$n-rw" "$VDEV" "$mnt"; then
                sstep "$n-rw-mdutil-off" 60 mdutil -i off "$mnt"
                sstep "$n-rw-write" 60 sh -c 'echo written >"$1/written"' sh "$mnt"
                sstep "$n-rw-files" 120 sh -c 'cd "$1" && find . -xdev | sort' sh "$mnt"
                sstep "$n-rw-sync" 60 sync
                unmount_vol "$n-rw" "$VDEV"
            fi
            detach "$n-rw" "$dev"
        fi
        step "$n-fsck-written" 300 fsck_apfs -n -W "$img"
        dump "$n-written" "$img"
    fi
    rm -f "$img"
    now "$n"
done <"$OUT/selected"

section done
sstep system-log 600 sh -c 'log show --start "$1" --style ndjson --predicate "$2" >"$3"' sh "$started" \
    'senderImagePath CONTAINS[c] "apfs" OR process == "fsck_apfs"' "$OUT/system-log.ndjson"
step mounts-end 30 mount
sudo -n chown -R "$(id -u)" "$OUT" 2>/dev/null
exit 0
