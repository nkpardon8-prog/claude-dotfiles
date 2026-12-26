#!/bin/bash
# rd-zram: compressed swap in RAM for a worker whose ~/rr lives in RAM (rd-rrfs RAM mode). Idle pages of that
# volume shrink to about 40% (dell1, node_modules in 4 KB blocks), so the same RAM holds a larger volume and more jobs.
#   sudo rd-zram on <GB>    a zram swap of that size, used before any disk swap; kept across a reboot
#   sudo rd-zram off        back to how it was
set -eu
UNIT=/etc/systemd/system/rd-zram.service SYSCTL=/etc/sysctl.d/95-rd-zram.conf SELF=/usr/local/sbin/rd-zram
die() { echo "rd-zram: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run it with sudo"
ours() { zramctl --noheadings --raw --output NAME,MOUNTPOINT 2>/dev/null | awk '$2 == "[SWAP]" { print $1; exit }'; }
case "${1:-}" in
  _start)
    [ -z "$(ours)" ] || exit 0
    modprobe zram
    dev=$(zramctl --find --size "${2}G" --algorithm zstd)
    mkswap "$dev" >/dev/null
    swapon --priority 100 "$dev" ;;
  _stop)
    dev=$(ours); [ -n "$dev" ] || exit 0
    swapoff "$dev" && zramctl --reset "$dev" ;;
  on)
    [[ "${2:-}" =~ ^[1-9][0-9]?$ ]] || die "usage: rd-zram on <GB>"
    [ "$(readlink -f "$0")" = "$SELF" ] || install -m 755 -o root -g root "$0" "$SELF"
    printf '[Unit]\nDescription=Compressed swap in RAM for the pool worker\n[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=%s _start %s\nExecStop=%s _stop\n[Install]\nWantedBy=multi-user.target\n' \
      "$SELF" "$2" "$SELF" > "$UNIT"
    echo 'vm.swappiness=100' > "$SYSCTL"
    systemctl daemon-reload
    systemctl enable --quiet rd-zram.service
    systemctl restart rd-zram.service
    sysctl -q -p "$SYSCTL"
    swapon --show ;;
  off)
    systemctl disable --now --quiet rd-zram.service || die "still in use: too little free RAM to take it back, try again when the worker is idle"
    rm -f "$UNIT" "$SYSCTL"; systemctl daemon-reload
    sysctl -q -p /etc/sysctl.d/90-rdocker.conf ;;
  *) die "usage: rd-zram on <GB> | off" ;;
esac
