"""Where the data of a workspace is: config/, logs/ and storage/.

On the PC of an Admin it is the program's own folder. On the server every account has a folder of its own, and so it has
on the worker while its job is done there; the program is the same one for all of them and PIAUTO_HOME names the folder.
"""
import os

PROGRAM = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = os.path.abspath(os.environ.get("PIAUTO_HOME") or PROGRAM)


def remote() -> bool:
    """PIAUTO_REMOTE=1: this workspace is on the server and its jobs are done by the worker (web/spaces.py). Nothing that
    needs the ERP is ever started here."""
    return os.environ.get("PIAUTO_REMOTE") == "1"
