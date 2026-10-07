"""M1 foundational package for the AI background secretary."""

from .events import EventBus
from .models import ModelConfig, ModelGateway
from .secrets import SecretStore

__all__ = ["EventBus", "ModelConfig", "ModelGateway", "SecretStore"]
