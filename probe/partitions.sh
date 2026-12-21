#!/usr/bin/env bash
# The partition maps Apple's tools write, and what macOS reads in each.
#
# Each row makes a disk image with Apple's own tools: `hdiutil create` with
# one of the layouts MediaKit offers, `diskutil partitionDisk` over a blank
# image attached at 512, 1024, 2048 or 4096 bytes a block, or `hdiutil
# makehybrid`. The image is then attached read-only, with nothing mounted, at
# each of those four block sizes in turn, and two readings of its map are
# kept: the kernel's at each block size, as the I/O Registry lists the media it
# made of the disk and of each partition (tables/NAME-kernel-bBLOCK.json), and
# MediaKit's, as `hdiutil imageinfo` reports it (tables/NAME-mediakit.json).
#
# An image is kept, as images/NAME.bd, only where partitionsutil.py check
# finds no code in it: no driver partition, no boot code in a sector shaped
# like an MBR, and no boot sector at a partition's start. A row refused for
# boot code alone is made again with those bytes zeroed and read again by
# macOS, as NAME-redacted. Every row's readings and the check's verdict are
# kept whether or not its image is (tables/NAME-check.json).
#
# The boot sectors newfs_msdos and newfs_exfat write over a whole disk are not
# kept. Only what their last 66 bytes read as, as the records of an MBR, is
# (bootsectors/NAME.json).
#
# partitions.json, written last, gathers every row.
#
# Usage: partitions.sh OUTDIR

. "$(dirname "$0")/lib.sh" "$1"
PU="$HERE/partitionsutil.py"
mkdir -p "$OUT/tables" "$OUT/bootsectors"
: >"$OUT/rows.tsv"

section env
step sw_vers 30 sw_vers
step runner-env 30 sh -c 'env | grep -E "^(ImageOS|ImageVersion|RUNNER_ARCH|RUNNER_LABEL)=" | sort'
# hdiutil info lists every image attached on the runner, the system's own
# among them, so only its first two lines, the framework's and the driver's
# versions, are kept.
step hdiutil-version 30 sh -c 'hdiutil info | sed -n 1,2p'

# attach_at NAME IMAGE BLOCK [hdiutil args] : attach_raw, at BLOCK bytes a
# block where BLOCK is not 512.
attach_at() {
    local name=$1 img=$2 block=$3
    shift 3
    if [ "$block" = 512 ]; then
        attach_raw "$name" "$img" "$@"
    else
        attach_raw "$name" "$img" -blocksize "$block" "$@"
    fi
}

# BLOCKS : the block sizes an image is made at and read back at.
BLOCKS="512 1024 2048 4096"

# read_at NAME IMAGE BLOCK : the kernel's reading of IMAGE attached at BLOCK
# bytes a block, as tables/NAME-kernel-bBLOCK.json.
read_at() {
    local n=$1-b$3 img=$2 block=$3 dev
    dev=$(attach_at "$n-read" "$img" "$block" -readonly) || return 1
    step "$n-ioreg" 60 sh -c 'ioreg -a -l -r -c IOMedia >"$0"' "$WORK/$n-ioreg.plist"
    step "$n-kernel" 60 "$PY" "$PU" kernel "$WORK/$n-ioreg.plist" "$dev" "$OUT/tables/$1-kernel-b$block.json"
    step "$n-diskutil-list" 60 diskutil list -plist "$dev"
    sstep "$n-gpt" 60 gpt -r show -l "$dev"
    sstep "$n-fdisk" 60 fdisk "$dev"
    detach "$n-read" "$dev"
    rm -f "$WORK/$n-ioreg.plist"
}

