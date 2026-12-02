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


ROOT = Path(__file__).resolve().parents[1]
NAME = "XiaoTai-Sim"
FFMPEG_COMMIT = "1c28c14f778a167936fe5e026e07b17223db39e5"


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
    if not is_windows:
        env["XIAOTAI_PACKAGE_FFMPEG"] = str(mac_ffmpeg(work, artifacts))

    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
        "--distpath", str(dist), "--workpath", str(work / "pyinstaller"),
        str(ROOT / "scripts" / "desktop-package.spec"),
    ], cwd=ROOT, env=env, check=True)

    app = dist / (NAME if is_windows else f"{NAME}.app")
    worker = app / (f"{NAME}-Worker.exe" if is_windows else f"Contents/MacOS/{NAME}")
    smoke = subprocess.run(
        [str(worker), "--package-smoke-test"],
        env={**env, "XIAOTAI_DESKTOP_WORKER": "1"}, cwd=work,
        capture_output=True, encoding="utf-8", errors="replace", timeout=30,
    )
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
