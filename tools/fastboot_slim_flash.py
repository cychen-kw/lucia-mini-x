#!/usr/bin/env python3
"""Flash a sparse image to the Lucia Mini using only download/flash.

Current Google fastboot hangs on this bootloader: it sends "fetch:", which never gets a reply.
usage: tools/venv/bin/python tools/fastboot_slim_flash.py PARTITION IMAGE.simg [PARTITION IMAGE.simg ...]
       tools/venv/bin/python tools/fastboot_slim_flash.py PARTITION IMAGE.simg --split-only DIR
"""
import struct, sys, time

LIMIT = 48 * 2**20          # bootloader max-download-size is 64 MiB


def split(path):
    """Yield complete sparse images below LIMIT; each skips the blocks held by the others."""
    f = open(path, "rb")
    magic, maj, mnr, fh, ch, bs, total, nchunks, _ = struct.unpack("<IHHHHIIII", f.read(28))
    assert (magic, fh, ch) == (0xED26FF3A, 28, 12)
    pos, body, count, size, start = 0, [], 0, 28, 0

    def done(end):
        tail = [struct.pack("<HHII", 0xCAC3, 0, total - end, 12)] if end < total else []
        return b"".join([struct.pack("<IHHHHIIII", magic, maj, mnr, 28, 12, bs, total, count + len(tail), 0)] + body + tail)
    def chunks():
        for _ in range(nchunks):
            head = f.read(12)
            kind, _, n, sz = struct.unpack("<HHII", head)
            data = f.read(sz - 12)
            if kind != 0xCAC2:
                yield head, data, n, sz
                continue
            # This bootloader answers OKAY to FILL chunks but writes nothing: send them as RAW.
            while n:
                k = min(n, 1024)
                yield struct.pack("<HHII", 0xCAC1, 0, k, 12 + k * bs), data * (k * bs // 4), k, 12 + k * bs
                n -= k
    for head, data, n, sz in chunks():
        if size + sz + 12 > LIMIT:
            yield done(pos)
            body, count, size = [struct.pack("<HHII", 0xCAC3, 0, pos, 12)], 1, 40
        body.append(head + data)
        count, size, pos = count + 1, size + sz, pos + n
    assert pos == total
    yield done(pos)


def main(*args):
    import usb.core, usb.util
    parts = [(name, p) for name, path in zip(args[::2], args[1::2]) for p in split(path)]
    print("parts:", [(name, len(p)) for name, p in parts], flush=True)
    end, dev = time.time() + 540, None
    while time.time() < end:
        dev = usb.core.find(idVendor=0x0E8D, idProduct=0x201C)
        if dev is not None:
            try:
                itf = dev.get_active_configuration()[(0, 0)]
                usb.util.claim_interface(dev, 0)
                ein = next(e for e in itf if e.bEndpointAddress & 0x80)
                out = next(e for e in itf if not e.bEndpointAddress & 0x80)

                def reply(timeout):
                    while True:
                        r = bytes(ein.read(512, timeout))
                        if r[:4] != b"INFO":
                            return r
                        print("  ", r[4:].decode("ascii", "replace"), flush=True)
                out.write(b"getvar:version", 2000)
                r = reply(3000)
                if r[:4] == b"OKAY":
                    print("bootloader answers", r, flush=True)
                    break
                print("unexpected", r, flush=True)
            except usb.core.USBError as e:
                print("not responding, replug needed:", e, flush=True)
            usb.util.dispose_resources(dev)
            dev = None
            time.sleep(3)
        time.sleep(0.3)
    if dev is None:
        sys.exit("no bootloader; nothing written")
    for k, (partition, p) in enumerate(parts, 1):
        t = time.time()
        out.write(b"download:%08x" % len(p), 5000)
        r = reply(10000)
        if r != b"DATA%08x" % len(p):
            sys.exit("download refused: %r" % r)
        for o in range(0, len(p), 2**20):
            out.write(p[o:o + 2**20], 20000)
        r = reply(60000)
        if r[:4] != b"OKAY":
            sys.exit("download failed: %r" % r)
        print("part %d/%d sent %.0fs, writing..." % (k, len(parts), time.time() - t), flush=True)
        out.write(b"flash:" + partition.encode(), 5000)
        r = reply(300000)
        print("part %d/%d %r %.0fs" % (k, len(parts), r, time.time() - t), flush=True)
        if r[:4] != b"OKAY":
            sys.exit("FLASH FAILED")
    print("FLASH OK, rebooting", flush=True)
    out.write(b"reboot", 5000)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[3] == "--split-only":
        for n, part in enumerate(split(sys.argv[2])):
            open("%s/part%d.simg" % (sys.argv[4], n), "wb").write(part)
    else:
        assert len(sys.argv) > 2 and len(sys.argv) % 2, __doc__
        main(*sys.argv[1:])
