#!/usr/bin/env python3
"""The tree a volume is converted with, what the conversion changed of it, and
the check a converted image passes before it is kept.

    convertutil.py tree MNT LINKS AFSCTOOL OUT.json
    convertutil.py slice LIST.plist NAME
    convertutil.py compare BEFORE.json AFTER.json OUT.json
    convertutil.py scrub IMAGE OUT.json VOLUMES [DRIVER...]

`tree` builds, at the root of an HFS+ volume, files about the sizes the two
filesystems allocate in, attributes and resource forks, names in several
scripts, a named pipe and symbolic links, files compressed by afsctool, and,
where LINKS is `links`, hard links. `slice` prints the slice `diskutil list
-plist` names NAME. `compare` reads two manifests corpusutil.py took, one of the
volume before its conversion and one after, and records every field of every
path that differs.

`scrub` keeps the boot driver of Apple's that a converted container can hold
out of the image. The container's superblock names a block whose magic is JSDR,
which gives the driver's length and the runs of blocks it is kept in; those
blocks are zeroed, and only their length and SHA-256 recorded. The image may be
kept, and the command exits 0, only where the scrubbed image then holds no
executable at the start of any sector, no block of a DRIVER file, no code in
its first sector, and no volume but the one converted.
"""

import hashlib
import json
import os
import plistlib
import stat
import struct
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import compressutil  # noqa: E402
import corpusutil  # noqa: E402
import fsprobe  # noqa: E402
from fsprobe import text  # noqa: E402

BLOCK = 4096
SECTOR = 512
FORK = b"com.apple.ResourceFork"


def build(t, links, afsctool):
    for d in ("plain", "xattr", "fork", "names", "links", "special", "many", "compress"):
        t.mkdir(d)
    for name, n in corpusutil.PLAIN:
        t.put("plain/" + name, corpusutil.plain(n))
    for name, size in (("small", 5), ("inline", 3000), ("over-3803", 3805), ("stream", 64 * 1024)):
        if t.put("xattr/" + name, name.encode()):
            t.run("setxattr xattr/" + name, fsprobe.set_xattr, t.p("xattr/" + name),
                  b"convert.value", text(size, 10 + size % 89))
    t.run("setxattr xattr", fsprobe.set_xattr, t.p("xattr"), b"convert.dir", b"on a directory")
    for name, data, fork in (("both", 5000, 300), ("fork-only", 0, 70000), ("large", 9000, 200000)):
        if t.put("fork/" + name, text(data, 7)):
            t.run("setxattr fork/" + name, fsprobe.set_xattr, t.p("fork/" + name), FORK, text(fork, 8))
    for name in fsprobe.NAMES:
        t.put("names/" + name, b"")
    t.put("links/target", text(40, 4))
    if links:
        t.mkdir("links/other")
        for rel in ("links/hard1", "links/other/hard2"):
            if t.run(rel, os.link, t.p("links/target"), t.p(rel)):
                t.expect(rel, text(40, 4))
    for name, target in (("sym", b"target"), ("sym-long", b"d/" * 400 + b"end")):
        t.run("links/" + name, os.symlink, target, t.p("links/" + name))
    t.run("special/fifo", os.mkfifo, t.p("special/fifo"), 0o644)
    t.run("special/cdev", os.mknod, t.p("special/cdev"), stat.S_IFCHR | 0o644, os.makedev(1, 2))
    # Directories of a count a reader can check: 300 files, and 12 with 5 since removed.
    for i in range(300):
        t.put("many/file-%03d" % i, b"")
    t.mkdir("removed")
    for i in range(12):
        t.put("removed/%02d" % i, b"kept" if i >= 5 else b"")
    for i in range(5):
        t.run("rm removed/%02d" % i, os.unlink, t.p("removed/%02d" % i))
        t.forget("removed/%02d" % i)
    contents = compressutil.contents()
    for label, name, kept in corpusutil.AFSCTOOL:
        d = "compress/" + label
        t.mkdir(d)
        for c in kept:
            t.put(d + "/" + c, contents[c])
        if os.path.exists(afsctool):
            proc = subprocess.run([afsctool, "-c", "-T", name, t.p(d)], capture_output=True)
            t.log.ops.append({"op": "afsctool -c -T %s %s" % (name, d), "ok": proc.returncode == 0,
                              "returncode": proc.returncode,
                              "stderr": proc.stderr.decode("utf-8", "replace")})


def tree(mnt, links, afsctool, out):
    t = corpusutil.Tree(mnt)
    build(t, links == "links", afsctool)
    t.save(out)


def slice_named(listing, name):
    with open(listing, "rb") as f:
        disks = plistlib.load(f)["AllDisksAndPartitions"]
    for disk in disks:
        for part in disk.get("Partitions", []) + [disk]:
            if part.get("VolumeName") == name:
                return part["DeviceIdentifier"]
    raise SystemExit("no slice named %s" % name)


