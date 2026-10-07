"""本地密钥存储和插件命名空间隔离。

优先使用系统钥匙串（``keyring``）；没有安装钥匙串后端时才回退到
``config.env``。回退文件只存 ``ABS_SECRET_<NAME>``，并在权限不是 0600
时给出明确警告。这个模块故意不提供读取全部值的接口，避免密钥落入
日志、诊断包或导出文件。
"""
from __future__ import annotations

import os
import re
import stat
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


_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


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
        self._values: dict[str, str] = {}
        if not self.use_keyring:
            self._load_file()

    @staticmethod
    def _normalise(name: str) -> str:
        name = name.strip()
        if not _NAME.fullmatch(name):
            raise SecretError("密钥名称只能包含字母、数字、点、下划线和短横线")
        return name

    def _load_file(self) -> None:
        try:
            mode = stat.S_IMODE(self.config_file.stat().st_mode)
            if mode != 0o600:
                warnings.warn(
                    f"密钥配置文件 {self.config_file} 权限为 {oct(mode)}，建议改为 600",
                    RuntimeWarning,
                    stacklevel=2,
                )
            lines = self.config_file.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise SecretError(f"无法读取密钥配置文件：{exc}") from exc
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key.startswith("ABS_SECRET_"):
                self._values[key.removeprefix("ABS_SECRET_")] = value.strip().strip("'\"")

    @staticmethod
    def _key(name: str) -> str:
        return f"ABS_SECRET_{name}"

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
                self._index_path().parent.mkdir(parents=True, exist_ok=True)
                self._index_path().write_text("".join(f"{n}\n" for n in sorted(names)), encoding="utf-8")
                os.chmod(self._index_path(), 0o600)
                return
            except Exception as exc:  # pragma: no cover - 系统钥匙串故障
                raise SecretError(f"写入系统钥匙串失败：{exc}") from exc
        self._values[name] = value
        self._write_file()

    def get(self, name: str, *, plugin_id: str | None = None) -> str | None:
        name = self._normalise(name)
        self._check_plugin(name, plugin_id)
        if self.use_keyring:
            try:
                return keyring.get_password(self.service, name)
            except Exception as exc:  # pragma: no cover
                raise SecretError(f"读取系统钥匙串失败：{exc}") from exc
        return self._values.get(name)

    def delete(self, name: str, *, plugin_id: str | None = None) -> bool:
        name = self._normalise(name)
        self._check_plugin(name, plugin_id)
        if self.use_keyring:
            try:
                keyring.delete_password(self.service, name)
                return True
            except Exception as exc:
                # keyring 对不存在和后端故障使用同一个异常类型，删除命令保持幂等。
                if "not found" in str(exc).lower() or "password not found" in str(exc).lower():
                    return False
                raise SecretError(f"删除系统钥匙串密钥失败：{exc}") from exc
            names = [n for n in self._index_names() if n != name]
            try:
                self._index_path().write_text("".join(f"{n}\n" for n in names), encoding="utf-8")
            except OSError:
                pass
            return True
        existed = name in self._values
        self._values.pop(name, None)
        if existed:
            self._write_file()
        return existed

    def list_names(self, *, plugin_id: str | None = None) -> list[str]:
        if self.use_keyring:
            # keyring 没有跨平台的列举 API；维护一个仅含名称的索引，不写值。
            names = self._index_names()
        else:
            names = list(self._values)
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

    def _write_file(self) -> None:
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        content = "# abs-lab secrets; do not commit\n" + "".join(
            f"{self._key(k)}={v}\n" for k, v in sorted(self._values.items())
        )
        self.config_file.write_text(content, encoding="utf-8")
        os.chmod(self.config_file, 0o600)

    def export_safe(self) -> dict[str, object]:
        """供诊断/导出使用的安全摘要，绝不包含值。"""
        return {"backend": "keyring" if self.use_keyring else "config.env", "names": self.list_names()}
