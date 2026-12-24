#!/usr/bin/env python3
from __future__ import annotations
"""Cross-platform peripheral enumeration, stable device keys, and safe fallback.

Zero third-party dependencies beyond the simulator's existing runtime:
- Windows cameras: ctypes DirectShow COM (ole32.dll / oleaut32.dll)
- macOS cameras: ffmpeg -f avfoundation -list_devices true
- Audio (Windows WASAPI / MME fallback, macOS Core Audio): existing sounddevice
"""

import ctypes
from dataclasses import dataclass
import re
import shutil
import subprocess
import sys
from typing import Callable, NamedTuple


_MAC_AVFOUNDATION_DEVICE_RE = re.compile(r"\[AVFoundation[^\]]*\]\s+\[(\d+)\]\s+(.+?)\s*$")
_MAC_CAPTURE_SCREEN_RE = re.compile(r"^Capture screen \d+$", re.IGNORECASE)
_LOOPBACK_RE = re.compile(r"\bloopback\b", re.IGNORECASE)
_MME_VIRTUAL_PREFIXES = (
    "microsoft sound mapper",
    "primary sound",
)

# DirectShow / COM constants for Windows camera enumeration.
_COINIT_MULTITHREADED = 0x0
_CLSCTX_INPROC_SERVER = 0x1
_S_OK = 0
_S_FALSE = 1
_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106 signed 32-bit
_VT_BSTR = 8

_CLSID_SYSTEM_DEVICE_ENUM = "{62BE5D10-60EB-11d0-BD3B-00A0C911CE86}"
_IID_ICREATE_DEV_ENUM = "{29840822-5B84-11D0-BD3B-00A0C911CE86}"
_CLSID_VIDEO_INPUT_DEVICE_CATEGORY = "{860BB310-5D01-11d0-BD3B-00A0C911CE86}"
_IID_IPROPERTY_BAG = "{55272A00-42CB-11CE-8135-00AA004BB851}"


@dataclass(frozen=True)
class MediaDevice:
    key: str
    name: str
    display_name: str
    index: int
    hostapi: str
    is_default: bool = False

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "name": self.name,
            "display_name": self.display_name,
            "index": self.index,
            "hostapi": self.hostapi,
            "is_default": self.is_default,
        }


class AudioDevices(NamedTuple):
    mics: list[MediaDevice]
    speakers: list[MediaDevice]


class ResolvedDevice(NamedTuple):
    device: MediaDevice | None
    used_default: bool
    fallback_reason: str = ""


def _hostapi_slug(hostapi_name: str) -> str:
    lower = (hostapi_name or "").lower()
    if "wasapi" in lower:
        return "wasapi"
    if "mme" in lower or "windows multi" in lower:
        return "mme"
    if "core audio" in lower or "coreaudio" in lower:
        return "coreaudio"
    slug = re.sub(r"[^a-z0-9]+", "_", lower).strip("_")
    return slug or "audio"


def _is_wasapi_api(api_name: str) -> bool:
    return "wasapi" in (api_name or "").lower()


def _is_mme_api(api_name: str) -> bool:
    lower = (api_name or "").lower()
    return "mme" in lower or "windows multi" in lower


def _is_coreaudio_api(api_name: str) -> bool:
    lower = (api_name or "").lower()
    return "core audio" in lower or "coreaudio" in lower


def _is_mme_virtual_alias(name: str) -> bool:
    lower = (name or "").strip().lower()
    return any(lower.startswith(prefix) for prefix in _MME_VIRTUAL_PREFIXES)


def _is_loopback_endpoint(info: dict) -> bool:
    if info.get("is_loopback"):
        return True
    name = str(info.get("name") or "")
    return bool(_LOOPBACK_RE.search(name))


def _dedupe_display_name(name: str, occurrence: int) -> str:
    return name if occurrence == 0 else f"{name} #{occurrence + 1}"


