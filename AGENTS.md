# Lucia mini X: guide for AI agents

This repo turns a discontinued Lucia Mini smart speaker (MediaTek MT8516) into an AirPlay speaker with a
voice assistant (Gemini or OpenAI), without opening it. You are probably helping an owner do that to their own speaker.
Answer in the owner's language. `README.md` (Traditional Chinese) is the user manual.

Everything here was developed on **one** speaker. Treat every number as something to check, not to assume.

## Rules

1. **Never mount `system_a` (`/`, `/dev/mmcblk0p8`) read-write** unless you are doing step 7 below. A single
   read-write mount, even with no change, makes the next boot stop at a solid cyan LED with no USB, Wi-Fi or SSH.
2. **After any write to `system_a`, do not reboot or unplug until `rootfs_guard.sh check` says `safe to reboot`.**
3. **Ask the owner before each flash, each write to `system_a` or a boot partition, and that first reboot.** Name the
   partition and the file. Never write `boot_a/b`, `tee_a/b`, `nvram`, `misc`, `sec_ro` or the preloader.
4. **Have a rescue image on the computer before you edit `system_a`** (step 7).
5. **`OKAY` from this bootloader does not prove data was written.** It ignores sparse FILL chunks. Use
   `tools/fastboot_slim_flash.py`, and verify by reading back.
6. Never print, commit or upload `ai.json`, `ai.env`, Wi-Fi passwords, serial numbers, MAC addresses, or anything in `backup/`.
   Let the owner type secrets. `.gitignore` is a whitelist; add new public files to it on purpose.
7. Put changes in `/data`. It is not signature-checked.
8. If a header, size or hash differs from this file, stop: it may be other firmware.

You cannot press buttons, see the LED or hear the speaker. Ask the owner, one action at a time.

## Ways in

Unplug first, hold the keys, then plug in USB.

| Keys held | Mode | USB ID | Use |
|---|---|---|---|
| none | normal boot | `0e8d:2005` | `ADB_LIBUSB=1 adb shell` (root, after step 3) |
| Vol+ | fastboot | `0e8d:201c` | `tools/fastboot_slim_flash.py`; works even when Linux cannot boot |
| Vol+ and Vol- | BROM | `0e8d:0003` | read-only tools in `tools/mt8516-nand-reader/` |

The LED is solid cyan in fastboot mode **and** when boot failed. Tell them apart by USB ID.
Google's own `fastboot` hangs on this bootloader.

After the install, `ssh root@lucia-mini.local` lands in an **Alpine chroot**, not in the stock system:

- stock root as seen from Alpine: `/proc/1/root`; run stock tools with `chroot /proc/1/root CMD`
- `/data` is the same in both. Alpine lives in `/data/lucia/alpine`
- Wi-Fi tools (`wpa_supplicant`, `hostapd`, `dnsmasq`, `iw`, `iptables`) are in the stock system; Python, sshd,
  AirPlay are in Alpine

## Hardware facts

- Stock: Yocto, Linux 4.4.22, systemd, 512 MB RAM. eMMC sectors: `system_a` starts at 68608 (642 MiB),
  `userdata` at 2698240 (617072 blocks of 4 KiB, `/dev/mmcblk0p10`).
- Speaker: `hw:0,6` (DL1, music) and `hw:0,9` (DL2, voice; needs the switches `O03 I07` and `O04 I08`, set in `boot.sh`), S32. They mix
  in hardware, but only at one rate (44.1 kHz). Use the names `music` and `voice` from `asound.conf`. Do not switch off `O03 I05` or `O04 I06`
  while music plays: the amp stays silent afterwards. To mute, set the control `Music` to 0. `hw:0,0` plays without error but is silent. Mics: `hw:0,1`, 6 channels, S32, 16 kHz.
- Amp volume `TAS5782M DAC Master` accepts only 0, 10, ... 100. Any other value mutes. The owner's volume has steps of 5: `trim()` in `assistant.py` lowers the
  software controls `Music` and `Voice` (`asound.conf`) by half an amp step. These two exist only after their channel was opened once.
