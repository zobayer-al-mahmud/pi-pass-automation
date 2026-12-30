"""Makes the setup file for the PCs of the Admins: dist/PI-Pass-Automation-setup.zip, offered by the panel.

    python deploy/station/build.py --server http://HOST:8750

It holds the program as it is in git, this PC's Python with the packages it uses, and Tesseract. It never holds an
account, a password, a token, a report address with an employee's number, documents or records. Only the address of the
ERP is taken from config/settings.yaml. Nothing is downloaded.
"""
import argparse
import os
import subprocess
import sys
import zipfile

import yaml

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
OUT = os.path.join(ROOT, "dist", "PI-Pass-Automation-setup.zip")
SKIP_DIRS = {"__pycache__", "test", "tests", "idlelib", "ensurepip", "Doc", "include", "libs", "Scripts", "turtledemo", "venv"}
SKIP_PACKAGES = ("pip", "pytest", "_pytest", "pluggy", "iniconfig", "oracledb", "pypdf-", "pygments", "PyWin32.chm", "isapi", "py.py")


def settings() -> str:
    """The settings a new workspace starts with: the program's own, with the address of the company's ERP."""
    with open(os.path.join(ROOT, "config", "settings.example.yaml"), encoding="utf-8") as f:
        new = yaml.safe_load(f)
    try:
        with open(os.path.join(ROOT, "config", "settings.yaml"), encoding="utf-8") as f:
            erp = (yaml.safe_load(f) or {}).get("erp") or {}
    except FileNotFoundError:
        erp = {}
    for k in ("url", "company", "window_title"):
        new["erp"][k] = erp.get(k) or new["erp"][k]
    new["erp"].update(users=["", "", ""], report_url_template="", attachment_url_template="")
    new["run"].update(erp_driver="desktop", submitted_by="")
    return "# Settings of this workspace. Managed in the panel under Settings.\n\n" + yaml.safe_dump(new, sort_keys=False, allow_unicode=True)


def program() -> list:
    """The tracked files that the program needs, never what lies beside them."""
    names = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True).stdout.decode().split("\0")
    return [n for n in names if n.startswith("piauto/") or n in ("config/checklist.yaml", "config/suppliers.yaml", "deploy/autostart.ps1")
            or (n.endswith(".py") and "/" not in n and n not in ("live_report.py",) and not n.startswith("scratch_"))]


def tree(base: str, into: str, keep):
    for folder, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            path = os.path.join(folder, name)
            rel = os.path.relpath(path, base).replace("\\", "/")
            if keep(rel):
                yield path, f"{into}/{rel}"


def python_files():
    def keep(rel):
        part = rel[len("Lib/site-packages/"):] if rel.startswith("Lib/site-packages/") else ""
        return not rel.endswith((".pyc", ".whl")) and not (part and part.split("/")[0].startswith(SKIP_PACKAGES))
    return tree(sys.base_prefix, "app/python", keep)


def tesseract_files():
    base = os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"), "Tesseract-OCR")
    if not os.path.exists(os.path.join(base, "tesseract.exe")):
        raise SystemExit("Tesseract is not installed on this PC")
    return tree(base, "app/tesseract", lambda r: r == "tesseract.exe" or r.endswith(".dll") and "/" not in r or
                r.startswith("tessdata/") and not r.endswith(".jar") and not r.startswith("tessdata/script"))


def build(server: str, out: str = OUT) -> str:
    os.makedirs(os.path.dirname(out), exist_ok=True)
    tmp, here = out + ".tmp", os.path.dirname(os.path.abspath(__file__))
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name in program():
            z.write(os.path.join(ROOT, name), "app/" + name.replace("config/", "defaults/"))
        z.writestr("app/defaults/settings.yaml", settings())
        z.writestr("server.txt", server)
        for name in ("Setup.cmd", "setup.ps1", "Worker-Setup.cmd", "worker.ps1"):
            z.write(os.path.join(here, name), name)
        for path, name in (*python_files(), *tesseract_files()):
            z.write(path, name)
    os.replace(tmp, out)
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True, help="the address of the central panel")
    made = build(ap.parse_args().server.rstrip("/"))
    print(made, f"{os.path.getsize(made) / 1e6:.0f} MB")