def _build_audio_list(
    devices: list[dict],
    apis: list[dict],
    allowed_api_indices: set[int],
    want_input: bool,
    *,
    default_index: int | None,
    filter_mme_aliases: bool = False,
    filter_loopback: bool = False,
) -> list[MediaDevice]:
    ch_key = "max_input_channels" if want_input else "max_output_channels"
    occurrences: dict[str, int] = {}
    result: list[MediaDevice] = []
    for index, info in enumerate(devices):
        api_idx = info.get("hostapi")
        if api_idx not in allowed_api_indices:
            continue
        if int(info.get(ch_key) or 0) <= 0:
            continue
        name = str(info.get("name") or "").strip()
        if not name:
            continue
        if filter_mme_aliases and _is_mme_virtual_alias(name):
            continue
        if filter_loopback and _is_loopback_endpoint(info):
            continue
        hostapi_name = str(apis[api_idx].get("name") or "")
        occ = occurrences.get(name, 0)
        occurrences[name] = occ + 1
        key = f"{_hostapi_slug(hostapi_name)}::{name}::{occ}"
        result.append(MediaDevice(
            key=key,
            name=name,
            display_name=_dedupe_display_name(name, occ),
            index=index,
            hostapi=hostapi_name,
            is_default=(index == default_index),
        ))
    return result


def _default_index_for_apis(
    apis: list[dict],
    api_indices: list[int],
    want_input: bool,
    sd_default_index: int | None,
    candidate_indices: set[int],
) -> int | None:
    default_key = "default_input_device" if want_input else "default_output_device"
    for api_idx in api_indices:
        candidate = apis[api_idx].get(default_key, -1)
        if isinstance(candidate, int) and candidate in candidate_indices:
            return candidate
    if isinstance(sd_default_index, int) and sd_default_index in candidate_indices:
        return sd_default_index
    return None


def _enumerate_audio_direction(
    devices: list[dict],
    apis: list[dict],
    platform: str,
    want_input: bool,
    sd_default_index: int | None,
) -> list[MediaDevice]:
    if platform == "win32":
        wasapi_apis = [i for i, a in enumerate(apis) if _is_wasapi_api(a.get("name", ""))]
        if wasapi_apis:
            raw = _build_audio_list(
                devices, apis, set(wasapi_apis), want_input,
                default_index=None, filter_loopback=True,
            )
            if raw:
                default_idx = _default_index_for_apis(
                    apis, wasapi_apis, want_input, sd_default_index,
                    {d.index for d in raw},
                )
                return [
                    MediaDevice(d.key, d.name, d.display_name, d.index, d.hostapi,
                                is_default=(d.index == default_idx))
                    for d in raw
                ]
        mme_apis = [i for i, a in enumerate(apis) if _is_mme_api(a.get("name", ""))]
        if mme_apis:
            raw = _build_audio_list(
                devices, apis, set(mme_apis), want_input,
                default_index=None, filter_mme_aliases=True,
            )
            if raw:
                default_idx = _default_index_for_apis(
                    apis, mme_apis, want_input, sd_default_index,
                    {d.index for d in raw},
                )
                return [
                    MediaDevice(d.key, d.name, d.display_name, d.index, d.hostapi,
                                is_default=(d.index == default_idx))
                    for d in raw
                ]
        return []

    if platform == "darwin":
        core_apis = [i for i, a in enumerate(apis) if _is_coreaudio_api(a.get("name", ""))]
        selected_apis = core_apis or list(range(len(apis)))
        if not selected_apis:
            return []
        raw = _build_audio_list(
            devices, apis, set(selected_apis), want_input,
            default_index=None,
        )
        if not raw:
            return []
        default_idx = _default_index_for_apis(
            apis, selected_apis, want_input, sd_default_index,
            {d.index for d in raw},
        )
        return [
            MediaDevice(d.key, d.name, d.display_name, d.index, d.hostapi,
                        is_default=(d.index == default_idx))
            for d in raw
        ]

    return []


def list_audio_devices(*, platform: str | None = None, sd_module=None) -> AudioDevices:
    """Enumerate usable microphones and speakers for the current host platform."""
    target_platform = sys.platform if platform is None else platform
    if target_platform not in ("win32", "darwin"):
        return AudioDevices([], [])
    if sd_module is None:
        try:
            import sounddevice as sd_module
        except Exception:
            return AudioDevices([], [])
    try:
        devices = list(sd_module.query_devices())
        apis = list(sd_module.query_hostapis())
        default_pair = getattr(getattr(sd_module, "default", None), "device", (None, None))
        default_in = default_pair[0] if isinstance(default_pair, (list, tuple)) and len(default_pair) > 0 else None
        default_out = default_pair[1] if isinstance(default_pair, (list, tuple)) and len(default_pair) > 1 else None
    except Exception:
        return AudioDevices([], [])

    mics = _enumerate_audio_direction(devices, apis, target_platform, True, default_in)
    speakers = _enumerate_audio_direction(devices, apis, target_platform, False, default_out)
    return AudioDevices(mics, speakers)