- Keys: voice 30, mute 50, Vol+ 115 on `/dev/input/event2`; Vol- 114 on `event3`.
- Wi-Fi is 2.4 GHz here. `echo AP > /dev/wmtWifi` creates `ap0` next to `wlan0`; hostapd on `wlan0` fails.
- A software reboot used to take 90 s to shut down, because the stock `appmainprog` ignores the stop signal. `boot.sh` sets its limit to 10 s for
  the next shutdown. Then about 15 s to boot. Without that setting, wait 2 minutes before calling it dead.
- Boot check: the kernel hashes MiB 0, 2, ... 18 of `system_a` plus 50 bytes of the `EXTC` header behind the file
  system, and compares with an RSA signature. Known good SHA-256 on our unit:
  `99bcff267062fe89811981b10a5e6dafa64b80917838bc686708337f2696d911`.

## Install

Stop at each **Check** if the result differs.

### 1. Computer

Python 3.9 or later. On Debian also `adb` and `e2fsprogs`; on macOS the Homebrew equivalents.

```sh
git clone https://github.com/bkerler/mtkclient tools/mtkclient
git -C tools/mtkclient checkout f591dcffa90684ea6e6973c373dd06a8a0a5c640
python3 -m venv tools/venv
tools/venv/bin/pip install pyusb pyserial pycryptodome pycryptodomex colorama capstone unicorn
# mtkclient imports mfusepy, which needs libfuse. Not used here, so stub it:
printf 'class Operations: pass\nclass LoggingMixIn: pass\nFUSE = None\n' > tools/mtkclient/mfusepy.py
```

On Python 3.9 also add `from __future__ import annotations` as the first line of
`tools/mtkclient/mtkclient/Library/Exploit/heapbait.py`.

**Check:** `python3 tools/make_simg.py --selftest`, and `--selftest` on each of `assistant.py`, `ai.py`, `media.py`, `online.py`, `bluetooth.py`,
`wifi_setup.py`, `admin.py` in `build/lucia_scripts/`, all print `selftest ok`.

### 2. Back up (BROM, read-only)

Start a script, then have the owner plug in with Vol+ and Vol- held. One replug per script. They take no arguments.

| Script | Saves |
|---|---|
| `run_emmc_preloader_dump.py` | preloader and partition table to `backup/` |
| `dump_partitions.py` | `misc`, `nvram`, `boot_a` to `backup/partitions/` |
| `probe_fs.py` | first MiB of `system_a` and `userdata` |
| `explore_ext4.py`, `read_boot_scripts.py` | listings and boot scripts to `backup/inspect/` |

**Gap: no script here copies all files of `/data`, and step 3 replaces `/data`.** Write one first, using `LiveExt4`
from `explore_ext4.py` (copy its set-up code; `data_fs` is `LiveExt4(ep_out, ep_in, 2698240, byte_addr)`). Walk with
`listdir_ino` from inode 2, read with `read_inode_data`, passing a large `max_bytes` because the default truncates.
It handles extents and the first 12 direct blocks only, so fail loudly if a file comes out shorter than its inode size.
Skipping caches and logs is fine; `nvram`, `config`, `factory`, `misc`, `wifi`, `etc` and the top-level files are not optional.

**Check:** the partition table matches the offsets above, and file sizes match the inodes. Copy `backup/` elsewhere.

### 3. Get root over USB

adbd is already enabled, but `/usr/bin/retail_chk.sh` kills it while `/data/retail.flag` exists. Rebuild `/data`
from the owner's own files without that flag. Never use another speaker's image: it holds calibration and serials.

```sh
# DIR = copy of the owner's /data files, with retail.flag removed
mke2fs -t ext4 -b 4096 -I 256 -O '^64bit,^metadata_csum,^uninit_bg' -d DIR data.raw 617072
python3 tools/make_simg.py data data.raw data.simg
```

If a newer mke2fs adds `orphan_file` or `metadata_csum_seed`, disable them too (`^orphan_file,^metadata_csum_seed`).

**Check:** `e2fsck -fn data.raw` is clean. Then ask, and after a yes have the owner enter fastboot (Vol+):

