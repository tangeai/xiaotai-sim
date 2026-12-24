"""Language selection and translations for the desktop window."""

import ctypes
from locale import windows_locale
import os
import re
import sys


_ENGLISH = {
    "小钛设备模拟器": "XiaoTai Device Simulator",
    "◉ 小钛": "◉ XiaoTai",
    "正在启动": "Starting up",
    "模拟音视频文件": "Sample media files",
    "电脑外设": "Computer peripherals",
    "登录小钛设备页": "Sign in to XiaoTai",
    "首次使用请先注册账号。": "Create an account if you're new to XiaoTai.",
    "添加设备": "Add device",
    "输入左侧屏幕上的六位验证码。": "Enter the six-digit code shown on the device.",
    "前往小钛设备管理　↗": "Manage XiaoTai devices  ↗",
    "重播验证码": "Replay pairing code",
    "AI 对话": "AI chat",
    "你：{text}": "You: {text}",
    "AI：{text}": "AI: {text}",
    "微信通话": "WeChat call",
    "设备通话": "Device call",
    "设备": "Device",
    "微信": "WeChat",
    "正在呼叫": "Calling",
    "等待接听": "Incoming call",
    "等待对方接听": "Waiting for an answer",
    "取消呼叫": "Cancel call",
    "离线": "Offline",
    "对方设备离线": "Device offline",
    "对方上线后可重新呼叫。": "Try again when the device comes online.",
    "视频呼叫不可用": "Video call unavailable",
    "当前设备仅支持语音呼叫。": "This device supports voice calls only.",
    "已有通话": "Call already in progress",
    "结束当前通话后再试。": "End the current call and try again.",
    "无法呼叫此联系人": "Can't call this contact",
    "请检查联系人或授权状态。": "Check the contact and their call permissions.",
    "对方未接听": "No answer",
    "对方已拒接": "Call declined",
    "对方正忙": "Contact busy",
    "呼叫超时": "Call timed out",
    "呼叫失败": "Call failed",
    "请稍后重试。": "Try again later.",
    "无法播放铃声，请检查扬声器。": "Could not play the ringtone. Check the speaker.",
    "多人对讲": "Group talk",
    "声音识别": "Audio recognition",
    "AI 录音笔": "AI voice recorder",
    "AI 音频识别": "AI audio",
    "已生效": "Enabled",
    "未生效": "Disabled",
    "本地音频文件": "Local audio file",
    "麦克风录音": "Microphone",
    "未选择音频文件（支持 WAV/Ogg/PCM/MP3 等）": "No audio selected (WAV/Ogg/PCM/MP3…)",
    "选择文件": "Choose file",
    "选择要识别的音频文件": "Choose an audio file to recognize",
    "音频文件 (*.wav *.ogg *.opus *.pcm *.mp3 *.m4a *.flac)": "Audio files (*.wav *.ogg *.opus *.pcm *.mp3 *.m4a *.flac)",
    "已录时长：": "Recorded: ",
    "本机麦克风已就绪，点击下方按钮开始录音": "Microphone ready. Click below to record.",
    "当前平台不支持本机麦克风录音，请切换至本地音频文件": "Microphone unavailable on this platform. Use a local audio file.",
    "正在麦克风录音…": "Recording from microphone…",
    "正在校验与准备音频…": "Validating and preparing audio…",
    "正在上传音频…": "Uploading audio…",
    "等待 AI 音频识别结果…": "Waiting for AI audio result…",
    "服务已开启，可上传或录音识别": "Service enabled, ready to recognize",
    "AI 音频识别服务未开启": "AI audio recognition disabled",
    "触发声音异常告警": "Sound alert triggered",
    "转写：{status}（{count} 句）": "Transcript: {status} ({count} segments)",
    "总结：{status}": "Summary: {status}",
    "开始识别": "Recognize",
    "正在识别…": "Recognizing…",
    "开始录音": "Start recording",
    "停止并识别": "Stop & recognize",
    "AI 识图": "AI vision",
    "方案": "Scheme",
    "可选：输入想问的问题（留空按方案分析）": "Optional question (leave blank for default analysis)",
    "正在采集画面…": "Capturing frame…",
    "正在上传图片…": "Uploading image…",
    "等待 AI 识图结果…": "Waiting for AI vision result…",
    "服务已开启，可拍照识图": "Service enabled, ready to capture",
    "AI 识图服务未开启": "AI vision service disabled",
    "拍照识图": "Snap & recognize",
    "正在识图…": "Recognizing…",
    "选图识图": "Choose image",
    "选择要识别的图片": "Choose an image to recognize",
    "图片文件 (*.jpg *.jpeg *.png *.webp)": "Images (*.jpg *.jpeg *.png *.webp)",
    "任务：{id}": "Task: {id}",
    "状态：{status}": "Status: {status}",
    "严重警告": "Critical alert",
    "警告": "Warning",
    "提示": "Notice",
    "已降级": "Downgraded",
    "播报：{text}": "Speech: {text}",
    "标签：{labels}": "Labels: {labels}",
    "应用": "Apps",
    "鱼缸": "Aquarium",
    "打开 Lua 应用…": "Open Lua app…",
    "退出应用": "Exit app",
    "正在加载应用…": "Loading app…",
    "来访待审批": "Visit pending",
    "正在呼叫": "Calling",
    "通话中": "In call",
    "同意": "Accept",
    "拒绝": "Reject",
    "挂断": "Hang up",
    "静音": "Mute",
    "开麦": "Unmute",
    "结束 AI": "Stop AI",
    "暂无可呼叫设备": "No callable devices",
    "关闭": "Dismiss",
    "选择 xiaotai 源码目录…": "Choose xiaotai source folder…",
    "Lua 应用 (*.lua *.xsa *.luaapp)": "Lua apps (*.lua *.xsa *.luaapp)",
    "找不到 Lua 应用：{path}": "Lua app not found: {path}",
    "无法启动 Lua 应用：{error}": "Could not start Lua app: {error}",
    "Lua 应用已退出，退出码 {code}": "Lua app exited with code {code}",
    "开始": "Start",
    "继续": "Resume",
    "暂停": "Pause",
    "停止": "Stop",
    "刷新": "Refresh",
    "录音中": "Recording",
    "已暂停": "Paused",
    "正在上传识别…": "Uploading for recognition…",
    "正在启动录音…": "Starting recording…",
    "正在检查服务状态…": "Checking service status…",
    "服务已开启，可开始录音": "Service enabled, ready to record",
    "AI 录音笔服务未开启": "AI voice recorder service disabled",
    "识别结果：{summary}": "Recognition result: {summary}",
    "识别失败，请查看设备日志": "Recognition failed. Check device logs.",
    "挂断": "Hang up",
    "呼叫设备": "Call device",
    "呼叫微信": "Call WeChat",
    "设备菜单": "Device menu",
    "关闭麦克风": "Mute mic",
    "开启麦克风": "Unmute mic",
    "扬声器静音": "Mute speaker",
    "恢复声音": "Unmute speaker",
    "音量 −": "Volume −",
    "音量 ＋": "Volume +",
    "选择音频": "Choose audio",
    "选择视频": "Choose video",
    "设备命令": "Device command",
    "微信上行编码": "WeChat uplink codec",
    "未保存，当前使用 {codec}": "Unsaved. Using {codec}",
    "保存并重启": "Save and restart",
    "请先结束当前会话": "End the current session first",
    "设备尚未上线。上线前可使用 ep-show、ep-set 和 ep-reset。":
        "The device is offline. You can still use ep-show, ep-set, and ep-reset.",
    "发送": "Send",
    "重新启动": "Restart",
    "设备日志": "Device logs",
    "打开完整日志": "Open full log",
    "无法创建日志文件：{error}": "Could not create the log file: {error}",
    "无法继续写入日志文件：{error}": "Could not continue writing the log file: {error}",
    "无法打开日志文件：{path}": "Could not open the log file: {path}",
    "模拟设备已退出，退出码 {code}": "Device worker exited with code {code}",
    "正在播报验证码…": "Playing the pairing code…",
    "已播报，可再次收听。": "Pairing code played. You can replay it.",
    "播放失败，请检查扬声器后重播。": "Playback failed. Check the speaker and try again.",
    "返回": "Back",
    "命令帮助": "Command help",
    "正在读取联系人…": "Loading contacts…",
    "暂无联系人，请在设备页添加。": "No contacts yet. Add one on the devices page.",
    "添加微信联系人": "Add WeChat contacts",
    "用微信扫码登录小程序，选择这台设备并授权呼叫。":
        "Scan with WeChat, sign in, select this device, and allow calls.",
    "未命名微信联系人": "Unnamed WeChat contact",
    "语音呼叫": "Voice call",
    "视频呼叫": "Video call",
    "加入房间": "Join room",
    "六位房间号": "Six-digit room code",
    "确定": "OK",
    "取消": "Cancel",
    "创建房间": "Create room",
    "退出房间": "Leave room",
    "按住说话": "Hold to talk",
    "正在处理…": "Working…",
    "设备尚未连接。": "The device is offline.",
    "设备未绑定或没有权限，请检查绑定状态。": "Check that the device is paired and you have access.",
    "房间密码错误。": "Incorrect room password.",
    "房间不存在或已关闭。": "The room does not exist or has closed.",
    "房间已满。": "The room is full.",
    "设备已在房间中，请先退出当前房间。": "Leave the current room first.",
    "房间操作失败（错误码 {code}）。": "Room operation failed (error {code}).",
    "已退出房间。": "Left the room.",
    "房间已创建，房间号 {room_code}": "Room created. Room code {room_code}",
    "正在加入房间 {room_code}": "Joining room {room_code}",
    "选择与启动编码格式匹配的素材": "Choose a file that matches the configured codec",
    "应用素材": "Use selected file",
    "重新启动设备以使用所选文件？": "Restart the device to use the selected file?",
    "绑定设备": "Pair device",
    "打开 https://xiaotai.chat": "Open https://xiaotai.chat",
    "首次使用先注册，已有账号直接登录": "Sign in or create an account",
    "选择「添加设备」，输入下方验证码": "Select Add device and enter the code below",
    "有效期剩余 {seconds} 秒": "Expires in {seconds} seconds",
    "等待绑定，验证码将语音播报 3 次": "Waiting to pair. The code will play three times.",
    "正在获取验证码…": "Getting pairing code…",
    "正在刷新验证码…": "Refreshing pairing code…",
    "绑定成功，正在启动…": "Paired. Starting up…",
    "点屏幕接听": "Tap the screen to answer",
    "点屏幕结束会话": "Tap the screen to end the session",
    "点屏幕开始 AI 对话": "Tap the screen to start an AI chat",
    "请查看设备日志": "Check device logs",
    "在线": "Online",
    "绑定到你的账号": "Link to your account",
    "设备控制": "Controls",
    "接听": "Answer",
    "结束会话": "End session",
    "拒接": "Decline",
    "扬声器音量　{volume}%": "Speaker volume  {volume}%",
    "麦克风已关闭，请先开启麦克风。": "Unmute the microphone to start an AI chat.",
    "设备已停止": "Device stopped",
    "启动或运行失败": "Device failed to run",
    "等待绑定": "Waiting to pair",
    "正在连接": "Connecting",
    "正在获取验证码语音…": "Loading pairing code audio…",
    "无法播报验证码，请使用屏幕上的数字。": "Couldn't play the pairing code. Use the digits on the screen.",
    "摄像头 {index}": "Camera {index}",
    "摄像头": "Camera",
    "麦克风": "Microphone",
    "扬声器": "Speaker",
    "外设设置": "Devices",
    "仅在检测到多个同类设备时显示；切换后将重新启动模拟设备。":
        "Shown only when multiple devices are detected. Saving restarts the simulator.",
    "跟随系统默认": "System Default",
    "跟随系统默认（当前：{name}）": "System Default (Current: {name})",
    "刷新设备": "Refresh",
    "刷新中…": "Refreshing…",
    "当前各类外设均不超过 1 台，将自动使用系统默认设备。":
        "Only one device per category is available. System defaults will be used.",
    "纯音频": "Audio only",
    "{title}\n音频　{audio}\n视频　{video}": "{title}\nAudio  {audio}\nVideo  {video}",
    "等待重新连接": "Waiting to reconnect",
    "微信来电": "Incoming WeChat call",
    "设备来电": "Incoming device call",
    "来电": "Incoming call",
    "安静待机": "Standby",
    "缺少 Qt 图形组件，请安装 requirements.txt 中的依赖。":
        "Install the dependencies in requirements.txt to open the Qt window.",
    "当前没有可用的图形显示。": "No graphical display is available.",
    "无法初始化 Qt 图形界面（{detail}）。": "Could not initialize the Qt graphical display ({detail}).",
    "Qt 图形显示探测超时。": "Timed out while checking the Qt graphical display.",
    "{reason}使用终端和模拟音视频文件继续运行。": "{reason} Continuing in terminal mode with sample media files.",
    "无法加载 Qt 界面。": "Could not load the Qt interface.",
    "收到无法读取的设备状态。": "Could not read a device status message.",
    "音频": "Audio",
    "视频": "Video",
    "音量": "Volume",
    "松开结束": "Release to stop",
}


