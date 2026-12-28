#!/usr/bin/env python3
"""Dump MT8516 internal SRAM (0x00200000..0x00238000) to extract factory EMI/Preloader."""

from __future__ import annotations

import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "mtkclient"))
sys.path.insert(0, str(ROOT))

import dump_nand_readonly as dnr
from mtkclient.config.mtk_config import MtkConfig
from mtkclient.Library.mtk_class import Mtk


def main():
    payload_path = ROOT / "prebuilt" / "mt8516_nand_reader.bin"
    print("=== MT8516 Factory EMI / Preloader SRAM Dumper ===", flush=True)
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
    if early[:8] != b"MT8516OK":
        return 1

    dnr.send_cmd(ep_out, dnr.CMD_PING, 0x12345678, 0, 0)
    pong = dnr.usb_read_exact(ep_in, 16, timeout_ms=5000)
    print(f"PING OK: {pong[:4]!r}", flush=True)

    # Dump 0x00200000..0x00238000 (224 KB)
    base = 0x00200000
    size = 0x38000
    buf = bytearray()
    for off in range(0, size, 64):
        vals = dnr.peek_regs(ep_out, ep_in, base + off, 16)
        buf.extend(struct.pack("<16I", *vals))
        if (off & 0x7FFF) == 0:
            print(f"  dumped 0x{base + off:08x} ({off // 1024} KB / {size // 1024} KB)...", flush=True)

    out_dir = ROOT.parent.parent / "backup"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_raw = out_dir / "sram_200000_224k.bin"
    out_raw.write_bytes(buf)
    print(f"Saved {len(buf)} bytes to {out_raw}", flush=True)

    # Search for MTK_BLOADER_INFO / MTK_BIN
    data = bytes(buf)
    idx = data.find(b"MTK_BLOADER_INFO")
    if idx != -1:
        print(f"FOUND MTK_BLOADER_INFO at SRAM 0x{base + idx:08x} (offset 0x{idx:x})!", flush=True)
        # Extract up to 8KB from MTK_BLOADER_INFO for mtkclient --preloader
        emi_slice = data[idx:idx + 0x2000]
        out_emi = out_dir / "lucia_mini_emi.bin"
        out_emi.write_bytes(emi_slice)
        print(f"Saved factory EMI header to {out_emi}", flush=True)
        print("Header preview:", data[idx:idx + 128], flush=True)
    else:
        print("MTK_BLOADER_INFO not found in 0x200000..0x238000.", flush=True)
        for tag in [b"MTK_BIN", b"preloader", b"MMM", b"EMMC_BOOT"]:
            p = data.find(tag)
            if p != -1:
                print(f"  Found {tag!r} at offset 0x{p:x}", flush=True)

    mtk.port.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
