"""安全的本地 Markdown 文件夹被动输入适配器。"""
from .reader import ObsidianFolderReader, ReaderError

__all__ = ["ObsidianFolderReader", "ReaderError"]
