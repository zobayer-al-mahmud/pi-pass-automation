"""One-time, interactive setup: store an ERP bot password in Windows Credential Manager.

Run this ON THE ERP HOST, once per bot user:

    python -m piauto.erp.setup_credentials

It prompts for the username and password and saves them via `keyring` (Windows Credential
Manager). The password is NOT echoed, NOT written to the repo, and NOT put in settings.yaml.
After this, the bot logs in unattended with no human typing.
"""
from __future__ import annotations

import getpass
import sys

from .credentials import SERVICE


def main():
    try:
        import keyring
    except ImportError:
        print("The 'keyring' package is required. Install it:  pip install keyring")
        sys.exit(1)

    print("Store an ERP bot credential in Windows Credential Manager (service: %s)\n" % SERVICE)
    username = input("ERP username: ").strip()
    if not username:
        print("Aborted: username is required.")
        sys.exit(1)
    pw1 = getpass.getpass("ERP password (hidden): ")
    pw2 = getpass.getpass("Confirm password     : ")
    if pw1 != pw2:
        print("Aborted: passwords do not match.")
        sys.exit(1)
    keyring.set_password(SERVICE, username, pw1)
    print(f"\nStored. The bot can now log in as '{username}' without anyone typing the password.")
    print("Tip: also set settings.yaml  erp.users: ['%s', ...]  so the bot knows which user to use." % username)


if __name__ == "__main__":
    main()
