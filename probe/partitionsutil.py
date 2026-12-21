#!/usr/bin/env python3
"""Read back the partition maps the partitions probe has Apple's tools write.

    partitionsutil.py kernel IOREG.plist DEV OUT.json
    partitionsutil.py mediakit IMAGEINFO.plist OUT.json
    partitionsutil.py check IMAGE MEDIAKIT.json OUT.json KERNEL.json [KERNEL.json...]
    partitionsutil.py redact IMAGE CHECK.json OUT-IMAGE
    partitionsutil.py records IMAGE OUT.json
    partitionsutil.py index OUTDIR

`kernel` reads `ioreg -a -l -r -c IOMedia` and keeps the media the kernel
made of the whole disk DEV and of each partition it found on it: for each,
its byte offset in the disk (`Base`), its size, its block size, its content
(the partition's type as the kernel names it), its `Partition ID`, its `UUID`,
its name in the registry, and every other property whose value is a number,
a string or a truth value, other than the ones that change from one attach to
the next. The object between the disk and its partitions is the partition
scheme the kernel read, and its class is kept beside them.

`mediakit` turns `hdiutil imageinfo -plist`'s `partitions` dictionary into
JSON: the scheme, the block size, and every entry MediaKit lists, those it
synthesizes for the map's own structures and for free space included.

`check` decides whether an image may be kept, and exits 0 if it may and 1 if
not, writing its reasons to OUT.json either way. An image is kept only where
it holds no code a tool wrote into it, so these are each a reason to refuse:

  - a partition type naming a driver or patches, or an Apple partition type
    outside the ones a disk with no driver carries (the map, free space,
    HFS, HFSX, UFS and APFS);
  - an Apple driver descriptor record that lists a driver;
  - any 512-byte sector ending in 0x55 0xAA whose first 440 bytes are not all
    zero, outside a partition that holds an HFS+ volume or an APFS container:
    the boot code of an MBR or an extended boot record;
  - a partition whose first 1024 bytes are none of these: all zero (an
    unformatted partition, or HFS+'s boot blocks), an Apple partition map
    entry, an APFS container's superblock, or a sector of the shape above
    with no code in it. A FAT or exFAT boot sector is refused by this rule.

The partitions are the regions the first KERNEL.json names, the kernel's
reading at the block size the image was made at, and the ones MediaKit
names, but for a GUID partition map's protective record, which covers the
map itself. MediaKit reads an image at 512 bytes a block, so it names the
protective record of a map made at a larger block as a partition. A reading at another block size can name a region that is no
partition, such as a GUID partition map's protective record read as an MBR's,
so the later readings add only the types they name. A refused image's readings are kept with the reasons.

`redact` copies an image that check refused for boot code alone, with the
first 440 bytes of each sector it named zeroed, and exits 0. Those bytes are
code, and no partition map is read from them. It exits 1, writing nothing,
where check had another reason or none. The probe has macOS read the copy
again, so the copy is held to macOS's own reading of it.

`records` reads the last 66 bytes of an image's first sector as the four
16-byte records and the signature of an MBR would be read, without judging
whether they are one: whether each record's bytes are zero, its first byte,
its type byte, and its start and size as little-endian 32-bit numbers, and
whether bytes 446 to 509 are all zero. These are the fields a reader of
partition tables meets in a boot sector Apple's formatters write. Nothing
else of the sector is kept.

`index` writes partitions.json from an output directory: one entry per row,
with how the image was made, the block size it was made at, the kernel's
reading at each block size it was asked at, MediaKit's reading, the check's
verdict and, for a kept image, the dump that holds it.
"""

import hashlib
import json
import os
import plistlib
import struct
import sys

SECTOR = 512

# Apple partition types a disk with no driver carries. Every other type that
# begins "Apple_" refuses the image, so a driver type named nowhere here is
# refused as well.
APPLE_TYPES = {
    "apple_partition_map",
    "apple_free",
    "apple_hfs",
    "apple_hfsx",
    "apple_ufs",
    "apple_apfs",
    "apple_iso",
}

# The type a GUID partition map's protective record has, as the kernel and
# MediaKit name it.
PROTECTIVE = {"0xee", "type ee"}

# Properties that differ between two attaches of the same image.
VOLATILE = {
    "BSD Major",
    "BSD Minor",
    "BSD Unit",
    "IORegistryEntryID",
    "IOBusyInterest",
    "IOGeneralInterest",
    "IOMediaIcon",
    "Open",
    "IOStorageFeatures",
}


def load_plist(path):
    with open(path, "rb") as f:
        data = f.read()
    start = data.find(b"<?xml")
    if start < 0:
        raise SystemExit("%s: no plist" % path)
    return plistlib.loads(data[start:])


def plain(value):
    """A plist value as JSON can hold it: bytes as hex."""
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    if isinstance(value, bytes):
        return {"hex": value.hex()}
    return value


