#!/bin/bash
# rd-netcheck: run by rd-netcheck.timer every 2 min. Two independent checks, each with its own streak:
#  1. Tailscale: `tailscale status` failed 3 checks in a row -> restart tailscaled (a wedged Tailscale does
#     not heal itself).
#  2. LAN: no IPv4 default route, or neither the gateway nor two public addresses answer a ping, 2 checks in
#     a row -> bounce the LAN interface so DHCP runs again; 3 bounces with no recovery -> restart the network
#     service. dell1 lost its DHCP address on 2026-12-16 with the link up and sat offline 2.5 h: Tailscale
#     still answered `status`, so check 1 never fired. Skipped on WSL, where Windows owns the network.
# Test hooks (env): RD_NETCHECK_STATE (Tailscale counter file; the LAN files sit beside it), RD_NETCHECK_WSL.
set -u
STATE="${RD_NETCHECK_STATE:-/run/rdocker-netcheck.count}"
LAN_STATE="$STATE.lan"        # "<fails> <bounces>"
LAN_IF="$STATE.lanif"         # last interface that carried the default route

num() { case "$1" in ''|*[!0-9]*) echo 0 ;; *) echo "$1" ;; esac; }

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
echo "$n" > "$STATE"

# 2. LAN ----------------------------------------------------------------------------------------------------
wsl="${RD_NETCHECK_WSL:-}"
[ -n "$wsl" ] || { grep -qi microsoft /proc/version 2>/dev/null && wsl=1 || wsl=0; }
[ "$wsl" = 1 ] && exit 0

read -r gw dev <<EOF
$(ip -4 route show default 2>/dev/null | awk '/^default/{for(i=1;i<=NF;i++){if($i=="via")g=$(i+1);if($i=="dev")d=$(i+1)}; print g, d; exit}')
EOF
lan_ok=0
if [ -n "${gw:-}" ] && [ -n "${dev:-}" ]; then
  echo "$dev" > "$LAN_IF"
  for t in "$gw" 1.1.1.1 8.8.8.8; do
    if ping -c 2 -W 2 "$t" >/dev/null 2>&1; then lan_ok=1; break; fi
  done
fi

read -r fails bounces < "$LAN_STATE" 2>/dev/null
fails=$(num "${fails:-}"); bounces=$(num "${bounces:-}")
if [ "$lan_ok" = 1 ]; then
  echo "0 0" > "$LAN_STATE"
  exit 0
fi
fails=$((fails + 1))
if [ "$fails" -ge 2 ]; then
  ifc="${dev:-$(cat "$LAN_IF" 2>/dev/null)}"
  if [ "$bounces" -ge 3 ]; then
    svc=systemd-networkd
    systemctl is-active --quiet NetworkManager && svc=NetworkManager
    logger -t rd-netcheck "LAN still down after $bounces interface bounces: restarting $svc"
    systemctl restart "$svc"
    bounces=0
  elif [ -n "$ifc" ]; then
    logger -t rd-netcheck "LAN down $fails checks in a row (default route: ${gw:-none}): bouncing $ifc"
    ip link set dev "$ifc" down
    sleep 3
    ip link set dev "$ifc" up
    bounces=$((bounces + 1))
  else
    logger -t rd-netcheck "LAN down $fails checks in a row and no interface known: restarting network service"
    systemctl restart systemd-networkd
  fi
  fails=0
fi
echo "$fails $bounces" > "$LAN_STATE"
