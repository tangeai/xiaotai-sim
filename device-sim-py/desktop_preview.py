"""在本机浏览器打开桌面交互设计预览。"""

import argparse
from pathlib import Path
import webbrowser


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file-media", action="store_true", help="预览模拟音视频文件模式")
    args = parser.parse_args()
    url = Path(__file__).with_name("desktop-prototype.html").resolve().as_uri()
    if args.file_media:
        url += "?file-media"
    if not webbrowser.open(url):
        raise SystemExit(f"请在图形桌面的浏览器中打开 {url}")


if __name__ == "__main__":
    main()
