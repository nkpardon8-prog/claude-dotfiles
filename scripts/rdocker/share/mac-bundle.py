#!/usr/bin/python3
"""mac-bundle.py - make the bundle that turns a new Mac into a pool worker, and print the lines to paste there.

  mac-bundle.py --refresh --out FILE     (a Mac that is already a worker: how to stage the bundle there, and the one line)
  mac-bundle.py [--serve MINUTES] [--out FILE] [--cap 40g] [--reporter FLEET-NAME] [--share LEVEL] [--ip <this Mac's Tailscale IPv4>] [--port 8931]

The bundle is share/ + server/ files setup-mac-worker.sh needs, plus a fleet.json cut down to the public client
keys (without their comments) and the pool's node major: no machine list, no addresses, no secrets (checked
before anything is written). The same files always give the same bytes, so the same sha256.
--reporter adds the dashboard reporter to the bundle and the line; --share opens the Mac to jobs as the last step.
--serve hands out that one file, on this Mac's Tailscale address only, for MINUTES, then stops.
--out writes it, for AirDrop: the fallback lines read it from the new Mac's Downloads folder.
"""
import argparse
import gzip
import hashlib
import http.server
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOP = "rdocker-mac"
NAME = TOP + ".tgz"
FILES = """share/setup-mac-worker.sh share/mac-check.sh share/rd-confined.sh share/rd-disk-cap-mac.sh
share/uninstall-mac-worker.sh share/install-worker-mac.sh share/refresh-mac-worker.sh share/install-doctor-mac.sh share/install-power-mac.sh
share/rd-worker-mac.sh share/rd-power-mac.sh share/rd-runs-public.py share/rdocker-share.sh share/rdocker-share.1m.sh
share/rd-service-plist.sh share/com.rdocker.worker.plist share/com.rdocker.doctor.plist share/com.rdocker.power.plist
share/com.rdocker.runs-public.plist server/rd-doctor.sh server/rd-tune.sh""".split()
REPORTER_FILES = ["reporter/rd-reporter.mjs", "share/rd-reporter-start.sh", "share/rd-reporter-service-mac.sh"]
PUBLIC_KEY = re.compile(r"(ssh-(?:ed25519|rsa) [A-Za-z0-9+/]+={0,2})(?: .*)?")
SECRET = re.compile(rb"PRIVATE KEY|tskey-[a-z]|gh[pousr]_[A-Za-z0-9]{20}|sk-[A-Za-z0-9_-]{20}|AKIA[0-9A-Z]{16}|eyJ[A-Za-z0-9_-]{20}"
                    rb"|[A-Za-z0-9._%+-]+@(?:gmail|icloud|me|outlook|hotmail|yahoo)\.com")

# Read-only, no password, no names: answers only.
PASTE_CHECK = (
    """( yn() { "$@" >/dev/null 2>&1 && echo yes || echo no; }; echo "chip: $(sysctl -n machdep.cpu.brand_string)";"""
    """ echo "memory: $(($(sysctl -n hw.memsize)/1073741824)) GB"; echo "free disk: $(df -g / | awk 'NR==2{print $4" of "$2}') GB";"""
    """ echo "macOS: $(sw_vers -productVersion)"; fdesetup status | head -1;"""
    """ echo "backup set up: $(tmutil destinationinfo 2>/dev/null | grep -c '^ID ')";"""
    """ echo "last backup: $(tmutil latestbackup 2>/dev/null | grep -oE '[0-9]{4}-[0-9]{2}-[0-9]{2}-[0-9]{6}' | tail -1 | grep . || echo unreadable)";"""
    """ echo "Tailscale: $(yn test -d /Applications/Tailscale.app)"; echo "admin: $(yn dseditgroup -o checkmember admin)";"""
    """ echo "Apple tools: $(yn xcode-select -p)"; echo "rd user: $(yn id rd)";"""
    """ pmset -g | awk '$1~/^(sleep|disksleep|displaysleep|SleepDisabled|autorestart|womp)$/{print $1": "$2}'; echo "DONE, nothing was changed" )""")

PKG = "https://pkgs.tailscale.com/stable/Tailscale-latest-macos.pkg"
STOPPED = "|| echo 'STOPPED: that did not finish. Send the last lines above to the pool steward.'"
PASTE_TAILSCALE = (
    "( { [ -d /Applications/Tailscale.app ] || { d=$(mktemp -d) && curl -fL --progress-bar -o \"$d/ts.pkg\" " + PKG +
    " && spctl -a -t install \"$d/ts.pkg\" && pkgutil --check-signature \"$d/ts.pkg\" | grep -qF 'Tailscale Inc. (W5364U7YZB)'"
    " && sudo installer -pkg \"$d/ts.pkg\" -target / ; } ; } && open -a Tailscale"
    " && { xcode-select -p >/dev/null 2>&1 || xcode-select --install ; }"
    " && echo 'DONE: now sign in to Tailscale, and click Install if Apple offers the command line tools.' ) " + STOPPED)
STAGED = "/Users/Shared/" + NAME
UNDO = "sudo sh /usr/local/libexec/rdocker-uninstall"


def reduced_fleet(text):
    fleet = json.loads(text)
    keys = [PUBLIC_KEY.fullmatch(k) for k in fleet["client_keys"]]
    if not keys or not all(keys):
        raise SystemExit("mac-bundle: fleet.json client_keys holds something that is not a public ssh key")
    return json.dumps({"client_keys": [k.group(1) for k in keys], "pool_node_major": fleet["pool_node_major"]}, indent=1).encode() + b"\n"


