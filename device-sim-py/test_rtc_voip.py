#!/usr/bin/env python3

import ctypes
from fractions import Fraction
import gc
import os
import tempfile
import threading
import time
import unittest
import weakref
from unittest import mock


import rtc_voip


_STATE_FIELDS = {
    "state": "_session_state",
    "hconn": "_active_hconn",
    "audio_file": "_audio_file_path",
    "recv_file": "_recv_file",
    "recv_video_file": "_recv_video_file",
    "recv_audio_path": "_recv_audio_path",
    "recv_video_path": "_recv_video_path",
    "recv_root": "_recv_root",
    "stream_thread": "_stream_thread",
    "video_thread": "_video_thread",
    "video_file": "_video_file_path",
    "session_video_file": "_session_video_file",
    "role": "_session_role",
    "device_id": "_device_id",
    "connect_cb_ref": "_connect_cb_ref",
    "connect_cb_refs": "_connect_cb_refs",
    "whip_connect_timer": "_whip_connect_timer",
    "connect_timer": "_connect_timer",
    "session_generation": "_session_generation",
    "service_active": "_service_active",
    "speaker": "_speaker",
    "mic_capture": "_mic_capture",
    "received_audio": "_received_audio",
    "media_end": "_media_end",
}


class _FakeThread:
    def __init__(self, target, args=(), daemon=None, name=None):
        self.target = target
        self.args = args
        self.daemon = daemon
        self.name = name
        self.started = False

    def start(self):
        self.started = True

    def is_alive(self):
        return self.started

    def join(self, timeout=None):
        self.started = False


class _FakeTimer:
    def __init__(self, interval, callback, args=(), kwargs=None):
        self.interval = interval
        self.callback = callback
        self.args = args
        self.kwargs = kwargs or {}
        self.daemon = False
        self.started = False
        self.cancelled = False

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.callback(*self.args, **self.kwargs)


