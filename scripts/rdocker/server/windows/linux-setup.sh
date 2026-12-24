#!/bin/bash
# Linux half: an admin login that takes the serving Mac's keys, sshd, and Tailscale. Run as root. Safe to run again.
set -euo pipefail
NAME=${1:?name}; ADMIN=pooladmin
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
[ -d /run/systemd/system ] || { echo "systemd is not running in this Ubuntu"; exit 1; }
export DEBIAN_FRONTEND=noninteractive
apt-get -o DPkg::Lock::Timeout=300 update -q
apt-get -o DPkg::Lock::Timeout=300 install -y -q openssh-server curl ca-certificates sudo python3 perl
id "$ADMIN" >/dev/null 2>&1 || useradd -m -s /bin/bash "$ADMIN"
usermod -aG sudo "$ADMIN"
# add-server needs sudo without a password once; remove this file right after it
printf '%s ALL=(ALL) NOPASSWD:ALL\n' "$ADMIN" > /etc/sudoers.d/pool-setup; chmod 0440 /etc/sudoers.d/pool-setup
visudo -cq
install -d -m 700 -o "$ADMIN" -g "$ADMIN" "/home/$ADMIN/.ssh"
cat > "/home/$ADMIN/.ssh/authorized_keys" <<'K'
@CLIENT_KEYS@
K
chown "$ADMIN:$ADMIN" "/home/$ADMIN/.ssh/authorized_keys"; chmod 600 "/home/$ADMIN/.ssh/authorized_keys"
systemctl enable --now ssh.service
command -v tailscale >/dev/null || curl -fsSL https://tailscale.com/install.sh | sh
systemctl enable --now tailscaled
tailscale up --hostname="$NAME" --accept-dns=false
echo; echo "READY $NAME $(tailscale ip -4)"