def write_json(path, value):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as f:
        json.dump(value, f, indent=1, sort_keys=True)
        f.write("\n")


def bare(dev):
    return os.path.basename(dev)


def properties(entry):
    """An I/O Registry entry's stable scalar properties."""
    out = {}
    for k, v in entry.items():
        if k == "IORegistryEntryChildren" or k in VOLATILE:
            continue
        if isinstance(v, (bool, int, str)):
            out[k] = v
    return out


def find_disk(roots, name):
    """The IOMedia entry whose BSD Name is name, searched depth first."""
    stack = list(roots)
    while stack:
        e = stack.pop()
        if e.get("IOObjectClass") == "IOMedia" and e.get("BSD Name") == name:
            return e
        stack.extend(e.get("IORegistryEntryChildren", []))
    return None


def kernel(ioreg_path, dev, out_path):
    roots = load_plist(ioreg_path)
    if isinstance(roots, dict):
        roots = [roots]
    disk = find_disk(roots, bare(dev))
    if disk is None:
        raise SystemExit("no IOMedia named %s" % bare(dev))
    schemes = []
    partitions = []
    # The partitions are the IOMedia below the disk's own children: the
    # children of the scheme object the kernel attached to the disk.
    for child in disk.get("IORegistryEntryChildren", []):
        if child.get("IOObjectClass") == "IOMedia":
            continue
        scheme = {"class": child.get("IOObjectClass"), "properties": properties(child)}
        schemes.append(scheme)
        for media in child.get("IORegistryEntryChildren", []):
            if media.get("IOObjectClass") != "IOMedia":
                continue
            p = properties(media)
            p["IORegistryEntryName"] = media.get("IORegistryEntryName")
            partitions.append(p)
    partitions.sort(key=lambda p: (p.get("Partition ID", 0), p.get("Base", 0)))
    whole = properties(disk)
    whole["IORegistryEntryName"] = disk.get("IORegistryEntryName")
    write_json(out_path, {"disk": whole, "schemes": schemes, "partitions": partitions})


def mediakit(imageinfo_path, out_path):
    info = load_plist(imageinfo_path)
    write_json(out_path, plain(info.get("partitions", {})))


def mediakit_entries(mk):
    """MediaKit's entries as a list, in its own order."""
    entries = mk.get("partitions", [])
    if isinstance(entries, dict):
        entries = [entries[k] for k in sorted(entries, key=lambda k: int(k))]
    return entries


def regions(kerns, mk):
    """(offset, length, type) for every partition any reading names."""
    out = []
    for kern in kerns:
        for p in kern.get("partitions", []):
            if "Base" in p and "Size" in p:
                out.append((p["Base"], p["Size"], p.get("Content", "")))
    block = mk.get("block-size", SECTOR)
    for e in mediakit_entries(mk):
        if e.get("partition-synthesized"):
            continue
        if "partition-start" in e and "partition-length" in e:
            out.append((e["partition-start"] * block, e["partition-length"] * block,
                        e.get("partition-hint", "")))
    return sorted(set(out))


def is_mbr_shaped(sector):
    return len(sector) == SECTOR and sector[510:512] == b"\x55\xaa"


def holds_volume(head):
    """Whether a partition's first bytes open an HFS+ volume or an APFS container."""
    if len(head) >= 1026 and not any(head[:1024]) and head[1024:1026] in (b"H+", b"HX"):
        return True
    return len(head) >= 36 and head[32:36] == b"NXSB"


def opens_cleanly(head):
    """Whether a partition's first 1024 bytes are of a shape check accepts."""
    if not any(head[:1024]):
        return True
    if head[:2] == b"PM":
        return True
    if len(head) >= 36 and head[32:36] == b"NXSB":
        return True
    return is_mbr_shaped(head[:SECTOR]) and not any(head[:440])


