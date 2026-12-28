#!/usr/bin/env python3
"""Read-only MT8516 hardware & storage prober via BROM SRAM payload."""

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


def main():
    payload_path = ROOT / "prebuilt" / "mt8516_nand_reader.bin"
    print("=== MT8516 Read-Only Hardware Prober ===", flush=True)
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

    probes = [
        ("TOPCKGEN 0x10000000", 0x10000000, 16),
        ("TOPCKGEN 0x10000040", 0x10000040, 16),
        ("TOPRGU   0x10007000", 0x10007000, 8),
        ("DEVINFO  0x10206000", 0x10206000, 16),
        ("DEVINFO  0x10206040", 0x10206040, 16),
        ("DEVINFO  0x10206100", 0x10206100, 16),
        ("GPIO_TRP 0x100056e0", 0x100056E0, 12),
        ("NFI      0x11001000", 0x11001000, 8),
        ("SNFI     0x11001500", 0x11001500, 12),
        ("MSDC0    0x11120000", 0x11120000, 12),
        ("SFLASH   0x11014000", 0x11014000, 8),
    ]
    for name, addr, cnt in probes:
        try:
            vals = dnr.peek_regs(ep_out, ep_in, addr, cnt)
            hexv = " ".join(f"{v:08x}" for v in vals)
            print(f"{name}: {hexv}", flush=True)
        except Exception as e:
            print(f"{name}: ERR {e}", flush=True)

    # Also dump first 4KB of BROM SRAM (0x00100000) to see boot trap / strings
    sram = bytearray()
    for off in range(0, 0x4000, 64):
        vals = dnr.peek_regs(ep_out, ep_in, 0x00100000 + off, 16)
        sram.extend(struct.pack("<16I", *vals))
    out_sram = ROOT.parent.parent / "backup" / "brom_sram_16k.bin"
    out_sram.parent.mkdir(parents=True, exist_ok=True)
    out_sram.write_bytes(sram)
    print(f"Saved 16KB BROM SRAM to {out_sram}", flush=True)

    # Scan for readable ASCII strings in BROM SRAM
    import re
    strings = re.findall(rb"[ -~]{4,}", bytes(sram))
    print("BROM SRAM strings:", [s.decode("ascii", "ignore") for s in strings[:30]], flush=True)

    mtk.port.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
