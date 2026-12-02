import os
import sys
from importlib.metadata import distribution
from pathlib import Path

from PyInstaller.utils.hooks import copy_metadata

root = Path(SPECPATH).resolve().parent
source = root / "device-sim-py"
name = "XiaoTai-Sim"
is_windows = sys.platform == "win32"
platform_dir = "windows-x86_64" if is_windows else "macos-arm64"
sys.path.insert(0, str(source))
from sdk_version import DEFAULT_SDK_VERSION

sdk_lib = Path(platform_dir) / DEFAULT_SDK_VERSION / "lib"
libraries = ("libTiRTC.dll", "webrtc.dll") if is_windows else ("libTiRTC.dylib", "libtgrtc.dylib")
binaries = [(str(root / "sdk" / sdk_lib / library), sdk_lib.as_posix()) for library in libraries]
datas = [(str(root / "assets" / asset), "assets") for asset in ("audio.g711a", "video.h264", "ai.pcm", "ca-certificates.crt")]
datas += [(str(root / filename), ".") for filename in ("LICENSE", "THIRD_PARTY_NOTICES.md")]
if is_windows:
    opus = distribution("opuslib-next-bundled").locate_file("opuslib_next/_native/opus.dll")
    binaries.append((str(opus), "opuslib_next/_native"))
    datas += copy_metadata("opuslib-next-bundled")
else:
    ffmpeg = Path(os.environ["XIAOTAI_PACKAGE_FFMPEG"])
    binaries.append((str(ffmpeg), "bin"))
    datas.append((str(ffmpeg.parent / "COPYING.LGPLv2.1"), "licenses/ffmpeg"))

a = Analysis(
    [str(source / "device_sim_main.py")],
    pathex=[str(source)],
    binaries=binaries,
    datas=datas,
    hiddenimports=["av", "av.video.reformatter", "sounddevice", "soxr", "PIL._tkinter_finder"],
)
pyz = PYZ(a.pure)
gui = EXE(pyz, a.scripts, [], exclude_binaries=True, name=name, console=False, upx=False)
if is_windows:
    # The worker needs real standard streams even when the desktop launcher has no console.
    worker = EXE(pyz, a.scripts, [], exclude_binaries=True, name=name + "-Worker", console=True, upx=False)
    collect = COLLECT(gui, worker, a.binaries, a.datas, upx=False, name=name)
else:
    collect = COLLECT(gui, a.binaries, a.datas, upx=False, name=name)
    app = BUNDLE(
        collect, name=name + ".app", icon=None,
        bundle_identifier="ai.tange.xiaotai-sim",
        version="1.0.0",
        info_plist={
            "NSCameraUsageDescription": "小钛设备模拟器使用相机发送实时视频。",
            "NSMicrophoneUsageDescription": "小钛设备模拟器使用麦克风采集设备音频。",
        },
    )
