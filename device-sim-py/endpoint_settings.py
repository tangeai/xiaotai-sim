"""Persistent service discovery override for the simulated device."""

import os
from pathlib import Path
import tempfile
from urllib.parse import urlsplit

from app_paths import user_data_dir


def _settings_path() -> Path:
    return user_data_dir() / "service_endpoint.txt"


def _validate_address(address: str) -> str:
    if (not address.startswith(("http://", "https://"))
            or any(c.isspace() or not c.isprintable() for c in address)
            or any(c in address for c in "?#")):
        raise ValueError
    url = urlsplit(address)
    if not url.hostname or url.username is not None or url.port == 0:
        raise ValueError
    return address


def load_endpoint() -> str:
    """Return the saved service discovery override, or an empty string."""
    try:
        return _validate_address(_settings_path().read_text(encoding="utf-8").strip())
    except FileNotFoundError:
        return ""


def _save_endpoint(address: str) -> None:
    path = _settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent, prefix=".service-endpoint-", delete=False
        ) as output:
            temporary_path = Path(output.name)
            output.write(address + "\n")
            output.flush()
            os.fsync(output.fileno())
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def handle_endpoint_command(line, report, restart) -> bool:
    """Handle a service discovery command without requiring an online device."""
    words = line.split()
    if words and words[0].lower() == "ap_cmd":
        words = words[1:]
    if not words:
        return False
    name, *arguments = words
    name = name.lower()
    if name not in ("ep-show", "ep-set", "ep-reset"):
        return False
    if len(arguments) != (1 if name == "ep-set" else 0):
        report(f"用法：{name}" + (" <地址>" if name == "ep-set" else ""))
        return True
    if name == "ep-set":
        try:
            address = _validate_address(arguments[0])
        except ValueError:
            report("服务发现地址无效，请输入带主机名或 IP 的 HTTP(S) 地址。地址不能包含查询参数或片段。")
            return True
    try:
        if name == "ep-show":
            report(f"服务发现地址覆盖项：{load_endpoint() or 'default'}")
            return True
        if name == "ep-set":
            _save_endpoint(address)
        else:
            _settings_path().unlink(missing_ok=True)
    except (OSError, ValueError):
        report(f"{name} 失败，无法读取或更新服务发现地址设置。")
        return True
    report("服务发现地址已保存，正在重启。" if name == "ep-set" else "已恢复默认服务发现地址，正在重启。")
    restart()
    return True
