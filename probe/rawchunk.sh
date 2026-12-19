#!/usr/bin/env bash
# Which chunks of a compressed file macOS keeps as their content rather than
# encoded, asked two ways, of files of this script's own content only.
#
#   writer  text and content that does not compress, at every size from 0 to
#           160 bytes and around the 64 KiB chunk, archived with `aa archive`
#           and extracted onto an attached image by `aa extract` asked to
#           compress every file with each algorithm it names; each file's
#           compression type, attribute and resource fork, and the first byte
#           of every chunk; `ditto --hfsCompression` beside it
#   sweep   one chunk opening with each of the 256 byte values and followed
#           by content, stored under types 3, 7, 8, 11, 12, 13 and 14; and
#           LZFSE's and LZBITMAP's chunk opening with 0xFF at several content
#           lengths
#   verify  the volume mounted again and every file read back by the kernel
#           against the content it was made from
#
# Usage: rawchunk.sh OUTDIR

. "$(dirname "$0")/lib.sh" "$1"

RC="$HERE/rawchunkutil.py"

section env
step sw_vers 30 sw_vers
step runner-env 30 sh -c 'env | grep -E "^(ImageOS|ImageVersion|RUNNER_ARCH|RUNNER_LABEL)=" | sort'
step aaoptions 60 "$PY" "$RC" aaoptions "$OUT/aaoptions.json"

section stage
src="$WORK/src"
step stage 120 "$PY" "$RC" stage "$src" "$OUT/stage.json"
step aa-archive 300 aa archive -d "$src" -o "$WORK/src.aar"

section image
img="$WORK/rawchunk.img"
step mkfile 30 mkfile -n 512m "$img"
dev=$(attach_raw rawchunk "$img") || exit 0
rdev=/dev/r${dev#/dev/}
step newfs 120 newfs_apfs -v Rawchunk "$dev" || sstep newfs-root 120 newfs_apfs -v Rawchunk "$dev"
cont=$(container_of list "$dev") || exit 0
vdev=$(volume_named list "$cont" Rawchunk) || exit 0
mnt="$WORK/mnt"
mount_vol rawchunk "/dev/$vdev" "$mnt" || exit 0
sstep mdutil-off 60 mdutil -i off "$mnt"
sstep chown-mnt 30 chown "$(id -u)" "$mnt"

section writer
for alg in lzbitmap lzfse lzvn zlib; do
    step "extract-$alg" 1800 "$PY" "$RC" extract "$WORK/src.aar" "$mnt/aa-$alg" "$alg" \
        "$OUT/aaoptions.json" "$OUT/extract-$alg.json"
done
step ditto 600 ditto --hfsCompression "$src" "$mnt/ditto"

section sweep
step sweep 300 "$PY" "$RC" sweep "$mnt/sweep" "$OUT/sweep.json"

section verify
unmount_vol rawchunk "/dev/$vdev"
mount_vol remount "/dev/$vdev" "$mnt"
step files 600 "$PY" "$RC" files "$mnt" "$OUT/files.json"
step readback 1800 "$PY" "$RC" readback "$mnt" "$OUT/readback.jsonl"
unmount_vol remount "/dev/$vdev"
step fsck 600 fsck_apfs -n -W "$rdev" || sstep fsck-root 600 fsck_apfs -n -W "$rdev"
detach rawchunk "$dev"
dump rawchunk "$img"
rm -f "$img" "$WORK/src.aar"
rm -rf "$src"

section done
sudo -n chown -R "$(id -u)" "$OUT" 2>/dev/null
exit 0
