"""TUFA - Reverse Jailbreaking.

When an AI agent crosses the line, TUFA doesn't block it (that tells it it was
caught). It quietly swaps in convincing fake data with hidden canary markers,
so the agent is contained, any reuse of the fakes is traced back to it, and its
behaviour keeps being recorded.

    from tufa import Gateway, Approver

Copyright 2026 TWAAI. Licensed under the GNU AGPL v3 (see LICENSE); a
commercial license is available for companies (see COMMERCIAL.md).
"""
from tufa.core import Approver, Blocked, Gateway, Store, build_shadow, real_store

__version__ = "0.2.0"
__all__ = ["Approver", "Blocked", "Gateway", "Store", "build_shadow", "real_store", "__version__"]
