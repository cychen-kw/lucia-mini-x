#!/usr/bin/env python3
"""Read first 1 MiB of system_a and userdata to inspect ext4/squashfs superblocks (~8s)."""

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


def inspect_fs(name: str, data: bytes):
    print(f"=== {name} ({len(data)} bytes) ===", flush=True)
    if data[:4] in (b"hsqs", b"sqsh"):
        bytes_used = struct.unpack_from("<Q", data, 40)[0]
        print(f"  SquashFS! bytes_used={bytes_used} ({bytes_used/1048576:.2f} MiB)", flush=True)
        return
    # Check ext2/3/4 superblock at offset 1024 (magic 0xEF53 at 1024+56)
    magic = struct.unpack_from("<H", data, 1024 + 56)[0]
    if magic == 0xEF53:
        inodes_cnt, blocks_cnt, r_blocks_cnt, free_blocks_cnt, free_inodes_cnt = struct.unpack_from("<5I", data, 1024)
        log_block_size = struct.unpack_from("<I", data, 1024 + 24)[0]
        blk_size = 1024 << log_block_size
        blocks_per_group = struct.unpack_from("<I", data, 1024 + 32)[0]
        vol_name = data[1024 + 120:1024 + 136].split(b"\x00", 1)[0].decode("ascii", "ignore")
        last_mnt = data[1024 + 136:1024 + 200].split(b"\x00", 1)[0].decode("ascii", "ignore")
        used_mb = ((blocks_cnt - free_blocks_cnt) * blk_size) / 1048576
        total_mb = (blocks_cnt * blk_size) / 1048576
        print(f"  EXT4! block_size={blk_size} total={total_mb:.2f} MiB used={used_mb:.2f} MiB free={total_mb-used_mb:.2f} MiB", flush=True)
        print(f"  blocks={blocks_cnt} blocks_per_group={blocks_per_group} inodes={inodes_cnt} free_inodes={free_inodes_cnt}", flush=True)
        print(f"  volume_name={vol_name!r} last_mounted={last_mnt!r}", flush=True)
    else:
        print(f"  Unknown FS: first 32B={data[:32].hex()} sb_magic=0x{magic:04x}", flush=True)


def main():
    payload_path = ROOT / "prebuilt" / "mt8516_emmc_reader.bin"
    out_dir = ROOT.parent.parent / "backup" / "partitions"
    out_dir.mkdir(parents=True, exist_ok=True)

    print("=== MT8516 Filesystem Superblock Prober (~8s) ===", flush=True)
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

    for name, lba, sectors in [
        ("system_a_head", 68608, 2048),     # 1 MiB
        ("userdata_head", 2698240, 2048),   # 1 MiB
    ]:
        buf = bytearray()
        for off in range(0, sectors, 64):
            buf.extend(repd.emmc_read_sectors(ep_out, ep_in, lba + off, min(64, sectors - off), byte_addr=byte_addr))
        p = out_dir / f"{name}.bin"
        p.write_bytes(buf)
        inspect_fs(name, bytes(buf))

    mtk.port.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
