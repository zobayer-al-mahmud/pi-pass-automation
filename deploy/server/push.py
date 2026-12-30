"""Puts the program of the central panel on the server, after every change of the program:

    python deploy/station/build.py --server http://HOST:8750     # first the setup file for a new worker
    python deploy/server/push.py [--lib FOLDER_WITH_WHEELS]      # --lib: also the web libraries, only the first time

The server (config/service.yaml) signs users in and passes their requests on to their PCs. It gets the program as it is in
git and the setup file. Its accounts (~/piauto/central/config/admin.yaml) and records stay as they are and are never sent from
here. When the new program does not answer, the one before is put back. A run in progress is waited for. The worker then takes
the new program over by itself (piauto/agent.py); only other libraries still need Worker-Setup.cmd there.
"""
import argparse
import io
import os
import subprocess
import sys
import tarfile
import zipfile

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SETUP = os.path.join(ROOT, "dist", "PI-Pass-Automation-setup.zip")
AT = "piauto/central"
SWAP = r"""set -eu
cd ~/piauto/central
# not in the middle of somebody's run: no new one is started, and the one in progress is waited for
if [ -d workspaces ] && [ "$1" = start ]; then
  touch workspaces/hold; trap 'rm -f ~/piauto/central/workspaces/hold' EXIT
  busy() { grep -q '"job_id"' workspaces/dispatch.json 2>/dev/null; }
  if busy; then echo "a run is in progress: the update waits until it has ended"; fi
  while busy; do sleep 2; done
fi
mkdir -p ~/.config/systemd/user
[ -d new/lib ] && { rm -rf lib; mv new/lib lib; }
[ -f new/dist/PI-Pass-Automation-setup.zip ] && { mkdir -p dist; mv new/dist/*.zip dist/; }
rm -rf defaults; mv new/defaults defaults
mv new/piauto-central.service ~/.config/systemd/user/
rm -rf before; [ -d piauto ] && mv piauto before
mv new/piauto piauto; rm -rf new
systemctl --user daemon-reload
if [ "$1" = nostart ]; then echo "copied, not started"; exit 0; fi
answers() { for _ in $(seq 20); do curl -fs -m 3 http://127.0.0.1:8751/healthz >/dev/null && return 0; sleep 1; done; return 1; }
systemctl --user enable -q piauto-central; systemctl --user restart piauto-central
if answers; then echo "the central panel answers with the new program"; exit 0; fi
journalctl --user -u piauto-central -n 15 --no-pager || true
[ -d before ] && { rm -rf piauto; mv before piauto; systemctl --user restart piauto-central; }
echo "NOT installed: it did not answer. The program before is back."; exit 1
"""


def package(lib: str = "", setup: bool = True) -> bytes:
    """The files for the server: never a setting, an account or a record of this PC."""
    names = subprocess.run(["git", "ls-files", "-z", "piauto"], cwd=ROOT, capture_output=True, check=True).stdout.decode().split("\0")
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz", compresslevel=1) as t:
        for n in filter(None, names):
            t.add(os.path.join(ROOT, n), "new/" + n)
        t.add(os.path.join(ROOT, "deploy", "server", "piauto-central.service"), "new/piauto-central.service")
        for n in ("checklist.yaml", "suppliers.yaml", "settings.example.yaml"):      # what a new account starts with
            t.add(os.path.join(ROOT, "config", n), "new/defaults/" + n)
        with open(os.path.join(ROOT, "config", "settings.yaml"), encoding="utf-8") as f:
            erp = (yaml.safe_load(f) or {}).get("erp") or {}
        erp = yaml.safe_dump({k: erp[k] for k in ("url", "company", "window_title") if erp.get(k)}).encode()
        info = tarfile.TarInfo("new/defaults/erp.yaml")
        info.size, info.mode = len(erp), 0o600
        t.addfile(info, io.BytesIO(erp))
        if setup:
            t.add(SETUP, "new/dist/" + os.path.basename(SETUP))
        for wheel in sorted(os.listdir(lib)) if lib else ():
            if not wheel.endswith(".whl"):
                continue
            with zipfile.ZipFile(os.path.join(lib, wheel)) as z:
                for i in z.infolist():
                    if not i.is_dir():
                        info = tarfile.TarInfo("new/lib/" + i.filename)
                        info.size, info.mode = i.file_size, 0o644
                        t.addfile(info, io.BytesIO(z.read(i)))
    return out.getvalue()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lib", default="", help="folder with the wheels of Flask, waitress and PyYAML for the server's Python")
    ap.add_argument("--no-start", action="store_true", help="only copy")
    ap.add_argument("--now", action="store_true", help="do not wait for a run in progress; it pauses for some seconds")
    a = ap.parse_args()
    with open(os.path.join(ROOT, "config", "service.yaml"), encoding="utf-8") as f:
        ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30", "-o", "StrictHostKeyChecking=yes", yaml.safe_load(f)["server"]]
    subprocess.run(ssh + [f"umask 077; mkdir -p {AT}/config {AT}/logs && cd {AT} && rm -rf new && tar xzf -"], input=package(a.lib), check=True)
    return subprocess.run(ssh + ["bash -s " + ("nostart" if a.no_start else "now" if a.now else "start")], input=SWAP.encode()).returncode


if __name__ == "__main__":
    sys.exit(main())
