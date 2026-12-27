"""Trigger the bot's own unattended login to the Pridesys ERP.

YOU run this (it's your system authenticating itself); the password is read from Windows
Credential Manager — nobody types it here. Prereqs, once:

    pip install pywinauto pyautogui keyring
    python -m piauto.erp.setup_credentials        # store the bot user's password once

Then, with the ERP Log On window open:

    python bot_login.py

It focuses the Pridesys window and keys in the username + stored password. The company-selection
and popup-dismiss keystrokes may need a one-time tweak in piauto/erp/desktop_driver.py for your
exact screen; run once and adjust if it stops before the main screen.
"""
import yaml
from piauto.erp.desktop_driver import DesktopERPDriver
from piauto.erp.credentials import has_credential

settings = yaml.safe_load(open("config/settings.yaml", encoding="utf-8"))

if not has_credential(1, settings):
    raise SystemExit(
        "No stored password for the bot user. Run:  python -m piauto.erp.setup_credentials\n"
        "and set the username in config/settings.yaml -> erp.users: ['<erp user>']")

print("Logging in with the bot (password from Credential Manager)...")
DesktopERPDriver(settings=settings, company=settings.get("erp", {}).get("company", "Ananta Companies")).login()
print("Login sequence sent. Check the ERP window.")
