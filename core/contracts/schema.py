"""Compatibility import for callers that expect ``core.contracts.schema``."""

from . import models as _models
from .models import *

__all__ = _models.__all__
