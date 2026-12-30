from __future__ import annotations

import sys


def on_mac() -> bool:
    return sys.platform == "darwin"
