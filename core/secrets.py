"""本地密钥存储和插件命名空间隔离。

优先使用系统钥匙串（``keyring``）；没有安装钥匙串后端时才回退到配置文件专属的
``.abs-secrets-<配置文件名>``。首次写入时导入旧配置中的密钥。回退文件只存 ``ABS_SECRET_<NAME>``，并在权限不是 0600
时给出明确警告。这个模块故意不提供读取全部值的接口，避免密钥落入
日志、诊断包或导出文件。
"""
from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import threading
import warnings
from pathlib import Path

try:  # keyring 是可选依赖，桌面安装通常会提供系统后端
    import keyring  # type: ignore
except Exception:  # pragma: no cover - 运行环境没有 keyring 时走回退
    keyring = None


class SecretError(RuntimeError):
    """密钥操作失败。"""


class SecretAccessError(SecretError, PermissionError):
    """插件尝试访问不属于自己的命名空间。"""


_FILE_LOCK = threading.RLock()
_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_FILE_HEADER = "# abs-secret-store-v1"
_LEGACY_HEADER = "# abs-lab secrets; do not commit"


class SecretStore:
    service = "abs-lab"

    def __init__(self, config_file: str | Path | None = None, *, use_keyring: bool = True):
        self.config_file = Path(config_file or os.environ.get(
            "ABS_CONFIG_FILE", str(Path.home() / ".abs-lab" / "config.env"))).expanduser()
        usable_keyring = False
        if use_keyring and keyring is not None:
            try:
                backend = keyring.get_keyring()
                usable_keyring = getattr(backend, "priority", 0) > 0 and "fail" not in type(backend).__module__.lower()
            except Exception:
                usable_keyring = False
        self.use_keyring = usable_keyring
        self.secrets_file = self.config_file.with_name(f".abs-secrets-{self.config_file.name}")

    @staticmethod
    def _normalise(name: str) -> str:
        name = name.strip()
        if not _NAME.fullmatch(name):
            raise SecretError("密钥名称只能包含字母、数字、点、下划线和短横线")
        return name

    def _load_file(self) -> dict[str, str]:
        # Once a snapshot exists it is authoritative, including after deleting
        # the last imported key. Falling back per key would resurrect it.
        values = self._read_env(self.secrets_file)
        if values is not None:
            return values
        # The shared legacy filename has no config identity. Only import it
        # for the default config, never into a second profile in the directory.
        legacy_name = {"config.env": "secrets.env", "secrets.env": "abs-secrets.env"}.get(self.config_file.name)
        if legacy_name:
            values = self._read_env(self.config_file.with_name(legacy_name), legacy_store=True)
            if values is not None:
                return values
        return self._read_env(self.config_file) or {}

    def _read_env(self, path: Path, *, legacy_store: bool = False) -> dict[str, str] | None:
        destination = path == self.secrets_file
        if destination and path.is_symlink():
            raise SecretError("密钥回退文件不能是符号链接")
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return None
        except UnicodeDecodeError as exc:
            if legacy_store:
                return None
            raise SecretError("密钥文件编码无效") from exc
        except OSError as exc:
            raise SecretError(f"无法读取密钥配置文件：{exc}") from exc
        owned = bool(lines and lines[0] in (_FILE_HEADER, _LEGACY_HEADER))
        values = {}
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            key, separator, value = line.partition("=")
            key = key.strip().removeprefix("export ").strip()
            name = key.removeprefix("ABS_SECRET_")
            if not separator or key == name or not _NAME.fullmatch(name):
                if destination and not owned:
                    raise SecretError("密钥回退文件缺少归属标记且包含非本应用字段")
                continue
            value = value.strip()
            if (destination or legacy_store) and value.startswith('"'):
                try:
                    value = json.loads(value)
                except ValueError as exc:
                    raise SecretError("密钥文件格式无效") from exc
            else:
                value = value.strip("'\"")
            values[name] = value
        if legacy_store and not owned and not values:
            return None
        if values:
            mode = stat.S_IMODE(path.stat().st_mode)
            if os.name == "posix" and mode != 0o600:
                warnings.warn(f"密钥配置文件 {path} 权限为 {oct(mode)}，建议改为 600", RuntimeWarning)
        return values

    @staticmethod
    def _key(name: str) -> str:
        return f"ABS_SECRET_{name}"

    def _file_version(self) -> tuple[int, int, int, int] | None:
        try:
            info = self.secrets_file.lstat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns

    def _check_plugin(self, name: str, plugin_id: str | None) -> None:
        if plugin_id and not name.startswith(f"{plugin_id}."):
            raise SecretAccessError(
                f"插件 {plugin_id!r} 不能访问命名空间 {name!r}（只允许 {plugin_id}. 开头）"
            )

    def set(self, name: str, value: str, *, plugin_id: str | None = None) -> None:
        name = self._normalise(name)
        self._check_plugin(name, plugin_id)
        if not isinstance(value, str) or not value:
            raise SecretError("密钥值不能为空")
        if self.use_keyring:
            try:
                keyring.set_password(self.service, name, value)
                names = set(self._index_names())
                names.add(name)
                self._atomic_write(self._index_path(), "".join(f"{n}\n" for n in sorted(names)))
                return
            except Exception as exc:  # pragma: no cover - 系统钥匙串故障
                raise SecretError(f"写入系统钥匙串失败：{exc}") from exc
        with _FILE_LOCK:
            version = self._file_version()
            values = self._load_file()
            values[name] = value
            self._write_file(values, version)

    def get(self, name: str, *, plugin_id: str | None = None) -> str | None:
        name = self._normalise(name)
        self._check_plugin(name, plugin_id)
        if self.use_keyring:
            try:
                return keyring.get_password(self.service, name)
            except Exception as exc:  # pragma: no cover
                raise SecretError(f"读取系统钥匙串失败：{exc}") from exc
        return self._load_file().get(name)

    def delete(self, name: str, *, plugin_id: str | None = None) -> bool:
        name = self._normalise(name)
        self._check_plugin(name, plugin_id)
        if self.use_keyring:
            try:
                keyring.delete_password(self.service, name)
                existed = True
            except Exception as exc:
                # keyring 对不存在和后端故障使用同一个异常类型，删除命令保持幂等。
                if "not found" in str(exc).lower() or "password not found" in str(exc).lower():
                    existed = False
                else:
                    raise SecretError(f"删除系统钥匙串密钥失败：{exc}") from exc
            names = self._index_names()
            if name in names:
                self._atomic_write(self._index_path(), "".join(f"{n}\n" for n in names if n != name))
            return existed
        with _FILE_LOCK:
            version = self._file_version()
            values = self._load_file()
            if name not in values:
                return False
            del values[name]
            self._write_file(values, version)
            return True

    def list_names(self, *, plugin_id: str | None = None) -> list[str]:
        if self.use_keyring:
            # keyring 没有跨平台的列举 API；维护一个仅含名称的索引，不写值。
            names = self._index_names()
        else:
            names = list(self._load_file())
        if plugin_id:
            names = [n for n in names if n.startswith(f"{plugin_id}.")]
        return sorted(names)

    def _index_path(self) -> Path:
        return self.config_file.with_suffix(self.config_file.suffix + ".names")

    def _index_names(self) -> list[str]:
        try:
            return [x.strip() for x in self._index_path().read_text(encoding="utf-8").splitlines() if x.strip()]
        except OSError:
            return []

    def _atomic_write(self, path: Path, content: str, *, version: tuple[int, int, int, int] | None = None) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # mkstemp opens exclusively with mode 0600, before any bytes exist.
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(content)
                out.flush()
                os.fsync(out.fileno())
            if path == self.secrets_file:
                if version is None:
                    # Publish without clobbering a file created during migration.
                    try:
                        os.link(tmp, path)
                    except FileExistsError as exc:
                        raise SecretError("密钥回退文件已被其他进程创建，请重试") from exc
                    return
                if self._file_version() != version:
                    raise SecretError("密钥回退文件已变更，请重试")
            os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def _write_file(self, values: dict[str, str], version: tuple[int, int, int, int] | None) -> None:
        content = _FILE_HEADER + "\n" + "".join(
            f"{self._key(k)}={json.dumps(v, ensure_ascii=True)}\n" for k, v in sorted(values.items())
        )
        self._atomic_write(self.secrets_file, content, version=version)

    def export_safe(self) -> dict[str, object]:
        """供诊断/导出使用的安全摘要，绝不包含值。"""
        return {"backend": "keyring" if self.use_keyring else "secrets.env", "names": self.list_names()}
