#!/usr/bin/env python3
"""Build and smoke-test a Windows x64 or macOS arm64 desktop ZIP natively."""

import argparse
import hashlib
from importlib.util import find_spec
import json
import os
from pathlib import Path
import platform
import plistlib
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "device-sim-py"))
from sim_version import DEVICE_SIM_VERSION

NAME = "XiaoTai-Sim"
PACKAGING_GUIDE = "https://github.com/tangeai/xiaotai-sim/blob/main/device-sim-py/README.md#打包桌面程序"
BUILD_REQUIREMENTS = ROOT / "device-sim-py" / "requirements-desktop-build.txt"
FFMPEG_COMMIT = "1c28c14f778a167936fe5e026e07b17223db39e5"
XIAOTAI_REPO = "https://github.com/tangeai/xiaotai.git"
XIAOTAI_COMMIT = "b7e5ad1976d3cd94998a61b47883a5f734b2861b"
SPEEXDSP_VERSION = "1.2.1-2"
SPEEXDSP_URL = (
    "https://mirror.msys2.org/mingw/ucrt64/"
    f"mingw-w64-ucrt-x86_64-speexdsp-{SPEEXDSP_VERSION}-any.pkg.tar.zst"
)
SPEEXDSP_SHA256 = "397f3e3b7922cc7016c965ba42a67c22372ab8e0c4c144eddd26092a562acbf8"


def windows_speexdsp(work: Path) -> tuple[Path, Path]:
    vcpkg = os.environ.get("VCPKG_ROOT") or os.environ.get("VCPKG_INSTALLATION_ROOT")
    if not vcpkg and (vcpkg_exe := shutil.which("vcpkg.exe")):
        vcpkg = Path(vcpkg_exe).resolve().parent
    if vcpkg:
        native = Path(vcpkg).resolve() / "installed" / "x64-windows"
        dll = native / "bin" / "libspeexdsp.dll"
        license_file = native / "share" / "speexdsp" / "copyright"
        if dll.is_file() and license_file.is_file():
            return dll, license_file

    cache = work / f"msys2-speexdsp-{SPEEXDSP_VERSION}"
    dll = cache / "libspeexdsp.dll"
    license_file = cache / "LICENSE"
    if dll.is_file() and license_file.is_file():
        return dll, license_file

    print(f"Downloading SpeexDSP {SPEEXDSP_VERSION} for Windows x64 from MSYS2", flush=True)
    tar = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tar.exe"
    with TemporaryDirectory(dir=work) as tmp:
        staging = Path(tmp)
        archive = staging / "speexdsp.pkg.tar.zst"
        with urlopen(SPEEXDSP_URL, timeout=30) as response:
            content = response.read()
        if hashlib.sha256(content).hexdigest() != SPEEXDSP_SHA256:
            raise ValueError("MSYS2 SpeexDSP archive SHA-256 mismatch")
        archive.write_bytes(content)
        for member, target in (
            ("ucrt64/bin/libspeexdsp-1.dll", dll),
            ("ucrt64/share/licenses/speexdsp/LICENSE", license_file),
        ):
            data = subprocess.check_output([str(tar), "-xOf", str(archive), member])
            if not data:
                raise ValueError(f"Empty SpeexDSP archive member: {member}")
            (staging / target.name).write_bytes(data)
        cache.mkdir(exist_ok=True)
        (staging / dll.name).replace(dll)
        (staging / license_file.name).replace(license_file)
    return dll, license_file


