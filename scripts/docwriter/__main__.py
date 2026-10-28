"""Enable ``python -m scripts.docwriter`` by delegating to the CLI in cli.py (#109)."""
from __future__ import annotations

import sys

from .cli import main

sys.exit(main())
