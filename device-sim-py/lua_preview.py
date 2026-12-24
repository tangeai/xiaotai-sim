"""Qt display, touch input and local peer transport for XiaoTai Lua apps."""

from collections import deque
import hashlib
import os
from pathlib import Path
import signal
import sys
import time

from PySide6.QtCore import QPointF, QRectF, QSettings, QStandardPaths, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (QApplication, QHBoxLayout, QLabel, QMessageBox, QPushButton,
                               QVBoxLayout, QWidget)

from lua_runtime import ScriptError, load_host


WIDTH = 304
HEIGHT = 192
TOUCH_DOWN, TOUCH_MOVE, TOUCH_UP, TOUCH_CANCEL = range(1, 5)


def _read_save(settings, key):
    words = settings.value(key, [0, 0, 0, 0])
    if isinstance(words, list) and len(words) == 4:
        try:
            words = [int(word) for word in words]
        except (TypeError, ValueError):
            pass
        else:
            if all(-0x80000000 <= word <= 0x7fffffff for word in words):
                return words
    return [0, 0, 0, 0]


class Canvas(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumSize(WIDTH, HEIGHT)
        self.frame = None
        self.events = deque()
        self.pressed = False

    def _viewport(self):
        scale = min(self.width() / WIDTH, self.height() / HEIGHT)
        x = (self.width() - WIDTH * scale) / 2
        y = (self.height() - HEIGHT * scale) / 2
        return QRectF(x, y, WIDTH * scale, HEIGHT * scale), scale

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if self.frame is not None:
            viewport, scale = self._viewport()
            painter.translate(viewport.topLeft())
            painter.scale(scale, scale)
            painter.setClipRect(QRectF(0, 0, WIDTH, HEIGHT))
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            for r in self.frame.rects[:self.frame.rect_count]:
                painter.setBrush(QColor.fromRgb(r.rgb))
                rect = QRectF(r.x, r.y, r.w, r.h)
                if r.rounded:
                    radius = min(r.w, r.h) / 2
                    painter.drawRoundedRect(rect, radius, radius)
                else:
                    painter.drawRect(rect)
            painter.setFont(self.font())
            for entry in self.frame.texts[:self.frame.text_count]:
                painter.setPen(QColor.fromRgb(entry.rgb))
                painter.drawText(QPointF(entry.x, entry.y + painter.fontMetrics().ascent()),
                                 entry.value.decode("utf-8", errors="replace"))
        painter.end()

    def _queue(self, gesture, point):
        viewport, scale = self._viewport()
        x = int((point.x() - viewport.x()) // scale)
        y = int((point.y() - viewport.y()) // scale)
        if gesture == TOUCH_MOVE and self.events and self.events[-1][0] == TOUCH_MOVE:
            self.events[-1] = (gesture, x, y)
        elif len(self.events) >= 32:
            self.events.clear()
            self.events.append((TOUCH_CANCEL, -1, -1))
            self.pressed = False
        else:
            self.events.append((gesture, x, y))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._viewport()[0].contains(event.position()):
            self.pressed = True
            self._queue(TOUCH_DOWN, event.position())

    def mouseMoveEvent(self, event):
        if self.pressed:
            self._queue(TOUCH_MOVE, event.position())

    def mouseReleaseEvent(self, event):
        if self.pressed and event.button() == Qt.MouseButton.LeftButton:
            self._queue(TOUCH_UP, event.position())
            self.pressed = False


class PreviewWindow(QWidget):
    def __init__(self, path, apps, settings):
        super().__init__()
        self.setWindowTitle(f"小钛 Lua · {path.name}")
        self._settings = settings
        self._apps = apps
        self._canvases = []
        self._save_keys = []
        self._generation = 0
        self._connected = False
        self._mail = [-1, -1]
        self._next_send = [0, 0]

        layout = QVBoxLayout(self)
        panels = QHBoxLayout()
        layout.addLayout(panels)
        for side, app in enumerate(apps):
            panel = QVBoxLayout()
            if len(apps) == 2:
                panel.addWidget(QLabel(("房主", "访客")[side]))
            canvas = Canvas()
            panel.addWidget(canvas)
            panels.addLayout(panel)
            self._canvases.append(canvas)
            identity = app.app_id or hashlib.sha256(os.fsencode(path)).hexdigest()
            key = f"scripts/{identity}/{side}"
            self._save_keys.append(key)
            app.saved[:] = _read_save(settings, key)
            canvas.frame = app.step(0)

        if len(apps) == 2:
            self._visit = QPushButton("开始本地到访")
            self._visit.clicked.connect(self._toggle_visit)
            layout.addWidget(self._visit)

        self.resize(2 * WIDTH * len(apps), 2 * HEIGHT + 50)
        self._started = time.monotonic_ns()
        self._timer = QTimer(self, interval=33, timerType=Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _toggle_visit(self):
        self._connected = not self._connected
        if self._connected:
            self._generation += 1
        self._mail = [-1, -1]
        self._next_send = [0, 0]
        self._visit.setText("结束本地到访" if self._connected else "开始本地到访")

    def _step(self, elapsed):
        next_mail = self._mail.copy()
        for side, (app, canvas) in enumerate(zip(self._apps, self._canvases)):
            event = canvas.events.popleft() if canvas.events else (0, -1, -1)
            frame = app.step(elapsed, event, generation=self._generation if self._connected else 0,
                             guest=side == 1, remote=self._mail[side],
                             can_send=self._connected and elapsed >= self._next_send[side])
            if self._connected and frame.message != -1 and elapsed >= self._next_send[side]:
                next_mail[1 - side] = frame.message
                self._next_send[side] = elapsed + 200
            canvas.frame = frame
            canvas.update()
        self._mail = next_mail

    def _tick(self):
        try:
            self._step((time.monotonic_ns() - self._started) // 1_000_000)
        except ScriptError as exc:
            self._timer.stop()
            print(exc, file=sys.stderr)
            QMessageBox.critical(self, self.windowTitle(), str(exc))
            self.close()
            QApplication.exit(1)

    def closeEvent(self, event):
        self._timer.stop()
        for app, key in zip(self._apps, self._save_keys):
            self._settings.setValue(key, list(app.saved))
        self._settings.sync()
        if self._settings.status() != QSettings.Status.NoError:
            QMessageBox.warning(self, self.windowTitle(), "无法写入 Lua 存档")
        super().closeEvent(event)


def launch(path, xiaotai_root, local_visit, render_path):
    if sys.platform.startswith("linux"):
        from desktop_ui import DesktopUnavailable, ensure_linux_qt_display

        try:
            ensure_linux_qt_display()
        except DesktopUnavailable as exc:
            reason = str(exc).rstrip("。.")
            print(
                f"Lua 模拟需要图形显示环境：{reason}。请安装 Qt 桌面依赖并在图形环境中运行。",
                file=sys.stderr,
            )
            return 1
    app = QApplication([sys.argv[0]])
    app.setOrganizationName("XiaoTai")
    app.setApplicationName("LuaPreview")
    cache = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.CacheLocation))
    apps = []
    try:
        host = load_host(cache, xiaotai_root=xiaotai_root)
        for _ in range(2 if local_visit else 1):
            apps.append(host.open(path, render_path=render_path))
        window = PreviewWindow(path.resolve(), apps, QSettings())
        window.show()
        previous_term = signal.signal(signal.SIGTERM, lambda *_: QTimer.singleShot(0, window.close))
        try:
            return app.exec()
        finally:
            signal.signal(signal.SIGTERM, previous_term)
    except (OSError, ScriptError) as exc:
        print(f"{path}: {exc}", file=sys.stderr)
        return 1
    finally:
        for instance in apps:
            instance.close()
