#!/usr/bin/env python3
"""Read startup scripts & systemd wants from system_a and userdata (~3s)."""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "mtkclient"))
sys.path.insert(0, str(ROOT))

import dump_nand_readonly as dnr
import run_emmc_preloader_dump as repd
from explore_ext4 import LiveExt4
from mtkclient.config.mtk_config import MtkConfig
from mtkclient.Library.mtk_class import Mtk


def main():
    payload_path = ROOT / "prebuilt" / "mt8516_emmc_reader.bin"
    out_dir = ROOT.parent.parent / "backup" / "inspect"
    out_dir.mkdir(parents=True, exist_ok=True)

    print("=== Reading Lucia Mini boot scripts (~3s) ===", flush=True)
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

    for d in ["/etc/systemd/system/basic.target.wants", "/etc/systemd/system/multi-user.target.wants", "/etc/init.d"]:
        print(f"DIR {d}: {sorted(sys_fs.listdir(d))}", flush=True)

    sys_files = [
        "/usr/bin/bootcode.sh",
        "/usr/bin/bootsample.sh",
        "/usr/bin/appmainprog.sh",
        "/usr/bin/droproot_setup.sh",
        "/usr/bin/Aispeech.sh",
        "/usr/bin/android-gadget-setup",
        "/etc/init.d/cei_avs_server.sh",
        "/etc/init.d/cei_button_server.sh",
        "/etc/init.d/cei_led_server.sh",
        "/etc/init.d/cht.sh",
        "/etc/init.d/gdaemon.sh",
        "/etc/checkNetwork.sh",
    ]
    for fp in sys_files:
        txt = sys_fs.read_text(fp, max_bytes=16384)
        if txt is not None:
            print(f"\n=== {fp} ===\n{txt.strip()}", flush=True)
            (out_dir / ("script_" + fp.strip("/").replace("/", "_"))).write_text(txt)

    data_files = [
        "/config/auto_set_mac.sh",
        "/config/checkdevicelled.sh",
        "/config/ota.sh",
        "/config/DeviceStatus.json",
        "/config/hostname.txt",
    ]
    for fp in data_files:
        txt = data_fs.read_text(fp, max_bytes=16384)
        if txt is not None:
            print(f"\n=== /data{fp} ===\n{txt.strip()}", flush=True)
            (out_dir / ("data_" + fp.strip("/").replace("/", "_"))).write_text(txt)

    mtk.port.close()
    print("\n=== DONE ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
