#!/usr/bin/env python3
"""Which chunks of a compressed file macOS keeps as their content rather than
encoded, asked of files of this script's own content only.

    rawchunkutil.py stage DIR OUT.json
    rawchunkutil.py aaoptions OUT.json
    rawchunkutil.py extract ARCHIVE DEST ALGORITHM OPTIONS.json OUT.json
    rawchunkutil.py files DIR OUT.json
    rawchunkutil.py sweep DIR OUT.json
    rawchunkutil.py readback MNT OUT.jsonl

`stage` writes the contents the writer is given: text and content that does
not compress at every size from 0 to 160 bytes, and at sizes around 64 KiB,
the length of one chunk. `aaoptions` keeps the names of the options `aa`
offers that concern file compression, and the algorithm names that appear
beside them; no other text of its help is kept. `extract` extracts ARCHIVE
into DEST with each spelling of those options that names ALGORITHM, keeps
the first that compresses a file under the algorithm's type, and records
every spelling tried. `files` records every regular file under DIR: its
compression type, the header size, the attribute, and for a type keeping
its chunks in the resource fork, each chunk's offset, length and first byte,
with the fork itself where it is short. `sweep` stores one chunk opening
with each of the 256 byte values and followed by content, under types 3, 7,
8, 11, 12, 13 and 14, and LZFSE's and LZBITMAP's chunk opening with 0xFF at
several content lengths. `readback` reads every file under MNT through the
kernel, one process of its own per file, against the content its name says
it was made from.
"""

import errno
import json
import os
import re
import stat
import struct
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fsprobe import get_xattr, pattern, text  # noqa: E402
from compressutil import (  # noqa: E402
    CHUNK, DECMPFS, FORK, READ_CHILD, compression_of, fork, header, libc, sha, store,
    write_json)

# The sizes the writer is given: every size up to 160 bytes, past which the
# encoders seen so far keep nothing raw, and sizes around one 64 KiB chunk and
# two.
SIZES = list(range(0, 161)) + [1000, 3000, CHUNK - 1, CHUNK, CHUNK + 1, 2 * CHUNK + 1]
KINDS = {"text": text, "random": pattern}

# The type pair each algorithm `aa` may name is stored under: the attribute
# type and the resource-fork type.
TYPES = {"zlib": (3, 4), "lzvn": (7, 8), "lzfse": (11, 12), "lzbitmap": (13, 14)}

# The content each swept chunk holds after its opening byte.
SWEEP_CONTENT = text(40, 77)
SWEEP_KINDS = [(3, "inline"), (7, "inline"), (8, "fork"), (11, "inline"), (12, "fork"),
               (13, "inline"), (14, "fork")]
# The content lengths the 0xFF opening is asked at, beyond the sweep's 40.
RAW_LENGTHS = [1, 6, 13, 100, 1000, 3000]
RAW_FORK_LENGTHS = [1, 13, CHUNK - 1, CHUNK]

# The longest fork a record of `files` keeps whole.
FORK_KEEP = 4096


def content_of(name):
    """The content a file's name says it was made from, or None."""
    m = re.match(r"(text|random)-(\d+)$", name)
    if m:
        return KINDS[m.group(1)](int(m.group(2)), int(m.group(2)) + 1000)
    m = re.match(r"sweep-t\d\d-(?:inline|fork)-[0-9a-f]{2}$", name)
    if m:
        return SWEEP_CONTENT
    m = re.match(r"raw-t\d\d-(?:inline|fork)-(\d+)$", name)
    if m:
        return text(int(m.group(1)), 78)
    return None


def stage(directory, out):
    os.makedirs(directory, exist_ok=True)
    record = {}
    for kind in KINDS:
        for size in SIZES:
            name = "%s-%d" % (kind, size)
            data = content_of(name)
            with open(os.path.join(directory, name), "wb") as f:
                f.write(data)
            record[name] = {"size": size, "sha256": sha(data)}
    write_json(out, record)


