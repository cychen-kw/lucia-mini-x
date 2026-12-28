#!/usr/bin/env python3
"""Strictly read-only MT8516 eMMC partition dumper (misc, nvram, boot_a)."""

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

PARTITIONS = [
    ("misc",   59392, 60415),   # 0.50 MiB
    ("nvram",   1024,  9215),   # 4.00 MiB
    ("boot_a",  9216, 33791),   # 12.00 MiB
]


def main():
    payload_path = ROOT / "prebuilt" / "mt8516_emmc_reader.bin"
    out_dir = ROOT.parent.parent / "backup" / "partitions"
    out_dir.mkdir(parents=True, exist_ok=True)

    print("=== MT8516 Read-Only Partition Dumper (misc, nvram, boot_a) ===", flush=True)
    print("Waiting for BROM (Vol+ + Vol- + USB)...", flush=True)

    cfg = MtkConfig(loglevel=30)
    mtk = Mtk(config=cfg, loglevel=30)
    if not mtk.preloader.init(display=True):
        print("ERR: BROM handshake failed.", flush=True)
        return 1

    ep_in = mtk.port.cdc.EP_IN
    ep_out = mtk.port.cdc.EP_OUT
    print(f"BROM OK: hwcode=0x{mtk.config.hwcode:x}", flush=True)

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
        print(f"ERR: unexpected banner {early[:8]!r}", flush=True)
        return 1

    # Print PMIC status immediately before eMMC init
    pwrap_done = repd.peek(ep_out, ep_in, 0x1000F09C, 1)[0]
    dnr.send_cmd(ep_out, repd.CMD_PING, 0x12345678, 0, 0)
    _, _, pmic_before, pmic_after = struct.unpack("<4I", dnr.usb_read_exact(ep_in, 16, timeout_ms=5000))
    print(f"PWRAP_INIT_DONE2=0x{pwrap_done:08x} MT6392_TOP_RST_MISC: before=0x{pmic_before:04x} -> after=0x{pmic_after:04x}", flush=True)

    # Init eMMC
    msdc_cfg = repd.peek(ep_out, ep_in, 0x11120000, 1)[0]
    sdc_cfg = repd.peek(ep_out, ep_in, 0x11120030, 1)[0]
    new_cfg = (msdc_cfg | 0x0B) & ~0x04
    slow_cfg = (new_cfg & ~(0xFFF << 8)) | (0x40 << 8)
    repd.poke(ep_out, ep_in, 0x11120000, slow_cfg)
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
    if not ocr:
        print("ERR: eMMC CMD1 failed.", flush=True)
        return 1
    byte_addr = 0 if (ocr & 0x40000000) else 1

    repd.emmc_cmd(ep_out, ep_in, 2, 2, 0)
    repd.emmc_cmd(ep_out, ep_in, 3, 1, 0x00010000)
    repd.emmc_cmd(ep_out, ep_in, 7, 7, 0x00010000)

    # Fast & stable MSDC clock (div=2 -> ~233 KB/s)
    fast_cfg = (new_cfg & ~(0xFFF << 8)) | (2 << 8)
    repd.poke(ep_out, ep_in, 0x11120000, fast_cfg)
    time.sleep(0.01)

    # Check PWRAP_INIT_DONE2 + MT6392 TOP_RST_MISC before/after via CMD_PING
    pwrap_done = repd.peek(ep_out, ep_in, 0x1000F09C, 1)[0]
    dnr.send_cmd(ep_out, repd.CMD_PING, 0x12345678, 0, 0)
    _, _, pmic_before, pmic_after = struct.unpack("<4I", dnr.usb_read_exact(ep_in, 16, timeout_ms=5000))
    print(f"PWRAP_INIT_DONE2=0x{pwrap_done:08x} MT6392_TOP_RST_MISC: before=0x{pmic_before:04x} -> after=0x{pmic_after:04x}", flush=True)

    # Ensure USER area is selected
    repd.emmc_cmd(ep_out, ep_in, 6, 7, 0x03B34800)
    time.sleep(0.01)

    for name, first_lba, last_lba in PARTITIONS:
        total_sec = last_lba - first_lba + 1
        out_path = out_dir / f"{name}.img"
        existing_bytes = out_path.stat().st_size if out_path.exists() else 0
        done = existing_bytes // 512
        if done >= total_sec:
            print(f"SKIP {name}: already complete ({existing_bytes} bytes)", flush=True)
            continue
        mode = "r+b" if done > 0 else "wb"
        print(f"Dumping {name} from sector {done}/{total_sec} ({total_sec * 512 / 1048576:.2f} MiB) -> {out_path}...", flush=True)
        t0 = time.time()
        start_done = done
        with open(out_path, mode) as f:
            if done > 0:
                f.seek(done * 512)
                f.truncate(done * 512)
            while done < total_sec:
                chunk = min(32, total_sec - done)
                data = repd.emmc_read_sectors(ep_out, ep_in, first_lba + done, chunk, byte_addr=byte_addr)
                f.write(data)
                f.flush()
                done += chunk
                if done == total_sec or (done % 1024) == 0:
                    dt = max(time.time() - t0, 0.01)
                    kbps = ((done - start_done) * 512 / 1024) / dt
                    print(f"  {name}: {done}/{total_sec} sectors ({done * 512 / 1048576:.2f} MiB) @ {kbps:.0f} KB/s", flush=True)
        print(f"DONE {name} in {time.time() - t0:.1f}s!", flush=True)

    print("=== ALL 3 PARTITIONS DUMPED SUCCESSFULLY ===", flush=True)
    mtk.port.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