def refresh_portaudio(sd_module=None) -> bool:
    """Safely reinitialize PortAudio so hot-plugged devices appear in this process."""
    if sd_module is None:
        try:
            import sounddevice as sd_module
        except Exception:
            return False
    terminate = getattr(sd_module, "_terminate", None)
    initialize = getattr(sd_module, "_initialize", None)
    if not callable(terminate) or not callable(initialize):
        return False
    try:
        terminate()
        initialize()
        return True
    except Exception:
        return False


def _enumerate_windows_dshow_raw() -> list[tuple[str, str]]:
    """Return [(FriendlyName, DevicePath), ...] in exact DirectShow / CAP_DSHOW order."""
    if not hasattr(ctypes, "WINFUNCTYPE"):
        return []

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", ctypes.c_uint32),
            ("Data2", ctypes.c_uint16),
            ("Data3", ctypes.c_uint16),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _VARIANT(ctypes.Structure):
        _fields_ = [
            ("vt", ctypes.c_ushort),
            ("wReserved1", ctypes.c_ushort),
            ("wReserved2", ctypes.c_ushort),
            ("wReserved3", ctypes.c_ushort),
            ("val", ctypes.c_void_p),
            ("pad", ctypes.c_void_p),
        ]

    ole32 = ctypes.windll.ole32
    oleaut32 = ctypes.windll.oleaut32

    ole32.CLSIDFromString.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(_GUID)]
    ole32.CLSIDFromString.restype = ctypes.c_long
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.c_uint32,
        ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    oleaut32.VariantInit.argtypes = [ctypes.POINTER(_VARIANT)]
    oleaut32.VariantInit.restype = None
    oleaut32.VariantClear.argtypes = [ctypes.POINTER(_VARIANT)]
    oleaut32.VariantClear.restype = ctypes.c_long

    def _guid(text: str) -> _GUID:
        guid = _GUID()
        hr_guid = ole32.CLSIDFromString(text, ctypes.byref(guid))
        if hr_guid < 0:
            raise OSError(f"CLSIDFromString failed: {hr_guid:#x}")
        return guid

    def _vtable(ptr: ctypes.c_void_p, index: int, proto):
        vtable_ptr = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return proto(vtable_ptr[index])

    release_proto = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)
    create_enum_proto = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32,
    )
    next_proto = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_ulong),
    )
    bind_storage_proto = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p),
    )
    prop_read_proto = ctypes.WINFUNCTYPE(
        ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p,
        ctypes.POINTER(_VARIANT), ctypes.c_void_p,
    )

    def _release(ptr: ctypes.c_void_p) -> None:
        if ptr and ptr.value:
            _vtable(ptr, 2, release_proto)(ptr)

    def _read_prop_str(prop_bag: ctypes.c_void_p, prop_name: str) -> str:
        var = _VARIANT()
        oleaut32.VariantInit(ctypes.byref(var))
        try:
            hr_read = _vtable(prop_bag, 3, prop_read_proto)(prop_bag, prop_name, ctypes.byref(var), None)
            if hr_read == _S_OK and var.vt == _VT_BSTR and var.val:
                return ctypes.wstring_at(var.val).strip()
            return ""
        finally:
            oleaut32.VariantClear(ctypes.byref(var))

    hr_init = ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
    should_uninit = hr_init in (_S_OK, _S_FALSE)
    if hr_init < 0 and hr_init != _RPC_E_CHANGED_MODE:
        return []

    dev_enum = ctypes.c_void_p()
    enum_moniker = ctypes.c_void_p()
    results: list[tuple[str, str]] = []
    try:
        clsid_sys = _guid(_CLSID_SYSTEM_DEVICE_ENUM)
        iid_create = _guid(_IID_ICREATE_DEV_ENUM)
        clsid_cat = _guid(_CLSID_VIDEO_INPUT_DEVICE_CATEGORY)
        iid_bag = _guid(_IID_IPROPERTY_BAG)

        hr = ole32.CoCreateInstance(
            ctypes.byref(clsid_sys), None, _CLSCTX_INPROC_SERVER,
            ctypes.byref(iid_create), ctypes.byref(dev_enum),
        )
        if hr < 0 or not dev_enum.value:
            return []

        hr = _vtable(dev_enum, 3, create_enum_proto)(
            dev_enum, ctypes.byref(clsid_cat), ctypes.byref(enum_moniker), 0,
        )
        if hr != _S_OK or not enum_moniker.value:
            return []

        next_fn = _vtable(enum_moniker, 3, next_proto)
        while True:
            moniker = ctypes.c_void_p()
            fetched = ctypes.c_ulong(0)
            hr = next_fn(enum_moniker, 1, ctypes.byref(moniker), ctypes.byref(fetched))
            if hr != _S_OK or fetched.value == 0 or not moniker.value:
                break
            prop_bag = ctypes.c_void_p()
            try:
                hr_bind = _vtable(moniker, 9, bind_storage_proto)(
                    moniker, None, None, ctypes.byref(iid_bag), ctypes.byref(prop_bag),
                )
                friendly = ""
                device_path = ""
                if hr_bind >= 0 and prop_bag.value:
                    friendly = _read_prop_str(prop_bag, "FriendlyName")
                    device_path = _read_prop_str(prop_bag, "DevicePath")
                results.append((friendly, device_path))
            finally:
                _release(prop_bag)
                _release(moniker)
        return results
    finally:
        _release(enum_moniker)
        _release(dev_enum)
        if should_uninit:
            ole32.CoUninitialize()


