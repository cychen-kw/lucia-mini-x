#!/usr/bin/env python3
"""Make sparse images for fastboot_slim_flash.py (standard library only; touches no device).

usage: make_simg.py data IMAGE.raw OUT.simg    pack an ext4 image for userdata: every block in use, zeros included
       make_simg.py guard KEEP_DIR OUT.simg    rescue image for system_a from what rootfs_guard.sh saved
       make_simg.py --selftest
Only RAW and DONT_CARE chunks are used: this bootloader ignores FILL. Blocks not in the image keep
their old content on the device.
"""
import os, struct, sys, tempfile

BS = 4096
USERDATA_BLOCKS = 617072            # 2410.44 MiB
SYSTEM_BLOCKS = 164352              # 642 MiB
REGIONS = range(0, 20, 2)           # MiB; same list as rootfs_guard.sh


def write(out, total, runs):
    """runs: sorted (first block, data)"""
    chunks, pos = [], 0
    for start, data in runs:
        n = len(data) // BS
        assert start >= pos and n and len(data) % BS == 0
        if start > pos:
            chunks.append(struct.pack("<HHII", 0xCAC3, 0, start - pos, 12))
        chunks.append(struct.pack("<HHII", 0xCAC1, 0, n, 12 + len(data)) + data)
        pos = start + n
    assert pos <= total
    if pos < total:
        chunks.append(struct.pack("<HHII", 0xCAC3, 0, total - pos, 12))
    with open(out, "wb") as f:
        f.write(struct.pack("<IHHHHIIII", 0xED26FF3A, 1, 0, 28, 12, BS, total, len(chunks), 0) + b"".join(chunks))


def data_runs(path, total=USERDATA_BLOCKS):
    f = open(path, "rb")
    f.seek(1024)
    sb = f.read(1024)
    blocks, first, log, per_group = [struct.unpack_from("<I", sb, o)[0] for o in (4, 20, 24, 32)]
    incompat, ro = struct.unpack_from("<II", sb, 96)
    if struct.unpack_from("<H", sb, 56)[0] != 0xEF53 or log != 2 or first or blocks != total:
        sys.exit("need an ext4 image with 4 KiB blocks and exactly %d blocks" % total)
    if incompat & 0x80 or ro & 0x410:
        sys.exit("make it with -O ^64bit,^metadata_csum,^uninit_bg (old kernel, and bitmaps must be complete)")
    groups = -(-blocks // per_group)
    f.seek(BS)
    gdt = f.read(groups * 32)
    used = []
    for g in range(groups):
        f.seek(struct.unpack_from("<I", gdt, g * 32)[0] * BS)
        bitmap = f.read(BS)
        used += [g * per_group + k for k in range(min(per_group, blocks - g * per_group)) if bitmap[k >> 3] >> (k & 7) & 1]
    k = 0
    while k < len(used):
        n = 1
        while n < 1024 and k + n < len(used) and used[k + n] == used[k] + n:
            n += 1
        f.seek(used[k] * BS)
        yield used[k], f.read(n * BS).ljust(n * BS, b"\0")
        k += n


def guard_runs(keep):
    data = [open(os.path.join(keep, str(m)), "rb").read() for m in REGIONS]
    if any(len(d) != 2**20 for d in data):
        sys.exit("each saved region must be exactly 1 MiB")
    return [(m * 256, d) for m, d in zip(REGIONS, data)]


def expand(path):
    """What the bootloader writes: {block: data}"""
    out, pos = {}, 0
    with open(path, "rb") as f:
        head = struct.unpack("<IHHHHIIII", f.read(28))
        for _ in range(head[7]):
            kind, _, n, size = struct.unpack("<HHII", f.read(12))
            body = f.read(size - 12)
            assert kind == 0xCAC3 and not body or kind == 0xCAC1 and len(body) == n * BS
            for k in range(n if body else 0):
                out[pos + k] = body[k * BS:(k + 1) * BS]
            pos += n
    assert pos == head[6]
    return out


def selftest():
    with tempfile.TemporaryDirectory() as d:
        want = {}
        for m in REGIONS:
            data = os.urandom(2**20)
            open(os.path.join(d, str(m)), "wb").write(data)
            want.update({m * 256 + k: data[k * BS:(k + 1) * BS] for k in range(256)})
        out = os.path.join(d, "o.simg")
        write(out, SYSTEM_BLOCKS, guard_runs(d))
        assert expand(out) == want

        # one-group "ext4": superblock, descriptor, bitmap in block 2, an all-zero block 3 in use, data in 9
        img, raw = bytearray(16 * BS), os.path.join(d, "raw")
        struct.pack_into("<I", img, 1024 + 4, 16); struct.pack_into("<I", img, 1024 + 24, 2)
        struct.pack_into("<I", img, 1024 + 32, 32768); struct.pack_into("<H", img, 1024 + 56, 0xEF53)
        struct.pack_into("<I", img, BS, 2)
        img[2 * BS:2 * BS + 2] = bytes([0b1111, 0b10]); img[9 * BS:10 * BS] = os.urandom(BS)
        open(raw, "wb").write(img)
        write(out, 16, data_runs(raw, 16))
        assert expand(out) == {b: bytes(img[b * BS:(b + 1) * BS]) for b in (0, 1, 2, 3, 9)}
    print("selftest ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["--selftest"]:
        selftest()
    elif len(sys.argv) == 4 and sys.argv[1] in ("data", "guard"):
        kind, src, out = sys.argv[1:]
        if kind == "data":
            write(out, USERDATA_BLOCKS, data_runs(src))
        else:
            write(out, SYSTEM_BLOCKS, guard_runs(src))
        print(out, os.path.getsize(out), "bytes")
    else:
        sys.exit(__doc__)