def help_text(args):
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (done.stdout or "") + (done.stderr or "")


ALGORITHM_WORDS = ["zlib", "lzvn", "lzfse", "lzbitmap", "lzma", "lz4", "lzraven", "lzmesh"]


def aaoptions(out):
    """The `-afsc` option names `aa` and `aa extract` print, and which of
    ALGORITHM_WORDS appear on a line naming one. Nothing else of the help is
    kept."""
    seen = set()
    words = set()
    for args in (["aa", "-h"], ["aa", "extract", "-h"], ["aa", "help"]):
        for line in help_text(args).splitlines():
            found = re.findall(r"-afsc[A-Za-z0-9_-]*", line)
            if found:
                seen.update(found)
                low = line.lower()
                words.update(w for w in ALGORITHM_WORDS if re.search(r"\b%s\b" % w, low))
    write_json(out, {"options": sorted(seen), "algorithms": sorted(words)})


# The option names tried where `aa` prints none.
FALLBACK_OPTIONS = ["-afsc", "-afsc-algorithm", "-afsc-all"]


def spellings(options, algorithm):
    """The argument lists that might ask `aa extract` to compress every file
    with ALGORITHM, built from the option names `aa` printed, the plainest
    first."""
    out = []
    for o in options:
        out.append([o, algorithm])
    for o in options:
        for p in options:
            if p != o:
                out.append([o, algorithm, p])
                out.append([p, o, algorithm])
    for o in options:
        out.append(["%s=%s" % (o, algorithm)])
    seen = []
    for s in out:
        if s not in seen:
            seen.append(s)
    return seen


def type_counts(directory):
    counts = {}
    for top, _, files in os.walk(directory):
        for name in files:
            path = os.path.join(top, name)
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                continue
            key = "plain"
            if getattr(st, "st_flags", 0) & stat.UF_COMPRESSED:
                key = str(compression_of(path.encode()).get("type", "unreadable"))
            counts[key] = counts.get(key, 0) + 1
    return counts


def extract(archive, dest, algorithm, options_json, out):
    import shutil
    with open(options_json) as f:
        options = json.load(f)["options"] or FALLBACK_OPTIONS
    want = {str(t) for t in TYPES[algorithm]}
    attempts = []
    kept = None
    for spelling in spellings(options, algorithm):
        trial = dest + ".try"
        shutil.rmtree(trial, ignore_errors=True)
        os.makedirs(trial)
        args = ["aa", "extract", "-d", trial, "-i", archive] + spelling
        try:
            done = subprocess.run(args, capture_output=True, timeout=300)
            rc = done.returncode
        except subprocess.TimeoutExpired:
            rc = "timeout"
        counts = type_counts(trial)
        attempts.append({"args": spelling, "exit": rc, "types": counts})
        if rc == 0 and want & set(counts):
            os.rename(trial, dest)
            kept = spelling
            break
        shutil.rmtree(trial, ignore_errors=True)
    write_json(out, {"algorithm": algorithm, "kept": kept, "attempts": attempts})


