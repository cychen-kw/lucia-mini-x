#!/usr/bin/env python3
"""Read-only live EXT4 file/directory explorer over MT8516 BROM eMMC reader (~5s)."""

from __future__ import annotations

import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "mtkclient"))
sys.path.insert(0, str(ROOT))

import dump_nand_readonly as dnr
import run_emmc_preloader_dump as repd
from mtkclient.config.mtk_config import MtkConfig
from mtkclient.Library.mtk_class import Mtk


class LiveExt4:
    def __init__(self, ep_out, ep_in, part_lba: int, byte_addr: int = 0):
        self.ep_out = ep_out
        self.ep_in = ep_in
        self.part_lba = part_lba
        self.byte_addr = byte_addr
        self.blk_cache: dict[int, bytes] = {}

        # Read superblock (offset 1024..2048 -> sectors 2..3)
        sb = self._read_sectors(2, 2)
        self.inodes_cnt, self.blocks_cnt = struct.unpack_from("<II", sb, 0)
        log_bs = struct.unpack_from("<I", sb, 24)[0]
        self.bs = 1024 << log_bs
        self.sectors_per_blk = self.bs // 512
        self.blocks_per_grp = struct.unpack_from("<I", sb, 32)[0]
        self.inodes_per_grp = struct.unpack_from("<I", sb, 40)[0]
        self.inode_size = struct.unpack_from("<H", sb, 88)[0]
        feat_incompat = struct.unpack_from("<I", sb, 96)[0]
        self.desc_size = struct.unpack_from("<H", sb, 254)[0] if (feat_incompat & 0x80) else 32
        if self.desc_size == 0:
            self.desc_size = 32
        self.gdt_blk = 1 if self.bs > 1024 else 2
        self.num_groups = (self.blocks_cnt + self.blocks_per_grp - 1) // self.blocks_per_grp
        # Cache GDT blocks
        gdt_bytes = self.num_groups * self.desc_size
        gdt_blks = (gdt_bytes + self.bs - 1) // self.bs
        self.gdt = b"".join(self.read_block(self.gdt_blk + i) for i in range(gdt_blks))

    def _read_sectors(self, rel_lba: int, count: int) -> bytes:
        out = bytearray()
        done = 0
        while done < count:
            c = min(32, count - done)
            out.extend(repd.emmc_read_sectors(self.ep_out, self.ep_in, self.part_lba + rel_lba + done, c, byte_addr=self.byte_addr))
            done += c
        return bytes(out)

    def read_block(self, blk: int) -> bytes:
        if blk not in self.blk_cache:
            self.blk_cache[blk] = self._read_sectors(blk * self.sectors_per_blk, self.sectors_per_blk)
        return self.blk_cache[blk]

    def read_inode(self, ino: int) -> bytes:
        grp = (ino - 1) // self.inodes_per_grp
        idx = (ino - 1) % self.inodes_per_grp
        gdt_off = grp * self.desc_size
        ino_tbl_lo = struct.unpack_from("<I", self.gdt, gdt_off + 8)[0]
        byte_off = idx * self.inode_size
        blk = ino_tbl_lo + (byte_off // self.bs)
        off_in_blk = byte_off % self.bs
        return self.read_block(blk)[off_in_blk:off_in_blk + self.inode_size]

    def _iter_extent_blocks(self, hdr_bytes: bytes) -> list[tuple[int, int]]:
        magic, entries, _max, depth = struct.unpack_from("<4H", hdr_bytes, 0)
        if magic != 0xF30A:
            return []
        res = []
        if depth == 0:
            for i in range(entries):
                ee_blk, ee_len, ee_hi, ee_lo = struct.unpack_from("<IHHI", hdr_bytes, 12 + i * 12)
                phys = ee_lo | (ee_hi << 32)
                length = ee_len & 0x7FFF  # handle uninitialized extents
                for k in range(length):
                    res.append((ee_blk + k, phys + k))
        else:
            for i in range(entries):
                _ei_blk, ei_leaf_lo, ei_leaf_hi = struct.unpack_from("<IIH", hdr_bytes, 12 + i * 12)
                leaf = ei_leaf_lo | (ei_leaf_hi << 32)
                res.extend(self._iter_extent_blocks(self.read_block(leaf)))
        return res

    def read_inode_data(self, ino: int, max_bytes: int = 262144) -> tuple[int, bytes]:
        raw = self.read_inode(ino)
        mode, _uid, size_lo = struct.unpack_from("<HHI", raw, 0)
        flags = struct.unpack_from("<I", raw, 32)[0]
        size = min(size_lo, max_bytes)
        if (mode & 0xF000) == 0xA000 and size_lo <= 60:
            return mode, raw[40:40 + size_lo]
        if flags & 0x80000:
            ext_blks = self._iter_extent_blocks(raw[40:100])
            out = bytearray(size)
            for log_blk, phys_blk in ext_blks:
                off = log_blk * self.bs
                if off >= size:
                    continue
                bdata = self.read_block(phys_blk)
                n = min(self.bs, size - off)
                out[off:off + n] = bdata[:n]
            return mode, bytes(out)
        else:
            blks = struct.unpack_from("<12I", raw, 40)
            out = bytearray()
            for b in blks:
                if b == 0 or len(out) >= size:
                    break
                out.extend(self.read_block(b))
            return mode, bytes(out[:size])

    def listdir_ino(self, ino: int) -> list[tuple[int, int, str]]:
        _mode, data = self.read_inode_data(ino, max_bytes=262144)
        entries = []
        p = 0
        while p + 8 <= len(data):
            e_ino, rec_len, name_len, ftype = struct.unpack_from("<IHBB", data, p)
            if rec_len == 0:
                break
            if e_ino != 0 and name_len > 0:
                name = data[p + 8:p + 8 + name_len].decode("utf-8", "ignore")
                entries.append((e_ino, ftype, name))
            p += rec_len
        return entries

    def resolve(self, path: str) -> int | None:
        cur = 2
        for part in [p for p in path.split("/") if p]:
            found = None
            for e_ino, _ft, name in self.listdir_ino(cur):
                if name == part:
                    found = e_ino
                    break
            if found is None:
                return None
            cur = found
        return cur

    def listdir(self, path: str) -> list[str]:
        ino = self.resolve(path)
        if ino is None:
            return []
        return [f"{name}{'/' if ft == 2 else ('@' if ft == 7 else '')}" for _, ft, name in self.listdir_ino(ino) if name not in (".", "..")]

    def read_text(self, path: str, max_bytes: int = 16384) -> str | None:
        ino = self.resolve(path)
        if ino is None:
            return None
        _mode, data = self.read_inode_data(ino, max_bytes=max_bytes)
        return data.decode("utf-8", errors="replace")


def main():
    payload_path = ROOT / "prebuilt" / "mt8516_emmc_reader.bin"
    out_dir = ROOT.parent.parent / "backup" / "inspect"
    out_dir.mkdir(parents=True, exist_ok=True)

    print("=== MT8516 Live Read-Only EXT4 Explorer ===", flush=True)
    print("Waiting for BROM (Vol+ + Vol- + USB)...", flush=True)

    cfg = MtkConfig(loglevel=30)
    mtk = Mtk(config=cfg, loglevel=30)
    if not mtk.preloader.init(display=True):
        return 1

    ep_in = mtk.port.cdc.EP_IN
    ep_out = mtk.port.cdc.EP_OUT
    payload = payload_path.read_bytes()
    if not dnr.send_da_raw(mtk.preloader, 0x201000, payload):
        return 1
    if not dnr.jump_da_ex64(mtk.preloader, 0x201000):
        return 1

    if hasattr(mtk.port.cdc, "rxleft") and mtk.port.cdc.rxleft:
        dnr.rx_stash.extend(mtk.port.cdc.rxleft)
        mtk.port.cdc.rxleft.clear()
    if hasattr(mtk.port.cdc, "queue") and mtk.port.cdc.queue is not None:
        while not mtk.port.cdc.queue.empty():
            chunk = mtk.port.cdc.queue.get_nowait()
            if chunk:
                dnr.rx_stash.extend(chunk)

    early = dnr.usb_read_exact(ep_in, 16, timeout_ms=5000)
    if early[:8] != b"MT85EMMC":
        return 1

    # Init eMMC
    msdc_cfg = repd.peek(ep_out, ep_in, 0x11120000, 1)[0]
    sdc_cfg = repd.peek(ep_out, ep_in, 0x11120030, 1)[0]
    new_cfg = (msdc_cfg | 0x0B) & ~0x04
    repd.poke(ep_out, ep_in, 0x11120000, (new_cfg & ~(0xFFF << 8)) | (0x40 << 8))
    repd.poke(ep_out, ep_in, 0x11120030, (sdc_cfg & ~(3 << 16)) | (0x08 << 24))
    time.sleep(0.02)
    repd.emmc_cmd(ep_out, ep_in, 0, 0, 0)
    time.sleep(0.02)
    ocr = 0
    for _ in range(100):
        ints, r0, _, _ = repd.emmc_cmd(ep_out, ep_in, 1, 3, 0x40FF8080)
        if (ints & 0x100) and (r0 & 0x80000000):
            ocr = r0
            break
        time.sleep(0.01)
    byte_addr = 0 if (ocr & 0x40000000) else 1
    repd.emmc_cmd(ep_out, ep_in, 2, 2, 0)
    repd.emmc_cmd(ep_out, ep_in, 3, 1, 0x00010000)
    repd.emmc_cmd(ep_out, ep_in, 7, 7, 0x00010000)
    repd.poke(ep_out, ep_in, 0x11120000, (new_cfg & ~(0xFFF << 8)) | (2 << 8))
    repd.emmc_cmd(ep_out, ep_in, 6, 7, 0x03B34800)
    time.sleep(0.01)

    sys_fs = LiveExt4(ep_out, ep_in, 68608, byte_addr)
    data_fs = LiveExt4(ep_out, ep_in, 2698240, byte_addr)

    report = []
    def log(msg: str):
        print(msg, flush=True)
        report.append(msg)

    log("=== system_a directories ===")
    for dpath in ["/", "/etc", "/etc/init.d", "/etc/systemd/system", "/lib/systemd/system", "/usr/bin", "/usr/sbin", "/sbin", "/opt"]:
        ents = sys_fs.listdir(dpath)
        if ents:
            if dpath in ("/usr/bin", "/usr/sbin", "/sbin"):
                interesting = [e for e in ents if any(k in e.lower() for k in ["adb", "ssh", "dropbear", "telnet", "python", "curl", "wget", "wpa", "aplay", "arecord", "alsa", "pulse", "bluetooth", "avahi", "airplay", "shair", "gstream", "ffmpeg", "busybox", "nc", "socat"])]
                log(f"  {dpath} ({len(ents)} total, notable): {sorted(interesting)}")
            else:
                log(f"  {dpath}: {sorted(ents)}")

    log("\n=== system_a key files ===")
    for fpath in ["/etc/os-release", "/etc/fstab", "/etc/inittab", "/etc/passwd", "/etc/shadow", "/etc/asound.conf", "/etc/init.d/rcS", "/etc/rc.local"]:
        txt = sys_fs.read_text(fpath)
        if txt is not None:
            log(f"--- {fpath} ---\n{txt.strip()}\n")
            (out_dir / fpath.strip("/").replace("/", "_")).write_text(txt)

    # Also read any adb/usb/retail/lucia/app scripts in /etc/init.d or /lib/systemd/system
    for dpath in ["/etc/init.d", "/etc/systemd/system", "/lib/systemd/system"]:
        for name in sys_fs.listdir(dpath):
            if name.endswith("/") or name.endswith("@"):
                continue
            low = name.lower()
            if any(k in low for k in ["adb", "usb", "ssh", "dropbear", "lucia", "app", "start", "audio", "wifi", "bt", "retail", "init", "boot", "mtk", "ai", "voice", "service"]):
                fp = f"{dpath}/{name}"
                txt = sys_fs.read_text(fp, max_bytes=8192)
                if txt and "\x00" not in txt[:128]:
                    log(f"--- {fp} ---\n{txt.strip()[:2000]}\n")
                    (out_dir / fp.strip("/").replace("/", "_")).write_text(txt)

    log("\n=== userdata (/data) directories & files ===")
    for dpath in ["/", "/etc", "/config", "/wifi", "/usr", "/factory"]:
        ents = data_fs.listdir(dpath)
        if ents:
            log(f"  /data{dpath}: {sorted(ents)}")
    for fpath in ["/retail.flag", "/mute_status.txt", "/bt_status.txt"]:
        txt = data_fs.read_text(fpath, max_bytes=4096)
        if txt is not None:
            log(f"--- /data{fpath} ---\n{txt.strip()!r}\n")

    (out_dir / "report.txt").write_text("\n".join(report))
    print(f"\n=== Saved full report to {out_dir / 'report.txt'} ===", flush=True)
    mtk.port.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
