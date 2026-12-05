#!/usr/bin/env python3
"""Build and smoke-test a Windows x64 or macOS arm64 desktop ZIP natively."""

import argparse
import hashlib
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
NAME = "XiaoTai-Sim"
FFMPEG_COMMIT = "1c28c14f778a167936fe5e026e07b17223db39e5"
SPEEXDSP_VERSION = "1.2.1-2"
SPEEXDSP_URL = (
    "https://mirror.msys2.org/mingw/ucrt64/"
    f"mingw-w64-ucrt-x86_64-speexdsp-{SPEEXDSP_VERSION}-any.pkg.tar.zst"
)
SPEEXDSP_SHA256 = "397f3e3b7922cc7016c965ba42a67c22372ab8e0c4c144eddd26092a562acbf8"


def windows_speexdsp(work: Path) -> tuple[Path, Path]:
    vcpkg = os.environ.get("VCPKG_INSTALLATION_ROOT") or os.environ.get("VCPKG_ROOT")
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
    flags = [
        "--disable-autodetect", "--disable-doc", "--disable-debug",
        "--disable-ffplay", "--disable-ffprobe", "--disable-network",
        "--enable-avfoundation", "--enable-videotoolbox",
    ]
    subprocess.run([str(source / "configure"), *flags], cwd=build, check=True)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    is_windows = sys.platform == "win32"
    machine = platform.machine().lower()
    if is_windows and machine in ("amd64", "x86_64"):
        target = "Windows-x64"
    elif sys.platform == "darwin" and machine in ("arm64", "aarch64"):
        target = "macOS-arm64"
    else:
        parser.error("Build on Windows x64 or an Apple Silicon Mac with a native Python.")

    artifacts = args.output_dir.resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    work = ROOT / "build" / "desktop-package" / target
    work.mkdir(parents=True, exist_ok=True)
    dist = work / "bundle"
    env = os.environ.copy()
    if is_windows:
        try:
            speex, speex_license = windows_speexdsp(work)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc:
            parser.error(
                f"Could not prepare SpeexDSP from MSYS2: {exc}. "
                "Alternatively install speexdsp:x64-windows with vcpkg and set VCPKG_ROOT."
            )
    else:
        native = Path(subprocess.check_output(["brew", "--prefix", "speexdsp"], text=True).strip())
        speex = native / "lib" / "libspeexdsp.1.dylib"
        speex_license = native / "COPYING"
        if not speex.is_file() or not speex_license.is_file():
            parser.error("Install SpeexDSP with brew install speexdsp.")
    env["XIAOTAI_PACKAGE_SPEEXDSP"] = str(speex)
    env["XIAOTAI_PACKAGE_SPEEXDSP_LICENSE"] = str(speex_license)
    if not is_windows:
        opus_prefix = Path(subprocess.check_output(["brew", "--prefix", "opus"], text=True).strip())
        opus = opus_prefix / "lib" / "libopus.0.dylib"
        opus_license = opus_prefix / "COPYING"
        if not opus.is_file() or not opus_license.is_file():
            parser.error("Install Opus with brew install opus.")
        env["XIAOTAI_PACKAGE_OPUS"] = str(opus)
        env["XIAOTAI_PACKAGE_OPUS_LICENSE"] = str(opus_license)
        env["XIAOTAI_PACKAGE_FFMPEG"] = str(mac_ffmpeg(work, artifacts))

    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--distpath", str(dist), "--workpath", str(work / "pyinstaller"),
        str(ROOT / "scripts" / "desktop-package.spec"),
    ], cwd=ROOT, env=env, check=True)

    app = dist / (NAME if is_windows else f"{NAME}.app")
    worker = app / (f"{NAME}-Worker.exe" if is_windows else f"Contents/MacOS/{NAME}")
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

    zip_path = artifacts / f"{NAME}-{target}.zip"
    if is_windows:
        shutil.make_archive(str(zip_path.with_suffix("")), "zip", app.parent, app.name)
    else:
        subprocess.run(["codesign", "--verify", "--deep", "--strict", str(app)], check=True)
        subprocess.run(["ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app), str(zip_path)], check=True)
    with zip_path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    zip_path.with_suffix(".zip.sha256").write_text(f"{digest}  {zip_path.name}\n", encoding="ascii")
    print(zip_path)


if __name__ == "__main__":
    main()
