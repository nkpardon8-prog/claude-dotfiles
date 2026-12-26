#!/bin/sh
# mac-user-colima: finish a Homebrew-free Docker engine for a Mac worker, as the worker account (no admin).
#   mac-user-colima.sh [cpu] [memory GB] [disk GB]      default 4 4 10
# First unpack the published colima, lima and docker CLI builds (checksums checked) into ~/rr/tools-docker, so
# ~/rr/tools-docker/bin holds colima, limactl and docker. This puts a small `colima` in front of the real one:
# it finds limactl, and starts the VM at this machine's own size whatever size the runner asks for (the
# runner's VM_DISK_GB and half the RAM are too much for a borrowed Mac). The runner looks there when there is no
# Homebrew (rr_runner.pl mac_tool). Safe to run again. rd-doctor and rd-tune do not repair or prune this VM.
set -eu
cpu=${1:-4} mem=${2:-4} disk=${3:-10}
for n in "$cpu" "$mem" "$disk"; do case $n in ''|*[!0-9]*) echo "mac-user-colima: sizes are whole numbers" >&2; exit 64 ;; esac; done
bin="${RR_ROOT:-$HOME/rr}/tools-docker/bin"
for t in colima limactl docker; do [ -x "$bin/$t" ] || { echo "mac-user-colima: no $bin/$t" >&2; exit 1; }; done
[ -x "$bin/colima.bin" ] || mv "$bin/colima" "$bin/colima.bin"
cat > "$bin/colima.new" <<W
#!/bin/sh
# written by share/mac-user-colima.sh
PATH="$bin:/usr/bin:/bin:/usr/sbin:/sbin"; export PATH
if [ "\${1:-}" = start ]; then
  exec "$bin/colima.bin" start --cpu $cpu --memory $mem --disk $disk --root-disk 10 --vm-type vz --ssh-config=false
fi
exec "$bin/colima.bin" "\$@"
W
chmod 755 "$bin/colima.new"
mv "$bin/colima.new" "$bin/colima"
echo "mac-user-colima: $bin/colima starts the VM with $cpu CPU, $mem GB memory, $disk GB disk"
