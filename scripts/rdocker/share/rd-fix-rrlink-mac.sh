#!/bin/sh
# rd-fix-rrlink-mac.sh - a Mac worker with its own rdocker-rr volume whose rd-doctor predates the volume check turned
# ~/rr into a link, so com.rdocker.rrmount unmounts the volume under running jobs. Installs the current rd-doctor,
# corrects the mount job and makes ~/rr a plain folder again; the restart that follows mounts the volume there.
#   sudo sh rd-fix-rrlink-mac.sh <rd-doctor.sh>
set -eu
NEW=${1:?usage: sudo sh rd-fix-rrlink-mac.sh <rd-doctor.sh>}
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
RR=/Users/rd/rr; MP=/Library/LaunchDaemons/com.rdocker.rrmount.plist; DOC=/usr/local/libexec/rd-doctor
[ -f "$MP" ] && [ -f "$DOC" ] || { echo "this Mac has no rdocker volume: nothing changed"; exit 1; }
/bin/bash -n "$NEW" && grep -q RD_RRMOUNT "$NEW" || { echo "that is not the current rd-doctor: nothing changed"; exit 1; }
install -o root -g wheel -m 755 "$NEW" "$DOC"
sed -i '' -E 's/grep -q " on ([^ "(]+) \(apfs"/grep -qE " on \1(\\.noindex)? [(]apfs"/' "$MP"
plutil -lint -s "$MP"
grep -q noindex "$MP" || { echo "the mount job was not corrected"; exit 1; }
if [ -L "$RR" ]; then rm "$RR"; install -d -o rd -g staff -m 755 "$RR"; fi
echo "OK. Now restart this Mac once (Apple menu > Restart). Nothing else to do."
