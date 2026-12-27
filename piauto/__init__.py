"""Ananta P.I Pass Automation — PI cross-check engine.

See PLAN.md for architecture. The public surface:

    from piauto.models import PIDocument, LineItem
    from piauto.match.engine import compare
    from piauto.parse.pi_parser import parse_pi_file
"""

__version__ = "0.1.0"
