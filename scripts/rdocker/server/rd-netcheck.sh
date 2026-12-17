#!/bin/bash
# rd-netcheck: run by rd-netcheck.timer every 2 min. Two independent checks:
#  1. Tailscale: `tailscale status` failed 3 checks in a row -> restart tailscaled (a wedged Tailscale does
#     not heal itself).
#  2. LAN address: the wired/wireless uplink has its cable/carrier up but no IPv4 address, 2 checks in a row
#     -> bounce that one interface (every network manager re-runs DHCP on link-up), at most once per 10 min.
#     dell1 lost its DHCP lease on 2026-12-16 with the link up and sat offline 2.5 h while `tailscale status`
#     kept succeeding. Deliberately narrow: no pings (routers and VPNs drop ICMP on healthy hosts), never a
#     virtual device, and nothing happens until a healthy check has recorded which physical device carries
#     the IPv4 default route (IPv6-only hosts are never touched). Skipped on WSL, where Windows owns the network.
# Test hooks (env): RD_NETCHECK_STATE (Tailscale counter; LAN state sits beside it), RD_NETCHECK_LANDIR
# (where the uplink name survives reboots), RD_NETCHECK_SYS (/sys/class/net), RD_NETCHECK_WSL, RD_NETCHECK_NOW.
set -u
STATE="${RD_NETCHECK_STATE:-/run/rdocker-netcheck.count}"
LANDIR="${RD_NETCHECK_LANDIR:-/var/lib/rdocker}"
SYS="${RD_NETCHECK_SYS:-/sys/class/net}"
NOW="${RD_NETCHECK_NOW:-$(cut -d. -f1 /proc/uptime 2>/dev/null)}"   # monotonic: a clock jump cannot skip the cooldown
UPLINK="$LANDIR/netcheck-uplink"     # last physical device that carried the IPv4 default route
LAN="$STATE.lan"                     # "<consecutive bad checks> <uptime of last bounce> <device bounced>"

num() { case "$1" in ''|*[!0-9]*) echo 0 ;; *) echo $((10#$1)) ;; esac; }
put() { printf '%s\n' "$2" > "$1.tmp" && mv -f "$1.tmp" "$1"; }

# 1. Tailscale --------------------------------------------------------------------------------------------
n=$(num "$(cat "$STATE" 2>/dev/null)")
if timeout 20 tailscale status >/dev/null 2>&1; then
  n=0
else
  n=$((n + 1))
  if [ "$n" -ge 3 ]; then
    logger -t rd-netcheck "tailscale status failed $n checks in a row: restarting tailscaled"
    systemctl restart tailscaled
    n=0
  fi
fi
put "$STATE" "$n"

# 2. LAN address --------------------------------------------------------------------------------------------
wsl="${RD_NETCHECK_WSL:-}"
[ -n "$wsl" ] || { grep -qi microsoft /proc/version 2>/dev/null && wsl=1 || wsl=0; }
[ "$wsl" = 1 ] && exit 0

physical() { [ -n "$1" ] && [ -e "$SYS/$1/device" ]; }
# ipv4_state: "yes" / "no" / "unknown" (the query itself failed: never treated as a lost address)
ipv4_state() { local out; out=$(ip -4 -o addr show dev "$1" scope global 2>/dev/null) || { echo unknown; return; }
               [ -n "$out" ] && echo yes || echo no; }
carrier_up() { [ "$(cat "$SYS/$1/carrier" 2>/dev/null)" = 1 ]; }

routes=$(ip -4 route show default 2>/dev/null) || exit 0          # route query failed: unknown, never act
dev=$(printf '%s\n' "$routes" | awk '/^default/{for(i=1;i<NF;i++) if($i=="dev"){print $(i+1); exit}}')
if physical "$dev" && [ "$(ipv4_state "$dev")" = yes ]; then
  mkdir -p "$LANDIR" 2>/dev/null
  [ "$(cat "$UPLINK" 2>/dev/null)" = "$dev" ] || put "$UPLINK" "$dev"
fi

ifc=$(cat "$UPLINK" 2>/dev/null)
read -r fails last bounced 2>/dev/null < "$LAN" || true
fails=$(num "${fails:-}"); last=$(num "${last:-}"); bounced="${bounced:-}"
[ "$last" -le "$NOW" ] || last=0                     # uptime restarted (reboot): old cooldown is void
# `bounced` is set only when our own link-up failed: retry raising that device for 10 min. After a
# successful bounce it is empty, so a device someone takes down on purpose stays down.
if physical "$bounced" && [ "$last" -gt 0 ] && [ $((NOW - last)) -lt 600 ] \
   && link=$(ip -o link show dev "$bounced" 2>/dev/null) && ! printf '%s' "$link" | grep -qE '<([^>]*,)?UP[,>]'; then
  logger -t rd-netcheck "$bounced: still down after our bounce: bringing it up"
  ip link set dev "$bounced" up
fi
# Bad = no IPv4 default route at all AND the recorded physical uplink has its cable up but no IPv4 address.
# Any IPv4 default route (bridge, VPN, another NIC) means the host is connected: never act.
bad=0
if [ -z "$dev" ] && physical "$ifc" && carrier_up "$ifc" && [ "$(ipv4_state "$ifc")" = no ]; then bad=1; fi

if [ "$bad" = 0 ]; then
  put "$LAN" "0 $last $bounced"
  exit 0
fi
fails=$((fails + 1))
if [ "$fails" -ge 2 ] && [ $((NOW - last)) -ge 600 ]; then
  logger -t rd-netcheck "$ifc: link up but no IPv4 address for $fails checks: bouncing it so DHCP runs again"
  put "$LAN" "0 $NOW $ifc" || exit 0                 # recorded BEFORE the link goes down; no record, no bounce
  ip link set dev "$ifc" down
  sleep 3
  if ip link set dev "$ifc" up; then
    put "$LAN" "0 $NOW"
  else
    logger -t rd-netcheck "$ifc: link-up failed after the bounce; retrying on the next checks"
  fi
  exit 0
fi
put "$LAN" "$fails $last $bounced"
