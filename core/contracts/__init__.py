"""Machine-readable v0.3 data contract.

Importing from this module is the supported public API, for example::

    from core.contracts import ContextItem, Approval

The v0.2 runtime schemas under ``abs_lab.schema`` are intentionally left
untouched; this package is the new single source of truth for v0.3 producers
and consumers.
"""

from .models import *
from .models import __all__ as __all__
