#!/usr/bin/env python3
"""Serves the Windows worker setup to a PC on the same wifi and prints the line to paste there.

serve.py <name> [--port N]    stop it with Ctrl-C once the PC says DONE
serve.py <name> --print       only print the finished script
"""
import argparse
import base64
import http.server
import pathlib
import re
import subprocess

HERE = pathlib.Path(__file__).resolve().parent
CLIENT_KEYS = ("rdocker_ed25519.pub", "id_ed25519.pub")


def finished_script(name, ssh_dir):
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,30}", name):
        raise SystemExit(f"serve.py: bad machine name {name!r}")
    keys = [(ssh_dir / k).read_text().strip() for k in CLIENT_KEYS if (ssh_dir / k).exists()]
    if not keys:
        raise SystemExit(f"serve.py: none of {', '.join(CLIENT_KEYS)} is in {ssh_dir}")
    linux = (HERE / "linux-setup.sh").read_text().replace("@CLIENT_KEYS@", "\n".join(keys))
    windows = (HERE / "install.ps1").read_text()
    return windows.replace("'@NAME@'", f"'{name}'").replace(
        "'@LINUX_SETUP@'", f"'{base64.b64encode(linux.encode()).decode()}'")


def wifi_address():
    route = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True).stdout
    interface = re.search(r"interface: (\S+)", route)
    if not interface:
        raise SystemExit("serve.py: this Mac has no network")
    return subprocess.run(["ipconfig", "getifaddr", interface[1]], capture_output=True, text=True).stdout.strip()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("name")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--print", action="store_true")
    args = parser.parse_args()
    body = finished_script(args.name, pathlib.Path.home() / ".ssh")
    if args.print:
        print(body)
        return

    class OnlyTheScript(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            found = self.path == "/w"
            self.send_response(200 if found else 404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            if found:
                self.wfile.write(body.encode())

    address = wifi_address()
    print("On the PC: open PowerShell with \"Run as administrator\" and paste:\n"
          f"  irm http://{address}:{args.port}/w | iex", flush=True)
    http.server.ThreadingHTTPServer((address, args.port), OnlyTheScript).serve_forever()


if __name__ == "__main__":
    main()
