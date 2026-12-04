"""``python -m checkin_app`` 入口。"""

from __future__ import annotations

import sys

from checkin_app.cli import main

if __name__ == "__main__":
    sys.exit(main())