# keep NAME IMAGE BLOCK HOW : record the row, read IMAGE's map back as the
# kernel reads it at each block size and as MediaKit reads it, and keep the
# image if check finds no code in it. BLOCK is the block size it was made at,
# and HOW says how. The image is removed after.
keep() {
    local n=$1 img=$2 block=$3 how=$4 info b
    printf '%s\t%s\t%s\n' "$n" "$block" "$how" >>"$OUT/rows.tsv"
    info=$n-imageinfo
    step "$info" 60 hdiutil imageinfo -plist -imagekey diskimage-class=CRawDiskImage "$img" || {
        info=$n-imageinfo-plain
        step "$info" 60 hdiutil imageinfo -plist "$img"
    }
    step "$n-mediakit" 60 "$PY" "$PU" mediakit "$OUT/log/$info.out" "$OUT/tables/$n-mediakit.json" ||
        echo '{}' >"$OUT/tables/$n-mediakit.json"
    for b in $BLOCKS; do
        read_at "$n" "$img" "$b"
    done
    # An image is checked only where the kernel read it at the block size it
    # was made at. That reading names the partitions, and every reading the
    # types.
    if [ -f "$OUT/tables/$n-kernel-b$block.json" ] &&
        step "$n-check" 300 "$PY" "$PU" check "$img" "$OUT/tables/$n-mediakit.json" \
            "$OUT/tables/$n-check.json" "$OUT/tables/$n-kernel-b$block.json" \
            "$OUT/tables/$n-kernel-b"*.json; then
        dump "$n" "$img"
    elif step "$n-redact" 120 "$PY" "$PU" redact "$img" "$OUT/tables/$n-check.json" \
        "$WORK/$n-redacted.img"; then
        keep "$n-redacted" "$WORK/$n-redacted.img" "$block" \
            "$how, then bytes 0 to 439 of each sector check named zeroed"
    fi
    rm -f "$img"
}

section layouts
# Each layout by the name MediaKit gives it, bare and with an HFS+ volume. A
# name a release does not offer fails its create step.
for layout in NONE SPUD SPCD "UNIVERSAL CD" "UNIVERSAL HD" MBRSPUD GPTSPUD ISOCD; do
    slug=$(echo "$layout" | tr 'A-Z ' 'a-z-')
    for fs in bare hfs; do
        n=layout-$slug-$fs
        rm -f "$WORK/$n.dmg" "$WORK/$n.cdr"
        if [ "$fs" = bare ]; then
            how="hdiutil create -size 64m -layout '$layout'"
            step "$n-create" 120 hdiutil create -size 64m -layout "$layout" "$WORK/$n.dmg" || continue
        else
            how="hdiutil create -size 64m -layout '$layout' -fs HFS+ -volname Probe"
            step "$n-create" 120 hdiutil create -size 64m -layout "$layout" -fs HFS+ -volname Probe \
                "$WORK/$n.dmg" || continue
        fi
        step "$n-convert" 120 hdiutil convert "$WORK/$n.dmg" -format UDTO -o "$WORK/$n"
        rm -f "$WORK/$n.dmg"
        [ -f "$WORK/$n.cdr" ] && keep "$n" "$WORK/$n.cdr" 512 "$how, converted to UDTO"
    done
done

# partition NAME BLOCK SCHEME SPEC... : a blank 64 MiB image attached at BLOCK
# bytes a block and given to diskutil partitionDisk as SCHEME SPEC.
partition() {
    local n=$1 block=$2 dev ok=0 img="$WORK/$1.img"
    shift 2
    rm -f "$img"
    step "$n-blank" 30 mkfile -n 64m "$img" || return
    dev=$(attach_at "$n" "$img" "$block") || { rm -f "$img"; return; }
    step "$n-info" 30 diskutil info -plist "$dev"
    if step "$n-partition" 300 diskutil partitionDisk "$dev" "$@"; then
        ok=1
    elif sstep "$n-partition-root" 300 diskutil partitionDisk "$dev" "$@"; then
        ok=1
    fi
    detach "$n" "$dev"
    sudo -n chown "$(id -u)" "$img" 2>/dev/null
    if [ "$ok" = 1 ]; then
        keep "$n" "$img" "$block" \
            "diskutil partitionDisk DEV$(printf ' %q' "$@"), on a blank 64 MiB image at $block bytes a block"
    fi
    rm -f "$img"
}

