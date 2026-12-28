#!/usr/bin/env python3
"""Strictly read-only MT8516 eMMC boot1 (preloader) + GPT dumper via SRAM payload."""

from __future__ import annotations

import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "mtkclient"))
sys.path.insert(0, str(ROOT))

import dump_nand_readonly as dnr
from mtkclient.config.mtk_config import MtkConfig
from mtkclient.Library.mtk_class import Mtk

CMD_PING = 1
CMD_PEEK_REG = 4
CMD_POKE_MSDC = 5
CMD_EMMC_CMD = 10
CMD_EMMC_READ = 11


def peek(ep_out, ep_in, addr: int, cnt: int = 1):
    dnr.send_cmd(ep_out, CMD_PEEK_REG, addr, cnt, 0)
    raw = dnr.usb_read_exact(ep_in, cnt * 4, timeout_ms=5000)
    return struct.unpack(f"<{cnt}I", raw)


def poke(ep_out, ep_in, addr: int, val: int):
    dnr.send_cmd(ep_out, CMD_POKE_MSDC, addr, val, 0)
    raw = dnr.usb_read_exact(ep_in, 16, timeout_ms=5000)
    return struct.unpack("<4I", raw)[0]


def emmc_cmd(ep_out, ep_in, opcode: int, rsptyp: int, arg: int):
    rawcmd = opcode | (rsptyp << 7)
    dnr.send_cmd(ep_out, CMD_EMMC_CMD, rawcmd, arg, 0)
    raw = dnr.usb_read_exact(ep_in, 16, timeout_ms=5000)
    return struct.unpack("<4I", raw)


def emmc_read_sectors(ep_out, ep_in, start_lba: int, count: int, byte_addr: int = 0) -> bytes:
    dnr.send_cmd(ep_out, CMD_EMMC_READ, start_lba, count, byte_addr)
    out = bytearray()
    for _ in range(count):
        hdr = dnr.usb_read_exact(ep_in, 16, timeout_ms=5000)
        st, lba, sz, _ = struct.unpack("<4I", hdr)
        if st != 0:
            raise RuntimeError(f"eMMC read error at lba={lba}: status=0x{st:08x}")
        sec = dnr.usb_read_exact(ep_in, sz, timeout_ms=5000)
        out.extend(sec)
    return bytes(out)


def parse_gpt(gpt_bytes: bytes):
    if gpt_bytes[512:520] != b"EFI PART":
        print("No EFI PART signature at LBA 1 (offset 512).", flush=True)
        return
    num_entries = struct.unpack_from("<I", gpt_bytes, 512 + 80)[0]
    entry_size = struct.unpack_from("<I", gpt_bytes, 512 + 84)[0]
    print(f"=== GPT Partition Table ({num_entries} max entries, {entry_size}B each) ===", flush=True)
    for i in range(min(num_entries, 128)):
        off = 1024 + i * entry_size
        if off + entry_size > len(gpt_bytes):
            break
        ent = gpt_bytes[off:off + entry_size]
        if ent[:16] == b"\x00" * 16:
            continue
        first_lba, last_lba = struct.unpack_from("<QQ", ent, 32)
        name = ent[56:128].decode("utf-16le", errors="ignore").rstrip("\x00")
        size_mb = ((last_lba - first_lba + 1) * 512) / (1024 * 1024)
        print(f"  [{i:2d}] {name:18s} LBA {first_lba:10d} .. {last_lba:10d} ({size_mb:7.2f} MiB)", flush=True)


