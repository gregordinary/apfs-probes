#!/usr/bin/env bash
# What Apple's in-place converter makes of an HFS+ volume.
#
# Each row of ROWS is a 512 MiB disk image with a GUID partition map holding one
# HFS+ volume, filled with this repository's own tree (convertutil.py tree):
#
#   before   the volume mounted read-only and every entry recorded as macOS
#            reports it (corpusutil.py manifest), and checked by fsck_hfs -n
#   convert  the volume converted in place, by hfs_convert itself or by
#            `diskutil apfs convert`
#   after    the image attached again, its container listed, the volume mounted
#            read-only and recorded the same way, and every field that differs
#            named (convertutil.py compare); checked by fsck_apfs -n -W
#   scrub    a boot driver of Apple's, if the converter embedded one, zeroed in
#            the image, and the image searched for any other executable
#            (convertutil.py scrub). An image the search finds something in is
#            not kept; its records are.
#   dump     the scrubbed image kept, and checked by fsck_apfs -n -W once more
#
# hfs_convert embeds a driver only where it is given one, and this probe gives it
# none; `diskutil` chooses for itself.
#
# Usage: convert.sh OUTDIR [ROW...]

. "$(dirname "$0")/lib.sh" "$1"
shift
ONLY=" $* "
CU="$HERE/corpusutil.py"
VU="$HERE/convertutil.py"
HFS_CONVERT="$RES/hfs_convert"
mkdir -p "$OUT/rows"

# name, the volume's kind as diskutil names it, hard links or none, converter,
# and hfs_convert's options with a comma for each space
ROWS="
direct-jhfs JHFS+ links direct -
direct-hfs HFS+ nolinks direct -
direct-jhfsx JHFSX links direct -
direct-jhfsx-keep JHFSX nolinks direct -s
direct-jhfs-b16k JHFS+ nolinks direct -o,-b16384
diskutil-jhfs JHFS+ links diskutil -
diskutil-jhfsx JHFSX nolinks diskutil -
"

section env
step sw_vers 30 sw_vers
step runner-env 30 sh -c 'env | grep -E "^(ImageOS|ImageVersion|RUNNER_ARCH|RUNNER_LABEL)=" | sort'
step apfs-fs-plist 30 plutil -p /System/Library/Filesystems/apfs.fs/Contents/Info.plist
step diskutil-convert-usage 30 diskutil apfs convert
step brew-install-afsctool 1200 env HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 \
    brew install afsctool
