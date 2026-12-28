#!/usr/bin/env python3
"""Load mtkclient's ARM32 stage2.bin via standard BROM SEND_DA/JUMP_DA (for SBC=False)
and dump Lucia Mini's factory preloader from eMMC boot1 directly from SRAM (no DRAM needed)."""

from __future__ import annotations

import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MTKCLIENT_DIR = ROOT.parent / "mtkclient"
sys.path.insert(0, str(MTKCLIENT_DIR))

from mtkclient.config.mtk_config import MtkConfig
from mtkclient.Library.mtk_class import Mtk
import stage2 as st2mod


def main():
    stage2_path = MTKCLIENT_DIR / "mtkclient" / "payloads" / "stage2.bin"
    out_dir = ROOT.parent.parent / "backup"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_pl = out_dir / "lucia_mini_preloader.bin"

    print("=== MT8516 Direct SRAM Stage2 eMMC Preloader Dumper ===", flush=True)
    print("Waiting for BROM (Vol+ + Vol- + USB)...", flush=True)

    cfg = MtkConfig(loglevel=20)
    mtk = Mtk(config=cfg, loglevel=20)
    if not mtk.preloader.init(display=True):
        print("ERR: BROM handshake failed.", flush=True)
        return 1

    print(f"BROM OK: hwcode=0x{mtk.config.hwcode:x} SBC={mtk.config.target_config['sbc']}", flush=True)

    stage2_data = stage2_path.read_bytes()
    while len(stage2_data) % 0x200:
        stage2_data += b"\x00"

    addr = 0x201000
    print(f"Sending stage2.bin ({len(stage2_data)} bytes) to 0x{addr:x} via standard SEND_DA...", flush=True)
    if not mtk.preloader.send_da(addr, len(stage2_data), 0x100, stage2_data):
        print("ERR: send_da failed.", flush=True)
        return 1

    print(f"Jumping to 0x{addr:x} via standard 32-bit JUMP_DA...", flush=True)
    if not mtk.preloader.jump_da(addr):
        print("ERR: jump_da failed.", flush=True)
        return 1

    time.sleep(0.5)
    # Check if stage2 sent startup magic (0xB1B2B3B4 or 0xA1A2A3A4)
    try:
        magic = mtk.port.usbread(4)
        print(f"Stage2 startup bytes: {magic.hex() if magic else None}", flush=True)
    except Exception as e:
        print(f"Note: no initial banner ({e}), proceeding to probe...", flush=True)

    # Use Stage2 class on the already-open USB connection
    s2 = st2mod.Stage2(mtk.port, loglevel=20)
    if not s2.preinit():
        print("ERR: Stage2 preinit failed.", flush=True)
        return 1

    print("Stage2 preinit OK! Dumping factory preloader from eMMC boot1...", flush=True)
    s2.preloader(start=None, length=None, filename=str(out_pl))
    if out_pl.exists() and out_pl.stat().st_size > 0:
        print(f"SUCCESS! Saved factory preloader ({out_pl.stat().st_size} bytes) to {out_pl}", flush=True)
        d = out_pl.read_bytes()
        idx = d.find(b"MTK_BLOADER_INFO")
        print(f"MTK_BLOADER_INFO offset: {hex(idx) if idx != -1 else -1}", flush=True)
    else:
        print("WARN: preloader file not created or empty.", flush=True)

    # Also dump first 34 sectors (17KB) of eMMC user area (GPT header)
    out_gpt = out_dir / "emmc_gpt_34sec.bin"
    print(f"Dumping eMMC GPT (first 34 sectors) to {out_gpt}...", flush=True)
    s2.userdata(start=0, length=34 * 0x200, filename=str(out_gpt))

    mtk.port.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
