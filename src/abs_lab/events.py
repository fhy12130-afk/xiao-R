"""兼容导出：M1 事件总线的实现位于顶层 ``core.events``。"""

try:
    from core.events import EVENT_TYPES, EventBus
except ImportError:  # pragma: no cover - 仅在裁剪后的旧安装中触发
    EVENT_TYPES = set()
    EventBus = None

__all__ = ["EVENT_TYPES", "EventBus"]