def mac_ffmpeg(work: Path, artifacts: Path) -> Path:
    source = work / "ffmpeg"
    if not source.exists():
        subprocess.run([
            "git", "clone", "--depth", "1", "--branch", "n8.0.2",
            "https://github.com/FFmpeg/FFmpeg.git", str(source),
        ], check=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    if revision != FFMPEG_COMMIT or subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=no"], cwd=source, text=True
    ).strip():
        raise SystemExit("FFmpeg checkout does not match the expected source")
    build = work / "ffmpeg-build"
    build.mkdir(exist_ok=True)
    # FFmpeg accepts src/configure even when the checkout path contains spaces.
    source_link = build / "src"
    if not source_link.exists() and not source_link.is_symlink():
        source_link.symlink_to(Path("..") / source.name, target_is_directory=True)
    if source_link.resolve() != source:
        raise SystemExit(f"Unexpected FFmpeg source link at {source_link}. Move {build} aside and retry.")
    flags = [
        "--disable-autodetect", "--disable-doc", "--disable-debug",
        "--disable-ffplay", "--disable-ffprobe", "--disable-network",
        "--enable-avfoundation", "--enable-videotoolbox",
    ]
    subprocess.run(["src/configure", *flags], cwd=build, check=True)
    subprocess.run(["make", "-j", str(os.cpu_count() or 2), "ffmpeg"], cwd=build, check=True)
    shutil.copyfile(source / "COPYING.LGPLv2.1", build / "COPYING.LGPLv2.1")
    # Include the exact corresponding source and the build recipe with the test artifact.
    subprocess.run([
        "git", "archive", "--format=tar.gz", "--prefix=ffmpeg-8.0.2/",
        f"--output={artifacts / 'FFmpeg-8.0.2-source.tar.gz'}", revision,
    ], cwd=source, check=True)
    (artifacts / "FFmpeg-build.txt").write_text(
        "FFmpeg 8.0.2, LGPL 2.1 or later\n"
        "Source: https://github.com/FFmpeg/FFmpeg\n"
        f"Revision: {revision}\n"
        f"Configure: {' '.join(flags)}\nMake: make ffmpeg\n"
        "The license is also included in the application bundle.\n",
        encoding="utf-8",
    )
    return build / "ffmpeg"