def compare(before, after, out):
    one, two = ({e["path_hex"]: e for e in corpusutil.read_json(p)["entries"]} for p in (before, after))
    housekeeping = tuple(n.hex() for n in corpusutil.HOUSEKEEPING)
    rows, fields = [], {}
    for path in sorted(set(one) | set(two)):
        if path.startswith(housekeeping):
            continue
        a, b = one.get(path), two.get(path)
        if a is None or b is None:
            rows.append({"path_hex": path, "only": "before" if b is None else "after"})
            continue
        differ = {k: [a.get(k), b.get(k)] for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)}
        for k in differ:
            fields[k] = fields.get(k, 0) + 1
        if differ:
            rows.append({"path_hex": path, "differs": differ})
    corpusutil.write_json(out, {"paths": [len(one), len(two)], "fields": fields, "rows": rows})
    print(json.dumps(fields, sort_keys=True))


def starts(image):
    """Where a container can begin: the image's start, and each partition of its GPT."""
    yield 0
    image.seek(SECTOR)
    head = image.read(SECTOR)
    if head[:8] != b"EFI PART":
        return
    first, count, size = struct.unpack_from("<QII", head, 72)
    image.seek(first * SECTOR)
    table = image.read(min(count, 1024) * size)
    for at in range(0, len(table) - size + 1, size):
        if any(table[at:at + 16]):
            yield struct.unpack_from("<Q", table, at + 32)[0] * SECTOR


def scrub_container(image, start, bs, block_zero):
    """Zero the runs the container's boot driver description lists."""
    at = struct.unpack_from("<Q", block_zero, 1272)[0]
    if at == 0:
        return {"driver": None}
    image.seek(start + at * bs)
    block = image.read(bs)
    if block[32:36] != b"JSDR":
        return {"driver": None, "error": "block %d holds no driver description" % at}
    version, length, count = struct.unpack_from("<III", block, 36)
    runs = [struct.unpack_from("<QQ", block, 176 + 16 * i) for i in range(min(count, (bs - 176) // 16))]
    held = b""
    for first, blocks in runs:
        image.seek(start + first * bs)
        held += image.read(blocks * bs)
        image.seek(start + first * bs)
        image.write(bytes(blocks * bs))
    return {"driver": {"version": version, "length": length, "runs": runs, "described_at": at,
                       "sha256": hashlib.sha256(held[:length]).hexdigest()}}


def executable(data, at):
    """Whether an executable of the kind EFI loads begins at data[at]."""
    if data[at:at + 2] != b"MZ" or at + 64 > len(data):
        return False
    pe = at + struct.unpack_from("<I", data, at + 60)[0]
    return data[pe:pe + 4] == b"PE\0\0" or pe + 4 > len(data)


def faults(path, volumes, drivers):
    """What the image holds that keeps it from being kept."""
    known = set()
    for driver in drivers:
        with open(driver, "rb") as f:
            whole = f.read()
        known |= {whole[i:i + SECTOR] for i in range(0, len(whole) - SECTOR + 1, SECTOR)
                  if len(set(whole[i:i + SECTOR])) > 16}
    found = []
    if volumes != 1:
        found.append("%d volumes" % volumes)
    with open(path, "rb") as image:
        if any(image.read(440)):
            found.append("code in the first sector")
        image.seek(0)
        at = 0
        while chunk := image.read(1 << 22):
            if any(chunk):
                for i in range(0, len(chunk), SECTOR):
                    if executable(chunk, i):
                        found.append("an executable at byte %d" % (at + i))
                    elif chunk[i:i + SECTOR] in known:
                        found.append("a sector of a driver file at byte %d" % (at + i))
            at += len(chunk)
    return found


def scrub(path, out, volumes, drivers):
    result = {"containers": [], "driver_files": []}
    for driver in drivers:
        with open(driver, "rb") as f:
            whole = f.read()
        result["driver_files"].append({"path": driver, "length": len(whole),
                                       "sha256": hashlib.sha256(whole).hexdigest()})
    with open(path, "r+b") as image:
        for start in starts(image):
            image.seek(start)
            zero = image.read(BLOCK)
            if zero[32:36] == b"NXSB":
                bs = struct.unpack_from("<I", zero, 36)[0]
                done = scrub_container(image, start, bs, zero)
                result["containers"].append({"start": start, "block_size": bs, **done})
    result["faults"] = faults(path, volumes, drivers)
    if not result["containers"]:
        result["faults"].append("no container")
    result["faults"] += [c["error"] for c in result["containers"] if "error" in c]
    result["kept"] = not result["faults"]
    corpusutil.write_json(out, result)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["kept"] else 1


def main(argv):
    if len(argv) == 6 and argv[1] == "tree":
        tree(*argv[2:])
    elif len(argv) == 4 and argv[1] == "slice":
        print(slice_named(argv[2], argv[3]))
    elif len(argv) == 5 and argv[1] == "compare":
        compare(*argv[2:])
    elif len(argv) >= 5 and argv[1] == "scrub":
        return scrub(argv[2], argv[3], int(argv[4]), argv[5:])
    else:
        sys.exit(__doc__)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