```sh
tools/venv/bin/python tools/fastboot_slim_flash.py userdata data.simg
```

**Check:** it ends with `FLASH OK, rebooting`; after a normal boot `ADB_LIBUSB=1 adb shell id` says `uid=0`, and
the owner's files are in `/data`. Now also back up what BROM could not, e.g. all of `/dev/mmcblk0p8` with `dd` and `adb pull`.

### 4. Alpine

1. Download the Alpine **3.20 `armv7` minirootfs**, verify its SHA-256, `adb push`, extract to `/data/lucia/alpine`.
2. Have the owner create `/data/lucia/wpa_supplicant.conf` (mode 600) for their 2.4 GHz network, with
   `ctrl_interface=/tmp/wpa_supplicant`. Connect as `boot.sh` does (`wpa_supplicant`, then `udhcpc`).
3. Bind-mount `/proc /sys /dev /dev/pts /data` into it and write `etc/resolv.conf` as `boot.sh` does, then in the chroot:
   `apk add shairport-sync avahi dbus openssh alsa-utils python3 curl ffmpeg py3-pip`, `pip install --break-system-packages yt-dlp` and `ssh-keygen -A`.
4. `shairport-sync.conf` and `asound.conf` go to Alpine's `/etc/`. In `/etc/avahi/avahi-daemon.conf` under `[server]` set
   `host-name=lucia-mini`, `use-ipv6=no`, `allow-interfaces=wlan0`.
5. The owner's public key goes to `/root/.ssh/authorized_keys`; set `PermitRootLogin prohibit-password` and
   `PasswordAuthentication no`.

### 5. Programs

Copy `boot.sh`, `assistant.py`, `ai.py`, `media.py`, `online.py`, `bluetooth.py`, `wifi_setup.py`, `admin.py`, `app.png`, `boot.wav`, `voice/` to `/data/lucia/`; scripts mode 755.
The owner sets their place on the settings page (default is Taipei).

### 6. Try it before touching `system_a`

Run `/data/lucia/boot.sh` from adb. **Check:** chime plays; SSH works; AirPlay lists "Lucia mini X" and plays; the
settings page opens at `http://lucia-mini.local`. The first password is `00000000`; ask the owner to change it at once, since anyone on their network can log in until then.
The owner picks an AI service there and enters its key; then the voice key works. **This is a safe place to stop**: running
`boot.sh` by hand after each power-up avoids step 7 entirely. Tell the owner about that choice.

### 7. Start at boot (risky: edits `system_a`)

In the stock system through adb, not in Alpine:

```sh
adb push tools/rootfs_guard.sh /data/rootfs_guard.sh
adb shell sh /data/rootfs_guard.sh save        # saved <hash>
adb shell sh /data/rootfs_guard.sh check       # unchanged: safe to reboot
adb pull /data/rootfs_guard backup/rootfs_guard
python3 tools/make_simg.py guard backup/rootfs_guard backup/system_a_rescue.simg
```

If the header is refused, stop. Get the owner's yes, then in one adb shell:

```sh
blockdev --setrw /dev/mmcblk0p8 && mount -o remount,rw /
cp /data/lucia/lucia-custom.service /etc/systemd/system/      # push it there first
chmod 644 /etc/systemd/system/lucia-custom.service
ln -s /etc/systemd/system/lucia-custom.service /etc/systemd/system/multi-user.target.wants/
sync; mount -o remount,ro / && sh /data/rootfs_guard.sh restore
```

On our unit these stock services were also disabled by removing their `*.wants` links (copy the links first):
`bootsample Aispeech qtdemo weston upgrade_app tcpdump dnsmasq stp_dump`. They hold the speaker, keys or memory.

**Check:** `restore` ends with `unchanged: safe to reboot`, and the unit file and link are still there. If the remount
to `ro` says busy, find the writer; do not reboot. Do this edit once: the restored block bitmaps no longer know about
the new files, so a later read-write mount could overwrite them.

