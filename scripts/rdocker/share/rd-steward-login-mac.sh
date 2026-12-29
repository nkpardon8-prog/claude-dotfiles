#!/bin/sh
# rd-steward-login-mac.sh - let the pool's steward administer this Mac worker over the private network.
#   sudo sh rd-steward-login-mac.sh <steward's private-network IP> "ssh-ed25519 AAAA..."   turn it on
#   sudo sh rd-steward-login-mac.sh off                                                    take it away again
# A second sshd (com.rdocker.steward) for root alone: one key, only from that IP, only on this Mac's private address,
# no passwords, no forwarding. macOS Remote Login and the people's own accounts stay as they are.
set -eu
D=${RD_STEWARD_DIR:-/etc/ssh/rdocker-steward}; WHO=${RD_STEWARD_USER:-root}; PORT=${RD_STEWARD_PORT:-2223}
POOL=${RD_STEWARD_POOL_CONF:-/etc/ssh/rdocker/sshd_config}; DAEMONS=${RD_STEWARD_DAEMONS:-/Library/LaunchDaemons}
LABEL=com.rdocker.steward; PLIST=$DAEMONS/$LABEL.plist
say() { echo "rd-steward-login: $*"; }
[ -n "${RD_STEWARD_DIR:-}" ] || [ "$(id -u)" = 0 ] || { say "run it with sudo"; exit 1; }
off() { launchctl bootout "system/$LABEL" 2>/dev/null || true; rm -rf "$D"; rm -f "$PLIST"; }
[ "${1:-}" != off ] || { off; say "RD-STEWARD-LOGIN-OFF"; exit 0; }

FROM=${1:-}; KEY=${2:-}
printf '%s\n' "$FROM" | grep -Eqx '[0-9]{1,3}(\.[0-9]{1,3}){3}' || { say "bad address: $FROM"; exit 2; }
[ "$(printf '%s\n' "$KEY" | wc -l | tr -d ' ')" = 1 ] && printf '%s\n' "$KEY" | grep -Eqx 'ssh-ed25519 [A-Za-z0-9+/=]{60,80}' || {
  say "bad key"; exit 2; }
ADDR=$(awk '$1 == "ListenAddress" { print $2; exit }' "$POOL" 2>/dev/null || true)
[ -n "$ADDR" ] || { say "this Mac is not a pool worker ($POOL has no address)"; exit 1; }

off
trap 'say "it did not work; everything is taken away again"; off' EXIT
umask 077; mkdir -p "$D"; chmod 755 "$D"
ssh-keygen -q -t ed25519 -N '' -C "$LABEL" -f "$D/host_key"
ssh-keygen -q -t ed25519 -N '' -C selfcheck -f "$D/check"
{ printf 'restrict,from="%s" %s steward\n' "$FROM" "$KEY"; printf 'restrict,from="%s" %s\n' "$ADDR" "$(cat "$D/check.pub")"; } > "$D/keys"
cat > "$D/sshd_config" <<C
Port $PORT
ListenAddress $ADDR
HostKey $D/host_key
PidFile $D/sshd.pid
AllowUsers $WHO
PermitRootLogin prohibit-password
AuthenticationMethods publickey
PasswordAuthentication no
KbdInteractiveAuthentication no
AuthorizedKeysFile $D/keys
DisableForwarding yes
MaxAuthTries 3
LoginGraceTime 20
ClientAliveInterval 30
UsePAM no
C
/usr/sbin/sshd -t -f "$D/sshd_config"
cat > "$PLIST" <<P
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>$LABEL</string>
<key>ProgramArguments</key><array><string>/usr/sbin/sshd</string><string>-D</string><string>-f</string><string>$D/sshd_config</string></array>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ThrottleInterval</key><integer>15</integer>
</dict></plist>
P
chmod 644 "$PLIST"
launchctl bootstrap system "$PLIST"

# a real login with a throwaway key, before anyone is told it works
printf '[%s]:%s %s\n' "$ADDR" "$PORT" "$(cut -d' ' -f1,2 "$D/host_key.pub")" > "$D/known"
i=0; until ssh -F /dev/null -n -T -i "$D/check" -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes -o ConnectTimeout=5 \
    -o UserKnownHostsFile="$D/known" -o GlobalKnownHostsFile=/dev/null -o StrictHostKeyChecking=yes -p "$PORT" "$WHO@$ADDR" true 2>"$D/err"; do
  i=$((i + 1)); [ "$i" -lt 10 ] || { cat "$D/err"; exit 1; }; sleep 1; done
grep -v ' selfcheck$' "$D/keys" > "$D/keys.new"; mv "$D/keys.new" "$D/keys"
rm -f "$D/check" "$D/check.pub" "$D/known" "$D/err"
trap - EXIT
say "RD-STEWARD-LOGIN-OK"