def check(image, mediakit_path, out_path, kernel_paths):
    # kernel_paths[0] is the reading at the block size the image was made at.
    kerns = []
    for path in kernel_paths:
        with open(path) as f:
            kerns.append(json.load(f))
    with open(mediakit_path) as f:
        mk = json.load(f)
    reasons = []
    size = os.path.getsize(image)
    digest = hashlib.sha256()
    with open(image, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)

    types = [p.get("Content", "") for kern in kerns for p in kern.get("partitions", [])]
    types += [e.get("partition-hint", "") for e in mediakit_entries(mk)]
    for t in sorted(set(t for t in types if isinstance(t, str))):
        low = t.lower()
        if "driver" in low or "patches" in low:
            reasons.append("partition type %r names a driver or patches" % t)
        elif low.startswith("apple_") and low not in APPLE_TYPES:
            reasons.append("Apple partition type %r is not one a disk with no driver carries" % t)

    found = regions(kerns[:1], mk)
    volumes = []
    with open(image, "rb") as f:
        first = f.read(SECTOR)
        if first[:2] == b"ER" and len(first) >= 18:
            count = struct.unpack(">H", first[16:18])[0]
            if count:
                reasons.append("the driver descriptor record lists %d drivers" % count)
        for offset, length, kind in found:
            if str(kind).lower() in PROTECTIVE:
                continue
            f.seek(offset)
            head = f.read(1026)
            if holds_volume(head):
                volumes.append((offset, offset + length))
            if not opens_cleanly(head):
                reasons.append("the partition at byte %d (%s) opens with bytes check does not keep"
                               % (offset, kind))
        f.seek(0)
        at = 0
        code = []
        while True:
            sector = f.read(SECTOR)
            if len(sector) < SECTOR:
                break
            inside = any(lo <= at < hi for lo, hi in volumes)
            if not inside and is_mbr_shaped(sector) and any(sector[:440]):
                code.append(at)
                reasons.append("the sector at byte %d ends in 0x55 0xAA and holds code" % at)
                if len(code) > 64:
                    break
            at += SECTOR

    verdict = {
        "keep": not reasons,
        "reasons": reasons,
        "code_sectors": code,
        "image_size": size,
        "image_sha256": digest.hexdigest(),
        "regions": [{"offset": o, "length": n, "type": t} for o, n, t in found],
    }
    write_json(out_path, verdict)
    return 0 if not reasons else 1


def redact(image, check_path, out_image):
    with open(check_path) as f:
        verdict = json.load(f)
    code = verdict.get("code_sectors", [])
    if not code or len(code) != len(verdict.get("reasons", [])) or len(code) > 64:
        return 1
    tmp = out_image + ".part"
    with open(image, "rb") as src, open(tmp, "wb") as dst:
        while True:
            chunk = src.read(1 << 20)
            if not chunk:
                break
            dst.write(chunk)
    with open(tmp, "r+b") as f:
        for at in code:
            f.seek(at)
            f.write(bytes(440))
    os.replace(tmp, out_image)
    return 0


def records(image, out_path):
    with open(image, "rb") as f:
        sector = f.read(SECTOR)
    if len(sector) < SECTOR:
        raise SystemExit("%s: shorter than one sector" % image)
    out = []
    for slot in range(4):
        r = sector[446 + 16 * slot: 462 + 16 * slot]
        start, count = struct.unpack("<II", r[8:16])
        out.append({
            "slot": slot + 1,
            "zero": not any(r),
            "boot_indicator": r[0],
            "type": r[4],
            "start": start,
            "size": count,
        })
    write_json(out_path, {
        "signature": sector[510:512].hex(),
        "bytes_446_to_509_zero": not any(sector[446:510]),
        "records": out,
    })


def read_rows(outdir):
    rows = []
    with open(os.path.join(outdir, "rows.tsv")) as f:
        for line in f:
            name, block, how = line.rstrip("\n").split("\t", 2)
            rows.append({"name": name, "block": int(block), "how": how})
    return rows


def maybe(path):
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def index(outdir):
    rows = []
    for row in read_rows(outdir):
        n = row["name"]
        tables = os.path.join(outdir, "tables")
        row["kernel"] = {}
        for name in sorted(os.listdir(tables)):
            prefix = n + "-kernel-b"
            if name.startswith(prefix) and name.endswith(".json") and name[len(prefix):-5].isdigit():
                row["kernel"][name[len(prefix):-5]] = maybe(os.path.join(tables, name))
        row["mediakit"] = maybe(os.path.join(tables, n + "-mediakit.json"))
        row["check"] = maybe(os.path.join(tables, n + "-check.json"))
        dump = os.path.join(outdir, "images", n + ".bd")
        row["dump"] = "images/%s.bd" % n if os.path.exists(dump) else None
        rows.append(row)
    sectors = {}
    bdir = os.path.join(outdir, "bootsectors")
    if os.path.isdir(bdir):
        for name in sorted(os.listdir(bdir)):
            if name.endswith(".json"):
                sectors[name[:-5]] = maybe(os.path.join(bdir, name))
    write_json(os.path.join(outdir, "partitions.json"), {"rows": rows, "boot_sectors": sectors})


def main(argv):
    if len(argv) == 5 and argv[1] == "kernel":
        kernel(argv[2], argv[3], argv[4])
    elif len(argv) == 4 and argv[1] == "mediakit":
        mediakit(argv[2], argv[3])
    elif len(argv) >= 6 and argv[1] == "check":
        return check(argv[2], argv[3], argv[4], argv[5:])
    elif len(argv) == 5 and argv[1] == "redact":
        return redact(argv[2], argv[3], argv[4])
    elif len(argv) == 4 and argv[1] == "records":
        records(argv[2], argv[3])
    elif len(argv) == 3 and argv[1] == "index":
        index(argv[2])
    else:
        sys.stderr.write(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