def _macos_language():
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    cf.CFLocaleCopyPreferredLanguages.argtypes = ()
    cf.CFLocaleCopyPreferredLanguages.restype = ctypes.c_void_p
    cf.CFArrayGetCount.argtypes = (ctypes.c_void_p,)
    cf.CFArrayGetCount.restype = ctypes.c_long
    cf.CFArrayGetValueAtIndex.argtypes = (ctypes.c_void_p, ctypes.c_long)
    cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p
    cf.CFStringGetCString.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32)
    cf.CFStringGetCString.restype = ctypes.c_bool
    cf.CFRelease.argtypes = (ctypes.c_void_p,)
    cf.CFRelease.restype = None
    languages = cf.CFLocaleCopyPreferredLanguages()
    if not languages:
        return ""
    try:
        if cf.CFArrayGetCount(languages):
            first = cf.CFArrayGetValueAtIndex(languages, 0)
            buffer = ctypes.create_string_buffer(64)
            utf8 = 0x08000100  # kCFStringEncodingUTF8
            if cf.CFStringGetCString(first, buffer, len(buffer), utf8):
                return buffer.value.decode("utf-8")
        return ""
    finally:
        cf.CFRelease(languages)


def _system_locale():
    try:
        if sys.platform == "darwin":
            tag = _macos_language()
            if tag:
                return tag
        elif sys.platform == "win32":
            get_language = ctypes.windll.kernel32.GetUserDefaultUILanguage
            get_language.argtypes = ()
            get_language.restype = ctypes.c_uint16
            return windows_locale.get(get_language(), "en")
    except (OSError, AttributeError):
        pass
    for variable in ("LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG"):
        if value := os.environ.get(variable):
            return value.split(":", 1)[0]
    return "en"


def desktop_language():
    primary = re.split(r"[-_.@]", _system_locale().strip().lower(), maxsplit=1)[0]
    return "zh" if primary == "zh" else "en"


def translator(language):
    messages = _ENGLISH if language == "en" else {}

    def translate(message, **values):
        template = messages.get(message, message)
        return template.format(**values) if values else template

    return translate