class RtcVoipTests(unittest.TestCase):
    def setUp(self):
        rtc_voip._callback_guard.start()
        self._saved = {
            name: getattr(rtc_voip, attr_name)
            for name, attr_name in _STATE_FIELDS.items()
        }
        self._bind_runtime = mock.patch.object(
            rtc_voip.process_tirtc_runtime,
            "bind_active_connection",
            return_value=True,
        )
        self._bind_runtime.start()
        self._safe_disconnect = mock.patch.object(
            rtc_voip.sdk, "TiRtcDisconnect", return_value=0)
        self._safe_disconnect.start()
        rtc_voip._stream_stop.clear()

    def tearDown(self):
        rtc_voip._callback_guard.close()
        for handle_name in ("_recv_file", "_recv_video_file"):
            handle = getattr(rtc_voip, handle_name)
            if handle is not None:
                handle.close()
                setattr(rtc_voip, handle_name, None)
        for name, attr_name in _STATE_FIELDS.items():
            setattr(rtc_voip, attr_name, self._saved[name])
        self._safe_disconnect.stop()
        self._bind_runtime.stop()
        rtc_voip._stream_stop.set()

    def test_build_profile_includes_camera_rotation(self):
        rtc_voip._video_file_path = "video.h264"

        with mock.patch.dict(os.environ, {
            "VOIP_CAMERA_ROTATION": "180",
            "VOIP_DOWN_VIDEO_ROTATION": "1",
            "VOIP_ASPECT_RATIO": "1.7777777778",
            "VOIP_SCREEN_WIDTH": "1024",
            "VOIP_SCREEN_HEIGHT": "600",
            "VOIP_HOR_MIRROR": "true",
            "VOIP_VERT_MIRROR": "false",
            "VOIP_OBJECT_FIT": "contain",
            "VOIP_VIDEO_RES_MODE": "fit_screen",
        }), \
                mock.patch.object(rtc_voip, "_down_video_format", "mjpeg"):
            profile = rtc_voip.build_profile(with_video=True)

        self.assertEqual(profile["camera_rotation"], 180)
        self.assertEqual(profile["down_video_rotation"], 1)
        self.assertEqual(profile["screen_width"], 1024)
        self.assertEqual(profile["screen_height"], 600)
        self.assertEqual(profile["aspect_ratio"], 1.7777777778)
        self.assertIs(profile["hor_mirror"], True)
        self.assertIs(profile["vert_mirror"], False)
        self.assertEqual(profile["object_fit"], "contain")
        self.assertEqual(profile["down_video_mt"], "mjpeg")
        self.assertEqual(profile["video_res_mode"], "fit_screen")

    def test_reject_callback_survives_after_sdk_accepts_the_request(self):
        def accept_request(_path, _body, _token, callback, _context):
            callbacks.append(weakref.ref(callback))
            return 0

        callbacks = []
        with mock.patch.object(rtc_voip.sdk, "TiRtcServiceRequest", side_effect=accept_request):
            for room in ("first-room", "second-room"):
                rtc_voip.reject_session("app", "model", "test-token", room, "", 5)
            gc.collect()
            callback = callbacks[0]()
            self.assertIsNotNone(callback)
            self.assertIs(callback, callbacks[1]())
            callback(b'{"code":0}', None)

    def test_voip_hangup_waits_for_in_flight_media_subscription(self):
        entered, release, disconnected = (threading.Event() for _ in range(3))

        def subscribe(_conn, _stream):
            entered.set()
            release.wait(2)
            return 0

        def disconnect(_conn):
            disconnected.set()
            return 0

        rtc_voip._active_hconn = 0x1234
        rtc_voip._session_state = "CONNECTING"
        rtc_voip._stream_thread = rtc_voip._video_thread = None
        with mock.patch.object(rtc_voip.sdk, "TiRtcSubscribeAudio", side_effect=subscribe), \
                mock.patch.object(rtc_voip.sdk, "TiRtcSendCommand"), \
                mock.patch.object(rtc_voip.sdk, "TiRtcDisconnect", side_effect=disconnect), \
                mock.patch.object(rtc_voip, "_close_receive_files"):
            start = threading.Thread(target=rtc_voip._start_media_threads, args=(0x1234,))
            stop = threading.Thread(target=rtc_voip.stop_session)
            start.start()
            try:
                self.assertTrue(entered.wait(1))
                stop.start()
                self.assertTrue(rtc_voip._stream_stop.wait(1))
                self.assertFalse(disconnected.wait(0.05))
            finally:
                release.set()
                start.join(2)
                if stop.ident is not None:
                    stop.join(2)
            self.assertTrue(disconnected.is_set())
            self.assertFalse(stop.is_alive())

    def test_preview_rotation_does_not_change_reported_camera_rotation(self):
        with mock.patch.dict(os.environ, {"VOIP_PREVIEW_ROTATION": "180"}, clear=True):
            profile = rtc_voip.build_profile(with_video=True)
            self.assertEqual(rtc_voip._video_rotation("VOIP_PREVIEW_ROTATION", 90), 180)
        self.assertEqual(profile["camera_rotation"], 270)
        self.assertEqual(profile["aspect_ratio"], 4 / 3)
        self.assertEqual(profile["object_fit"], "contain")
        self.assertNotIn("down_video_rotation", profile)

    def test_build_profile_falls_back_to_contain_for_invalid_object_fit(self):
        with mock.patch.dict(os.environ, {"VOIP_OBJECT_FIT": "cover"}):
            profile = rtc_voip.build_profile(with_video=True)
        self.assertEqual(profile["object_fit"], "contain")

    def test_remote_preview_rotates_clockwise(self):
        import sys
        from pathlib import Path
        from PIL import Image
        from desktop_video import RemoteVideo

        image = Image.new("RGB", (3, 2))
        image.putpixel((0, 0), (255, 0, 0))
        decoder = mock.Mock()
        decoder.sample_aspect_ratio = None
        decoder.decode.return_value = [mock.Mock(width=3, height=2, to_image=lambda: image)]
        av = mock.Mock()
        av.CodecContext.create.return_value = decoder
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(sys.modules, {"av": av}):
            path = Path(directory) / "frame.png"
            preview = RemoteVideo(path, "h264", mock.Mock(), rotation=90)
            preview.receive(b"frame")
            with Image.open(path) as rotated:
                self.assertEqual(rotated.size, (2, 3))
                self.assertEqual(rotated.getpixel((1, 0)), (255, 0, 0))

    def test_remote_preview_preserves_frame_size_and_display_ratio_after_rotation(self):
        import sys
        from pathlib import Path
        from PIL import Image
        from desktop_video import RemoteVideo

        image = Image.new("RGB", (640, 480))
        decoder = mock.Mock()
        decoder.decode.return_value = [mock.Mock(width=640, height=480, to_image=lambda: image)]
        av = mock.Mock()
        av.CodecContext.create.return_value = decoder
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(sys.modules, {"av": av}):
            path = Path(directory) / "frame.png"
            for pixel_ratio, expected_size in ((None, (480, 640)), (Fraction(4, 3), (360, 640))):
                with self.subTest(pixel_ratio=pixel_ratio):
                    decoder.sample_aspect_ratio = pixel_ratio
                    RemoteVideo(path, "h264", mock.Mock(), rotation=90).receive(b"frame")
                    with Image.open(path) as rotated:
                        self.assertEqual(rotated.size, expected_size)

    def test_build_profile_omits_default_down_video_rotation(self):
        with mock.patch.dict(os.environ, {"VOIP_DOWN_VIDEO_ROTATION": "0"}):
            profile = rtc_voip.build_profile(with_video=False)
        self.assertNotIn("down_video_rotation", profile)

        with mock.patch.dict(os.environ, {"VOIP_DOWN_VIDEO_ROTATION": "1"}):
            profile = rtc_voip.build_profile(with_video=False)
        self.assertNotIn("down_video_rotation", profile)

    def test_prewarmed_keyframe_waits_for_answer_and_is_discarded_on_cancel(self):
        for answered in (False, True):
            with self.subTest(answered=answered):
                prepared = threading.Event()
                stop = threading.Event()
                reader = mock.Mock()
                reader.next_frame.return_value = (b"keyframe", True)
                def logged(message):
                    if "关键帧已准备" in message:
                        prepared.set()
                def send(*args):
                    stop.set()
                    return 8
                with mock.patch.object(rtc_voip, "_stream_stop", stop), \
                        mock.patch.object(rtc_voip, "_session_state", "CONNECTING"), \
                        mock.patch.object(rtc_voip, "_active_hconn", 123), \
                        mock.patch.object(rtc_voip, "_media_start_ms", int(time.monotonic() * 1000)), \
                        mock.patch.object(rtc_voip, "_info", side_effect=logged), \
                        mock.patch.object(rtc_voip, "open_video_source", return_value=reader), \
                        mock.patch.object(rtc_voip.sdk, "TiRtcSendVideoStream", side_effect=send) as submit:
                    worker = threading.Thread(target=rtc_voip._video_stream_worker,
                                              args=(123, "camera://0"), kwargs={"prewarm": True})
                    worker.start()
                    try:
                        self.assertTrue(prepared.wait(1))
                        submit.assert_not_called()
                    finally:
                        with rtc_voip._media_ready:
                            rtc_voip._session_state = "IN_CALL" if answered else "DISCONNECTING"
                            rtc_voip._media_ready.notify_all()
                        worker.join(2)
                    self.assertFalse(worker.is_alive())
                    self.assertEqual(submit.call_count, int(answered))
                    reader.next_frame.assert_called_once_with(force_key=True)
                    reader.close.assert_called_once()

    def test_voip_camera_keyframe_uses_wechat_stream(self):
        stop = threading.Event()
        reader = mock.Mock()
        reader.next_frame.return_value = (b"h264", True)
        def send(conn, info, data):
            if submit.call_count == 1:
                return 0
            stop.set()
            self.assertGreaterEqual(info._obj.ts, 2900)
            self.assertEqual(info._obj.stream_id, 1)
            self.assertEqual(info._obj.media, rtc_voip.VIDEO_FORMATS["h264"].media)
            self.assertEqual(info._obj.flags, rtc_voip.TIRTC_FRAME_FLAG_KEY_FRAME)
            return 4
        with mock.patch.object(rtc_voip, "_stream_stop", stop), \
                mock.patch.object(rtc_voip.time, "monotonic", return_value=12.9), \
                mock.patch.object(rtc_voip, "open_video_source", return_value=reader) as opened, \
                mock.patch.object(rtc_voip.sdk, "TiRtcSendVideoStream", side_effect=send) as submit:
            rtc_voip._video_stream_worker(123, "camera://0", media_start_ms=10000)
        opened.assert_called_once_with("camera://0", "h264", profile=rtc_voip.WECHAT_CAMERA, rotation=0)
        self.assertEqual(rtc_voip.WECHAT_CAMERA, (320, 240, 200000, 15))
        self.assertEqual(submit.call_count, 2)
        self.assertEqual(reader.next_frame.call_args_list, [mock.call(force_key=True)] * 2)

    def test_wechat_h264_send_strips_leading_aud_without_changing_slices(self):
        start = b"\x00\x00\x00\x01"
        short_start = b"\x00\x00\x01"
        idr = b"".join(start + bytes((header, 0x80)) for header in (0x67, 0x68, 0x06, 0x65, 0x65, 0x65))
        predicted = b"".join(short_start + bytes((0x41, 0x80)) for _ in range(3))
        aud = start + b"\x09\x10"
        stop = threading.Event()
        reader = mock.Mock()
        reader.next_frame.side_effect = [
            (aud + idr, True),
            (aud, False),
            (short_start + b"\x09\x30" + aud + predicted, False),
            (predicted, False),
            None,
        ]
        sent = []

        def send(_conn, info, data):
            sent.append((bytes(data), info._obj.length, info._obj.flags))
            return len(data)

        with mock.patch.object(rtc_voip, "_up_video_format", "h264"), \
                mock.patch.object(rtc_voip, "_input_video_format", "h264"), \
                mock.patch.object(rtc_voip, "_stream_stop", stop), \
                mock.patch.object(rtc_voip.time, "sleep"), \
                mock.patch.object(rtc_voip, "_check_first_h264_frame"), \
                mock.patch.object(rtc_voip, "open_video_source", return_value=reader) as opened, \
                mock.patch.object(rtc_voip.sdk, "TiRtcSendVideoStream", side_effect=send):
            rtc_voip._video_stream_worker(123, "fixture.h264")

        opened.assert_called_once_with(
            "fixture.h264", "h264", profile=rtc_voip.WECHAT_CAMERA, rotation=0, input_format="h264")
        self.assertEqual(sent, [
            (idr, len(idr), rtc_voip.TIRTC_FRAME_FLAG_KEY_FRAME),
            (predicted, len(predicted), 0),
            (predicted, len(predicted), 0),
        ])

    def test_start_session_waits_for_0x2000_before_starting_audio_and_video_threads(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)  # After tearDown closes receive files on Windows.
        root = temporary.name
        audio_path = os.path.join(root, "audio.g711a")
        video_path = os.path.join(root, "video.h264")
        with open(audio_path, "wb") as f:
            f.write(b"\xd5" * 320)
        with open(video_path, "wb") as f:
            f.write(b"\x00\x00\x00\x01\x67\x00\x00\x00\x01\x68\x00\x00\x00\x01\x65")

        rtc_voip._session_state = "IDLE"
        rtc_voip._active_hconn = None
        rtc_voip._audio_file_path = None
        rtc_voip._recv_root = root
        rtc_voip._stream_thread = None
        rtc_voip._video_thread = None
        rtc_voip._video_file_path = video_path
        rtc_voip._session_video_file = ""
        rtc_voip._session_role = "unknown"
        rtc_voip._device_id = "DEV000001"

        def whip_connect(_peer_id, _token, callback, _user_data):
            callback(0, ctypes.c_void_p(0x1234), None)
            return 0

        with mock.patch.object(rtc_voip, "_log_whip_connect_params"), \
                mock.patch.object(rtc_voip, "convert_audio_to_wav"), \
                mock.patch.object(rtc_voip, "convert_video_to_mp4"), \
                mock.patch.object(rtc_voip.sdk, "TiRtcWhipConnect", side_effect=whip_connect), \
                mock.patch.object(rtc_voip.threading, "Timer", side_effect=_FakeTimer), \
                mock.patch.object(rtc_voip.threading, "Thread", side_effect=_FakeThread) as thread_ctor:
            rtc_voip.start_session(
                "whips://peer",
                "token",
                audio_path,
                with_video=True,
                session_role="wx_caller",
            )
            self.assertEqual(rtc_voip._session_state, "CONNECTING")
            self.assertEqual(rtc_voip._active_hconn, 0x1234)
            self.assertIsNone(rtc_voip._stream_thread)
            self.assertIsNone(rtc_voip._video_thread)
            self.assertIsNotNone(rtc_voip._connect_timer)
            self.assertEqual(thread_ctor.call_count, 0)

            with mock.patch.object(rtc_voip.sdk, "TiRtcSubscribeAudio", return_value=0) as audio, \
                    mock.patch.object(rtc_voip.sdk, "TiRtcSubscribeVideo", return_value=0) as subscribe, \
                    mock.patch.object(rtc_voip.sdk, "TiRtcSendCommand", return_value=0) as command:
                rtc_voip._start_media_threads(0x1234)

            self.assertEqual(audio.call_args.args[1], 0)
            self.assertEqual(subscribe.call_args.args[1], 1)
            self.assertEqual(command.call_args.args[1] & 0xffff, 0x1105)
            self.assertEqual(command.call_args.args[2]._obj.value, 1)
            self.assertEqual(rtc_voip._session_state, "IN_CALL")
            self.assertIsNotNone(rtc_voip._stream_thread)
            self.assertTrue(rtc_voip._stream_thread.started)
            self.assertIsNotNone(rtc_voip._video_thread)
            self.assertTrue(rtc_voip._video_thread.started)
            self.assertEqual(thread_ctor.call_count, 2)

            rtc_voip._start_media_threads(0x1234)
            self.assertEqual(thread_ctor.call_count, 2)

    def test_voice_call_subscribes_to_mobile_audio_when_connected(self):
        rtc_voip._active_hconn = 0x1234
        rtc_voip._session_state = "CONNECTING"
        rtc_voip._session_video_file = ""
        rtc_voip._stream_thread = None
        rtc_voip._connect_timer = None
        frame = rtc_voip.TIRTCFRAMEINFO()
        frame.stream_id = 0
        fixture = b"\xd5" * 320
        frame.length = len(fixture)
        payload = ctypes.create_string_buffer(fixture)
        callbacks = rtc_voip._build_callbacks()
        received = mock.Mock()
        queue = mock.Mock(submit=received)

        def subscribe(conn, stream):
            if stream == frame.stream_id:
                callbacks.on_audio(conn, ctypes.byref(frame), payload)
            return 5

        with mock.patch.object(rtc_voip.threading, "Thread", side_effect=_FakeThread), \
                mock.patch.object(rtc_voip, "_receive_work", queue), \
                mock.patch.object(rtc_voip.sdk, "TiRtcSubscribeAudio", side_effect=subscribe) as audio, \
                mock.patch.object(rtc_voip.sdk, "TiRtcSubscribeVideo") as video, \
                mock.patch.object(rtc_voip.sdk, "TiRtcSendCommand") as command:
            rtc_voip._start_media_threads(0x1234)
            rtc_voip._start_media_threads(0x1234)

        self.assertEqual(audio.call_count, 1)
        conn, stream = audio.call_args.args
        self.assertEqual((conn.value, stream), (0x1234, 0))
        received.assert_called_once_with(("audio", fixture))
        video.assert_not_called()
        command.assert_not_called()
        self.assertTrue(rtc_voip._stream_thread.started)

    def test_failed_audio_subscription_does_not_start_a_one_way_call(self):
        rtc_voip._active_hconn = 0x1234
        rtc_voip._session_state = "CONNECTING"
        rtc_voip._stream_thread = None
        with mock.patch.object(rtc_voip.sdk, "TiRtcSubscribeAudio", return_value=-40006), \
                mock.patch.object(rtc_voip, "_schedule_disconnect_after_callback") as disconnect:
            rtc_voip._start_media_threads(0x1234)

        disconnect.assert_called_once_with(0x1234)
        self.assertIsNone(rtc_voip._stream_thread)

    def test_connect_ack_timeout_disconnects_and_recovers(self):
        with tempfile.TemporaryDirectory() as root:
            audio_path = os.path.join(root, "audio.g711a")
            with open(audio_path, "wb") as f:
                f.write(b"\xd5" * 320)

            rtc_voip._session_state = "IDLE"
            rtc_voip._active_hconn = None
            rtc_voip._audio_file_path = None
            rtc_voip._recv_root = root
            rtc_voip._stream_thread = None
            rtc_voip._video_thread = None
            rtc_voip._video_file_path = ""
            rtc_voip._session_video_file = ""
            rtc_voip._session_role = "unknown"
            rtc_voip._device_id = "DEV000001"

            def whip_connect(_peer_id, _token, callback, _user_data):
                callback(0, ctypes.c_void_p(0x1234), None)
                return 0

            with mock.patch.object(rtc_voip, "_log_whip_connect_params"), \
                    mock.patch.object(rtc_voip, "convert_audio_to_wav"), \
                    mock.patch.object(rtc_voip, "convert_video_to_mp4"), \
                    mock.patch.object(rtc_voip, "emit") as feedback, \
                    mock.patch.object(rtc_voip.sdk, "TiRtcWhipConnect", side_effect=whip_connect), \
                    mock.patch.object(rtc_voip.sdk, "TiRtcDisconnect", return_value=0) as disconnect, \
                    mock.patch.object(rtc_voip.threading, "Timer", side_effect=_FakeTimer):
                rtc_voip.start_session(
                    "whips://peer",
                    "token",
                    audio_path,
                    with_video=False,
                    session_role="device_caller",
                )
                self.assertEqual(rtc_voip._session_state, "CONNECTING")
                self.assertIsNotNone(rtc_voip._connect_timer)
                rtc_voip._connect_timer.fire()
                self.assertEqual(rtc_voip._session_state, "IDLE")
                disconnect.assert_called_once()
                feedback.assert_called_once_with(call_error="timeout")

    def test_missing_whip_callback_times_out_and_recovers(self):
        with tempfile.TemporaryDirectory() as root:
            audio_path = os.path.join(root, "audio.g711a")
            with open(audio_path, "wb") as f:
                f.write(b"\xd5" * 320)

            rtc_voip._session_state = "IDLE"
            rtc_voip._active_hconn = None
            rtc_voip._recv_root = root
            rtc_voip._video_file_path = ""
            rtc_voip._device_id = "DEV000001"
            session_end = mock.Mock()
            old_callback = rtc_voip._session_end_callback
            rtc_voip.set_session_end_callback(session_end)
            try:
                with mock.patch.object(rtc_voip, "_log_whip_connect_params"), \
                        mock.patch.object(
                            rtc_voip.sdk, "TiRtcWhipConnect", return_value=0), \
                        mock.patch.object(
                            rtc_voip.threading, "Timer",
                            side_effect=_FakeTimer):
                    rtc_voip.start_session(
                        "whips://peer", "token", audio_path,
                        with_video=False)
                    timer = rtc_voip._whip_connect_timer
                    self.assertIsNotNone(timer)
                    timer.fire()
            finally:
                rtc_voip.set_session_end_callback(old_callback)

            self.assertEqual(rtc_voip._session_state, "IDLE")
            session_end.assert_called_once_with()

    def test_late_connect_callback_after_cancel_is_disconnected(self):
        with tempfile.TemporaryDirectory() as root:
            audio_path = os.path.join(root, "audio.g711a")
            with open(audio_path, "wb") as f:
                f.write(b"\xd5" * 320)

            rtc_voip._session_state = "IDLE"
            rtc_voip._active_hconn = None
            rtc_voip._recv_root = root
            rtc_voip._video_file_path = ""
            rtc_voip._device_id = "DEV000001"
            rtc_voip._connect_cb_refs = {}
            captured = []
            runtime = rtc_voip.process_tirtc_runtime
            runtime._callback_guard.start()
            self.addCleanup(runtime._callback_guard.close)

            def whip_connect(_peer_id, _token, callback, _user_data):
                captured.append(callback)
                return 0

            with mock.patch.object(rtc_voip, "_log_whip_connect_params"), \
                    mock.patch.object(rtc_voip.sdk, "TiRtcWhipConnect", side_effect=whip_connect), \
                    mock.patch.object(rtc_voip.sdk, "TiRtcDisconnect", return_value=0) as disconnect:
                old_media = rtc_voip.start_session("whips://peer", "token", audio_path, with_video=False)
                self.assertEqual(rtc_voip._session_state, "CONNECTING")

                rtc_voip.stop_session()
                self.assertEqual(rtc_voip._session_state, "IDLE")
                self.assertFalse(old_media.is_set())
                new_media = rtc_voip.start_session("whips://peer", "token", audio_path, with_video=False)
                new_timer = rtc_voip._whip_connect_timer

                captured[0](0, ctypes.c_void_p(0x4321), None)
                rtc_voip._callback_guard.wait_for_all()
                self.assertFalse(old_media.is_set())
                runtime._on_disconnected(0x4321)
                runtime._callback_guard.wait_for_all()
                self.assertTrue(old_media.is_set())
                self.assertFalse(new_media.is_set())
                self.assertEqual(rtc_voip._session_state, "CONNECTING")
                self.assertIs(rtc_voip._whip_connect_timer, new_timer)
                self.assertIsNone(rtc_voip._active_hconn)
                disconnect.assert_called_once()
                self.assertEqual(disconnect.call_args.args[0].value, 0x4321)
                rtc_voip.stop_session()
                captured[1](1, None, None)

    def test_async_connect_failure_notifies_session_end(self):
        with tempfile.TemporaryDirectory() as root:
            audio_path = os.path.join(root, "audio.g711a")
            with open(audio_path, "wb") as f:
                f.write(b"\xd5" * 320)

            rtc_voip._session_state = "IDLE"
            rtc_voip._active_hconn = None
            rtc_voip._recv_root = root
            rtc_voip._video_file_path = ""
            rtc_voip._device_id = "DEV000001"
            rtc_voip._connect_cb_refs = {}
            captured = {}

            def whip_connect(_peer_id, _token, callback, _user_data):
                captured["callback"] = callback
                return 0

            session_end = mock.Mock()
            old_callback = rtc_voip._session_end_callback
            rtc_voip.set_session_end_callback(session_end)
            try:
                with mock.patch.object(rtc_voip, "_log_whip_connect_params"), \
                        mock.patch.object(rtc_voip.sdk, "TiRtcWhipConnect", side_effect=whip_connect), \
                        mock.patch.object(rtc_voip.sdk, "TiRtcGetErrorStr", return_value=b"connect failed"):
                    rtc_voip.start_session("whips://peer", "token", audio_path, with_video=False)
                    captured["callback"](123, ctypes.c_void_p(), None)
            finally:
                rtc_voip.set_session_end_callback(old_callback)

            self.assertEqual(rtc_voip._session_state, "IDLE")
            session_end.assert_called_once_with()

    def test_disconnect_error_keeps_media_end_without_acknowledgement(self):
        media_end = rtc_voip.VoipMediaEnd()
        finished = mock.Mock()
        media_end.when_closed(finished)
        with mock.patch.object(rtc_voip, "_media_end", media_end), \
                mock.patch.object(rtc_voip, "_session_state", "IN_CALL"), \
                mock.patch.object(rtc_voip, "_active_hconn", 0x1234), \
                mock.patch.object(rtc_voip, "_close_receive_files"), \
                mock.patch.object(rtc_voip.sdk, "TiRtcSendCommand"), \
                mock.patch.object(rtc_voip.sdk, "TiRtcGetErrorStr", return_value=b"disconnect failed"), \
                mock.patch.object(rtc_voip.sdk, "TiRtcDisconnect", return_value=-1) as disconnect:
            rtc_voip.stop_session()
            self.assertTrue(media_end.media_stopped.is_set())
            self.assertFalse(media_end.is_set())
            finished.assert_not_called()
            disconnect.assert_called_once()

    def test_late_handle_disconnect_error_keeps_media_end_without_acknowledgement(self):
        media_end = rtc_voip.VoipMediaEnd()
        media_end.mark_media_stopped()
        finished = mock.Mock()
        media_end.when_closed(finished)
        with mock.patch.object(rtc_voip, "_err") as error, \
                mock.patch.object(rtc_voip.sdk, "TiRtcDisconnect", return_value=-1):
            rtc_voip._disconnect_stale_after_callback(0x1234, media_end)
            rtc_voip._callback_guard.wait_for_all()
        error.assert_called_once()
        self.assertFalse(media_end.is_set())
        finished.assert_not_called()

    def test_cancel_on_connect_notifies_session_end_after_explicit_stop(self):
        with tempfile.TemporaryDirectory() as root:
            audio_path = os.path.join(root, "audio.g711a")
            with open(audio_path, "wb") as f:
                f.write(b"\xd5" * 320)

            rtc_voip._session_state = "IDLE"
            rtc_voip._active_hconn = None
            rtc_voip._recv_root = root
            rtc_voip._video_file_path = ""
            rtc_voip._device_id = "DEV000001"
            def whip_connect(_peer_id, _token, callback, _user_data):
                callback(0, ctypes.c_void_p(0x1234), None)
                return 0

            session_end = mock.Mock()
            old_callback = rtc_voip._session_end_callback
            rtc_voip.set_session_end_callback(session_end)
            try:
                with mock.patch.object(rtc_voip, "_log_whip_connect_params"), \
                        mock.patch.object(rtc_voip, "convert_audio_to_wav"), \
                        mock.patch.object(rtc_voip.sdk, "TiRtcWhipConnect", side_effect=whip_connect), \
                        mock.patch.object(rtc_voip.sdk, "TiRtcSendCommand"), \
                        mock.patch.object(rtc_voip.sdk, "TiRtcDisconnect"):
                    rtc_voip.start_session(
                        "whips://peer",
                        "token",
                        audio_path,
                        with_video=False,
                        cancel_on_connect=True,
                    )
                    rtc_voip._callback_guard.wait_for_all()
            finally:
                rtc_voip.set_session_end_callback(old_callback)

            self.assertEqual(rtc_voip._session_state, "IDLE")
            session_end.assert_called_once_with()

    def test_stop_service_stops_session_without_stopping_sdk(self):
        class _Closable:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        speaker = _Closable()
        mic = _Closable()
        rtc_voip._service_active = True
        rtc_voip._speaker = speaker
        rtc_voip._mic_capture = mic

        with mock.patch.object(rtc_voip, "stop_session") as stop_session, \
                mock.patch.object(rtc_voip.sdk, "TiRtcStop") as sdk_stop, \
                mock.patch.object(rtc_voip.sdk, "TiRtcUninit") as sdk_uninit:
            rtc_voip.stop_service()

        stop_session.assert_called_once_with()
        sdk_stop.assert_not_called()
        sdk_uninit.assert_not_called()
        self.assertFalse(rtc_voip._service_active)
        self.assertTrue(speaker.closed)
        self.assertTrue(mic.closed)
        self.assertIsNone(rtc_voip._speaker)
        self.assertIsNone(rtc_voip._mic_capture)

    def test_stop_service_waits_until_active_sdk_callback_returns(self):
        callback_entered = threading.Event()
        release_callback = threading.Event()

        def callback():
            callback_entered.set()
            release_callback.wait(timeout=2.0)

        tracked = rtc_voip._tracked_callback(callback)
        callback_thread = threading.Thread(target=tracked)
        callback_thread.start()
        self.assertTrue(callback_entered.wait(timeout=1.0))

        rtc_voip._service_active = True
        with mock.patch.object(rtc_voip, "stop_session"), \
                mock.patch.object(rtc_voip.sdk, "TiRtcStop") as sdk_stop, \
                mock.patch.object(rtc_voip.sdk, "TiRtcUninit") as sdk_uninit:
            stop_thread = threading.Thread(target=rtc_voip.stop_service)
            stop_thread.start()
            time.sleep(0.05)
            sdk_stop.assert_not_called()
            sdk_uninit.assert_not_called()

            release_callback.set()
            callback_thread.join(timeout=1.0)
            stop_thread.join(timeout=1.0)

        self.assertFalse(stop_thread.is_alive())
        sdk_stop.assert_not_called()
        sdk_uninit.assert_not_called()

    def test_remote_hangup_disconnects_only_after_command_callback_returns(self):
        rtc_voip._session_state = "IN_CALL"
        rtc_voip._active_hconn = 0x1234
        callbacks = rtc_voip._build_callbacks()

        with mock.patch.object(
                rtc_voip.sdk, "TiRtcDisconnect", return_value=0) as disconnect:
            callbacks.on_command(ctypes.c_void_p(0x1234), 0x2001, None, 0)
            rtc_voip._callback_guard.wait_for_all()

        disconnect.assert_called_once()
        self.assertEqual(disconnect.call_args.args[0].value, 0x1234)

    def test_hangup_releases_connection_after_both_media_workers_exit(self):
        runtime = rtc_voip.process_tirtc_runtime
        runtime._callback_guard.start()
        self.addCleanup(runtime._callback_guard.close)
        for local_hangup in (True, False):
            with self.subTest(local_hangup=local_hangup):
                events = mock.Mock()
                rtc_voip._session_state = "IN_CALL"
                rtc_voip._active_hconn = 0x1234
                media_end = rtc_voip._media_end = rtc_voip.VoipMediaEnd()
                media_end.when_closed(events.media_closed)
                rtc_voip._stream_stop.clear()
                rtc_voip._stream_thread = mock.Mock(join=events.audio_join)
                rtc_voip._stream_thread.is_alive.return_value = False
                rtc_voip._video_thread = mock.Mock(join=events.video_join)
                rtc_voip._video_thread.is_alive.return_value = False
                callbacks = rtc_voip._build_callbacks()

                with mock.patch.object(rtc_voip.sdk, "TiRtcSendCommand", events.hangup), \
                        mock.patch.object(rtc_voip.sdk, "TiRtcDisconnect", events.disconnect), \
                        mock.patch.object(rtc_voip, "_close_receive_files", events.close_files), \
                        mock.patch.object(rtc_voip, "_session_end_callback", events.session_end):
                    events.disconnect.return_value = 0
                    if local_hangup:
                        rtc_voip.stop_session()
                    else:
                        callbacks.on_command(ctypes.c_void_p(0x1234), 0x2001, None, 0)
                    rtc_voip._callback_guard.wait_for_all()
                    self.assertFalse(media_end.is_set())
                    # Native release can arrive after another business has taken over.
                    runtime._build_callbacks().on_disconnected(0x1234)
                    runtime._callback_guard.wait_for_all()
                    self.assertTrue(media_end.is_set())

                expected = ["audio_join", "video_join"]
                if local_hangup:
                    expected.append("hangup")
                expected.extend(("disconnect", "close_files"))
                if not local_hangup:
                    expected.append("session_end")
                expected.append("media_closed")
                self.assertEqual([call[0] for call in events.mock_calls], expected)
                self.assertEqual(rtc_voip.get_state(), "IDLE")

    def test_remote_disconnect_joins_media_threads_before_session_end(self):
        order = []

        class _MediaThread:
            def __init__(self, name):
                self.name = name

            def join(self, timeout=None):
                order.append(f"join:{self.name}")

        rtc_voip._session_state = "IN_CALL"
        rtc_voip._active_hconn = 0x1234
        rtc_voip._stream_thread = _MediaThread("audio")
        rtc_voip._video_thread = _MediaThread("video")
        old_callback = rtc_voip._session_end_callback
        rtc_voip.set_session_end_callback(lambda: order.append("session_end"))
        try:
            with mock.patch.object(rtc_voip, "_close_receive_files") as close_files:
                rtc_voip._handle_disconnect(0x1234)
        finally:
            rtc_voip.set_session_end_callback(old_callback)

        self.assertEqual(
            order,
            ["join:audio", "join:video", "session_end"],
        )
        close_files.assert_called_once_with()
        self.assertEqual(rtc_voip._session_state, "IDLE")
        self.assertIsNone(rtc_voip._active_hconn)

    def test_local_and_remote_hangup_release_once_during_active_media(self):
        sending, release = threading.Event(), threading.Event()
        operations = []
        callbacks = rtc_voip._build_callbacks()
        old_handle, new_handle = 0x1234, 0x5678

        def send_frame():
            sending.set()
            release.wait(3)
            operations.append("send returned")

        def disconnect(handle):
            operations.append(handle.value)
            callbacks.on_disconnected(handle)
            return 0

        media = threading.Thread(target=send_frame)
        hangup = threading.Thread(target=rtc_voip.stop_session)
        rtc_voip._active_hconn = old_handle
        rtc_voip._session_state = "IN_CALL"
        rtc_voip._stream_thread = media
        rtc_voip._video_thread = None
        with mock.patch.object(rtc_voip.sdk, "TiRtcSendCommand", return_value=0), \
                mock.patch.object(rtc_voip.sdk, "TiRtcDisconnect", side_effect=disconnect), \
                mock.patch.object(rtc_voip, "_close_receive_files"), \
                mock.patch.object(rtc_voip, "_session_end_callback") as ended:
            media.start()
            hangup.start()
            try:
                self.assertTrue(sending.wait(2))
                self.assertTrue(rtc_voip._stream_stop.wait(2))
                callbacks.on_command(old_handle, 0x2001, None, 0)
                rtc_voip._callback_guard.wait_for_all()
                self.assertEqual(operations, [])
            finally:
                release.set()
                hangup.join(3)
                media.join(3)
            self.assertFalse(hangup.is_alive())
            self.assertFalse(media.is_alive())
            self.assertEqual(rtc_voip.get_state(), "IDLE")

            rtc_voip._active_hconn = new_handle
            rtc_voip._session_state = "IN_CALL"
            rtc_voip._stream_stop.clear()
            callbacks.on_disconnected(old_handle)
            rtc_voip._callback_guard.wait_for_all()
            self.assertEqual(rtc_voip._active_hconn, new_handle)
            self.assertEqual(rtc_voip.get_state(), "IN_CALL")
            self.assertFalse(rtc_voip._stream_stop.is_set())

        self.assertEqual(operations, ["send returned", old_handle])
        ended.assert_not_called()

    def test_voip_video_worker_busy_does_not_kill_thread_and_recovers_with_keyframe(self):
        stop = threading.Event()
        now = [10.0]
        buffer_used = [rtc_voip.sdk.TIRTC_MAX_SEND_BUFFER_BYTES]
        force_keys = []
        send_calls = 0

        class _Reader:
            def next_frame(self, force_key=False):
                force_keys.append((round((now[0] - 10.0) * 1000), force_key))
                return b"\x00\x00\x00\x01\x65" if force_key else b"\x00\x00\x00\x01\x41", force_key

            def close(self):
                pass

        def fake_sleep(seconds):
            now[0] += max(0.067, seconds)
            if now[0] >= 14.0:
                buffer_used[0] = 0

        def send_video(_conn, info, _data):
            nonlocal send_calls
            send_calls += 1
            if send_calls <= 12:
                # 12 consecutive BUSY errors (more than the fatal limit of 10) must NOT kill the thread.
                now[0] += 0.30
                return rtc_voip.TIRTC_E_BUSY
            if send_calls == 13:
                self.assertEqual(info._obj.flags, rtc_voip.TIRTC_FRAME_FLAG_KEY_FRAME)
                return 10
            stop.set()
            return 10

        with mock.patch.object(rtc_voip, "_stream_stop", stop), \
                mock.patch.object(rtc_voip, "_up_video_format", "h264"), \
                mock.patch.object(rtc_voip, "_check_first_h264_frame"), \
                mock.patch.object(rtc_voip.time, "monotonic", side_effect=lambda: now[0]), \
                mock.patch.object(rtc_voip.time, "sleep", side_effect=fake_sleep), \
                mock.patch.object(rtc_voip, "open_video_source", return_value=_Reader()), \
                mock.patch.object(rtc_voip.sdk, "TiRtcGetSendBufferUsed",
                                  side_effect=lambda _h: buffer_used[0]), \
                mock.patch.object(rtc_voip.sdk, "TiRtcSendVideoStream", side_effect=send_video):
            rtc_voip._video_stream_worker(0x1234, "camera://0", media_start_ms=10000)

        self.assertEqual(send_calls, 14)
        self.assertTrue(force_keys[-2][1])
        self.assertFalse(force_keys[-1][1])

    def test_voip_defers_mic_open_until_connected_skips_sleep_and_preserves_ratecv_state(self):
        import audioop
        import numpy as np

        old_hw = rtc_voip._hardware_audio_enabled
        old_mic_dev = rtc_voip._mic_device
        old_up_fmt = rtc_voip._up_audio_format
        old_echo = rtc_voip._audio_echo
        old_playback = rtc_voip._playback_enabled
        try:
            # 1) configure_hardware_audio(True) must NOT instantiate MicCapture during ringing.
            fake_speaker = mock.Mock()
            with mock.patch("audio_device.select_mic", return_value=7), \
                    mock.patch("audio_device.MicCapture") as mic_cls, \
                    mock.patch.object(rtc_voip, "configure_playback",
                                      side_effect=lambda enable: setattr(rtc_voip, "_speaker", fake_speaker if enable else None)), \
                    mock.patch("rtc_aec.create_desktop_aec", return_value=None):
                rtc_voip.configure_hardware_audio(True, fmt="alaw_8khz")
                mic_cls.assert_not_called()
                self.assertIsNone(rtc_voip._mic_capture)
                self.assertTrue(rtc_voip._hardware_audio_enabled)
                self.assertEqual(rtc_voip._mic_device, 7)

            # 2) On 0x2000 (_audio_stream_worker), MicCapture opens lazily, uses no software sleep,
            #    preserves audioop.ratecv state across 40ms frames, and closes on exit.
            t = np.arange(1280) / 16000.0
            full_pcm = (np.sin(2 * np.pi * 440.0 * t) * 12000).astype(np.int16).tobytes()
            chunk1, chunk2 = full_pcm[:1280], full_pcm[1280:]
            expected_8k, _ = audioop.ratecv(full_pcm, 2, 1, 16000, 8000, None)
            expected_alaw = rtc_voip.alaw_encode(expected_8k)

            fake_mic = mock.Mock()
            fake_mic.read.side_effect = [chunk1, chunk2]
            sent_payloads = []
            ratecv_states_passed = []
            real_ratecv = audioop.ratecv

            def tracking_ratecv(fragment, width, nchannels, inrate, outrate, state):
                ratecv_states_passed.append(state)
                return real_ratecv(fragment, width, nchannels, inrate, outrate, state)

            def fake_send(_hconn, info, buf):
                sent_payloads.append(bytes(buf)[:info._obj.length])
                if len(sent_payloads) >= 2:
                    rtc_voip._stream_stop.set()
                return info._obj.length

            rtc_voip._up_audio_format = "alaw_8khz"
            rtc_voip._audio_echo = None
            rtc_voip._stream_stop.clear()
            with mock.patch("audio_device.MicCapture", return_value=fake_mic) as mic_cls, \
                    mock.patch.object(rtc_voip.audioop, "ratecv", side_effect=tracking_ratecv), \
                    mock.patch.object(rtc_voip.time, "sleep") as sleep_mock, \
                    mock.patch.object(rtc_voip.sdk, "TiRtcSendAudioStream", side_effect=fake_send):
                rtc_voip._audio_stream_worker(0x1234, "", media_start_ms=0)

            mic_cls.assert_called_once_with(7)
            fake_mic.close.assert_called_once_with()
            sleep_mock.assert_not_called()
            self.assertEqual(len(ratecv_states_passed), 2)
            self.assertIsNone(ratecv_states_passed[0])
            self.assertIsNotNone(ratecv_states_passed[1])
            self.assertEqual(b"".join(sent_payloads), expected_alaw)
        finally:
            rtc_voip._hardware_audio_enabled = old_hw
            rtc_voip._mic_device = old_mic_dev
            rtc_voip._up_audio_format = old_up_fmt
            rtc_voip._audio_echo = old_echo
            rtc_voip._playback_enabled = old_playback


if __name__ == "__main__":
    unittest.main()