step afsctool-version 60 brew list --versions afsctool
AFSCTOOL=$(command -v afsctool || echo "$(brew --prefix 2>/dev/null)/bin/afsctool")
# Every EFI driver file the system carries where a converter could find one.
DRIVERS=$(ls /usr/standalone/i386/*.efi "$RES"/*.efi 2>/dev/null)
started=$(date '+%Y-%m-%d %H:%M:%S')

# record_volume NAME VDEV OUT.json : mount VDEV read-only and record its entries.
record_volume() {
    local n=$1 vdev=$2 out=$3 mnt="$WORK/mnt"
    mkdir -p "$mnt"
    sstep "$n-mount" 120 diskutil mount readOnly nobrowse -mountPoint "$mnt" "$vdev" || return 1
    sstep "$n-ownership" 60 diskutil enableOwnership "$vdev"
    sstep "$n-manifest" 300 "$PY" "$CU" manifest "$mnt" "$out"
    unmount_vol "$n" "$vdev"
}

# fsck_store NAME IMAGE : fsck_apfs -n -W over the container in IMAGE.
fsck_store() {
    local dev store
    dev=$(attach_raw "$1" "$2") || return 1
    if container_of "$1-list" "$dev" >"$WORK/cont" &&
        store=$("$PY" "$HERE/disks.py" store "$OUT/log/$1-list.out" "$(cat "$WORK/cont")"); then
        sstep "$1" 300 fsck_apfs -n -W "/dev/$(basename "$store")"
    fi
    detach "$1" "$dev"
}

row() {
    local n=$1 kind=$2 links=$3 how=$4 options=$5 img="$WORK/$1.img" d="$OUT/rows/$1" dev part vdev volumes
    section "$n"
    mkdir -p "$d" "$WORK/mnt"
    step "$n-mkfile" 30 mkfile -n 512m "$img" || return
    dev=$(attach_raw "$n-make" "$img") || return
    sstep "$n-partition" 120 diskutil partitionDisk "$dev" 1 GPT "$kind" Convert 100%
    step "$n-disks" 60 diskutil list -plist "$dev"
    if ! part=$("$PY" "$VU" slice "$OUT/log/$n-disks.out" Convert); then
        detach "$n-make" "$dev"
        return
    fi
    # Partitioning mounts the volume under /Volumes, and the tree is written where it is known
    # to be mounted.
    unmount_vol "$n-made" "$part"
    if sstep "$n-fill-mount" 120 diskutil mount nobrowse -mountPoint "$WORK/mnt" "$part" &&
        mount | grep -q "^/dev/$part on "; then
        sstep "$n-ownership" 60 diskutil enableOwnership "$part"
        sstep "$n-mdutil-off" 60 mdutil -i off "$WORK/mnt"
        sstep "$n-tree" 600 "$PY" "$VU" tree "$WORK/mnt" "$links" "${AFSCTOOL:-none}" "$d/tree.json"
        sstep "$n-sync" 60 sync
    fi
    unmount_vol "$n-fill" "$part"
    record_volume "$n-before" "$part" "$d/before.json"
    sstep "$n-fsck-hfs" 300 fsck_hfs -n -f "/dev/$part"
    if [ "$how" = direct ]; then
        [ "$options" = - ] && options="" || options=$(echo "$options" | tr , ' ')
        # An option of hfs_convert's that takes format options takes them as one word.
        case "$options" in
            "-o "*) sstep "$n-convert" 900 "$HFS_CONVERT" -v -g -o "${options#-o }" "/dev/$part" ;;
            *) sstep "$n-convert" 900 "$HFS_CONVERT" -v -g $options "/dev/$part" ;;
        esac
    else
        sstep "$n-convert" 900 diskutil apfs convert "$part"
    fi
    detach "$n-make" "$dev"

    volumes=0
    if dev=$(attach_raw "$n-after" "$img"); then
        if list_named "$n-after" "$dev"; then
            volumes=$("$PY" "$HERE/disks.py" volumes "$OUT/log/$LIST.out" "$CONT" | wc -l | tr -d ' ')
            if vdev=$(volume_named "$LIST" "$CONT" Convert); then
                record_volume "$n-after" "$vdev" "$d/after.json" &&
                    step "$n-compare" 60 "$PY" "$VU" compare "$d/before.json" "$d/after.json" "$d/compare.json"
            fi
        fi
        detach "$n-after" "$dev"
    fi
    fsck_store "$n-fsck" "$img"
    if step "$n-scrub" 300 "$PY" "$VU" scrub "$img" "$d/scrub.json" "$volumes" $DRIVERS; then
        dump "$n" "$img"
        fsck_store "$n-fsck-scrubbed" "$img"
    fi
    rm -f "$img"
}

echo "$ROWS" | while read -r n kind links how options; do
    [ -n "$n" ] || continue
    case "$ONLY" in
        "  " | *" $n "*) row "$n" "$kind" "$links" "$how" "$options" </dev/null ;;
    esac
done

section done
sstep system-log 600 sh -c 'log show --start "$1" --style ndjson --predicate "$2" >"$3"' sh "$started" \
    'senderImagePath CONTAINS[c] "apfs" OR process == "fsck_apfs" OR process == "hfs_convert"' \
    "$OUT/system-log.ndjson"
step mounts-end 30 mount
sudo -n chown -R "$(id -u)" "$OUT" 2>/dev/null
exit 0