def main():
    payload_path = ROOT / "prebuilt" / "mt8516_emmc_reader.bin"
    out_dir = ROOT.parent.parent / "backup"
    out_dir.mkdir(parents=True, exist_ok=True)

    print("=== MT8516 Strictly Read-Only eMMC Preloader & GPT Dumper ===", flush=True)
    print("Waiting for BROM (Vol+ + Vol- + USB)...", flush=True)

    cfg = MtkConfig(loglevel=30)
    mtk = Mtk(config=cfg, loglevel=30)
    if not mtk.preloader.init(display=True):
        print("ERR: BROM handshake failed.", flush=True)
        return 1

    ep_in = mtk.port.cdc.EP_IN
    ep_out = mtk.port.cdc.EP_OUT
    print(f"BROM OK: hwcode=0x{mtk.config.hwcode:x} hwver=0x{mtk.config.hwver:x}", flush=True)

    payload = payload_path.read_bytes()
    print(f"Uploading mt8516_emmc_reader.bin ({len(payload)} bytes) to 0x201000...", flush=True)
    if not dnr.send_da_raw(mtk.preloader, 0x201000, payload):
        print("ERR: send_da_raw failed.", flush=True)
        return 1
    if not dnr.jump_da_ex64(mtk.preloader, 0x201000):
        print("ERR: jump_da_ex64 failed.", flush=True)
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
    print(f"BANNER: {early[:8]!r}", flush=True)
    if early[:8] != b"MT85EMMC":
        return 1

    dnr.send_cmd(ep_out, CMD_PING, 0x12345678, 0, 0)
    pong = dnr.usb_read_exact(ep_in, 16, timeout_ms=5000)
    print(f"PING OK: {pong[:4]!r}", flush=True)

    # Inspect MSDC0_CFG & SDC_CFG
    msdc_cfg = peek(ep_out, ep_in, 0x11120000, 1)[0]
    sdc_cfg = peek(ep_out, ep_in, 0x11120030, 1)[0]
    print(f"Initial MSDC_CFG=0x{msdc_cfg:08x} SDC_CFG=0x{sdc_cfg:08x}", flush=True)

    # Enable CKPDN (bit 1) + PIO (bit 3) + MODE (bit 0) + safe slow clock divider for init
    new_cfg = (msdc_cfg | 0x0B) & ~0x04  # MODE=1, CKPDN=1, RST=0, PIO=1
    rb = poke(ep_out, ep_in, 0x11120000, new_cfg)
    time.sleep(0.02)
    print(f"Enabled CKPDN -> MSDC_CFG=0x{rb:08x}", flush=True)

    # Try CMD13 first (in case card is already in Transfer state)
    ints, r0, r1, sts = emmc_cmd(ep_out, ep_in, 13, 1, 0x00010000)
    print(f"CMD13 (initial): ints=0x{ints:08x} r0=0x{r0:08x} sts=0x{sts:08x}", flush=True)

    byte_addr = 0
    if not (ints & 0x100):
        # Run standard eMMC init: slow clock (div=0x40), CMD0 -> CMD1 -> CMD2 -> CMD3 -> CMD7
        slow_cfg = (new_cfg & ~(0xFFF << 8)) | (0x40 << 8)
        poke(ep_out, ep_in, 0x11120000, slow_cfg)
        # Ensure 1-bit bus width in SDC_CFG (bits 16..17 = 0)
        poke(ep_out, ep_in, 0x11120030, (sdc_cfg & ~(3 << 16)) | (0x08 << 24))
        time.sleep(0.02)

        print("Running standard eMMC init (CMD0 -> CMD1 -> CMD2 -> CMD3 -> CMD7)...", flush=True)
        emmc_cmd(ep_out, ep_in, 0, 0, 0)
        time.sleep(0.02)
        ocr = 0
        for i in range(100):
            ints, r0, r1, sts = emmc_cmd(ep_out, ep_in, 1, 3, 0x40FF8080)
            if i < 3 or (r0 & 0x80000000):
                print(f"  CMD1[{i}]: ints=0x{ints:08x} ocr=0x{r0:08x}", flush=True)
            if (ints & 0x100) and (r0 & 0x80000000):
                ocr = r0
                break
            time.sleep(0.01)
        if not ocr:
            print("ERR: eMMC CMD1 did not become ready.", flush=True)
            mtk.port.close()
            return 1
        byte_addr = 0 if (ocr & 0x40000000) else 1
        print(f"eMMC READY! OCR=0x{ocr:08x} (sector_addressed={byte_addr == 0})", flush=True)

        ints, r0, r1, _ = emmc_cmd(ep_out, ep_in, 2, 2, 0)
        print(f"  CMD2 (CID): ints=0x{ints:08x} r0=0x{r0:08x} r1=0x{r1:08x}", flush=True)
        ints, r0, _, _ = emmc_cmd(ep_out, ep_in, 3, 1, 0x00010000)
        print(f"  CMD3 (RCA=1): ints=0x{ints:08x} r0=0x{r0:08x}", flush=True)
        ints, r0, _, _ = emmc_cmd(ep_out, ep_in, 7, 7, 0x00010000)
        print(f"  CMD7 (SELECT): ints=0x{ints:08x} r0=0x{r0:08x}", flush=True)

        # Speed up clock slightly (div=4)
        fast_cfg = (new_cfg & ~(0xFFF << 8)) | (4 << 8)
        poke(ep_out, ep_in, 0x11120000, fast_cfg)
        time.sleep(0.01)

    # 1. Select BOOT1 partition via CMD6: EXT_CSD[179] = 0x49 (BOOT_ACK=1, BOOT_PART=1, ACCESS=1)
    # Use WRITE_BYTE (0x03), index 179 (0xB3), value 0x49 -> 0x03B34900
    ints, r0, _, _ = emmc_cmd(ep_out, ep_in, 6, 7, 0x03B34900)
    print(f"CMD6 (select BOOT1): ints=0x{ints:08x} r0=0x{r0:08x}", flush=True)
    time.sleep(0.02)

    print("Reading 256 KB from eMMC BOOT1 (512 sectors)...", flush=True)
    boot1 = bytearray()
    for s in range(0, 512, 32):
        boot1.extend(emmc_read_sectors(ep_out, ep_in, s, 32, byte_addr=byte_addr))
        if (s % 128) == 0:
            print(f"  BOOT1 {s + 32}/512 sectors...", flush=True)

    out_boot1 = out_dir / "lucia_mini_boot1_256k.bin"
    out_boot1.write_bytes(boot1)
    print(f"Saved {len(boot1)} bytes to {out_boot1}", flush=True)
    print("BOOT1[0:32]:", boot1[:32], flush=True)

    pl_data = bytes(boot1[0x800:])
    out_pl = out_dir / "lucia_mini_preloader.bin"
    out_pl.write_bytes(pl_data)
    idx = pl_data.find(b"MTK_BLOADER_INFO")
    print(f"Saved preloader to {out_pl} — MTK_BLOADER_INFO @ {hex(idx) if idx != -1 else -1}", flush=True)
    if idx != -1:
        print("MTK_BLOADER_INFO:", pl_data[idx:idx + 128], flush=True)

    # 2. Switch back to USER area via CMD6: EXT_CSD[179] = 0x48 (ACCESS=0)
    ints, r0, _, _ = emmc_cmd(ep_out, ep_in, 6, 7, 0x03B34800)
    print(f"CMD6 (select USER): ints=0x{ints:08x} r0=0x{r0:08x}", flush=True)
    time.sleep(0.02)

    print("Reading first 34 sectors (GPT) from eMMC USER...", flush=True)
    gpt = emmc_read_sectors(ep_out, ep_in, 0, 34, byte_addr=byte_addr)
    out_gpt = out_dir / "lucia_mini_gpt.bin"
    out_gpt.write_bytes(gpt)
    print(f"Saved GPT to {out_gpt}", flush=True)
    parse_gpt(gpt)

    mtk.port.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