def _cameras_from_windows_raw(entries: list[tuple[str, str]]) -> list[MediaDevice]:
    name_counts: dict[str, int] = {}
    path_counts: dict[str, int] = {}
    cameras: list[MediaDevice] = []
    for index, (friendly_name, device_path) in enumerate(entries):
        name = (friendly_name or "").strip() or f"Camera {index}"
        name_occ = name_counts.get(name, 0)
        name_counts[name] = name_occ + 1
        path = (device_path or "").strip()
        if path:
            path_occ = path_counts.get(path, 0)
            path_counts[path] = path_occ + 1
            key = f"dshow::{path}" if path_occ == 0 else f"dshow::{path}::{path_occ}"
        else:
            key = f"dshow-name::{name}::{name_occ}"
        cameras.append(MediaDevice(
            key=key,
            name=name,
            display_name=_dedupe_display_name(name, name_occ),
            index=index,
            hostapi="DirectShow",
            is_default=(index == 0),
        ))
    return cameras


def parse_macos_avfoundation_cameras(output: str) -> list[MediaDevice]:
    """Parse `ffmpeg -f avfoundation -list_devices true` output into real cameras only."""
    in_video_section = False
    raw_entries: list[tuple[int, str]] = []
    for line in (output or "").splitlines():
        if "AVFoundation video devices:" in line:
            in_video_section = True
            continue
        if "AVFoundation audio devices:" in line:
            in_video_section = False
            continue
        if not in_video_section:
            continue
        match = _MAC_AVFOUNDATION_DEVICE_RE.search(line)
        if not match:
            continue
        index = int(match.group(1))
        name = match.group(2).strip()
        if not name or _MAC_CAPTURE_SCREEN_RE.match(name):
            continue
        raw_entries.append((index, name))

    if not raw_entries:
        return []

    default_index = 0 if any(idx == 0 for idx, _ in raw_entries) else raw_entries[0][0]
    occurrences: dict[str, int] = {}
    cameras: list[MediaDevice] = []
    for index, name in raw_entries:
        occ = occurrences.get(name, 0)
        occurrences[name] = occ + 1
        cameras.append(MediaDevice(
            key=f"avfoundation::{name}::{occ}",
            name=name,
            display_name=_dedupe_display_name(name, occ),
            index=index,
            hostapi="AVFoundation",
            is_default=(index == default_index),
        ))
    return cameras


def _list_macos_cameras(*, ffmpeg_path: str | None = None, timeout: float = 3.0) -> list[MediaDevice]:
    ffmpeg = ffmpeg_path or shutil.which("ffmpeg")
    if not ffmpeg:
        return []
    try:
        proc = subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-f", "avfoundation",
             "-list_devices", "true", "-i", ""],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    combined = (
        proc.stderr.decode("utf-8", errors="replace")
        + "\n"
        + proc.stdout.decode("utf-8", errors="replace")
    )
    return parse_macos_avfoundation_cameras(combined)


