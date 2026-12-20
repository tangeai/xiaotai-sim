"""Device audio recognition over HTTP; explicit commands, no background playback."""
from collections import OrderedDict
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.parse import urlsplit
import uuid
import wave

import requests
from urllib3.exceptions import HTTPError as TransportReadError

from desktop_events import emit as emit_desktop_event

_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_UPLOAD_BYTES = 5 << 20


class AudioRecognition:
    def __init__(self, server, token, output_dir, device_id="", capture=None, audio_ready=None, recorder=None,
                 image_recognizer=None, audio_recognizer=None):
        self.audio_ready = audio_ready
        self.capture = capture
        self.recorder = recorder
        self.image_recognizer = image_recognizer
        self.audio_recognizer = audio_recognizer
        self.device_id = device_id
        self._revisions = OrderedDict()
        self.server = server.rstrip("/")
        self.token = token
        self.output_dir = Path(output_dir) / "recognition"

    def on_notification(self, message):
        """Consume MQTT snapshots without HTTP work or media playback in callbacks."""
        if not isinstance(message, dict) or message.get("channel") != "recognition":
            return
        envelope = message.get("payload")
        if not isinstance(envelope, dict) or envelope.get("code") != 200:
            return
        if message.get("type") == "recognition_config_changed":
            print("[recognition] 识别配置已更新；可用 recognize config 查看，上传时自动读取最新配置", flush=True)
            emit_desktop_event(recognition_config_changed=True)
            return
        if message.get("type") != "recognition_result":
            return
        task = envelope.get("data")
        if not isinstance(task, dict):
            return
        request_id, revision = task.get("request_id"), task.get("status_revision")
        if (not isinstance(request_id, str) or not _ID.fullmatch(request_id)
                or type(revision) is not int or revision < 1
                or not isinstance(task.get("results"), list)
                or (self.device_id and task.get("device_id") != self.device_id)):
            return
        if revision <= self._revisions.get(request_id, 0):
            return
        self._revisions[request_id] = revision
        self._revisions.move_to_end(request_id)
        if len(self._revisions) > 256:
            self._revisions.popitem(last=False)
        print("[recognition] 异步识别结果 " + json.dumps(task, ensure_ascii=False, indent=2), flush=True)
        if self.image_recognizer is not None:
            self.image_recognizer.on_task_update(task)
        if self.audio_recognizer is not None:
            self.audio_recognizer.on_task_update(task)
        summaries = []
        speech_texts = []
        for item in task["results"]:
            if not isinstance(item, dict):
                continue
            item_result = item.get("result")
            if isinstance(item_result, dict):
                summary = item_result.get("summary") or item_result.get("text")
                if isinstance(summary, str) and summary.strip():
                    summaries.append(summary.strip())
                speech_text = item_result.get("speech_text")
                if isinstance(speech_text, str) and speech_text.strip():
                    speech_texts.append(speech_text.strip())
        emit_desktop_event(recognition_result={
            "request_id": request_id,
            "public_id": str(task.get("public_id", "")),
            "pipeline": str(task.get("pipeline", "")),
            "status": str(task.get("status", "")),
            "summary": "；".join(summaries)[:512],
            "speech_text": "；".join(speech_texts)[:512],
        })
        if any(isinstance(item, dict) and isinstance(item.get("speech"), dict)
               and item["speech"].get("status") == "ready" for item in task["results"]):
            print(f"[recognition] 语音已就绪，下载：recognize audio {request_id}", flush=True)
            if self.audio_ready is not None:
                for item in task["results"]:
                    if (isinstance(item, dict) and isinstance(item.get("speech"), dict)
                            and item["speech"].get("status") == "ready"
                            and isinstance(item.get("item_id"), str) and _ID.fullmatch(item["item_id"])):
                        self.audio_ready(request_id, item["item_id"])


    def _request(self, method, path, **kwargs):
        parsed = urlsplit(self.server)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username or parsed.query or parsed.fragment:
            raise ValueError("识别服务地址缺失或无效，请检查 --endpoint 对应的 /services 是否包含 recognition-srv")
        try:
            return requests.request(method, self.server + "/v1/recognition" + path,
                                    headers={"Authorization": "Bearer " + self.token},
                                    timeout=kwargs.pop("timeout", (5, 30)), allow_redirects=False, **kwargs)
        except requests.RequestException:
            raise ValueError("识别请求连接失败或超时，请稍后重试") from None

    def _json(self, method, path, **kwargs):
        with self._request(method, path, **kwargs) as response:
            try:
                body = response.json()
            except (ValueError, requests.RequestException):
                raise ValueError("识别服务未返回 JSON，请检查服务地址和代理路由") from None
            if not isinstance(body, dict) or response.status_code not in (200, 202) or body.get("code") != 200:
                code = body.get("code") if isinstance(body, dict) else response.status_code
                messages = {
                    401: "设备凭证失效，请重新启动模拟器",
                    6006: "设备已解绑或重置，请重新绑定后使用",
                    40300: "无权访问该设备",
                    40901: "识别未开启或配置已变更，请检查设备设置",
                    41500: "不支持的音频或图片格式",
                    42200: "音频或图片文件损坏、截断或像素尺寸超限",
                    429: "本月识别次数、录音时长或识图张数额度已用完",
                    50300: "私有对象存储未启用或模型 Key 尚未配置",
                    40000: "媒体或请求参数不符合要求",
                    50000: "识别服务内部错误或繁忙，请稍后重试",
                }
                raise ValueError(messages.get(code, "识别请求失败") + f"（code={code}）")
            return body["data"]

    @staticmethod
    def _id(value):
        if not _ID.fullmatch(value):
            raise ValueError("任务号或子项标识无效")
        return value

    @staticmethod
    def _require_available(state):
        if state.get("effective_enabled"):
            return
        policy = state.get("policy", {})
        if policy.get("enabled") is False:
            raise ValueError("设备 AI识别开关未开启，请在设备设置中开启并保存")
        if policy.get("allowed") is False:
            raise ValueError("管理员已禁止此设备使用 AI识别，请联系管理员")
        if policy.get("enabled") is not True:
            raise ValueError("设备识别状态不可用，请执行 recognize config 检查服务返回")
        if not policy.get("schemes"):
            raise ValueError("设备尚未选择识别类型，请在设备设置中选择并保存")
        schemes = state.get("schemes", [])
        if len(schemes) != len(policy["schemes"]) or any(not item.get("enabled") for item in schemes):
            raise ValueError("所选识别类型不可用，请检查类型是否已发布、停用或需要重新选择")
        limit = policy.get("monthly_limit")
        used = state.get("usage", {}).get("used")
        if isinstance(limit, int) and isinstance(used, int) and used + len(schemes) > limit:
            raise ValueError("设备本月剩余额度不足以执行所选识别类型，请联系管理员调整额度")
        raise ValueError("设备已开启，但识别服务尚不可用；请管理员检查 AI识别的千问 Key 是否已配置、发布并由服务加载")

    @staticmethod
    def recorder_pipeline(state):
        """Return (pipeline_name, limits_dict, scheme_names, scheme_id) if recorder is enabled."""
        pipelines = state.get("pipelines")
        if isinstance(pipelines, dict):
            asr = pipelines.get("audio_asr_llm")
            if isinstance(asr, dict) and asr.get("effective_enabled"):
                ogg_limit = None
                wav_limit = None
                for item in asr.get("accepted") or ():
                    if not isinstance(item, dict):
                        continue
                    val = item.get("max_file_bytes")
                    if not isinstance(val, int) or val <= 0:
                        continue
                    if item.get("container") == "ogg" and item.get("codec") == "opus":
                        ogg_limit = min(val, MAX_UPLOAD_BYTES)
                    elif item.get("container") == "wav":
                        wav_limit = min(val, MAX_UPLOAD_BYTES)
                max_bytes = ogg_limit if ogg_limit is not None else (wav_limit if wav_limit is not None else MAX_UPLOAD_BYTES)
                schemes = [s for s in (asr.get("schemes") or ()) if isinstance(s, dict)]
                names = [s.get("name", "") for s in schemes if s.get("name")]
                scheme_id = next((s.get("scheme_id", "") for s in schemes if s.get("scheme_id")), "")
                if scheme_id:
                    limits = {
                        "max_file_bytes": max_bytes,
                        "max_audio_seconds": 0,
                        "accepts_ogg_opus": ogg_limit is not None,
                        "ogg_max_file_bytes": ogg_limit or MAX_UPLOAD_BYTES,
                        "wav_max_file_bytes": wav_limit or MAX_UPLOAD_BYTES,
                    }
                    return "audio_asr_llm", limits, names, scheme_id
            direct = pipelines.get("audio_direct")
            if isinstance(direct, dict) and direct.get("effective_enabled"):
                limits = direct.get("upload_limits") or state.get("upload_limits") or {}
                names = [s.get("name", "") for s in (direct.get("schemes") or ())
                         if isinstance(s, dict) and s.get("name")]
                return "audio_direct", limits, names, ""
        if state.get("effective_enabled"):
            names = [s.get("name", "") for s in (state.get("schemes") or ())
                     if isinstance(s, dict) and s.get("name")]
            return "audio_direct", state.get("upload_limits") or {}, names, ""
        return None, None, [], ""

    @classmethod
    def require_recorder_available(cls, state):
        pipeline, limits, names, scheme_id = cls.recorder_pipeline(state)
        if pipeline is not None:
            return pipeline, limits, names, scheme_id
        policy = state.get("policy") or {}
        schemes = state.get("schemes") or []
        has_asr_scheme = any(isinstance(s, dict) and s.get("pipeline") == "audio_asr_llm" and s.get("enabled")
                             for s in schemes)
        if policy.get("enabled") is True and policy.get("allowed") is not False and has_asr_scheme:
            limit_sec = policy.get("monthly_audio_seconds")
            used_sec = (state.get("usage") or {}).get("audio_seconds")
            if isinstance(limit_sec, int) and limit_sec > 0 and isinstance(used_sec, int) and used_sec >= limit_sec:
                raise ValueError("设备本月会议录音时长额度已用完，请联系管理员调整额度")
            raise ValueError("设备已开启 AI 会议纪要，但服务尚不可用；请管理员检查私有对象存储和千问 Key 是否已配置并发布")
        cls._require_available(state)
        raise ValueError("设备 AI 录音笔服务未开启")

    @staticmethod
    def pcm_to_wav(pcm_data, sample_rate=16000, channels=1):
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav_out:
            wav_out.setnchannels(channels)
            wav_out.setsampwidth(2)
            wav_out.setframerate(sample_rate)
            wav_out.writeframes(pcm_data)
        return buffer.getvalue()

    def fetch_config(self):
        return self._json("GET", "/config")

    def fetch_task(self, request_id):
        return self._json("GET", "/requests/" + self._id(request_id))

    def negotiate(self, pipelines, *, audio_formats=None, image_formats=None):
        payload = {"pipelines": list(pipelines)}
        if audio_formats:
            payload["audio_formats"] = list(audio_formats)
        if image_formats:
            payload["image_formats"] = list(image_formats)
        return self._json("POST", "/device/negotiate", json=payload)

    def negotiate_image(self):
        return self.negotiate(
            ["image_batch_llm"],
            image_formats=[
                {"container": "jpeg"},
                {"container": "png"},
                {"container": "webp"},
            ],
        )

    def negotiate_audio(self):
        return self.negotiate(
            ["audio_direct", "audio_asr_llm"],
            audio_formats=[
                {"codec": "opus", "container": "ogg", "sample_rate_hz": 16000, "channels": 1},
                {"codec": "pcm_s16le", "container": "wav", "sample_rate_hz": 16000, "channels": 1},
            ],
        )

    def upload_prepared_audio(self, config_revision, prepared, *, scheme_id="", request_id=None):
        """Upload a PreparedAudio payload for audio_direct or audio_asr_llm."""
        req_id = self._id(request_id) if request_id else ("sim_aud_" + uuid.uuid4().hex[:24])
        fields = {
            "request_id": req_id,
            "config_revision": str(int(config_revision)),
            "media_type": "audio",
            "audio_format": prepared.audio_format,
        }
        if prepared.pipeline == "audio_asr_llm":
            if not scheme_id:
                raise ValueError("AI 会议纪要必须指定 scheme_id")
            fields["scheme_id"] = scheme_id
            fields["container"] = prepared.container
            fields["sample_rate"] = str(int(prepared.sample_rate))
            fields["channels"] = str(int(prepared.channels))
            timeout = (5, 300)
        else:
            if prepared.audio_format == "pcm_s16le":
                fields["sample_rate"] = str(int(prepared.sample_rate))
                fields["channels"] = str(int(prepared.channels))
            timeout = (5, 30)
        print(f"[recognition] AI 音频识别任务号 {req_id}（{prepared.pipeline}，{prepared.size_bytes} 字节）", flush=True)
        return self._json(
            "POST",
            "/requests",
            data=fields,
            files={"files": (prepared.filename, prepared.data, prepared.mime_type)},
            timeout=timeout,
        )

    @staticmethod
    def image_pipeline(payload):
        """Return (effective_enabled, config_revision, schemes, limits) from negotiate or /config."""
        from image_recognition import (
            DEFAULT_IMAGE_BATCH_BYTES,
            DEFAULT_IMAGE_BATCH_FILES,
            DEFAULT_IMAGE_FILE_BYTES,
            HARD_MAX_IMAGE_BATCH_FILES,
            HARD_MAX_IMAGE_FILE_BYTES,
        )

        if not isinstance(payload, dict):
            return False, 0, [], {}
        revision = payload.get("config_revision")
        if not isinstance(revision, int):
            policy = payload.get("policy")
            revision = policy.get("revision", 0) if isinstance(policy, dict) else 0
        pipelines = payload.get("pipelines")
        img = pipelines.get("image_batch_llm") if isinstance(pipelines, dict) else None
        if not isinstance(img, dict):
            return False, revision, [], {}

        schemes = []
        for s in img.get("schemes") or ():
            if isinstance(s, dict) and s.get("scheme_id"):
                schemes.append({
                    "scheme_id": str(s["scheme_id"]),
                    "scheme_version": int(s.get("scheme_version") or 1),
                    "name": str(s.get("name") or s["scheme_id"]),
                })

        accepted = [a for a in (img.get("accepted_images") or ()) if isinstance(a, dict)]
        containers = [str(a.get("container", "")).lower() for a in accepted if a.get("container")]
        jpeg_spec = next((a for a in accepted if str(a.get("container", "")).lower() == "jpeg"), None)
        chosen = jpeg_spec or (accepted[0] if accepted else {})
        max_file_bytes = chosen.get("max_file_bytes")
        if not isinstance(max_file_bytes, int) or max_file_bytes <= 0:
            max_file_bytes = DEFAULT_IMAGE_FILE_BYTES
        max_batch_files = chosen.get("max_batch_files")
        if not isinstance(max_batch_files, int) or max_batch_files <= 0:
            max_batch_files = DEFAULT_IMAGE_BATCH_FILES
        max_batch_bytes = chosen.get("max_batch_bytes")
        if not isinstance(max_batch_bytes, int) or max_batch_bytes <= 0:
            max_batch_bytes = DEFAULT_IMAGE_BATCH_BYTES

        limits = {
            "max_file_bytes": min(max_file_bytes, HARD_MAX_IMAGE_FILE_BYTES),
            "max_batch_files": min(max_batch_files, HARD_MAX_IMAGE_BATCH_FILES),
            "max_batch_bytes": min(max_batch_bytes, DEFAULT_IMAGE_BATCH_BYTES),
            "containers": containers or ["jpeg"],
            "accepts_jpeg": (not containers) or ("jpeg" in containers),
        }
        return bool(img.get("effective_enabled")), int(revision or 0), schemes, limits

    @classmethod
    def require_image_available(cls, config_state, negotiate_state=None, *, negotiate_error=None):
        """Return (config_revision, schemes, limits) for image_batch_llm or raise actionable ValueError."""
        for source in (negotiate_state, config_state):
            enabled, revision, schemes, limits = cls.image_pipeline(source)
            if enabled:
                return revision, schemes, limits

        policy = (config_state or {}).get("policy") or {}
        if policy.get("enabled") is False:
            raise ValueError("设备 AI 识别开关未开启，请在设备设置中开启并保存")
        if policy.get("allowed") is False:
            raise ValueError("管理员已禁止此设备使用 AI 识别，请联系管理员")
        schemes = (config_state or {}).get("schemes") or []
        image_schemes = [
            s for s in schemes
            if isinstance(s, dict) and s.get("pipeline") == "image_batch_llm" and s.get("enabled")
        ]
        if not image_schemes:
            raise ValueError("设备尚未选择可用的 AI 识图方案，请在设备设置中开启并选择 AI 识图方案")
        usage = (config_state or {}).get("usage") or {}
        monthly_limit = policy.get("monthly_limit")
        used = usage.get("used")
        if isinstance(monthly_limit, int) and isinstance(used, int) and used >= monthly_limit:
            raise ValueError("设备本月 AI 识别次数额度已用完，请联系管理员调整额度")
        img_limit = policy.get("monthly_image_limit")
        img_used = usage.get("image_count")
        if isinstance(img_limit, int) and isinstance(img_used, int) and img_used >= img_limit:
            raise ValueError("设备本月 AI 识图张数额度已用完，请联系管理员调整额度")
        if negotiate_error is not None:
            raise ValueError(str(negotiate_error))
        raise ValueError("设备已开启 AI 识图，但服务尚不可用；请管理员检查私有对象存储和视觉模型 Key 是否已配置并发布")

    def upload_images(
        self,
        config_revision,
        images,
        *,
        scheme_id="",
        question="",
        trigger="manual",
        request_id=None,
        limits=None,
    ):
        """Upload one or more prepared images to POST /v1/recognition/requests (media_type=image)."""
        from image_recognition import (
            DEFAULT_IMAGE_BATCH_BYTES,
            DEFAULT_IMAGE_BATCH_FILES,
            DEFAULT_IMAGE_FILE_BYTES,
            HARD_MAX_IMAGE_BATCH_FILES,
            HARD_MAX_IMAGE_FILE_BYTES,
            MAX_QUESTION_CHARS,
            PreparedImage,
            VALID_TRIGGERS,
        )

        if not images:
            raise ValueError("至少需要上传 1 张图片")
        limits = limits or {}
        max_batch_files = min(int(limits.get("max_batch_files", DEFAULT_IMAGE_BATCH_FILES)), HARD_MAX_IMAGE_BATCH_FILES)
        max_file_bytes = min(int(limits.get("max_file_bytes", DEFAULT_IMAGE_FILE_BYTES)), HARD_MAX_IMAGE_FILE_BYTES)
        max_batch_bytes = min(int(limits.get("max_batch_bytes", DEFAULT_IMAGE_BATCH_BYTES)), DEFAULT_IMAGE_BATCH_BYTES)

        if len(images) > max_batch_files:
            raise ValueError(f"单次最多上传 {max_batch_files} 张图片")

        question = (question or "").strip()
        if len(question) > MAX_QUESTION_CHARS:
            raise ValueError(f"提问内容不能超过 {MAX_QUESTION_CHARS} 个字符")
        trigger = (trigger or "manual").strip() or "manual"
        if trigger not in VALID_TRIGGERS:
            raise ValueError("trigger 仅支持 manual/voice/scheduled/motion")

        file_parts = []
        total_bytes = 0
        for index, item in enumerate(images, start=1):
            if isinstance(item, PreparedImage):
                fname, payload, mime = item.filename, item.data, item.mime_type
            elif isinstance(item, tuple) and len(item) == 3:
                fname, payload, mime = item
            else:
                raise ValueError("图片上传项格式无效")
            if not payload:
                raise ValueError(f"第 {index} 张图片为空")
            if len(payload) > max_file_bytes:
                raise ValueError(f"第 {index} 张图片超过单图大小上限")
            total_bytes += len(payload)
            file_parts.append(("files", (fname or f"snapshot_{index}.jpg", payload, mime or "image/jpeg")))

        if total_bytes > max_batch_bytes:
            raise ValueError("图片批次总大小超过上传上限")

        req_id = self._id(request_id) if request_id else ("sim_img_" + uuid.uuid4().hex[:24])
        fields = {
            "request_id": req_id,
            "config_revision": str(int(config_revision)),
            "media_type": "image",
            "trigger": trigger,
        }
        if scheme_id and scheme_id.strip():
            fields["scheme_id"] = scheme_id.strip()
        if question:
            fields["question"] = question

        print(f"[recognition] AI 识图任务号 {req_id}（{len(file_parts)} 张，{total_bytes} 字节）", flush=True)
        return self._json(
            "POST",
            "/requests",
            data=fields,
            files=file_parts,
            timeout=(5, 120),
        )

    def upload_pcm(self, state, data, sample_rate=16000, channels=1, pipeline=None, scheme_id=""):
        if pipeline == "audio_asr_llm":
            wav_bytes = self.pcm_to_wav(data, sample_rate=sample_rate, channels=channels)
            return self._upload_data(
                state, wav_bytes, "recording.wav", sample_rate, channels, "wav",
                pipeline="audio_asr_llm", scheme_id=scheme_id,
            )
        return self._upload_data(state, data, "recording.pcm", sample_rate, channels, "pcm_s16le")

    def upload_ogg_opus(self, state, ogg_bytes, sample_rate=16000, channels=1, scheme_id=""):
        _, limits, _, default_scheme_id = self.recorder_pipeline(state)
        limits = limits or {"ogg_max_file_bytes": MAX_UPLOAD_BYTES}
        scheme_id = scheme_id or default_scheme_id
        if not scheme_id:
            raise ValueError("未找到可用的 AI 会议纪要识别类型，请检查设备设置")
        maximum = min(int(limits.get("ogg_max_file_bytes", MAX_UPLOAD_BYTES)), MAX_UPLOAD_BYTES)
        if not ogg_bytes or len(ogg_bytes) > maximum:
            raise ValueError("音频文件超过设备上传上限")
        if len(ogg_bytes) < 28 or ogg_bytes[:4] != b"OggS":
            raise ValueError("Ogg Opus 音频格式无效")
        request_id = "sim_" + uuid.uuid4().hex
        print(f"[recognition] 任务号 {request_id}", flush=True)
        return self._json(
            "POST", "/requests",
            data={
                "request_id": request_id,
                "config_revision": str(state["policy"]["revision"]),
                "scheme_id": scheme_id,
                "media_type": "audio",
                "audio_format": "opus",
                "container": "ogg",
                "sample_rate": str(sample_rate),
                "channels": str(channels),
            },
            files={"files": ("audio.ogg", ogg_bytes, "audio/ogg")},
            timeout=(5, 300),
        )

    @staticmethod
    def format_error(error):
        if type(error) is ValueError:
            return str(error)
        if isinstance(error, requests.RequestException):
            return "识别请求网络中断，请稍后重试"
        if isinstance(error, OSError):
            return "语音文件保存失败，请检查输出目录权限和磁盘空间"
        return "识别服务响应格式不正确，请检查服务端与模拟器版本"

    def upload(self, filename, sample_rate=16000, channels=1, audio_format=None):
        state = self.fetch_config()
        self._require_available(state)
        limits = state["upload_limits"]
        maximum = min(int(limits["max_file_bytes"]), MAX_UPLOAD_BYTES)
        try:
            with Path(filename).open("rb") as source:
                data = source.read(maximum + 1)
        except FileNotFoundError:
            raise ValueError("音频文件不存在，请检查实际文件名和路径：" + filename) from None
        except IsADirectoryError:
            raise ValueError("所选路径是文件夹，请选择音频文件：" + filename) from None
        except PermissionError:
            raise ValueError("无权读取音频文件，请检查文件权限或占用情况：" + filename) from None
        except OSError:
            raise ValueError("音频文件读取失败，请检查路径和磁盘状态：" + filename) from None
        return self._upload_data(state, data, filename, sample_rate, channels, audio_format)

    def record_once(self, stop_event):
        if sys.platform != "win32":
            raise ValueError("recognize record 仅支持 Windows 麦克风采集；其他平台请上传音频文件")
        if self.capture is None or stop_event is None:
            raise ValueError("麦克风录音入口未就绪")
        state = self._json("GET", "/config")
        self._require_available(state)
        limits = state["upload_limits"]
        if limits["max_audio_seconds"] < 10 or limits["max_file_bytes"] < 320044:
            raise ValueError("当前类型的上传限制不足10秒PCM录音，请调整类型限制后重试")
        if stop_event.is_set():
            raise ValueError("录音已取消，未上传")
        data = self.capture(stop_event)
        if stop_event.is_set():
            raise ValueError("录音已取消，未上传")
        if len(data) != 320000:
            raise ValueError("录音不足10秒，未上传")
        print("[recognition] 录音完成，正在上传一次识别任务", flush=True)
        return self._upload_data(state, data, "recording.pcm", 16000, 1, "pcm_s16le")

    def _upload_data(self, state, data, filename, sample_rate, channels, audio_format, pipeline=None, scheme_id=""):
        if pipeline == "audio_asr_llm":
            _, limits, _, default_scheme_id = self.recorder_pipeline(state)
            limits = limits or {"max_file_bytes": MAX_UPLOAD_BYTES, "max_audio_seconds": 0}
            scheme_id = scheme_id or default_scheme_id
            if not scheme_id:
                raise ValueError("未找到可用的 AI 会议纪要识别类型，请检查设备设置")
        else:
            limits = state["upload_limits"]
        maximum = min(int(limits.get("max_file_bytes", MAX_UPLOAD_BYTES)), MAX_UPLOAD_BYTES)
        max_seconds = limits.get("max_audio_seconds", 0)
        if len(data) > maximum:
            raise ValueError("音频文件超过设备上传上限")
        audio_format = audio_format or ("pcm_s16le" if Path(filename).suffix.lower() == ".pcm" else "wav")
        if pipeline == "audio_asr_llm":
            try:
                with wave.open(io.BytesIO(data), "rb") as audio:
                    duration = audio.getnframes() / audio.getframerate()
                    valid = (audio.getsampwidth() == 2 and audio.getcomptype() == "NONE"
                             and audio.getnchannels() in (1, 2) and 8000 <= audio.getframerate() <= 48000
                             and duration >= 1 and (not max_seconds or duration <= max_seconds))
                    wav_rate, wav_channels = audio.getframerate(), audio.getnchannels()
            except (wave.Error, EOFError, ZeroDivisionError):
                valid = False
                wav_rate, wav_channels = sample_rate, channels
            fields = {
                "scheme_id": scheme_id,
                "audio_format": "pcm_s16le",
                "container": "wav",
                "sample_rate": str(wav_rate),
                "channels": str(wav_channels),
            }
            upload_name, mime = "audio.wav", "audio/wav"
        elif audio_format == "pcm_s16le":
            if not 8000 <= sample_rate <= 48000 or channels not in (1, 2):
                raise ValueError("PCM 采样率须为 8000–48000，声道须为 1 或 2")
            duration = len(data) / (sample_rate * channels * 2)
            duration_ok = duration >= 1 and (not max_seconds or duration <= max_seconds)
            valid = len(data) % (channels * 2) == 0 and len(data) + 44 <= maximum and duration_ok
            fields = {"audio_format": audio_format, "sample_rate": str(sample_rate), "channels": str(channels)}
            upload_name, mime = "audio.pcm", "application/octet-stream"
        else:
            try:
                with wave.open(io.BytesIO(data), "rb") as audio:
                    duration = audio.getnframes() / audio.getframerate()
                    duration_ok = duration >= 1 and (not max_seconds or duration <= max_seconds)
                    valid = (audio.getsampwidth() == 2 and audio.getcomptype() == "NONE"
                             and audio.getnchannels() in (1, 2) and 8000 <= audio.getframerate() <= 48000
                             and duration_ok)
            except (wave.Error, EOFError, ZeroDivisionError):
                valid = False
            fields = {"audio_format": audio_format}
            upload_name, mime = "audio.wav", "audio/wav"
        if not valid:
            raise ValueError("请使用符合大小和时长限制的 PCM S16LE 裸数据或 PCM16 WAV（8–48kHz，单/双声道）")
        request_id = "sim_" + uuid.uuid4().hex
        print(f"[recognition] 任务号 {request_id}", flush=True)
        return self._json("POST", "/requests", data={"request_id": request_id,
                          "config_revision": str(state["policy"]["revision"]), "media_type": "audio", **fields},
                          files={"files": (upload_name, data, mime)},
                          timeout=(5, 300) if pipeline == "audio_asr_llm" else (5, 30))

    @staticmethod
    def _check_download(stop_event, deadline):
        if stop_event is not None and stop_event.is_set():
            raise ValueError("语音下载已取消")
        if time.monotonic() >= deadline:
            raise ValueError("语音下载超时，请重试")

    def _download_body(self, path, limit, stop_event, deadline):
        self._check_download(stop_event, deadline)
        with self._request("GET", path, stream=True, timeout=(5, 1)) as response:
            if response.status_code != 200:
                raise ValueError("语音下载失败")
            data = bytearray()
            # read1 returns after one underlying read, so trickle traffic cannot
            # indefinitely postpone cancellation/deadline checks. Older urllib3
            # falls back to one byte for the same guarantee.
            read1 = getattr(response.raw, "read1", None)
            while True:
                self._check_download(stop_event, deadline)
                try:
                    chunk = read1(65536, decode_content=True) if read1 else response.raw.read(1, decode_content=True)
                except (TransportReadError, OSError):
                    raise ValueError("语音下载中断或超时，请重试") from None
                self._check_download(stop_event, deadline)
                if not chunk:
                    return data
                data.extend(chunk)
                if len(data) > limit:
                    raise ValueError("返回内容超过大小上限")

    def download(self, request_id, item_id=None, stop_event=None):
        deadline = time.monotonic() + 60
        raw = self._download_body("/requests/" + self._id(request_id), 1 << 20, stop_event, deadline)
        body = json.loads(raw)
        if not isinstance(body, dict) or body.get("code") != 200 or not isinstance(body.get("data"), dict):
            raise ValueError("获取语音信息失败")
        task = body["data"]
        saved = []
        for item in task["results"]:
            if item_id is not None and item.get("item_id") != item_id:
                continue
            if item.get("speech", {}).get("status") != "ready":
                continue
            current_item_id = self._id(item["item_id"])
            # Construct the authenticated local route; never follow an upstream URL.
            path = f"/requests/{self._id(request_id)}/audio/{current_item_id}"
            data = self._download_body(path, 10 << 20, stop_event, deadline)
            if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
                raise ValueError("返回的语音不是 WAV 文件")
            self._check_download(stop_event, deadline)
            self.output_dir.mkdir(parents=True, exist_ok=True)
            destination = self.output_dir / f"{request_id}_{current_item_id}.wav"
            with tempfile.NamedTemporaryFile(dir=self.output_dir, delete=False) as output:
                temporary = Path(output.name)
                try:
                    output.write(data)
                    output.close()
                    temporary.replace(destination)
                finally:
                    temporary.unlink(missing_ok=True)
            saved.append(str(destination))
        return saved

    def command(self, line, stop_event=None):
        # Preserve Windows backslashes and spaces without shell parsing.
        action, _, argument = line.strip().partition(" ")
        argument = argument.strip()
        try:
            if action in ("start", "pause", "resume", "stop", "cancel", "state"):
                if argument:
                    raise ValueError(f"用法：recognize {action}")
                if self.recorder is None:
                    raise ValueError("AI 录音笔未就绪")
                if action == "start":
                    self.recorder.start()
                elif action == "pause":
                    self.recorder.pause()
                elif action == "resume":
                    self.recorder.resume()
                elif action == "stop":
                    self.recorder.stop()
                elif action == "cancel":
                    self.recorder.cancel()
                elif action == "state":
                    self.recorder.refresh_config()
                return
            if action == "audio-state":
                if argument:
                    raise ValueError("用法：recognize audio-state")
                if self.audio_recognizer is None:
                    raise ValueError("AI 音频识别未就绪")
                self.audio_recognizer.refresh_config()
                return
            if action == "audio-json":
                if self.audio_recognizer is None:
                    raise ValueError("AI 音频识别未就绪")
                try:
                    payload = json.loads(argument)
                except ValueError:
                    raise ValueError("AI 音频识别请求参数格式无效") from None
                if not isinstance(payload, dict):
                    raise ValueError("AI 音频识别请求参数必须为 JSON 对象")
                mode = str(payload.get("mode") or "file")
                opt = str(payload.get("option_id") or payload.get("scheme_id") or "")
                if mode == "mic_start":
                    self.audio_recognizer.start_mic_recording(option_id=opt)
                elif mode == "mic_stop":
                    self.audio_recognizer.stop_mic_and_submit()
                elif mode == "mic_cancel":
                    self.audio_recognizer.cancel_mic()
                else:
                    self.audio_recognizer.submit_file_async(
                        file_path=str(payload.get("file") or ""),
                        option_id=opt,
                    )
                return
            if action == "image-state":
                if argument:
                    raise ValueError("用法：recognize image-state")
                if self.image_recognizer is None:
                    raise ValueError("AI 识图未就绪")
                self.image_recognizer.refresh_config()
                return
            if action == "image-json":
                if self.image_recognizer is None:
                    raise ValueError("AI 识图未就绪")
                try:
                    payload = json.loads(argument)
                except ValueError:
                    raise ValueError("AI 识图请求参数格式无效") from None
                if not isinstance(payload, dict):
                    raise ValueError("AI 识图请求参数必须为 JSON 对象")
                self.image_recognizer.submit_async(
                    scheme_id=str(payload.get("scheme_id") or ""),
                    question=str(payload.get("question") or ""),
                    trigger=str(payload.get("trigger") or "manual"),
                    image_path=str(payload.get("file") or ""),
                )
                return
            if action in ("image", "snap"):
                if self.image_recognizer is None:
                    raise ValueError("AI 识图未就绪")
                parsed = self._parse_image_command(argument)
                self.image_recognizer.submit_async(
                    scheme_id=parsed["scheme_id"],
                    question=parsed["question"],
                    trigger=parsed["trigger"],
                    image_path=parsed["file"],
                )
                return
            if action == "task":
                if not argument:
                    raise ValueError("用法：recognize task <任务号>")
                result = self.fetch_task(argument)
                if isinstance(result, dict):
                    if result.get("pipeline") == "image_batch_llm":
                        from image_recognition import extract_image_result, format_image_result_text
                        print("[recognition] " + format_image_result_text(extract_image_result(result)), flush=True)
                    elif result.get("pipeline") in ("audio_direct", "audio_asr_llm") or result.get("media_type") == "audio":
                        from audio_recognition_runner import extract_audio_result, format_audio_result_text
                        print("[recognition] " + format_audio_result_text(extract_audio_result(result)), flush=True)
                print("[recognition] " + json.dumps(result, ensure_ascii=False, indent=2), flush=True)
                return
            if action == "record":
                if argument:
                    raise ValueError("用法：recognize record（固定录制10秒）")
                result = self.record_once(stop_event)
            elif action == "config":
                result = self._json("GET", "/config")
            elif action == "pcm":
                parts = argument.split(maxsplit=2)
                if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
                    raise ValueError('用法：recognize pcm 16000 1 "文件路径"')
                result = self.upload(parts[2].strip('"'), sample_rate=int(parts[0]),
                                     channels=int(parts[1]), audio_format="pcm_s16le")
            elif action == "audio":
                if argument == "state":
                    if self.audio_recognizer is None:
                        raise ValueError("AI 音频识别未就绪")
                    self.audio_recognizer.refresh_config()
                    return
                if argument.startswith("submit ") or any(flag in argument for flag in ("--file", "-f", "--scheme", "-s")):
                    if self.audio_recognizer is None:
                        raise ValueError("AI 音频识别未就绪")
                    sub = argument[len("submit "):].strip() if argument.startswith("submit ") else argument
                    parsed = self._parse_audio_command(sub)
                    self.audio_recognizer.submit_file_async(
                        file_path=parsed["file"],
                        option_id=parsed["scheme_id"],
                    )
                    return
                result = self.download(argument)
                if not result:
                    print("[recognition] 暂无就绪语音", flush=True)
            else:
                filename = line.strip().strip('"')
                if not filename:
                    raise ValueError(
                        "用法：recognize image [--scheme 方案] [--question 提问] [--file 图片] | "
                        "start|pause|resume|stop|cancel|state | 文件.pcm/文件.wav | pcm 16000 1 文件路径 | "
                        "config | task 任务号 | audio 任务号"
                    )
                result = self.upload(filename)
            print("[recognition] " + json.dumps(result, ensure_ascii=False, indent=2), flush=True)
        except (ValueError, OSError, KeyError, TypeError, requests.RequestException) as error:
            # Network exceptions can contain credentials/URLs; never dump them.
            print("[recognition] " + self.format_error(error), flush=True)

    @staticmethod
    def _parse_image_command(argument):
        import shlex

        scheme_id = ""
        question_parts = []
        trigger = "manual"
        file_path = ""
        if not argument:
            return {"scheme_id": "", "question": "", "trigger": "manual", "file": ""}
        try:
            # posix=False preserves Windows backslashes (e.g. C:\Users\a\photo.jpg).
            raw_tokens = shlex.split(argument, posix=False)
        except ValueError:
            raw_tokens = argument.split()
        tokens = [
            tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'") else tok
            for tok in raw_tokens
        ]
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if tok in ("--scheme", "-s"):
                if idx + 1 >= len(tokens):
                    raise ValueError("用法：recognize image [--scheme 方案ID] [--question 提问] [--file 图片路径] [--trigger manual|voice|scheduled|motion]")
                scheme_id = tokens[idx + 1]
                idx += 2
            elif tok in ("--question", "-q"):
                if idx + 1 >= len(tokens):
                    raise ValueError("用法：recognize image --question \"想问的问题\"")
                question_parts.append(tokens[idx + 1])
                idx += 2
            elif tok in ("--file", "-f"):
                if idx + 1 >= len(tokens):
                    raise ValueError("用法：recognize image --file \"图片路径\"")
                file_path = tokens[idx + 1]
                idx += 2
            elif tok in ("--trigger", "-t"):
                if idx + 1 >= len(tokens):
                    raise ValueError("用法：recognize image --trigger manual|voice|scheduled|motion")
                trigger = tokens[idx + 1]
                idx += 2
            else:
                question_parts.append(tok)
                idx += 1
        return {
            "scheme_id": scheme_id.strip(),
            "question": " ".join(question_parts).strip(),
            "trigger": trigger.strip() or "manual",
            "file": file_path.strip(),
        }

    @staticmethod
    def _parse_audio_command(argument):
        import shlex

        scheme_id = ""
        file_parts = []
        if not argument:
            raise ValueError('用法：recognize audio submit [--scheme 方案ID] --file "音频路径" | recognize audio state | recognize audio <任务号>')
        try:
            raw_tokens = shlex.split(argument, posix=False)
        except ValueError:
            raw_tokens = argument.split()
        tokens = [
            tok[1:-1] if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'") else tok
            for tok in raw_tokens
        ]
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if tok in ("--scheme", "-s"):
                if idx + 1 >= len(tokens):
                    raise ValueError('用法：recognize audio submit [--scheme 方案ID] --file "音频路径"')
                scheme_id = tokens[idx + 1]
                idx += 2
            elif tok in ("--file", "-f"):
                if idx + 1 >= len(tokens):
                    raise ValueError('用法：recognize audio submit [--scheme 方案ID] --file "音频路径"')
                file_parts.append(tokens[idx + 1])
                idx += 2
            else:
                file_parts.append(tok)
                idx += 1
        file_path = " ".join(file_parts).strip()
        if not file_path:
            raise ValueError('用法：recognize audio submit [--scheme 方案ID] --file "音频路径"')
        return {"scheme_id": scheme_id.strip(), "file": file_path}
