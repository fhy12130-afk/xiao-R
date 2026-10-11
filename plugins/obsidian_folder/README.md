# Obsidian 本地笔记输入

这是一个只读的 M3 被动输入适配器。用户明确指定一个 Markdown 文件夹后，适配器按文件增量扫描，返回统一的 `ContextItem` 字典；调用方再把 `(items, cursor)` 交给 `core.ingest.poll("obsidian.folder", reader)`。

安全边界：

- 只读取 `.md` 文件；默认跳过隐藏目录、符号链接和非普通文件。
- 每次扫描限制文件数量和单文件字节数，正文按 UTF-8 读取；解析 frontmatter 时只接受 `author`、日期和 `tags` 白名单字段，不执行 YAML。
- 每条输入标记为 `trust=untrusted`，`source_ref` 含相对路径和正文 SHA-256；文件编辑会产生新版本，未改变的文件由游标跳过。
- 默认作者为 `self`；frontmatter 明确写 `author: other` 或 `author: system` 时会被摄取层丢弃或按系统来源处理。
- 插件只读本地目录，不访问 Core SQLite、网络或密钥，也不会写回 Obsidian。

示例：

```python
from plugins.obsidian_folder import ObsidianFolderReader

reader = ObsidianFolderReader("/path/to/vault/04-资源")
report = core.ingest.poll("obsidian.folder", reader, now=core.clock.now())
```

stdio 宿主调用 `source.poll` 时，参数为 `root`、可选 `cursor`、`max_files` 和 `max_bytes`。