**Not proven:** `restore` was tested on an image file only. Our unit was repaired by flashing the original blocks from
fastboot. If the speaker stays cyan after the reboot: fastboot (Vol+), then, after a yes,
`tools/venv/bin/python tools/fastboot_slim_flash.py system_a backup/system_a_rescue.simg`.

## Changing the code

| File on the speaker | What |
|---|---|
| `boot.sh` | network, permissions, mounts, starts everything; log `/tmp/lucia-boot.log` |
| `ai.py` | the steps hear, think, say on Gemini, OpenAI or any OpenAI-compatible server; settings in `ai.json` |
| `assistant.py` | keys, recording, playback, factory reset; starts the next two; log `/tmp/assistant.log` |
| `media.py` | song, remote control and shared volume for AirPlay (metadata pipe of shairport-sync, DACP) and Bluetooth; decides who gets the speaker; a thread of `assistant.py` |
| `online.py` | YouTube Music and podcasts: search, queue, playback (`yt-dlp`, `ffmpeg`, `aplay -D music`); used by `media.py` and the page `/listen` of `admin.py` |
| `bluetooth.py` | drives the stock `btservice` through its client `btmw-rpc-test` on a pty; writes a drop-in to `/run` so that it plays to `hw:0,6` |
| `wifi_setup.py` | open hotspot `Lucia-Setup-XXXXXX` (hash of the Wi-Fi MAC), page at `http://10.77.0.1`, spoken prompts |
| `admin.py` | settings page on port 80, a thread of `assistant.py`; colours and base CSS (light, dark) come from `wifi_setup.py` |
| `ai.json` (or an old `ai.env` with only `GEMINI_API_KEY=`), `wpa_supplicant.conf`, `volume`, `mic_muted`, `name` (for AirPlay and Bluetooth), `bluetooth` (phones allowed to connect), `bluetooth_off` (exists while the owner has Bluetooth switched off), `admin_password` | owner's data, mode 600 where secret; erased by the factory reset (`USER_FILES`) |

- Python standard library only. Run `--selftest` before and after copying; `sh -n` for shell scripts.
- Apply: `pkill -f '^python3 /data/lucia/assistant.p[y]'`; a loop in `boot.sh` starts it again within 3 s.
  Without the `^` and brackets, pkill also kills your own remote shell.
- Prompts: edit `VOICE` in `wifi_setup.py`, then run `python3 /data/lucia/wifi_setup.py --make-voice` on the speaker
  (needs a Gemini key). All sentences are recorded in one request, because separate ones sound like different people.
- Audio must leave the speaker only after the voice key is pressed, and never while muted. One exception, off by default and switched on by the owner (`again` in `ai.json`): after an answer it
  listens again, with the blue light on, at most `TURNS` times and never after an order to play. The AI ends it with `[[end]]` when nobody talks to it.
- The settings page offers only Gemini and OpenAI, by the owner's choice. For a local AI or another OpenAI-compatible server, edit
  `ai.json`: `"mode": "custom"`, and in each of `hear`, `think`, `say` either `"by": "gemini"`/`"openai"` or `"by": "custom"` with
  `url` (ending in `/v1`, a LAN IP, not localhost), `model`, `key`. `say` must return 16-bit WAV. Saving AI settings on the page ends this mode.
- Voice orders are plain text: `ai.PLAY` asks the model to answer `[[song ...]]`, `[[podcast show|episode]]`, `[[pause]]` and so on; `media.voice()`
  carries them out and returns the sentence to say. Playback starts in `media.resume()`, after that sentence.
- `online.py --try WORDS` searches without playing. YouTube refuses about a third of its direct addresses (403, seen 2026-12), so HLS comes first in `FORMAT`.
  yt-dlp warns that it has no JavaScript runtime; it worked without. quickjs did not finish within 40 s in an emulated armv7.
- `fake_server()` in `ai.py` is a stand-in for such a server; extend it when you change requests.
- OpenAI shuts down every `/v1/audio/speech` model on 2027-01-06, so the OpenAI preset speaks through `gpt-audio-1.5`
  on `/v1/chat/completions`. Check model names against OpenAI's docs before blaming the code.
