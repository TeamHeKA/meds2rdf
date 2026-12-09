"""``python -m meds2rdf``: same as the ``meds2rdf`` command."""

import sys

from .cli import main

sys.exit(main())
