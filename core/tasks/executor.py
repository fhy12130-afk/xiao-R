"""Compatibility name for the M4 sub-agent runtime."""
from .worker import TaskExecutor, ToolDenied
__all__ = ["TaskExecutor", "ToolDenied"]