- A saved key must only ever go to the server it was entered for (`NoRedirect`).
- `btservice` crashes if its client gets commands before it prints `running.`, or when the client is replaced: restart both, as `session()` does.
- The stock `libbluetooth.default.so` does not tell phones that their volume can be sent. `bluetooth.py` writes a patched copy to `/run/lucia-bt`
  (`PATCH`, nine words; `LD_LIBRARY_PATH` in the drop-in). If the library differs, it is used unpatched and phone and speaker volume stay separate.
- To see what `btservice` does: a second drop-in that sends its output to a file in `/run`, and `BtSnoopLogOutput=true` in
  `/data/misc/bluedroid/bt_stack.conf`. Undo both afterwards; the logs contain phone addresses.
- The stock Bluetooth is discoverable as `8516_yocto_turnkey` until `bluetooth.py` has run once.
- The hotspot has no password. `firewall()` limits it to the setup page; keep that if you add services.

## Symptoms

| Symptom | Cause |
|---|---|
| Solid cyan, USB ID absent or not `201c`/`0003` | `system_a` check failed: flash the rescue image |
| Plays but silent | wrong device (see hardware facts), or volume not a multiple of 10 |
| shairport-sync segfaults on play | needs `use_precision_timing = "no"` |
| SSH refused after boot | stock `droproot_setup.sh` makes `/data` 775 at every boot; `boot.sh` must undo it after `ipcd` starts |
| `lucia-mini.local` and AirPlay are not found, the IP address works | the Wi-Fi driver drops all multicast after each join; the `allmulti` loop in `boot.sh` must run |
| avahi or dbus will not start | stale `/run/dbus/dbus.pid` |
| A new AirPlay entry after each boot | random `ifb0` MAC; `boot.sh` deletes `ifb0`/`ifb1` |
| Burst of noise after speech | C2PA data at the end of Gemini audio; `audio_only()` cuts it |
| Style text is read aloud | it belongs in `speechMetadata.style`, not in the text |
| Short orange flash every 2 s | no Wi-Fi for 10 s or more; steady orange is "thinking" |
| Answers with gaps, `underrun` in `/tmp/assistant.log` | Wi-Fi was slow: ping the router from the speaker. `steady()` holds the speech back in that case |
| Songs and podcasts take long to start | the Wi-Fi driver receives only 80 KB/s after each join until it has scanned once (`iw dev wlan0 scan`), then 2.5 MB/s (seen twice before and once in a direct test, 2026-12-31); the loop in `boot.sh` does it |
| Three red blinks when talking | the AI failed or is not set up: read `/tmp/assistant.log`, or press test on the settings page |
| Songs do not start, podcasts do | YouTube changed: read `/tmp/assistant.log`, `pip install --break-system-packages -U yt-dlp` (`online.py` does this once a day after a failure) |
| Flash says OKAY, data unchanged | FILL chunks: use the tools here |

## Not verified

The OpenAI preset and custom servers against real services (only a fake server, and "think" on Gemini's
OpenAI-compatible endpoint); any second unit or other firmware; `rootfs_guard.sh restore` on a live speaker; the hotspot firewall and the
password-free hotspot with a real phone; this install from start to finish in this order.
`online.py` was tried on the speaker with real songs and podcasts (2026-12-31), and Gemini kept to the `[[...]]` orders for ten typed requests; a spoken podcast request worked too. Open: changing songs with the keys while something plays, listening again after an answer (`again`) with a real voice,
handing over to and from AirPlay and Bluetooth, OpenAI's use of the orders, and joining another Wi-Fi from the settings page (going back after a failure was tried).
Volume in steps of 5 (2026-12-31): keys and mixer values were checked on the speaker. Not tried: phones (`ECHO_S` in `media.py`), and a reboot with a saved value that ends in 5.
Bluetooth was tried with one Android phone only (sound and volume in both directions). Not tried: iPhone, pairing with the 5 s press,
pause and resume around the voice key, the change between AirPlay and Bluetooth, previous/next on the settings page, a reboot with this `boot.sh`.
