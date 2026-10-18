"""Enable ``python -m scripts.loadtest`` by delegating to the CLI in run.py (#92, #93)."""
from __future__ import annotations

import sys

from .run import main

sys.exit(main())