def mac_audio_library(formula: str, library: str) -> tuple[Path, Path]:
    try:
        prefix = Path(subprocess.check_output(
            ["brew", "--prefix", "--installed", formula], text=True,
        ).strip())
    except FileNotFoundError as exc:
        raise ValueError("Install Apple Silicon Homebrew and make brew available on PATH.") from exc
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"Install {formula} with brew install {formula}.") from exc

    dylib = prefix / "lib" / library
    if not dylib.is_file():
        raise ValueError(f"Missing {dylib}. Check that you are using Apple Silicon Homebrew.")
    if subprocess.run(
        ["/usr/bin/xcrun", "lipo", str(dylib), "-verify_arch", "arm64"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode:
        raise ValueError(f"{dylib} is not usable as an arm64 library. Check your Homebrew installation.")
    for filename in ("COPYING", "LICENSE"):
        license_file = prefix / filename
        if license_file.is_file():
            return dylib, license_file
    raise ValueError(f"Missing COPYING or LICENSE in {prefix}. Try brew reinstall {formula}.")


def prepare_lua_runtime(work: Path, explicit_root: Path | None) -> tuple[Path, Path, Path, str]:
    import lua_runtime as lr

    env_root = os.environ.get("XIAOTAI_SOURCE_ROOT")
    candidates = [p for p in (explicit_root, Path(env_root) if env_root else None, ROOT.parent / "xiaotai") if p]
    source = next((p.resolve() for p in candidates if (p / "product" / "src" / "xiaotai_lua_app.c").is_file()), None)
    if source is None:
        source = work / "xiaotai"
        if not source.exists():
            subprocess.run(["git", "init", str(source)], check=True)
            subprocess.run(["git", "remote", "add", "origin", XIAOTAI_REPO], cwd=source, check=True)
        subprocess.run(["git", "fetch", "--depth", "1", "origin", XIAOTAI_COMMIT], cwd=source, check=True)
        subprocess.run(["git", "checkout", "--detach", XIAOTAI_COMMIT], cwd=source, check=True)

    revision = "未知"
    try:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
        dirty = subprocess.check_output(
            ["git", "status", "--porcelain", "--untracked-files=no"], cwd=source, text=True,
        ).strip()
        revision = f"{commit}（含未提交改动）" if dirty else commit
    except (OSError, subprocess.CalledProcessError):
        pass

    business, spk1 = lr.prepare_aquarium_assets(source, work / "lua-assets")
    staged_business = work / "aquarium_business.lua"
    staged_spk1 = work / "aquarium.spk1"
    shutil.copyfile(business, staged_business)
    shutil.copyfile(spk1, staged_spk1)
    host_lib = work / f"lua-host{lr.shared_library_extension()}"
    lr.compile_host_library(source, host_lib)
    return host_lib, staged_business, staged_spk1, revision


def package_version(platform_label: str, lua_revision: str = "") -> str:
    revision = "未知"
    try:
        prefix, _, commit = subprocess.check_output(
            ["git", "rev-parse", "--show-prefix", "HEAD"], cwd=ROOT,
            stderr=subprocess.DEVNULL,
        ).partition(b"\n")
        if not prefix.rstrip(b"\r") and commit.strip():
            status = subprocess.check_output(
                ["git", "status", "--porcelain", "--untracked-files=normal"], cwd=ROOT,
                stderr=subprocess.DEVNULL,
            )
            revision = commit.strip().decode("ascii")
            if status:
                revision += "（含未提交改动）"
    except (OSError, subprocess.CalledProcessError):
        pass
    lines = [
        f"小钛设备模拟器（{NAME}）",
        f"版本：{DEVICE_SIM_VERSION}",
        f"平台：{platform_label}",
        f"源码提交：{revision}",
    ]
    if lua_revision:
        lines.append(f"Lua 宿主来源：{XIAOTAI_REPO} @ {lua_revision}")
    return "\n".join(lines) + "\n"


def archive_desktop(app: Path, zip_path: Path, version_text: str, is_windows: bool) -> None:
    with TemporaryDirectory(dir=zip_path.parent) as tmp:
        archive = Path(tmp) / zip_path.name
        if is_windows:
            shutil.make_archive(str(archive.with_suffix("")), "zip", app.parent, app.name)
        else:
            subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)
            subprocess.run([
                "ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app), str(archive),
            ], check=True)
        with ZipFile(archive, "a") as package:
            package.writestr("VERSION.txt", version_text)
        archive.replace(zip_path)


def macos_entitlements(path: Path) -> dict:
    contents = subprocess.check_output(
        ["codesign", "-d", "--xml", "--entitlements", "-", str(path)], stderr=subprocess.PIPE,
    )
    return plistlib.loads(contents) if contents else {}


def verify_macos_permissions(app: Path) -> None:
    with (app / "Contents" / "Info.plist").open("rb") as file:
        info = plistlib.load(file)
    for key in ("NSCameraUsageDescription", "NSMicrophoneUsageDescription", "NSLocalNetworkUsageDescription"):
        description = info.get(key)
        if not isinstance(description, str) or not description.strip():
            raise SystemExit(f"Packaged app is missing required usage description: {key}")
    entitlements = macos_entitlements(app)
    for key in ("com.apple.security.device.camera", "com.apple.security.device.audio-input"):
        if entitlements.get(key) is not True:
            raise SystemExit(f"Packaged app is missing required entitlement: {key}")
    ffmpeg = app / "Contents" / "Frameworks" / "bin" / "ffmpeg"
    if macos_entitlements(ffmpeg).get("com.apple.security.device.camera") is not True:
        raise SystemExit("Packaged FFmpeg is missing the camera entitlement")


def notarize_macos(app: Path, keychain: str) -> None:
    with TemporaryDirectory() as tmp:
        submission = Path(tmp) / "notarization.zip"
        subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)
        subprocess.run([
            "ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app), str(submission),
        ], check=True)
        result = subprocess.check_output([
            "xcrun", "notarytool", "submit", str(submission), "--wait", "--timeout", "25m",
            "--keychain", keychain, "--keychain-profile", "xiaotai-sim-ci", "--output-format", "json",
        ], text=True)
        status = json.loads(result).get("status")
        if status != "Accepted":
            raise SystemExit(f"Apple notarization did not succeed: {result}")
    subprocess.run(["xcrun", "stapler", "staple", str(app)], check=True)
    subprocess.run(["xcrun", "stapler", "validate", str(app)], check=True)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=f"Build setup: {PACKAGING_GUIDE}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    parser.add_argument("--xiaotai-root", type=Path, help="path to a local xiaotai checkout for building the Lua host")
    parser.add_argument("--verify-macos-app", type=Path, help="check the signature and permissions of an extracted macOS app")
    args = parser.parse_args()
    if args.verify_macos_app is not None:
        if sys.platform != "darwin":
            parser.error("--verify-macos-app requires macOS")
        subprocess.run(["codesign", "--verify", "--deep", "--strict", str(args.verify_macos_app)], check=True)
        verify_macos_permissions(args.verify_macos_app)
        return
    is_windows = sys.platform == "win32"
    machine = platform.machine().lower()
    if is_windows and machine in ("amd64", "x86_64") and sys.maxsize > 2**32:
        target = "Windows-x64"
        platform_label = "Windows x64"
    elif sys.platform == "darwin" and machine in ("arm64", "aarch64"):
        target = "macOS-arm64"
        platform_label = "macOS（Apple 芯片）"
    else:
        parser.error(f"Use native 64-bit Python on Windows x64 or Apple Silicon macOS. See {PACKAGING_GUIDE}")
    if sys.version_info < (3, 11):
        parser.error(f"Desktop packaging needs Python 3.11 or newer. Use Python 3.12 as in CI. See {PACKAGING_GUIDE}")
    if find_spec("PyInstaller") is None:
        command = f'"{sys.executable}" -m pip install -r "{BUILD_REQUIREMENTS}"'
        launcher = "& " if is_windows else ""
        parser.error(f"Install the desktop build dependencies in this Python environment. Run {launcher}{command}")
    if not is_windows and subprocess.run(
        ["/usr/bin/xcrun", "--find", "clang"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode:
        parser.error(f"Install Xcode Command Line Tools with xcode-select --install. See {PACKAGING_GUIDE}")

    artifacts = args.output_dir.resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    work = ROOT / "build" / "desktop-package" / target
    work.mkdir(parents=True, exist_ok=True)
    dist = work / "bundle"
    lua_host, lua_business, lua_spk1, lua_revision = prepare_lua_runtime(work, args.xiaotai_root)
    version_text = package_version(platform_label, lua_revision=lua_revision)
    env = os.environ.copy()
    env["XIAOTAI_PACKAGE_LUA_HOST"] = str(lua_host)
    env["XIAOTAI_PACKAGE_LUA_AQUARIUM_BUSINESS"] = str(lua_business)
    env["XIAOTAI_PACKAGE_LUA_AQUARIUM_SPK1"] = str(lua_spk1)
    if is_windows:
        try:
            speex, speex_license = windows_speexdsp(work)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            parser.error(
                f"Could not prepare SpeexDSP from MSYS2: {exc}. "
                "Alternatively install speexdsp:x64-windows with vcpkg and set VCPKG_ROOT."
            )
    else:
        try:
            speex, speex_license = mac_audio_library("speexdsp", "libspeexdsp.1.dylib")
            opus, opus_license = mac_audio_library("opus", "libopus.0.dylib")
        except ValueError as exc:
            parser.error(f"{exc} See {PACKAGING_GUIDE}")
        env["XIAOTAI_PACKAGE_OPUS"] = str(opus)
        env["XIAOTAI_PACKAGE_OPUS_LICENSE"] = str(opus_license)
        env["XIAOTAI_PACKAGE_FFMPEG"] = str(mac_ffmpeg(work, artifacts))
    env["XIAOTAI_PACKAGE_SPEEXDSP"] = str(speex)
    env["XIAOTAI_PACKAGE_SPEEXDSP_LICENSE"] = str(speex_license)

    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--distpath", str(dist), "--workpath", str(work / "pyinstaller"),
        str(ROOT / "scripts" / "desktop-package.spec"),
    ], cwd=ROOT, env=env, check=True)

    app = dist / (NAME if is_windows else f"{NAME}.app")
    worker = app / (f"{NAME}-Worker.exe" if is_windows else f"Contents/MacOS/{NAME}")
    if not is_windows:
        verify_macos_permissions(app)
    smoke_env = {**os.environ, "XIAOTAI_DESKTOP_WORKER": "1", "PYTHONIOENCODING": "utf-8"}
    if is_windows:
        # Exercise the frozen app without DLLs or Python modules from the build environment.
        windows = Path(os.environ["SYSTEMROOT"])
        smoke_env["PATH"] = os.pathsep.join((str(windows / "System32"), str(windows)))
        for key in ("PYTHONPATH", "PYTHONHOME", "LIVEKIT_LIB_PATH", "QT_PLUGIN_PATH",
                    "QT_QPA_PLATFORM_PLUGIN_PATH", "QML_IMPORT_PATH", "QML2_IMPORT_PATH"):
            smoke_env.pop(key, None)
    smoke = subprocess.run(
        [str(worker), "--package-smoke-test"],
        env=smoke_env, cwd=work,
        capture_output=True, encoding="utf-8", errors="replace", timeout=30,
    )
    # Keep the worker's Unicode diagnostics readable on Windows CI and in redirected logs.
    sys.stdout.reconfigure(encoding="utf-8")
    print(smoke.stdout + smoke.stderr, flush=True)
    if smoke.returncode or "Desktop package ready:" not in smoke.stdout:
        raise SystemExit("Packaged worker failed its startup smoke test")

    notary_keychain = os.environ.get("XIAOTAI_NOTARY_KEYCHAIN")
    if not is_windows and notary_keychain:
        if not os.environ.get("XIAOTAI_CODESIGN_IDENTITY"):
            raise SystemExit("A Developer ID signing identity is required for notarization")
        notarize_macos(app, notary_keychain)

    zip_path = artifacts / f"{NAME}-{target}.zip"
    archive_desktop(app, zip_path, version_text, is_windows)
    with zip_path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    zip_path.with_suffix(".zip.sha256").write_text(f"{digest}  {zip_path.name}\n", encoding="ascii")
    print(zip_path)


if __name__ == "__main__":
    main()