def contents(root=ROOT, reporter=None):
    """-> {path in the bundle: bytes}"""
    out = {}
    for rel in FILES + (REPORTER_FILES if reporter else []):
        with open(os.path.join(root, rel), "rb") as f:
            out[rel] = f.read()
    with open(os.path.join(root, "fleet.json"), encoding="utf-8") as f:
        out["fleet.json"] = reduced_fleet(f.read())
    for rel, data in out.items():
        if SECRET.search(data):
            raise SystemExit("mac-bundle: %s looks like it holds a secret or an email address; no bundle made" % rel)
    return out


def pack(files):
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for rel in sorted(files):
            info = tarfile.TarInfo("%s/%s" % (TOP, rel))
            info.size, info.mode = len(files[rel]), 0o644
            tar.addfile(info, io.BytesIO(files[rel]))
    packed = io.BytesIO()
    with gzip.GzipFile(filename="", fileobj=packed, mode="wb", mtime=0) as z:
        z.write(raw.getvalue())
    return packed.getvalue()


def paste_setup(sha, fetch, flags):
    return ("( d=$(mktemp -d) && %s && [ \"$(shasum -a 256 \"$d/b.tgz\" | cut -c1-64)\" = %s ] && echo CHECKED && tar -xzf \"$d/b.tgz\" -C \"$d\""
            " && sudo sh \"$d/%s/share/setup-mac-worker.sh\" %s ) %s" % (fetch, sha, TOP, flags, STOPPED))


def paste_refresh(sha):
    # The pool user staged the file, so a job could swap it: the checked copy in the owner's own temp folder is what runs.
    return ("( d=$(mktemp -d) && cp %s \"$d/b.tgz\" && [ \"$(shasum -a 256 \"$d/b.tgz\" | cut -c1-64)\" = %s ] && tar -xzf \"$d/b.tgz\" -C \"$d\""
            " && sudo sh \"$d/%s/share/refresh-mac-worker.sh\" ) || echo 'FAILED: send the lines above to the pool steward.'" % (STAGED, sha, TOP))


def flags(cap, personal_files, reporter=None, share=None):
    return " ".join(["--no-brew --no-swiftbar --disk-cap", cap] + (["--confine"] if personal_files else [])
                    + (["--reporter", reporter] if reporter else []) + (["--share", share] if share else []))


def tailscale_ip():
    text = subprocess.run(["/sbin/ifconfig"], capture_output=True, text=True, check=True).stdout
    for ip in re.findall(r"inet (100\.\d+\.\d+\.\d+) ", text):
        if 64 <= int(ip.split(".")[1]) <= 127:
            return ip
    raise SystemExit("mac-bundle: this Mac has no Tailscale address up; start Tailscale or pass --ip")


def server(ip, port, data):
    class OneFile(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/" + NAME:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/gzip")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    return http.server.HTTPServer((ip, port), OneFile)


def serve(srv, minutes):
    end = time.time() + minutes * 60
    srv.timeout = 1
    while time.time() < end:
        srv.handle_request()
    srv.server_close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serve", type=float, metavar="MINUTES")
    ap.add_argument("--out")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--cap", default="40g")
    ap.add_argument("--reporter", metavar="FLEET-NAME")
    ap.add_argument("--share", choices=("low", "medium", "high"))
    ap.add_argument("--ip")
    ap.add_argument("--port", type=int, default=8931)
    ns = ap.parse_args(argv)
    if not re.fullmatch(r"[1-9]\d*g", ns.cap):
        ap.error("--cap must look like 40g")
    if ns.reporter and not re.fullmatch(r"[a-z0-9-]+", ns.reporter):
        ap.error("--reporter must be a fleet name like minim4")
    if ns.refresh and not ns.out:
        ap.error("--refresh needs --out FILE")
    files = contents(reporter=ns.reporter)
    data = pack(files)
    sha = hashlib.sha256(data).hexdigest()
    if ns.out:
        with open(ns.out, "xb") as f:
            f.write(data)
    if ns.refresh:
        print("STAGE it, from here (alias = the worker's name in ssh, e.g. rd-minim4):\n"
              "ssh -T <alias> 'umask 022; cat > %s.new && mv -f %s.new %s && shasum -a 256 %s' < %s" % (STAGED, STAGED, STAGED, STAGED, ns.out))
        print("it must print %s\n\nPASTE in Terminal on that Mac, as its owner:\n%s" % (sha, paste_refresh(sha)))
        return
    ip = ns.ip or tailscale_ip()
    srv = server(ip, ns.port, data) if ns.serve else None
    print("In the bundle (%d bytes, sha256 %s):" % (len(data), sha))
    for rel in sorted(files):
        print("  " + rel)
    web = "curl -fsS --connect-timeout 20 -o \"$d/b.tgz\" http://%s:%d/%s" % (ip, ns.port, NAME)
    airdrop = "cp ~/Downloads/%s \"$d/b.tgz\"" % NAME
    print("\nCHECK, on any Mac (read-only; send back what it prints):\n" + PASTE_CHECK)
    print("\nPASTE A, on either Mac (Tailscale; then sign in by hand):\n" + PASTE_TAILSCALE)
    for who, personal in (("a Mac with nobody's personal files at stake", False), ("a Mac with someone's personal files", True)):
        print("\nPASTE B, %s:\n%s" % (who, paste_setup(sha, web, flags(ns.cap, personal, ns.reporter, ns.share))))
        print("  the same after an AirDrop of the --out file:\n%s" % paste_setup(sha, airdrop, flags(ns.cap, personal, ns.reporter, ns.share)))
    print("\nUNDO, look first:\n%s --dry-run\nUNDO:\n%s" % (UNDO, UNDO))
    if srv:
        print("\nServing http://%s:%d/%s for %g minutes" % (ip, ns.port, NAME, ns.serve), flush=True)
        serve(srv, ns.serve)
        print("stopped serving")


if __name__ == "__main__":
    sys.exit(main())
