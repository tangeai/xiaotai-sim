#!/usr/bin/env python3
"""Secure local persistence for simulated device credentials."""

import json
import os
import shlex
import tempfile

from app_paths import user_data_dir


def get_creds_file(creds_file: str = "") -> str:
    return creds_file or str(user_data_dir() / "device_creds.json")


def credentials_are_paired(device_id: str, device_key: str) -> bool:
    return bool(device_id) == bool(device_key)


def load_saved_creds(creds_file: str = ""):
    """Return (device_id, device_key), or empty strings when unavailable."""
    device_id, device_key, _, _ = load_saved_identity(creds_file)
    return device_id, device_key


def load_saved_identity(creds_file: str = "") -> tuple[str, str, str, bool]:
    """Load credentials and optional serial provisioning settings."""
    path = get_creds_file(creds_file)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            device_id, device_key, client_id = (
                data.get(name, "") for name in ("device_id", "device_key", "client_id")
            )
            if isinstance(device_id, str) and isinstance(device_key, str) and credentials_are_paired(device_id, device_key):
                return (device_id, device_key, client_id if isinstance(client_id, str) else "",
                        data.get("serial_override") is True)
    except (ValueError, OSError):
        pass
    return "", "", "", False


def save_creds(device_id: str, device_key: str, creds_file: str = "", *,
               client_id: str = "", serial_override: bool = False) -> bool:
    """Atomically save credentials with owner-only permissions."""
    path = get_creds_file(creds_file)
    tmp_path = ""
    try:
        parent = os.path.dirname(os.path.abspath(path))
        os.makedirs(parent, mode=0o700, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=parent, prefix=".device-creds-",
                                         delete=False) as f:
            tmp_path = f.name
            # os.fchmod is unavailable on Windows. chmod is the portable
            # best-effort fallback (Windows ultimately uses filesystem ACLs).
            fchmod = getattr(os, "fchmod", None)
            if callable(fchmod):
                fchmod(f.fileno(), 0o600)
            else:
                os.chmod(tmp_path, 0o600)
            data = {"device_id": device_id, "device_key": device_key}
            if serial_override:
                data.update(client_id=client_id, serial_override=True)
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
        os.chmod(path, 0o600)
        if os.name == "posix":
            directory_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        print(f"\033[0;32m[device]\033[0m 凭证已保存到 {path}")
        return True
    except OSError as e:
        print(f"\033[1;33m[device]\033[0m 保存凭证失败: {e}")
        return False
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


def parse_credentials_command(line) -> tuple[str, str, str]:
    name = line.split(maxsplit=1)[0].lower()
    try:
        arguments = shlex.split(line)[1:]
    except ValueError:
        raise ValueError(f"{name} 参数引号不匹配。") from None
    if name == "tirtc-set" and len(arguments) in (2, 3) and all(arguments):
        device_id, device_key = arguments[:2]
        return device_id, device_key, arguments[2] if len(arguments) == 3 else ""
    if name == "tirtc-clear" and not arguments:
        return "", "", ""
    raise ValueError("用法：tirtc-set <设备 ID> <设备密钥> [client_id] 或 tirtc-clear")


def apply_serial_identity(identity, creds_file, report) -> bool:
    device_id, device_key, client_id = identity
    if not save_creds(device_id, device_key, creds_file, client_id=client_id, serial_override=True):
        report("无法保存设备凭证设置。")
        return False
    report("设备凭证已保存。" if device_id else "本机绑定凭证已清除。")
    return True
