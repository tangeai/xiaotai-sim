"""Decode WeChat video on the receive worker and publish the latest desktop frame."""

import os
from pathlib import Path
import time

FRAME_ENV = "XIAOTAI_DESKTOP_VIDEO_FRAME"


class RemoteVideo:
    def __init__(self, path, codec, log, *, rotation=0):
        import av
        self.av = av
        self.decoder = av.CodecContext.create(codec, "r")
        self.path = Path(path)
        self.log = log
        self.rotation = rotation
        self.next_update = 0
        self.reported_error = False

    def receive(self, data):
        try:
            frames = self.decoder.decode(self.av.Packet(data))
            now = time.monotonic()
            if not frames or now < self.next_update:
                return
            frame = frames[-1]
            image = frame.to_image()
            if self.rotation:
                image = image.rotate(-self.rotation, expand=True)
            image.thumbnail((320, 230))
            temp = self.path.with_suffix(".tmp")
            image.save(temp, format="PNG", compress_level=1)
            os.replace(temp, self.path)
            if not self.next_update:
                self.log(f"微信下行首帧已解码 {frame.width}×{frame.height}")
            self.next_update = now + 0.1
        except Exception as exc:
            if not self.reported_error:
                self.log(f"微信下行画面更新失败：{exc}")
                self.reported_error = True

    def close(self):
        self.path.unlink(missing_ok=True)
        self.path.with_suffix(".tmp").unlink(missing_ok=True)