def list_cameras(*, platform: str | None = None, timeout: float = 3.0) -> list[MediaDevice]:
    """Enumerate usable cameras without opening hardware or triggering noisy stderr."""
    target_platform = sys.platform if platform is None else platform
    try:
        if target_platform == "win32":
            return _cameras_from_windows_raw(_enumerate_windows_dshow_raw())
        if target_platform == "darwin":
            return _list_macos_cameras(timeout=timeout)
    except Exception:
        return []
    return []


def default_device(devices: list[MediaDevice]) -> MediaDevice | None:
    if not devices:
        return None
    for item in devices:
        if item.is_default:
            return item
    return devices[0]


def resolve_saved_device(
    saved_key: str | None,
    devices: list[MediaDevice],
    *,
    kind_label: str = "外设",
    log: Callable[[str], None] | None = None,
) -> ResolvedDevice:
    """Resolve a persisted device key against the live device list with safe fallback."""
    fallback = default_device(devices)
    key = (saved_key or "").strip()
    if not key:
        return ResolvedDevice(fallback, used_default=True, fallback_reason="")
    if len(devices) <= 1:
        reason = "single_device" if (fallback is None or fallback.key != key) else ""
        return ResolvedDevice(fallback, used_default=True, fallback_reason=reason)
    for item in devices:
        if item.key == key:
            return ResolvedDevice(item, used_default=False, fallback_reason="")
    if callable(log):
        target = fallback.display_name if fallback is not None else "系统默认"
        log(f"[media_devices] 已保存的{kind_label}不可用（可能已断开），自动回退为系统默认：{target}")
    return ResolvedDevice(fallback, used_default=True, fallback_reason="not_found")


def probe_devices_payload(*, platform: str | None = None, sd_module=None) -> dict:
    """Build JSON-serializable snapshot of all cameras, microphones, and speakers."""
    cameras = list_cameras(platform=platform)
    audio = list_audio_devices(platform=platform, sd_module=sd_module)
    default_cam = default_device(cameras)
    default_mic = default_device(audio.mics)
    default_spk = default_device(audio.speakers)
    return {
        "cameras": [d.to_dict() for d in cameras],
        "mics": [d.to_dict() for d in audio.mics],
        "speakers": [d.to_dict() for d in audio.speakers],
        "defaults": {
            "camera": default_cam.to_dict() if default_cam else None,
            "mic": default_mic.to_dict() if default_mic else None,
            "speaker": default_spk.to_dict() if default_spk else None,
        },
    }


def resolve_audio_output_index(
    speaker_spec: int | str | None,
    *,
    platform: str | None = None,
    sd_module=None,
    refresh_on_miss: bool = True,
) -> int | None:
    """Resolve a speaker key/index to a PortAudio output index, refreshing once on miss."""
    if speaker_spec is None or speaker_spec == "":
        return None
    if isinstance(speaker_spec, int):
        return speaker_spec
    key = str(speaker_spec).strip()
    if not key:
        return None
    speakers = list_audio_devices(platform=platform, sd_module=sd_module).speakers
    for item in speakers:
        if item.key == key:
            return item.index
    if refresh_on_miss and refresh_portaudio(sd_module=sd_module):
        speakers = list_audio_devices(platform=platform, sd_module=sd_module).speakers
        for item in speakers:
            if item.key == key:
                return item.index
    return None


def print_cameras(*, platform: str | None = None) -> None:
    target_platform = sys.platform if platform is None else platform
    if target_platform.startswith("linux"):
        print("[camera] Linux 暂不支持本机摄像头枚举与采集，运行模拟器时默认使用模拟视频文件")
        return
    cameras = list_cameras(platform=target_platform)
    print("[camera] 摄像头设备（编号用于 --camera-index）")
    if not cameras:
        print("[camera] 未发现可用摄像头，请连接设备或检查系统相机权限后重试")
        return
    for cam in cameras:
        marker = "（默认）" if cam.is_default else ""
        print(f"[{cam.index}] {cam.display_name} / {cam.hostapi}{marker}")
