"""Desktop shell for the Python device runtime. Tk owns the main thread."""

import base64
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser

from desktop_video import FRAME_ENV
from desktop_events import PREFIX, WORKER_ENV

ANSI = re.compile(r"\x1b\]8;;.*?\x1b\\|\x1b\[[0-9;]*[A-Za-z]")
SESSIONS = {"ai": "AI 对话", "voip": "微信通话", "call": "设备通话",
            "room": "多人对讲", "recognition": "声音识别"}


class DeviceWindow:
    def __init__(self, root, args):
        import tkinter as tk
        from tkinter import ttk

        self.root = root
        self.args = list(args)
        self.file_media = sys.platform.startswith("linux") or "--file-media" in args
        self.messages = queue.Queue(maxsize=512)
        self.video_dir = tempfile.TemporaryDirectory(prefix="xiaotai-video-")
        self.video_path = Path(self.video_dir.name) / "frame.png"
        self.video_stamp = None
        self.video_image = None
        self.process = None
        self.worker_finished = True
        self.online = False
        self.pending = self.owner = self.code = ""
        self.status = "正在启动"
        self.closing = False
        self.page = None
        self.contacts_requested = False
        self.restart_pending = False
        self.stop_timer = None
        self.muted = False
        self.volume = 100
        self.last_volume = 100
        self.binding_pcm = b""
        self.binding_speaker = None
        self.play_cancel = threading.Event()
        self.playing = False
        self.details_open = False
        root.title("小钛设备模拟器")
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure(".", background="#ffffff", foreground="#1c3635", font=("", 10))
        style.configure("TButton", background="#eef3f1", borderwidth=0, relief="flat",
                        padding=(10, 8), font=("", 10))
        style.map("TButton", background=[("pressed", "#d2e3dd"), ("active", "#e1ebe7")],
                  foreground=[("disabled", "#8b9994")])
        style.configure("Accent.TButton", background="#176557", foreground="white",
                        font=("", 11, "bold"), padding=(12, 10))
        style.map("Accent.TButton", background=[("disabled", "#d4e1dc"), ("active", "#217b69")])
        root.minsize(820, 570)
        root.configure(bg="#e7ede9")
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)
        header = tk.Frame(root, bg="#f9fbf8", padx=24, pady=12)
        header.grid(row=0, column=0, columnspan=2, sticky="ew")
        tk.Label(header, text="◉", bg="#176557", fg="white", padx=7,
                 font=("", 16, "bold")).pack(side="left")
        tk.Label(header, text="小钛设备模拟器", bg="#f9fbf8", fg="#183832",
                 font=("", 15, "bold")).pack(side="left", padx=12)
        self.connection = tk.StringVar()
        tk.Label(header, textvariable=self.connection, bg="#f9fbf8", fg="#486a61").pack(side="right")
        self.screen = tk.Canvas(root, width=462, height=450, bg="#e7ede9", highlightthickness=0)
        self.screen.grid(row=1, column=0, sticky="nsew", padx=16, pady=12)
        self.screen.bind("<Configure>", lambda _: self.draw())
        self.screen.bind("<Button-1>", lambda _: self.primary())
        panel = ttk.Frame(root, width=340, padding=(23, 20))
        panel.grid(row=1, column=1, sticky="nsew", padx=(0, 20), pady=15)
        self.heading = tk.StringVar()
        ttk.Label(panel, textvariable=self.heading, font=("", 19, "bold")).pack(anchor="w")
        self.media = tk.StringVar(value="模拟音视频文件" if self.file_media else "电脑外设")
        self.pair_panel = ttk.Frame(panel)
        ttk.Label(self.pair_panel, text="登录小钛设备页", font=("", 12, "bold")).pack(anchor="w", pady=(18, 4))
        ttk.Label(self.pair_panel, text="首次使用请先注册账号。").pack(anchor="w")
        ttk.Label(self.pair_panel, text="添加设备", font=("", 12, "bold")).pack(anchor="w", pady=(18, 4))
        ttk.Label(self.pair_panel, text="输入左侧屏幕上的六位验证码。").pack(anchor="w")
        ttk.Button(self.pair_panel, text="打开设备页　↗", style="Accent.TButton",
                   command=self.open_devices).pack(fill="x", pady=(20, 6))
        self.replay = ttk.Button(self.pair_panel, text="重播验证码", command=self.play_code)
        self.voice_note = tk.StringVar()
        ttk.Label(self.pair_panel, textvariable=self.voice_note, wraplength=260,
                  foreground="#557068").pack(anchor="w", side="bottom", pady=8)
        self.controls = ttk.Frame(panel)
        ttk.Label(self.controls, textvariable=self.media, wraplength=255,
                  foreground="#567169").pack(anchor="w", pady=(5, 10))
        self.buttons = []
        keys = ttk.Frame(self.controls)
        keys.pack(fill="x")

        def key(label, action, row, col):
            button = ttk.Button(keys, text=label, command=action)
            button.grid(row=row, column=col, padx=2, pady=3, sticky="ew")
            self.buttons.append(button)
            return button

        for col in range(2):
            keys.columnconfigure(col, weight=1)
        self.primary_key = key("AI 对话", self.primary, 0, 0)
        self.primary_key.configure(style="Accent.TButton")
        self.end_key = key("挂断", self.end, 0, 1)
        key("设备通讯录", lambda: self.contacts("call"), 1, 0)
        key("微信联系人", lambda: self.contacts("wxcall"), 1, 1)
        key("多人对讲", self.room_menu, 2, 0)
        key("设备菜单", self.menu, 2, 1)
        if not self.file_media:
            self.mic_button = key("关闭麦克风", self.toggle_mic, 3, 0)
            self.speaker_button = key("扬声器静音", self.toggle_speaker, 3, 1)
            key("音量 −", lambda: self.set_volume(max(0, self.volume - 10)), 4, 0)
            key("音量 ＋", lambda: self.set_volume(min(100, self.volume + 10)), 4, 1)
        else:
            for col, (label, option) in enumerate((("选择音频", "--up-audio-file"),
                                                   ("选择视频", "--up-video-file"))):
                ttk.Button(keys, text=label, command=lambda key=option: self.choose_file(key)).grid(
                    row=3, column=col, padx=2, pady=3, sticky="ew")
        self.sound = tk.StringVar()
        ttk.Label(self.controls, textvariable=self.sound).pack(anchor="w", pady=4)

        ttk.Label(self.controls, text="设备命令").pack(anchor="w")
        command_line = ttk.Frame(self.controls)
        command_line.pack(fill="x", pady=4)
        self.entry = ttk.Entry(command_line, width=21)
        self.entry.pack(side="left", expand=True, fill="x")
        self.entry.bind("<Return>", lambda _: self.submit())
        self.buttons.append(ttk.Button(command_line, text="发送", command=self.submit))
        self.buttons[-1].pack(side="left")
        self.restart = ttk.Button(panel, text="重新启动", command=self.start)
        self.restart.pack(side="bottom", fill="x", pady=4)
        ttk.Button(self.controls, text="打开设备页　↗", command=self.open_devices).pack(fill="x", pady=(8, 0))
        footer = tk.Frame(root, bg="#f9fbf8", padx=20, pady=5)
        footer.grid(row=2, column=0, columnspan=2, sticky="ew")
        self.log_toggle = ttk.Button(footer, text="设备消息　▸", command=self.toggle_log)
        self.log_toggle.pack(side="left")
        self.log = tk.Text(root, height=7, bg="#f7faf7", fg="#29463c", relief="flat",
                           padx=12, pady=6, wrap="word", state="disabled")
        self.log.grid(row=3, column=0, columnspan=2, sticky="ew", padx=20, pady=(0, 10))
        self.log.grid_remove()
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.start()
        self.poll_timer = root.after(50, self.poll)

    @staticmethod
    def open_devices():
        webbrowser.open("https://xiaotai.chat/devices")

    def toggle_log(self):
        self.details_open = not self.details_open
        if self.details_open:
            self.log.grid()
        else:
            self.log.grid_remove()
        self.log_toggle.configure(text="设备消息　▾" if self.details_open else "设备消息　▸")

    def clear_audio(self):
        self.play_cancel.set()
        self.playing = False
        self.binding_pcm = b""
        self.voice_note.set("")

    def play_code(self):
        if self.file_media or not self.code or not self.binding_pcm or self.playing:
            return
        self.play_cancel = cancel = threading.Event()
        self.playing = True
        pcm, speaker = self.binding_pcm, self.binding_speaker
        self.voice_note.set("正在播报验证码…")
        self.refresh()
        def play():
            try:
                from desktop_sound import play_binding
                play_binding(pcm, speaker, cancel)
                message = "已播报，可再次收听。"
            except Exception:
                message = "播放失败，请检查扬声器后重播。"
            if not cancel.is_set():
                self.messages.put((cancel, message))
        threading.Thread(target=play, daemon=True, name="binding-speaker").start()

    def home(self):
        self.contacts_requested = False
        if self.page is not None:
            self.page.destroy()
            self.page = None

    def show_page(self, title):
        from tkinter import ttk
        self.home()
        self.page = ttk.Frame(self.screen, padding=18)
        self.page.place(relx=.07, rely=.13, relwidth=.86, relheight=.72)
        header = ttk.Frame(self.page)
        header.pack(fill="x", pady=(0, 12))
        ttk.Label(header, text=title, font=("", 16, "bold")).pack(side="left")
        ttk.Button(header, text="返回", command=self.home).pack(side="right")
        return self.page

    def menu(self):
        from tkinter import ttk
        page = self.show_page("设备菜单")
        for name, action in (("AI 对话", self.primary), ("通讯录", lambda: self.contacts("call")),
                             ("多人对讲", self.room_menu), ("命令帮助", lambda: self.send("help"))):
            ttk.Button(page, text=name, command=action).pack(fill="x", pady=3)

    def contacts(self, command):
        from tkinter import ttk
        page = self.show_page("通讯录")
        ttk.Label(page, text="正在读取联系人…").pack()
        self.contacts_requested = self.send(command)

    def show_contacts(self, contacts):
        import tkinter as tk
        from tkinter import ttk
        page = self.show_page("通讯录")
        if not contacts:
            ttk.Label(page, text="暂无联系人，请在设备页添加。").pack()
            return
        names = tk.Listbox(page, height=5, exportselection=False)
        for item in contacts:
            names.insert("end", item["name"])
        names.pack(fill="both", expand=True)
        names.selection_set(0)
        def dial(mode):
            selected = names.curselection()
            if selected:
                target = contacts[selected[0]]["target"]
                if target and not any(c.isspace() for c in target):
                    self.send(f"call {target} {mode}")
                    self.home()
        row = ttk.Frame(page)
        row.pack(fill="x")
        for mode, label in (("audio", "语音呼叫"), ("video", "视频呼叫")):
            ttk.Button(row, text=label, command=lambda value=mode: dial(value)).pack(side="left")

    def room_menu(self):
        from tkinter import ttk
        from tkinter.simpledialog import askstring
        page = self.show_page("多人对讲")
        def join():
            code = askstring("加入房间", "六位房间号", parent=self.root)
            if code and re.fullmatch(r"[0-9]{6}", code):
                self.send("room-join " + code)
        for label, action in (("创建房间", lambda: self.send("room create")),
                              ("加入房间", join), ("退出房间", lambda: self.send("room-leave"))):
            ttk.Button(page, text=label, command=action).pack(fill="x", pady=2)
        talk = ttk.Button(page, text="按住说话")
        talk.pack(fill="x", pady=3)
        talk.bind("<ButtonPress-1>", lambda _: self.send("room-talk-start"))
        talk.bind("<ButtonRelease-1>", lambda _: self.send("room-talk-stop"))
        self.send("room-status")

    def choose_file(self, option):
        from tkinter import filedialog, messagebox
        path = filedialog.askopenfilename(parent=self.root, title="选择与启动编码格式匹配的素材")
        if not path or self.restart_pending:
            return
        if self.process.poll() is None:
            if not messagebox.askokcancel("应用素材", "重新启动设备以使用所选文件？", parent=self.root):
                return
            self.restart_pending = True
        # argparse uses the last occurrence, including when the first came from the shell.
        self.args.extend([option, path])
        if not self.worker_finished:
            self.restart_pending = True
        if self.restart_pending:
            self.stop_worker()
        else:
            self.start()

    def draw(self):
        c = self.screen
        c.delete("all")
        w, h = c.winfo_width(), c.winfo_height()
        def shell(left, top, right, bottom, radius, color):
            c.create_polygon(left+radius, top, right-radius, top, right, top, right, top+radius,
                             right, bottom-radius, right, bottom, right-radius, bottom,
                             left+radius, bottom, left, bottom, left, bottom-radius,
                             left, top+radius, left, top, smooth=True, splinesteps=18,
                             fill=color, outline="")
        # Keep the enclosure proportions on large displays.
        for x in range(8, w, 20):
            for y in range(8, h, 20):
                c.create_line(x,y,x+1,y,fill="#bacbc2")
        width = min(w-30, (h-20)*.94, 460)
        height = width / .94
        left, top = (w-width)/2, (h-height)/2
        def x(f): return left + f*width
        def y(f): return top + f*height
        shell(x(.015),y(.016),x(1.008),y(1.013),42,"#c3d1ca")
        shell(left,top,x(1),y(1),42,"#34494b")
        shell(x(.012),y(.009),x(.988),y(.987),40,"#223638")
        shell(x(.047),y(.075),x(.953),y(.857),30,"#091f24")
        c.create_oval(x(.49)-3,y(.039)-3,x(.49)+3,y(.039)+3,fill="#738e90",outline="#172b30")
        c.create_text(x(.5),y(.928),text="X I A O T A I",font=("",10,"bold"),fill="#a3b6b1")
        c.create_text(x(.095),y(.13),anchor="w",text="◉ 小钛",fill="#99dec9",font=("",12,"bold"))
        c.create_text(x(.905),y(.13),anchor="e",text="设备绑定" if self.code else self.status,
                      fill="#aac6bd",font=("",10))
        if self.code:
            c.create_text(x(.5),y(.32),text="设备验证码",fill="#e5f3ee",font=("",19,"bold"))
            for index, digit in enumerate(self.code[:6]):
                pos = .105 + index*.135
                shell(x(pos),y(.425),x(pos+.115),y(.60),8,"#254448")
                c.create_text(x(pos+.0575),y(.51),text=digit,fill="#d1f8df",font=("Courier",26,"bold"))
            hint = "在设备页选择「添加设备」"
        else:
            for pos in (.34, .66):
                shell(x(pos-.092),y(.37),x(pos+.092),y(.52),26,"#c2f2df")
                shell(x(pos-.008),y(.405),x(pos+.033),y(.492),9,"#16373b")
            c.create_arc(x(.445),y(.536),x(.555),y(.608),start=205,extent=130,
                         style="arc",width=3,outline="#a8d6c8")
            hint = "点屏幕接听" if self.pending else "点屏幕结束会话" if self.owner else "点屏幕开始 AI 对话"
            if not self.online:
                hint = "请查看设备消息"
        c.create_text(x(.5),y(.736),text=hint,fill="#b4ccc2")
        self.video_center = (x(.5), y(.45))
        self.video_bounds = (x(.055), y(.19), x(.945), y(.71))
        self.draw_video()

    def draw_video(self):
        self.screen.delete("remote_video")
        if self.video_image is not None and self.owner == "voip":
            self.screen.create_rectangle(*self.video_bounds, fill="#091f24", outline="", tags="remote_video")
            self.screen.create_image(*self.video_center, image=self.video_image, tags="remote_video")

    def poll_video(self):
        import tkinter as tk
        try:
            stamp = self.video_path.stat().st_mtime_ns if self.owner == "voip" else None
        except FileNotFoundError:
            stamp = None
        if stamp == self.video_stamp:
            return
        try:
            self.video_image = tk.PhotoImage(file=str(self.video_path)) if stamp else None
        except tk.TclError:
            return
        self.video_stamp = stamp
        self.draw_video()

    def start(self):
        if not self.worker_finished:
            return
        self.worker_finished = False
        self.clear_audio()
        self.home()
        self.online = self.muted = False
        self.volume = self.last_volume = 100
        self.owner = self.pending = self.code = ""
        self.status = "正在启动"
        self.refresh()
        self.restart.state(["disabled"])
        self.process = subprocess.Popen(
            _worker_command(self.args),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            env={**os.environ, WORKER_ENV: "1", FRAME_ENV: str(self.video_path), "PYTHONIOENCODING": "utf-8"})
        def read(process):
            with process.stdout:
                for line in process.stdout:
                    self.messages.put(line.rstrip())
            self.messages.put(process.wait())
        threading.Thread(target=read, args=(self.process,), daemon=True).start()

    def refresh(self):
        self.connection.set("●  在线" if self.online else "◌  " + self.status)
        if self.code:
            self.controls.pack_forget()
            self.pair_panel.pack(fill="x")
            self.heading.set("绑定到你的账号")
            if not self.file_media:
                self.replay.pack(fill="x")
                self.replay.state(["!disabled" if self.binding_pcm and not self.playing else "disabled"])
        else:
            self.pair_panel.pack_forget()
            self.controls.pack(fill="x")
            self.heading.set("设备控制")
        for button in self.buttons:
            button.state(["!disabled" if self.online else "disabled"])
        self.entry.state(["!disabled" if self.online else "disabled"])
        self.primary_key.configure(text="接听" if self.pending else "结束会话" if self.owner else "AI 对话")
        self.end_key.configure(text="拒接" if self.pending else "挂断")
        if not self.file_media:
            self.mic_button.configure(text="开启麦克风" if self.muted else "关闭麦克风")
            self.speaker_button.configure(text="恢复声音" if not self.volume else "扬声器静音")
            self.sound.set(f"扬声器音量　{self.volume}%")
        self.draw()

    def send(self, command):
        if not self.online or not command.strip():
            return False
        try:
            self.process.stdin.write(command.strip() + "\n")
            self.process.stdin.flush()
            return True
        except (BrokenPipeError, OSError, ValueError):
            return False

    def submit(self):
        if not self.details_open:
            self.toggle_log()
        if self.send(self.entry.get()):
            self.entry.delete(0, "end")

    def primary(self):
        self.home()
        if self.pending:
            self.send("call-answer")
        elif self.owner:
            self.end()
        elif not self.muted:
            self.send("ai-start")
        elif self.online:
            self.append("麦克风已关闭，请先开启麦克风。")

    def end(self):
        self.send("reject" if self.pending else "room-leave" if self.owner == "room" else
                  "ai-stop" if self.owner == "ai" else "call-hangup")

    def toggle_mic(self):
        self.send("mic on" if self.muted else "mic off")

    def set_volume(self, volume):
        self.send(f"volume {volume}")

    def toggle_speaker(self):
        if self.volume:
            self.last_volume = self.volume
        self.set_volume(0 if self.volume else self.last_volume)

    def append(self, line):
        self.log.configure(state="normal")
        self.log.insert("end", line + "\n")
        if int(self.log.index("end-1c").split(".")[0]) > 400:
            self.log.delete("1.0", "51.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def poll(self):
        for _ in range(96):
            try:
                line = self.messages.get_nowait()
            except queue.Empty:
                break
            if isinstance(line, tuple):
                cancel, message = line
                if cancel is self.play_cancel and not cancel.is_set():
                    self.playing = False
                    self.voice_note.set(message)
                    self.refresh()
            elif isinstance(line, int):
                self.clear_audio()
                if line and not self.details_open:
                    self.toggle_log()
                self.video_path.unlink(missing_ok=True)
                self.owner = ""
                self.worker_finished = True
                self.home()
                self.process.stdin.close()
                self.status = "设备已停止" if line == 0 else "启动或运行失败"
                self.online = False
                self.code = ""
                self.refresh()
                self.restart.state(["!disabled"])
                if self.restart_pending and not self.closing:
                    self.restart_pending = False
                    self.start()
            elif line.startswith(PREFIX):
                try:
                    self.event(json.loads(line[len(PREFIX):]))
                except (ValueError, TypeError):
                    self.append(ANSI.sub("", line))
            else:
                self.append(ANSI.sub("", line))
        if not self.closing:
            self.poll_video()
            self.poll_timer = self.root.after(50, self.poll)

    def event(self, data):
        if "contacts" in data and self.online and self.contacts_requested:
            self.show_contacts(data["contacts"])
        if "binding" in data:
            self.clear_audio()
            self.code = data["binding"]
            self.status = "等待绑定" if self.code else "正在连接"
            if self.code and not self.file_media:
                self.voice_note.set("正在获取验证码语音…")
        if self.code and data.get("code") == self.code and not self.file_media:
            if "binding_error" in data:
                self.voice_note.set(data["binding_error"])
            elif "binding_audio" in data:
                self.binding_pcm = base64.b64decode(data["binding_audio"], validate=True)
                self.binding_speaker = data["speaker"]
                self.play_code()
        if "media" in data:
            m = data["media"]
            title = "模拟音视频文件" if self.file_media else "电脑外设"
            video = m["video"]
            if video.startswith("camera://"):
                video = "摄像头 " + video.removeprefix("camera://")
            self.media.set(f"{title}\n音频　{Path(m['audio']).name}\n视频　{Path(video).name or '纯音频'}")
        if "online" in data:
            self.clear_audio()
            self.online = data["online"]
            self.code = ""
        if "session" in data:
            self.pending, self.owner = data["session"]
            if self.pending:
                self.home()
        if "online" in data or (self.online and "session" in data):
            self.status = ("等待重新连接" if not self.online else
                           SESSIONS.get(self.pending, "") + "来电" if self.pending else
                           SESSIONS.get(self.owner, "安静待机"))
        if "muted" in data:
            self.muted = data["muted"]
        if "volume" in data:
            self.volume = data["volume"]
        self.refresh()

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.clear_audio()
        self.root.after_cancel(self.poll_timer)
        self.root.withdraw()
        self.stop_worker()
        def finish():
            if self.process.poll() is not None:
                if self.stop_timer is not None:
                    self.root.after_cancel(self.stop_timer)
                self.video_dir.cleanup()
                self.root.destroy()
            else:
                self.root.after(100, finish)
        finish()

    def stop_worker(self):
        worker = self.process
        if worker.poll() is not None:
            return
        try:
            worker.stdin.write("exit\n")
            worker.stdin.flush()
        except (OSError, ValueError):
            pass
        def force_if_stuck():
            if worker.poll() is None:
                worker.kill()
        self.stop_timer = self.root.after(5000, force_if_stuck)


def _worker_command(args):
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        if sys.platform == "win32":
            executable = executable.with_name("XiaoTai-Sim-Worker.exe")
        return [str(executable), *args]
    return [str(executable), "-u", "-X", "faulthandler",
            str(Path(__file__).with_name("device_sim_main.py")), *args]


class DesktopUnavailable(Exception):
    """Tk is missing or cannot connect to the display."""


def launch(args):
    try:
        import tkinter as tk
    except ImportError as exc:
        raise DesktopUnavailable("缺少 Tk 图形组件，请安装与当前 Python 匹配的 Tk。") from exc
    if sys.platform == "darwin" and tk.TkVersion < 8.6:
        raise DesktopUnavailable(
            f"macOS 桌面窗口需要 Tk 8.6 或更新版本，当前为 Tk {tk.TkVersion}。"
            "请安装 python.org 的 Python 3.10–3.14，并用新解释器创建虚拟环境。"
        )
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise DesktopUnavailable(f"无法打开图形窗口：{exc}") from exc
    window = DeviceWindow(root, args)
    try:
        root.mainloop()
    finally:
        if window.process.poll() is None:
            window.process.terminate()
            window.process.wait()
