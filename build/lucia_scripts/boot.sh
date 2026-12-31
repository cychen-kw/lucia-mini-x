#!/bin/sh
LOG=/tmp/lucia-boot.log
exec >> "$LOG" 2>&1
echo "=== Lucia Custom Boot $(date) ==="

# Turn off stock blinking pairing LED
i2cset -y -f 1 0x30 0x04 0x00 2>/dev/null || true
i2cset -f -y 1 0x67 0x35 0x00 2>/dev/null || true

# Wait for wlan0 interface to appear (from mt7668 / wmtd / launcher_6627)
for i in $(seq 1 30); do
    if [ -d /sys/class/net/wlan0 ]; then
        break
    fi
    sleep 1
done

# Bring down unused ap0 hotspot and connect wlan0
ifconfig ap0 down 2>/dev/null || true
killall hostapd dnsmasq wpa_supplicant udhcpc 2>/dev/null || true
ifconfig wlan0 up
if [ -f /data/lucia/wpa_supplicant.conf ]; then     # otherwise assistant.py opens the setup hotspot
    wpa_supplicant -B -i wlan0 -c /data/lucia/wpa_supplicant.conf -D nl80211

    # Wait for DHCP lease (keep udhcpc running in background for lease renewal)
    udhcpc -i wlan0 -b -p /run/udhcpc.wlan0.pid -t 10
fi

# The stock appmainprog ignores the request to stop, so every reboot waited 90 s for it. In memory only.
D=/run/systemd/system/appmainprog.service.d
mkdir -p $D && printf "[Service]\nTimeoutStopSec=10\n" > $D/lucia.conf && systemctl daemon-reload

# Sync time in background once network is up
(sleep 3 && ntpdate -u pool.ntp.org 2>/dev/null || true) &

# Ensure ALSA speaker path is unmuted and at a comfortable volume
amixer sset "O03 I05" on 2>/dev/null || true
amixer sset "O04 I06" on 2>/dev/null || true
amixer sset "O03 I07" on 2>/dev/null || true     # second channel: the voice, see asound.conf
amixer sset "O04 I08" on 2>/dev/null || true
amixer sset "I2S O03_O04" on 2>/dev/null || true
amixer sset "Master" on 2>/dev/null || true
amixer sset "Master Switch X" on 2>/dev/null || true
# Only multiples of 10 work; any other value mutes the amp. 70 = stock level. For 45 it gets 50; assistant.py lowers the rest.
VOL=$(cat /data/lucia/volume 2>/dev/null)     # last volume, saved by assistant.py
case "$VOL" in 0|5|[1-4][05]) ;; *) VOL=50 ;; esac     # 50 = default, and the most after a start: power may come back at night
amixer sset "TAS5782M DAC Master" "$(( (VOL + 5) / 10 * 10 ))" 2>/dev/null || true

# Mount Alpine chroot
ALP=/data/lucia/alpine
mkdir -p "$ALP/data" "$ALP/run/dbus" "$ALP/var/run/dbus" "$ALP/run/avahi-daemon"
# Stock droproot_setup.sh does chown/chmod -R 775 on /data at every boot, which sshd refuses.
# It starts ipcd when finished; then undo it, before the bind mounts so -R stays inside Alpine.
if ! grep -q " $ALP/" /proc/mounts; then
    for i in $(seq 1 30); do pidof ipcd >/dev/null && break; sleep 1; done
    chown -Rh 0:0 "$ALP"
    chmod -R go-w "$ALP"
    chmod 1777 "$ALP/tmp" "$ALP/var/tmp"
    chmod 700 "$ALP/root" "$ALP/root/.ssh"
    chmod 600 "$ALP"/root/.ssh/authorized_keys "$ALP"/etc/ssh/ssh_host_*_key "$ALP"/etc/shadow
fi
chown 0:0 /data/lucia /data/lucia/*.*
chmod 755 /data/lucia /data/lucia/boot.sh
chmod 600 /data/lucia/ai.env /data/lucia/ai.json /data/lucia/admin_password /data/lucia/wpa_supplicant.conf 2>/dev/null
for d in proc sys dev dev/pts; do
    grep -q " $ALP/$d " /proc/mounts || mount --bind "/$d" "$ALP/$d"
done
grep -q " $ALP/data " /proc/mounts || mount --bind /data "$ALP/data"
printf "nameserver 8.8.8.8\nnameserver 1.1.1.1\n" > "$ALP/etc/resolv.conf"

# shairport-sync derives its AirPlay ID from the first interface's MAC. ifb0's is random at every
# boot, leaving one more "Lucia Mini" in the AirPlay list each time. Without ifb it uses tunl0 (all zero).
chroot "$ALP" /bin/sh -c 'ip link delete ifb0 type ifb; ip link delete ifb1 type ifb'

# Two faults of the Wi-Fi driver, back each time it joins a network. It drops all multicast, so that nobody finds
# lucia-mini.local: allmulti off and on. And it receives only 80 KB/s until it has scanned once; then 2.5 MB/s.
( joined=
while :; do
    ifconfig wlan0 -allmulti; ifconfig wlan0 allmulti
    now=$(cat /sys/class/net/wlan0/carrier_changes)
    if [ "$now" != "$joined" ] && [ "$(cat /sys/class/net/wlan0/carrier)" = 1 ]; then
        sleep 3
        iw dev wlan0 scan >/dev/null && joined=$now
    fi
    sleep 15
done ) >/dev/null 2>&1 &

# Start dbus, avahi, sshd, shairport-sync and the voice assistant inside Alpine
chroot "$ALP" /bin/sh -c "
    killall shairport-sync avahi-daemon dbus-daemon sshd 2>/dev/null || true
    dbus-uuidgen --ensure=/etc/machine-id
    rm -f /run/dbus/dbus.pid /run/dbus/system_bus_socket /run/avahi-daemon/pid
    dbus-daemon --system
    sleep 1
    avahi-daemon --no-drop-root -D
    sleep 1
    /usr/sbin/sshd
    # Both restart on exit; the assistant kills shairport-sync to take over the speaker
    setsid sh -c 'while :; do N=\$(cat /data/lucia/name 2>/dev/null); shairport-sync -c /etc/shairport-sync.conf -a \"\${N:-Lucia mini X}\"; sleep 2; done' >/tmp/shairport.log 2>&1 </dev/null &
    setsid sh -c 'while :; do python3 /data/lucia/assistant.py; sleep 3; done' >/tmp/assistant.log 2>&1 </dev/null &
"

# Boot chime: only once Wi-Fi has an address and AirPlay is listening (boot.wav: 48 kHz, 32-bit)
chroot "$ALP" /bin/sh -c '
    for i in $(seq 1 30); do
        if ip -4 addr show wlan0 | grep -q "inet " && netstat -ltn | grep -q ":5000 "; then
            timeout 10 aplay -q -D voice /data/lucia/boot.wav
            exit 0
        fi
        sleep 1
    done
    exit 1
' && {
    # Soft green blink once to indicate ready, then LED off. Without Wi-Fi assistant.py flashes orange instead.
    i2cset -y -f 1 0x30 0x00 0x18 2>/dev/null || true
    i2cset -y -f 1 0x30 0x04 0x04 2>/dev/null || true
    sleep 1
    i2cset -y -f 1 0x30 0x04 0x00 2>/dev/null || true
}

echo "=== Lucia Custom Boot Done ==="