section diskutil
# %noformat% leaves a partition with no file system, and "Free Space" leaves
# a gap. A type between percent signs asks for that type with no file system.
# MediaKit has no MBR type for %noformat% ("no such partition type"), so an
# MBR's partitions are given types it names.
three() {
    case $3 in
        MBR) partition "$1" "$2" MBR %DOS_FAT_32% A 16M "Free Space" gap 8M %Apple_HFS% B 16M %DOS_FAT_32% C R ;;
        *) partition "$1" "$2" "$3" %noformat% A 16M "Free Space" gap 8M %noformat% B 16M %noformat% C R ;;
    esac
}
three gpt-noformat 512 GPT
three mbr-typed 512 MBR
three apm-noformat 512 APM
partition gpt-types 512 GPT %0FC63DAF-8483-4772-8E79-3D69D8477DE4% Linux 16M \
    %EBD0A0A2-B9E5-4433-87C0-68B6B72699C7% Basic R
partition gpt-volumes 512 GPT JHFS+ Hfs 24M APFS Apfs R
partition mbr-five 512 MBR %DOS_FAT_32% A 8M %Apple_HFS% B 8M %DOS_FAT_32% C 8M %Apple_HFS% D 8M \
    %DOS_FAT_32% E R
partition mbr-volumes 512 MBR JHFS+ Hfs R
partition mbr-fat32 512 MBR "MS-DOS FAT32" FAT R
partition apm-types 512 APM %Apple_UFS% Ufs 16M %Apple_HFSX% Hfsx R
partition apm-volumes 512 APM JHFS+ Hfs 24M JHFS+ Two R

section blocks
for block in $BLOCKS; do
    [ "$block" = 512 ] && continue
    three "gpt-noformat-b$block" "$block" GPT
    three "mbr-typed-b$block" "$block" MBR
    three "apm-noformat-b$block" "$block" APM
    partition "apm-volumes-b$block" "$block" APM JHFS+ Hfs 24M JHFS+ Two R
done

section hybrid
# A CD image with an HFS volume and an Apple partition map. Its one file is
# this probe's. makehybrid names its output itself where it is not ISO 9660.
mkdir -p "$WORK/hybrid-src"
printf 'partitions probe\n' >"$WORK/hybrid-src/probe.txt"
for kind in hfs-iso hfs; do
    n=hybrid-$kind
    case $kind in
        hfs-iso) set -- -hfs -iso -joliet ;;
        hfs) set -- -hfs ;;
    esac
    rm -f "$WORK/$n".*
    step "$n-make" 120 hdiutil makehybrid "$@" -default-volume-name PROBE -o "$WORK/$n" \
        "$WORK/hybrid-src" || continue
    step "$n-made" 30 sh -c 'ls -ld "$0"*' "$WORK/$n"
    made=$(ls -d "$WORK/$n" "$WORK/$n".* 2>/dev/null | head -1)
    [ -n "$made" ] && keep "$n" "$made" 2048 "hdiutil makehybrid $* of one text file"
done

section bootsectors
# boot NAME SIZE FORMATTER... : FORMATTER run over a whole blank image of SIZE.
# Only what partitionsutil.py records reads of its first sector is kept.
boot() {
    local n=$1 size=$2 dev ok=0 img="$WORK/$1.img"
    shift 2
    rm -f "$img"
    step "$n-blank" 30 mkfile -n "$size" "$img" || return
    dev=$(attach_raw "$n" "$img") || { rm -f "$img"; return; }
    if step "$n-format" 120 "$@" "/dev/r${dev#/dev/}"; then
        ok=1
    elif sstep "$n-format-root" 120 "$@" "/dev/r${dev#/dev/}"; then
        ok=1
    fi
    detach "$n" "$dev"
    sudo -n chown "$(id -u)" "$img" 2>/dev/null
    [ "$ok" = 1 ] && step "$n-records" 60 "$PY" "$PU" records "$img" "$OUT/bootsectors/$n.json"
    rm -f "$img"
}
boot fat12 8m newfs_msdos -F 12 -v PROBE
boot fat16 64m newfs_msdos -F 16 -v PROBE
boot fat32 64m newfs_msdos -F 32 -v PROBE
boot exfat 64m newfs_exfat -v PROBE

section index
step index 120 "$PY" "$PU" index "$OUT"
sudo -n chown -R "$(id -u)" "$OUT" 2>/dev/null
exit 0