def fork_record(value):
    """The type 8 layout's table and each chunk's length and first byte."""
    if len(value) < 4:
        return {"error": "short", "len": len(value)}
    first = struct.unpack_from("<I", value, 0)[0]
    if first % 4 or first > len(value) or first < 8:
        return {"error": "table", "len": len(value), "first": first}
    offsets = list(struct.unpack_from("<%dI" % (first // 4), value, 0))
    chunks = []
    for a, b in zip(offsets, offsets[1:]):
        chunk = value[a:b] if a <= b <= len(value) else b""
        chunks.append({"offset": a, "len": b - a, "first": chunk[:1].hex()})
    return {"len": len(value), "offsets": offsets, "chunks": chunks}


def files(directory, out):
    record = []
    for top, dirs, names in os.walk(directory):
        dirs.sort()
        for name in sorted(names):
            path = os.path.join(top, name)
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                continue
            entry = {"file": os.path.relpath(path, directory), "size": st.st_size,
                     "flags": "0x%x" % getattr(st, "st_flags", 0)}
            if getattr(st, "st_flags", 0) & stat.UF_COMPRESSED:
                try:
                    attr = get_xattr(path.encode(), DECMPFS)
                    entry["attr"] = attr.hex()
                    if len(attr) >= 16:
                        kind, size = struct.unpack("<IQ", attr[4:16])
                        entry.update(type=kind, header_size=size)
                        if len(attr) > 16:
                            entry["chunk_first"] = attr[16:17].hex()
                except OSError as e:
                    entry["attr_error"] = errno.errorcode.get(e.errno, str(e.errno))
                try:
                    value = get_xattr(path.encode(), FORK)
                    entry["fork"] = fork_record(value)
                    if len(value) <= FORK_KEEP:
                        entry["fork_hex"] = value.hex()
                except OSError as e:
                    if e.errno != getattr(errno, "ENOATTR", 93):
                        entry["fork_error"] = errno.errorcode.get(e.errno, str(e.errno))
            record.append(entry)
    write_json(out, record)


def sweep(directory, out):
    os.makedirs(directory, exist_ok=True)
    lib = libc()
    record = {}
    for kind, place in SWEEP_KINDS:
        for value in range(256):
            name = "sweep-t%02d-%s-%02x" % (kind, place, value)
            chunk = bytes([value]) + SWEEP_CONTENT
            record[name] = store(lib, os.path.join(directory, name).encode(), place, kind,
                                 len(SWEEP_CONTENT), [chunk])
    for kind, place, lengths in ((11, "inline", RAW_LENGTHS), (13, "inline", RAW_LENGTHS),
                                 (12, "fork", RAW_FORK_LENGTHS),
                                 (14, "fork", RAW_FORK_LENGTHS)):
        for n in lengths:
            name = "raw-t%02d-%s-%d" % (kind, place, n)
            chunk = b"\xff" + content_of(name)
            record[name] = store(lib, os.path.join(directory, name).encode(), place, kind, n,
                                 [chunk])
    write_json(out, record)


def read_child(path):
    try:
        child = subprocess.run([sys.executable, "-c", READ_CHILD, path],
                               capture_output=True, text=True, timeout=10)
        return json.loads(child.stdout or "{}")
    except subprocess.TimeoutExpired:
        return {"timeout": True}
    except ValueError:
        return {}


def readback(mnt, out):
    with open(out, "w") as f:
        for top, dirs, names in os.walk(mnt):
            dirs.sort()
            for name in sorted(names):
                path = os.path.join(top, name)
                want = content_of(name)
                if want is None:
                    continue
                entry = {"file": os.path.relpath(path, mnt)}
                try:
                    st = os.lstat(path)
                    entry["flags"] = "0x%x" % getattr(st, "st_flags", 0)
                    entry["size"] = st.st_size
                except OSError as e:
                    entry["stat"] = errno.errorcode.get(e.errno, str(e.errno))
                got = read_child(path)
                if got.get("timeout"):
                    entry["read"] = "timeout"
                elif "errno" in got:
                    entry["read"] = "error"
                    entry["error"] = errno.errorcode.get(got["errno"], str(got["errno"]))
                elif "len" not in got:
                    entry["read"] = "no answer"
                elif got["sha256"] == sha(want):
                    entry["read"] = "match"
                else:
                    entry["read"] = "other"
                    entry.update(read_len=got["len"], head=got["head"])
                f.write(json.dumps(entry, sort_keys=True) + "\n")


def main(argv):
    cmd, args = argv[1], argv[2:]
    if cmd == "stage":
        stage(*args)
    elif cmd == "aaoptions":
        aaoptions(*args)
    elif cmd == "extract":
        extract(*args)
    elif cmd == "files":
        files(*args)
    elif cmd == "sweep":
        sweep(*args)
    elif cmd == "readback":
        readback(*args)
    else:
        sys.exit("unknown command %s" % cmd)


if __name__ == "__main__":
    main(sys.argv)
