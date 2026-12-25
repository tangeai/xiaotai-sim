#!/usr/bin/env python3

import ctypes
import threading
import time
import unittest
from unittest import mock

import rtc_ai
import rtc_call
import rtc_stream
from sdk_callback_guard import SdkCallbackGuard
from tirtc_runtime import TiRtcRuntime
from tirtc_runtime import ServiceKind
from tirtc_sdk import TIRTCCALLBACKS


class SdkLifecycleTests(unittest.TestCase):
    def test_stream_error_waits_for_active_send_and_only_closes_its_viewer(self):
        entered, release, survivor_sent, disconnected = (threading.Event() for _ in range(4))
        stop = threading.Event()
        source = mock.Mock(live_video=False, live_audio=False)
        source.has_video.return_value = False
        source.next_audio_packet.return_value = (b"audio", 40)
        source.get_audio_format.return_value = mock.Mock(media=1, flags=0)
        viewers = {n: rtc_stream._StreamConnection(pending=False, send_audio_subscribed=True)
                   for n in (0x101, 0x202)}
        operations = []
        guard = SdkCallbackGuard()
        guard.start()
        self.addCleanup(guard.close)

        def send(handle, _frame, _data):
            if handle.value == 0x101:
                entered.set()
                release.wait(3)
                operations.append("send returned")
            else:
                survivor_sent.set()
                stop.set()
            return 0

        def disconnect(handle):
            operations.append(handle.value)
            disconnected.set()
            callbacks.on_disconnected(handle)
            return 0

        with mock.patch.multiple(rtc_stream, _connections=viewers, _stop_event=stop,
                                 _callback_guard=guard, _active_thread=None), \
                mock.patch.object(rtc_stream.sdk, "TiRtcSendAudioStream", side_effect=send), \
                mock.patch.object(rtc_stream.sdk, "TiRtcGetErrorStr", return_value=b"test connection error"), \
                mock.patch.object(rtc_stream.sdk, "TiRtcDisconnect", side_effect=disconnect):
            callbacks = rtc_stream._build_callbacks()
            worker = threading.Thread(target=rtc_stream._stream_worker, args=(source,))
            worker.start()
            try:
                self.assertTrue(entered.wait(2))
                callbacks.on_conn_error(0x101, -1)
                callbacks.on_conn_error(0x101, -1)
                self.assertFalse(disconnected.wait(0.05))
                release.set()
                self.assertTrue(survivor_sent.wait(2))
            finally:
                release.set()
                stop.set()
                worker.join(3)
                guard.wait_for_all()
            self.assertFalse(worker.is_alive())
            self.assertEqual(operations, ["send returned", 0x101])
            self.assertEqual(set(viewers), {0x202})

    def test_stream_stop_joins_sender_before_disconnect(self):
        events = mock.Mock()
        thread = mock.Mock(join=events.join)
        thread.is_alive.return_value = False
        with mock.patch.multiple(
                rtc_stream, _service_active=True, _active_thread=thread,
                _connections={0x1234: rtc_stream._StreamConnection(pending=False)},
                _stop_event=threading.Event(), _talkback_work=None), \
                mock.patch.object(rtc_stream.sdk, "TiRtcDisconnect", events.disconnect), \
                mock.patch.object(rtc_stream, "_close_talkback_file"), \
                mock.patch.object(rtc_stream, "_close_talkback_playback"):
            rtc_stream.stop_service()
        self.assertEqual([call[0] for call in events.mock_calls], ["join", "disconnect"])

    def test_remote_call_teardown_stops_media_before_disconnect(self):
        for module in (rtc_ai, rtc_call):
            with self.subTest(module=module.__name__):
                events = mock.Mock()
                guard = mock.Mock()
                guard.defer.side_effect = lambda action, **_kwargs: action()
                state = dict(_active_hconn=0x1234, _session_state="IN_CALL",
                             _callback_guard=guard, _session_end_callback=events.finished)
                if module is rtc_call:
                    media_stop = mock.patch.object(module._media, "stop", events.stop_media)
                else:
                    state.update(_stream_stop=threading.Event(), _session_generation=42,
                                 _terminal_notified_generation=0, _connect_timer=None,
                                 _start_response_timer=None, _stream_thread=object())
                    state.update(_receive_work=None, _recv_recorder=None)
                    media_stop = mock.patch.object(
                        module, "join_worker_before_uninit",
                        side_effect=lambda thread, *_args: events.stop_media() if thread is not None else None)
                with mock.patch.multiple(module, **state), media_stop, \
                        mock.patch.object(module.sdk, "TiRtcDisconnect", events.disconnect):
                    module._schedule_disconnect_after_callback(0x1234)
                self.assertEqual(
                    [call[0] for call in events.mock_calls],
                    ["stop_media", "disconnect", "finished"],
                )

    def _start_blocked_callback(self, guard):
        entered = threading.Event()
        release = threading.Event()

        def callback():
            entered.set()
            release.wait(timeout=2.0)

        thread = threading.Thread(target=guard.wrap(callback))
        thread.start()
        self.assertTrue(entered.wait(timeout=1.0))
        return release, thread

    def test_callback_guard_waits_for_callback_return(self):
        guard = SdkCallbackGuard()
        release, callback_thread = self._start_blocked_callback(guard)
        wait_finished = threading.Event()

        waiter = threading.Thread(
            target=lambda: (guard.wait_for_idle(), wait_finished.set())
        )
        waiter.start()
        time.sleep(0.05)
        self.assertFalse(wait_finished.is_set())

        release.set()
        callback_thread.join(timeout=1.0)
        waiter.join(timeout=1.0)
        self.assertTrue(wait_finished.is_set())
        self.assertEqual(guard.active_count, 0)
        guard.close()

    def test_callback_guard_constructor_does_not_start_a_worker(self):
        guard = SdkCallbackGuard()
        self.assertIsNone(guard._work._thread)
        guard.close()

    def test_callback_guard_control_queue_waits_and_preserves_order(self):
        guard = SdkCallbackGuard()
        guard.start()
        order = []
        entered = threading.Event()
        release = threading.Event()

        def callback():
            guard.defer(lambda: order.append(1), name="first")
            guard.defer(lambda: order.append(2), name="second")
            entered.set()
            release.wait(timeout=2.0)

        callback_thread = threading.Thread(target=guard.wrap(callback))
        callback_thread.start()
        self.assertTrue(entered.wait(timeout=1.0))
        time.sleep(0.02)
        self.assertEqual([], order)

        release.set()
        callback_thread.join(timeout=1.0)
        guard.wait_for_all()
        self.assertEqual([1, 2], order)
        guard.close()

    def test_runtime_stop_waits_for_callback_return(self):
        runtime = TiRtcRuntime()
        release, callback_thread = self._start_blocked_callback(
            runtime._callback_guard
        )
        runtime._initialized = True
        runtime._start_submitted = True
        runtime._started = True
        runtime._stopped_event.set()
        with mock.patch.object(
                rtc_ai.sdk, "TiRtcStop", return_value=0) as sdk_stop, \
                mock.patch.object(rtc_ai.sdk, "TiRtcUninit") as sdk_uninit:
            stop_thread = threading.Thread(target=runtime.stop)
            stop_thread.start()
            time.sleep(0.05)
            sdk_stop.assert_not_called()
            sdk_uninit.assert_not_called()

            release.set()
            callback_thread.join(timeout=1.0)
            stop_thread.join(timeout=1.0)

        self.assertFalse(stop_thread.is_alive())
        sdk_stop.assert_called_once_with()
        sdk_uninit.assert_called_once_with()

    def test_runtime_stop_drains_service_deferred_tasks_before_sdk_stop(self):
        runtime = TiRtcRuntime()
        service_guard = SdkCallbackGuard()
        service_guard.start()
        runtime.register_service(
            ServiceKind.AI,
            TIRTCCALLBACKS(),
            accepts_inbound=False,
            callback_guard=service_guard,
        )
        runtime._initialized = True
        runtime._start_submitted = True
        runtime._started = True
        runtime._stopped_event.set()
        entered = threading.Event()
        release = threading.Event()

        def deferred_action():
            entered.set()
            release.wait(timeout=2.0)

        service_guard.defer(
            deferred_action, name="test-service-deferred")
        self.assertTrue(entered.wait(timeout=1.0))

        with mock.patch.object(
                rtc_ai.sdk, "TiRtcStop", return_value=0) as sdk_stop, \
                mock.patch.object(rtc_ai.sdk, "TiRtcUninit") as sdk_uninit:
            stop_thread = threading.Thread(target=runtime.stop)
            stop_thread.start()
            time.sleep(0.05)
            sdk_stop.assert_not_called()
            sdk_uninit.assert_not_called()

            release.set()
            stop_thread.join(timeout=1.0)

        self.assertFalse(stop_thread.is_alive())
        sdk_stop.assert_called_once_with()
        sdk_uninit.assert_called_once_with()

    def test_stream_service_stop_waits_for_callback_return(self):
        old_active = rtc_stream._service_active
        old_connections = rtc_stream._connections.copy()
        old_thread = rtc_stream._active_thread
        release, callback_thread = self._start_blocked_callback(
            rtc_stream._callback_guard
        )
        rtc_stream._service_active = True
        rtc_stream._connections.clear()
        rtc_stream._active_thread = None
        try:
            with mock.patch.object(rtc_stream, "_close_talkback_file"), \
                    mock.patch.object(
                        rtc_stream.sdk, "TiRtcStop", return_value=0
                    ) as sdk_stop, \
                    mock.patch.object(rtc_stream.sdk, "TiRtcUninit") as sdk_uninit:
                stop_thread = threading.Thread(
                    target=rtc_stream.stop_service)
                stop_thread.start()
                time.sleep(0.05)
                sdk_stop.assert_not_called()
                sdk_uninit.assert_not_called()

                release.set()
                callback_thread.join(timeout=1.0)
                stop_thread.join(timeout=1.0)
        finally:
            rtc_stream._service_active = old_active
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            rtc_stream._active_thread = old_thread

        self.assertFalse(stop_thread.is_alive())
        sdk_stop.assert_not_called()
        sdk_uninit.assert_not_called()

    def test_stream_video_subscription_requests_key_frame(self):
        rtc_stream._force_key_frame.clear()
        callbacks = rtc_stream.runtime_callbacks()
        old_connections = rtc_stream._connections.copy()
        try:
            rtc_stream._connections.clear()
            rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
                pending=False)
            result = callbacks.on_subscribe_video(
                ctypes.c_void_p(0x101), rtc_stream.VIDEO_STREAM_ID)

            self.assertEqual(result, 0)
            self.assertTrue(
                rtc_stream._connections[0x101].send_video_subscribed)
            self.assertTrue(rtc_stream._force_key_frame.is_set())

            rtc_stream._force_key_frame.clear()
            rtc_stream._connections[0x202] = rtc_stream._StreamConnection(
                pending=False)
            result = callbacks.on_subscribe_video(
                ctypes.c_void_p(0x202), rtc_stream.VIDEO_STREAM_ID)
            self.assertEqual(result, 0)
            self.assertFalse(
                rtc_stream._force_key_frame.is_set(),
                "第二个观看端不能跳转所有观看端共用的媒体源",
            )
            callbacks.on_request_key_frame(
                ctypes.c_void_p(0x202), rtc_stream.VIDEO_STREAM_ID)
            self.assertFalse(
                rtc_stream._force_key_frame.is_set(),
                "多端时单端关键帧请求不能跳转共享媒体源",
            )
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            rtc_stream._force_key_frame.clear()

    def test_stream_accepts_subscriptions_before_deferred_activation(self):
        callbacks = rtc_stream.runtime_callbacks()
        old_active = rtc_stream._service_active
        old_connections = rtc_stream._connections.copy()
        rtc_stream._service_active = True
        rtc_stream._connections.clear()
        try:
            with mock.patch.object(
                    rtc_stream._callback_guard, "defer", return_value=True):
                callbacks.on_conn_accepted(ctypes.c_void_p(0x202))
            self.assertTrue(rtc_stream._connections[0x202].pending)
            self.assertEqual(
                callbacks.on_subscribe_audio(0x202, rtc_stream.AUDIO_STREAM_ID),
                0,
            )
            self.assertEqual(
                callbacks.on_subscribe_video(0x202, rtc_stream.VIDEO_STREAM_ID),
                0,
            )
            self.assertTrue(
                rtc_stream._connections[0x202].send_audio_subscribed)
            self.assertTrue(
                rtc_stream._connections[0x202].send_video_subscribed)
        finally:
            rtc_stream._service_active = old_active
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)

    def test_stream_connection_subscribes_talkback_before_starting_media(self):
        old_active = rtc_stream._service_active
        old_connections = rtc_stream._connections.copy()
        old_thread = rtc_stream._active_thread
        old_factory = rtc_stream._media_factory
        source = mock.Mock()
        thread = mock.Mock()
        rtc_stream._service_active = True
        rtc_stream._connections.clear()
        rtc_stream._connections[0x202] = rtc_stream._StreamConnection()
        rtc_stream._active_thread = None
        rtc_stream._media_factory = lambda: source
        try:
            with mock.patch.object(
                    rtc_stream.sdk, "TiRtcSubscribeAudio",
                    create=True, return_value=0) as subscribe, \
                    mock.patch.object(
                        rtc_stream.sdk, "TiRtcSubscribeVideo",
                        return_value=0), \
                    mock.patch.object(rtc_stream, "_open_talkback_file"), \
                    mock.patch.object(
                        rtc_stream.threading, "Thread", return_value=thread):
                rtc_stream._activate_connection_after_callback(0x202)
            subscribe.assert_called_once()
            self.assertEqual(
                subscribe.call_args.args[1], rtc_stream.TALKBACK_STREAM_ID)
            self.assertTrue(
                rtc_stream._connections[0x202].talkback_subscribed)
            thread.start.assert_called_once_with()
        finally:
            rtc_stream._service_active = old_active
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            rtc_stream._active_thread = old_thread
            rtc_stream._media_factory = old_factory

    def test_stream_video_downlink_subscription_failure_does_not_drop_view(self):
        old_active = rtc_stream._service_active
        old_connections = rtc_stream._connections.copy()
        old_thread = rtc_stream._active_thread
        old_factory = rtc_stream._media_factory
        source = mock.Mock()
        thread = mock.Mock()
        rtc_stream._service_active = True
        rtc_stream._connections.clear()
        rtc_stream._connections[0x303] = rtc_stream._StreamConnection()
        rtc_stream._active_thread = None
        rtc_stream._media_factory = lambda: source
        try:
            with mock.patch.object(
                    rtc_stream.sdk, "TiRtcSubscribeAudio", return_value=0), \
                    mock.patch.object(
                        rtc_stream.sdk, "TiRtcSubscribeVideo", return_value=-1), \
                    mock.patch.object(rtc_stream, "_open_talkback_file"), \
                    mock.patch.object(
                        rtc_stream.threading, "Thread", return_value=thread), \
                    mock.patch.object(
                        rtc_stream.sdk, "TiRtcDisconnect") as disconnect:
                rtc_stream._activate_connection_after_callback(0x303)
            self.assertTrue(
                rtc_stream._connections[0x303].talkback_subscribed)
            self.assertFalse(
                rtc_stream._connections[0x303].talkback_video_subscribed)
            thread.start.assert_called_once_with()
            disconnect.assert_not_called()
        finally:
            rtc_stream._service_active = old_active
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            rtc_stream._active_thread = old_thread
            rtc_stream._media_factory = old_factory

    def test_stream_talkback_decodes_alaw_for_speaker(self):
        old_recorder = rtc_stream._talkback_recorder
        old_speaker = rtc_stream._talkback_speaker
        speaker = mock.Mock()
        frame = rtc_stream.TIRTCFRAMEINFO()
        frame.stream_id = rtc_stream.TALKBACK_STREAM_ID
        frame.media = rtc_stream.TIRTC_AUDIO_ALAW
        frame.flags = rtc_stream.TIRTC_AUDIOSAMPLE_16K16B1C
        payload = b"\xd5\x55"
        rtc_stream._talkback_recorder = None
        rtc_stream._talkback_speaker = speaker
        try:
            rtc_stream._process_talkback_item((frame, payload))
        finally:
            rtc_stream._talkback_recorder = old_recorder
            rtc_stream._talkback_speaker = old_speaker

        from alaw import alaw_decode
        speaker.play.assert_called_once_with(
            alaw_decode(payload), source_rate=16000)

    def test_stream_talkback_first_packet_logs_flags_and_rate(self):
        old_recorder = rtc_stream._talkback_recorder
        old_speaker = rtc_stream._talkback_speaker
        old_warns = rtc_stream._talkback_warn_last.copy()
        rtc_stream._talkback_warn_last.clear()
        recorder = mock.Mock(is_open=True, frame_count=1)
        frame = rtc_stream.TIRTCFRAMEINFO()
        frame.stream_id = rtc_stream.TALKBACK_STREAM_ID
        frame.media = rtc_stream.TIRTC_AUDIO_ALAW
        frame.flags = rtc_stream.TIRTC_AUDIOSAMPLE_8K16B1C
        frame.length = 341
        payload = b"\xd5" * 341
        rtc_stream._talkback_recorder = recorder
        rtc_stream._talkback_speaker = None
        try:
            with mock.patch.object(rtc_stream, "_info") as info_mock:
                rtc_stream._process_talkback_item((frame, payload))
            info_mock.assert_called_once()
            msg = info_mock.call_args.args[0]
            self.assertIn("flags=0", msg)
            self.assertIn("rate=8000", msg)
            self.assertIn("341bytes/帧", msg)
        finally:
            rtc_stream._talkback_recorder = old_recorder
            rtc_stream._talkback_speaker = old_speaker
            rtc_stream._talkback_warn_last.clear()
            rtc_stream._talkback_warn_last.update(old_warns)

    def test_stream_talkback_warns_rate_limited_on_bad_media_and_downmixes_stereo_flags(self):
        import numpy as np

        old_recorder = rtc_stream._talkback_recorder
        old_speaker = rtc_stream._talkback_speaker
        old_warns = rtc_stream._talkback_warn_last.copy()
        rtc_stream._talkback_warn_last.clear()
        speaker = mock.Mock()
        rtc_stream._talkback_recorder = None
        rtc_stream._talkback_speaker = speaker
        now = [100.0]
        try:
            with mock.patch.object(rtc_stream.time, "monotonic", side_effect=lambda: now[0]), \
                    mock.patch.object(rtc_stream, "_warn") as warn_mock:
                # Unsupported media (OPUS=4) warns once within rate-limit window, then again after 5s.
                bad_frame = rtc_stream.TIRTCFRAMEINFO()
                bad_frame.stream_id = rtc_stream.TALKBACK_STREAM_ID
                bad_frame.media = 4
                bad_frame.flags = 0
                bad_frame.length = 20
                for _ in range(4):
                    rtc_stream._process_talkback_item((bad_frame, b"\x00" * 20))
                    now[0] += 0.5
                self.assertEqual(warn_mock.call_count, 1)
                self.assertIn("media=4", warn_mock.call_args.args[0])
                speaker.play.assert_not_called()

                now[0] += 5.0
                rtc_stream._process_talkback_item((bad_frame, b"\x00" * 20))
                self.assertEqual(warn_mock.call_count, 2)

                # Stereo 16kHz PCM (flags=3) emits rate-limited warning and plays downmixed mono at 16kHz.
                stereo_frame = rtc_stream.TIRTCFRAMEINFO()
                stereo_frame.stream_id = rtc_stream.TALKBACK_STREAM_ID
                stereo_frame.media = rtc_stream.TIRTC_AUDIO_PCM
                stereo_frame.flags = rtc_stream.TIRTC_AUDIOSAMPLE_16K16B2C
                stereo_pcm = np.array([2000, 6000, -4000, -8000], dtype=np.int16).tobytes()
                stereo_frame.length = len(stereo_pcm)
                rtc_stream._process_talkback_item((stereo_frame, stereo_pcm))
                rtc_stream._process_talkback_item((stereo_frame, stereo_pcm))
                self.assertEqual(warn_mock.call_count, 3)
                self.assertIn("flags=3", warn_mock.call_args.args[0])
                self.assertEqual(speaker.play.call_count, 2)
                played_pcm, kwargs = speaker.play.call_args.args[0], speaker.play.call_args.kwargs
                self.assertEqual(kwargs["source_rate"], 16000)
                self.assertEqual(
                    np.frombuffer(played_pcm, dtype=np.int16).tolist(),
                    [4000, -6000],
                )

                # Unknown flags (e.g. 9) warns once and falls back to 8000Hz mono.
                unk_frame = rtc_stream.TIRTCFRAMEINFO()
                unk_frame.stream_id = rtc_stream.TALKBACK_STREAM_ID
                unk_frame.media = rtc_stream.TIRTC_AUDIO_PCM
                unk_frame.flags = 9
                unk_pcm = np.array([100, 200], dtype=np.int16).tobytes()
                unk_frame.length = len(unk_pcm)
                rtc_stream._process_talkback_item((unk_frame, unk_pcm))
                self.assertEqual(warn_mock.call_count, 4)
                self.assertEqual(speaker.play.call_args.kwargs["source_rate"], 8000)
        finally:
            rtc_stream._talkback_recorder = old_recorder
            rtc_stream._talkback_speaker = old_speaker
            rtc_stream._talkback_warn_last.clear()
            rtc_stream._talkback_warn_last.update(old_warns)

    def test_stream_receive_requires_matching_local_subscription(self):
        callbacks = rtc_stream.runtime_callbacks()
        old_connections = rtc_stream._connections.copy()
        old_work = rtc_stream._talkback_work
        work = mock.Mock()
        frame = rtc_stream.TIRTCFRAMEINFO()
        frame.stream_id = rtc_stream.TALKBACK_STREAM_ID
        frame.length = 1
        payload = (ctypes.c_uint8 * 1)(1)
        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False)
        rtc_stream._connections[0x202] = rtc_stream._StreamConnection()
        rtc_stream._talkback_work = work
        try:
            callbacks.on_audio(0x101, ctypes.byref(frame), payload)
            work.submit.assert_not_called()

            rtc_stream._connections[0x101].talkback_subscribed = True
            callbacks.on_audio(0x101, ctypes.byref(frame), payload)
            work.submit.assert_called_once()

            callbacks.on_audio(0x202, ctypes.byref(frame), payload)
            self.assertEqual(work.submit.call_count, 1)
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            rtc_stream._talkback_work = old_work

    def test_stream_talkback_playback_closes_speaker(self):
        old_speaker = rtc_stream._talkback_speaker
        speaker = mock.Mock()
        rtc_stream._talkback_speaker = speaker
        try:
            rtc_stream._close_talkback_playback()
            self.assertIsNone(rtc_stream._talkback_speaker)
        finally:
            rtc_stream._talkback_speaker = old_speaker

        speaker.close.assert_called_once_with()

    def test_stream_second_viewer_reuses_source_and_keeps_first_connection(self):
        old_active = rtc_stream._service_active
        old_connections = rtc_stream._connections.copy()
        old_thread = rtc_stream._active_thread
        old_factory = rtc_stream._media_factory
        existing_thread = mock.Mock()
        media_factory = mock.Mock()
        rtc_stream._service_active = True
        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False, send_video_subscribed=True)
        rtc_stream._connections[0x202] = rtc_stream._StreamConnection()
        rtc_stream._active_thread = existing_thread
        rtc_stream._media_factory = media_factory
        try:
            with mock.patch.object(
                    rtc_stream.sdk, "TiRtcDisconnect", return_value=0), \
                    mock.patch.object(
                        rtc_stream.sdk, "TiRtcSubscribeAudio",
                        return_value=0), \
                    mock.patch.object(
                        rtc_stream.sdk, "TiRtcSubscribeVideo",
                        return_value=0), \
                    mock.patch.object(rtc_stream, "_open_talkback_file"):
                rtc_stream._activate_connection_after_callback(0x202)
            self.assertIn(0x101, rtc_stream._connections)
            self.assertIn(0x202, rtc_stream._connections)
            self.assertFalse(rtc_stream._connections[0x202].pending)
            self.assertTrue(
                rtc_stream._connections[0x101].send_video_subscribed)
        finally:
            rtc_stream._service_active = old_active
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            rtc_stream._active_thread = old_thread
            rtc_stream._media_factory = old_factory

        media_factory.assert_not_called()

    def test_stream_viewers_keep_independent_subscriptions_and_disconnects(self):
        callbacks = rtc_stream.runtime_callbacks()
        old_connections = rtc_stream._connections.copy()
        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False)
        rtc_stream._connections[0x202] = rtc_stream._StreamConnection(
            pending=False)
        try:
            self.assertEqual(
                callbacks.on_subscribe_video(0x101, rtc_stream.VIDEO_STREAM_ID),
                0,
            )
            self.assertTrue(
                rtc_stream._connections[0x101].send_video_subscribed)
            self.assertFalse(
                rtc_stream._connections[0x202].send_video_subscribed)

            callbacks.on_disconnected(0x101)
            self.assertNotIn(0x101, rtc_stream._connections)
            self.assertIn(0x202, rtc_stream._connections)
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)

    def test_h5_camera_reopen_delivers_key_without_opening_microphone(self):
        callbacks = rtc_stream.runtime_callbacks()
        source = mock.Mock(live_video=True, live_audio=True)
        source.has_video.return_value = True
        source.get_video_format.return_value.media = 9
        source.next_video.side_effect = lambda force_key: (b"frame", force_key)
        stop = threading.Event()
        recipients = []
        def sent(handle, info, data):
            recipients.append(handle.value)
            if handle.value == 1 and len(recipients) == 1:
                self.assertEqual(callbacks.on_subscribe_video(2, 11), 0)
            if handle.value == 2:
                stop.set()
            return 0
        viewers = {n: rtc_stream._StreamConnection(pending=False) for n in (1, 2)}
        with mock.patch.object(rtc_stream, "_connections", viewers), \
                mock.patch.object(rtc_stream, "_stop_event", stop), \
                mock.patch.object(rtc_stream.sdk, "TiRtcSendVideoStream", side_effect=sent):
            callbacks.on_subscribe_video(1, 11)
            timer = threading.Timer(1, stop.set)
            timer.start()
            try:
                rtc_stream._stream_worker(source)
            finally:
                timer.cancel()
        self.assertIn(2, recipients)
        source.next_audio_packet.assert_not_called()

    def test_stream_worker_fans_one_frame_out_to_all_subscribed_viewers(self):
        old_connections = rtc_stream._connections.copy()
        old_stop_requested = rtc_stream._stop_event.is_set()
        source = mock.Mock()
        source.has_video.return_value = False
        source.next_audio_packet.return_value = (b"\xd5", 40)
        source.get_audio_format.return_value = mock.Mock(media=1, flags=0)
        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False, send_audio_subscribed=True)
        rtc_stream._connections[0x202] = rtc_stream._StreamConnection(
            pending=False, send_audio_subscribed=True)
        rtc_stream._stop_event.clear()

        def sent(_hconn, _frame, _data):
            if send.call_count == 2:
                rtc_stream._stop_event.set()
            return 0

        try:
            with mock.patch.object(
                    rtc_stream.sdk, "TiRtcSendAudioStream",
                    side_effect=sent) as send:
                rtc_stream._stream_worker(source)
            self.assertEqual(2, send.call_count)
            self.assertEqual(
                {0x101, 0x202},
                {call.args[0].value for call in send.call_args_list},
            )
            source.next_audio_packet.assert_called_once_with()
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            if old_stop_requested:
                rtc_stream._stop_event.set()
            else:
                rtc_stream._stop_event.clear()

    def test_stream_worker_realigns_after_all_viewers_stop_and_resume(self):
        old_connections = rtc_stream._connections.copy()
        old_stop_requested = rtc_stream._stop_event.is_set()
        source = mock.Mock()
        source.has_video.return_value = True
        source.next_audio_packet.return_value = (b"audio", 40)
        source.get_audio_format.return_value = mock.Mock(media=1, flags=0)
        source.next_video.return_value = (b"frame", False)
        source.get_video_format.return_value = mock.Mock(media=1)
        now_ms = 0
        phase = "initial"
        sends_after_resume = 0

        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False, send_video_subscribed=True)
        rtc_stream._stop_event.clear()

        def current_time():
            return now_ms

        def sleep(_seconds):
            nonlocal now_ms, phase
            if phase == "initial":
                rtc_stream._connections[0x101].send_video_subscribed = False
                now_ms = 300_000
                phase = "idle"
            elif phase == "idle":
                rtc_stream._connections[0x101].send_video_subscribed = True
                phase = "resumed"
            else:
                rtc_stream._stop_event.set()

        def send_video(_hconn, _frame, _data):
            nonlocal sends_after_resume
            if phase == "resumed":
                sends_after_resume += 1
                if sends_after_resume >= 2:
                    rtc_stream._stop_event.set()
            return 0

        try:
            with mock.patch.object(
                    rtc_stream, "_now_ms", side_effect=current_time), \
                    mock.patch.object(
                        rtc_stream.time, "sleep", side_effect=sleep), \
                    mock.patch.object(
                        rtc_stream.sdk, "TiRtcSendVideoStream",
                        side_effect=send_video):
                rtc_stream._stream_worker(source)
            self.assertEqual(
                sends_after_resume,
                1,
                "恢复订阅后必须先恢复实时节奏，不能补发空闲期帧",
            )
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            if old_stop_requested:
                rtc_stream._stop_event.set()
            else:
                rtc_stream._stop_event.clear()

    def test_stream_worker_keeps_media_content_aligned_when_audio_subscribes_late(self):
        old_connections = rtc_stream._connections.copy()
        old_stop_requested = rtc_stream._stop_event.is_set()
        old_key_requested = rtc_stream._force_key_frame.is_set()
        source = mock.Mock()
        source.has_video.return_value = True
        source.get_audio_format.return_value = mock.Mock(media=1, flags=0)
        source.get_video_format.return_value = mock.Mock(media=1)
        audio_index = 0
        video_index = 0
        last_video_sent = -1
        first_audio_sent = None
        now_ms = 0.0

        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False, send_video_subscribed=True)
        rtc_stream._stop_event.clear()
        rtc_stream._force_key_frame.clear()

        def next_audio_packet():
            nonlocal audio_index
            payload = bytes([audio_index])
            audio_index += 1
            return payload, 40.0

        def next_video(force_key=False):
            nonlocal video_index
            payload = bytes([video_index])
            is_key = video_index == 0 or (force_key and video_index == 0)
            video_index += 1
            return payload, is_key

        def current_time():
            return int(now_ms)

        def sleep(seconds):
            nonlocal now_ms
            now_ms += seconds * 1000.0

        def send_video(_hconn, _frame, data):
            nonlocal last_video_sent
            last_video_sent = bytes(data)[0]
            if last_video_sent == 4:
                with rtc_stream._state_lock:
                    rtc_stream._connections[0x101].send_audio_subscribed = True
            return 0

        def send_audio(_hconn, _frame, data):
            nonlocal first_audio_sent
            first_audio_sent = bytes(data)[0]
            rtc_stream._stop_event.set()
            return 0

        source.next_audio_packet.side_effect = next_audio_packet
        source.next_video.side_effect = next_video
        try:
            with mock.patch.object(
                    rtc_stream, "_now_ms", side_effect=current_time), \
                    mock.patch.object(
                        rtc_stream.time, "sleep", side_effect=sleep), \
                    mock.patch.object(
                        rtc_stream.sdk, "TiRtcSendVideoStream",
                        side_effect=send_video), \
                    mock.patch.object(
                        rtc_stream.sdk, "TiRtcSendAudioStream",
                        side_effect=send_audio):
                rtc_stream._stream_worker(source)

            self.assertIsNotNone(first_audio_sent)
            audio_content_ms = first_audio_sent * 40.0
            video_content_ms = last_video_sent * rtc_stream.VIDEO_FRAME_MS
            self.assertLessEqual(
                abs(audio_content_ms - video_content_ms),
                rtc_stream.VIDEO_FRAME_MS,
                "晚订阅音频必须从当前视频内容附近开始，不能从旧位置播放",
            )
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            if old_stop_requested:
                rtc_stream._stop_event.set()
            else:
                rtc_stream._stop_event.clear()
            if old_key_requested:
                rtc_stream._force_key_frame.set()
            else:
                rtc_stream._force_key_frame.clear()

    def test_stream_busy_viewer_waits_for_keyframe_without_seek_loop(self):
        old_connections = rtc_stream._connections.copy()
        old_stop_requested = rtc_stream._stop_event.is_set()
        old_key_requested = rtc_stream._force_key_frame.is_set()
        source = mock.Mock()
        source.has_video.return_value = True
        source.next_audio_packet.return_value = (b"audio", 40)
        source.get_audio_format.return_value = mock.Mock(media=1, flags=0)
        source.get_video_format.return_value = mock.Mock(media=1)
        force_key_values = []
        now_ms = -100

        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False,
            send_video_subscribed=True,
            video_waiting_for_key_frame=True,
        )
        rtc_stream._stop_event.clear()
        rtc_stream._force_key_frame.clear()

        def current_time():
            nonlocal now_ms
            now_ms += 100
            return now_ms

        def next_video(force_key=False):
            force_key_values.append(force_key)
            if len(force_key_values) == 2:
                rtc_stream._stop_event.set()
            return b"frame", force_key

        source.next_video.side_effect = next_video
        try:
            with mock.patch.object(
                    rtc_stream, "_now_ms", side_effect=current_time), \
                    mock.patch.object(
                        rtc_stream.sdk, "TiRtcSendVideoStream",
                        return_value=rtc_stream.TIRTC_E_BUSY):
                rtc_stream._stream_worker(source)
            self.assertEqual(force_key_values, [True, False])
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            if old_stop_requested:
                rtc_stream._stop_event.set()
            else:
                rtc_stream._stop_event.clear()
            if old_key_requested:
                rtc_stream._force_key_frame.set()
            else:
                rtc_stream._force_key_frame.clear()

    def test_stream_abnormal_disconnect_flushes_last_talkback_playback(self):
        callbacks = rtc_stream.runtime_callbacks()
        old_connections = rtc_stream._connections.copy()
        old_speaker = rtc_stream._talkback_speaker
        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False, talkback_subscribed=True)
        speaker = mock.Mock()
        rtc_stream._talkback_speaker = speaker

        def run_deferred(callback, *args, **_kwargs):
            callback(*args)
            return True

        try:
            with mock.patch.object(
                    rtc_stream._callback_guard, "defer",
                    side_effect=run_deferred):
                callbacks.on_disconnected(0x101)
            speaker.flush.assert_called_once_with()
        finally:
            rtc_stream._talkback_speaker = old_speaker
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)

    def test_stream_disconnect_keeps_talkback_for_surviving_viewer(self):
        callbacks = rtc_stream.runtime_callbacks()
        old_connections = rtc_stream._connections.copy()
        old_speaker = rtc_stream._talkback_speaker
        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False, talkback_subscribed=True)
        rtc_stream._connections[0x202] = rtc_stream._StreamConnection(
            pending=False, talkback_subscribed=True)
        speaker = mock.Mock()
        rtc_stream._talkback_speaker = speaker

        def run_deferred(callback, *args, **_kwargs):
            callback(*args)
            return True

        try:
            with mock.patch.object(
                    rtc_stream._callback_guard, "defer",
                    side_effect=run_deferred):
                callbacks.on_disconnected(0x101)
            speaker.flush.assert_not_called()
            self.assertIn(0x202, rtc_stream._connections)
        finally:
            rtc_stream._talkback_speaker = old_speaker
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)

    def test_stream_worker_does_not_send_to_viewer_removed_after_snapshot(self):
        old_connections = rtc_stream._connections.copy()
        old_stop_requested = rtc_stream._stop_event.is_set()
        source = mock.Mock()
        source.has_video.return_value = False
        source.get_audio_format.return_value = mock.Mock(media=1, flags=0)
        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False, send_audio_subscribed=True)
        rtc_stream._stop_event.clear()

        def next_audio_packet():
            with rtc_stream._state_lock:
                rtc_stream._connections.pop(0x101, None)
            rtc_stream._stop_event.set()
            return b"audio", 40

        source.next_audio_packet.side_effect = next_audio_packet
        try:
            with mock.patch.object(
                    rtc_stream.sdk, "TiRtcSendAudioStream") as send_audio:
                rtc_stream._stream_worker(source)
            send_audio.assert_not_called()
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            if old_stop_requested:
                rtc_stream._stop_event.set()
            else:
                rtc_stream._stop_event.clear()

    def test_stream_fatal_send_flushes_last_talkback_playback(self):
        old_connections = rtc_stream._connections.copy()
        old_stop_requested = rtc_stream._stop_event.is_set()
        old_speaker = rtc_stream._talkback_speaker
        source = mock.Mock()
        source.has_video.return_value = False
        source.get_audio_format.return_value = mock.Mock(media=1, flags=0)
        source.next_audio_packet.return_value = (b"audio", 40)
        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False,
            send_audio_subscribed=True,
            talkback_subscribed=True,
        )
        rtc_stream._stop_event.clear()
        speaker = mock.Mock()
        rtc_stream._talkback_speaker = speaker

        def run_deferred(callback, *args, **_kwargs):
            callback(*args)
            return True

        def disconnect(_hconn):
            rtc_stream._stop_event.set()
            return 0

        try:
            with mock.patch.object(
                    rtc_stream.sdk, "TiRtcSendAudioStream",
                    return_value=next(iter(rtc_stream.CONN_FATAL_ERRORS))), \
                    mock.patch.object(
                        rtc_stream.sdk, "TiRtcDisconnect",
                        side_effect=disconnect), \
                    mock.patch.object(
                        rtc_stream._callback_guard, "defer",
                        side_effect=run_deferred):
                rtc_stream._stream_worker(source)
            speaker.flush.assert_called_once_with()
            self.assertNotIn(0x101, rtc_stream._connections)
        finally:
            rtc_stream._talkback_speaker = old_speaker
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            if old_stop_requested:
                rtc_stream._stop_event.set()
            else:
                rtc_stream._stop_event.clear()

    def test_stream_rejects_viewer_above_bounded_capacity(self):
        callbacks = rtc_stream.runtime_callbacks()
        old_active = rtc_stream._service_active
        old_connections = rtc_stream._connections.copy()
        rtc_stream._service_active = True
        rtc_stream._connections.clear()
        for index in range(rtc_stream.MAX_STREAM_CONNECTIONS):
            rtc_stream._connections[0x100 + index] = (
                rtc_stream._StreamConnection(pending=False)
            )
        try:
            with mock.patch.object(
                    rtc_stream._callback_guard, "defer", return_value=True
            ) as defer:
                callbacks.on_conn_accepted(0x999)
            self.assertNotIn(0x999, rtc_stream._connections)
            defer.assert_called_once()
        finally:
            rtc_stream._service_active = old_active
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)

    def test_stream_duplicate_accept_keeps_existing_viewer(self):
        callbacks = rtc_stream.runtime_callbacks()
        old_active = rtc_stream._service_active
        old_connections = rtc_stream._connections.copy()
        existing = rtc_stream._StreamConnection(
            pending=False, send_video_subscribed=True)
        rtc_stream._service_active = True
        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = existing
        try:
            with mock.patch.object(
                    rtc_stream._callback_guard, "defer") as defer:
                callbacks.on_conn_accepted(0x101)
            defer.assert_not_called()
            self.assertIs(existing, rtc_stream._connections[0x101])
            self.assertTrue(existing.send_video_subscribed)
        finally:
            rtc_stream._service_active = old_active
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)

    def test_device_call_service_stop_waits_for_callback_return(self):
        old_active = rtc_call._service_active
        release, callback_thread = self._start_blocked_callback(
            rtc_call._callback_guard
        )
        rtc_call._service_active = True
        try:
            with mock.patch.object(rtc_call, "hangup"), \
                    mock.patch.object(rtc_call._media, "shutdown"), \
                    mock.patch.object(rtc_call.sdk, "TiRtcStop") as sdk_stop, \
                    mock.patch.object(rtc_call.sdk, "TiRtcUninit") as sdk_uninit:
                stop_thread = threading.Thread(
                    target=rtc_call.stop_service)
                stop_thread.start()
                time.sleep(0.05)
                sdk_stop.assert_not_called()
                sdk_uninit.assert_not_called()

                release.set()
                callback_thread.join(timeout=1.0)
                stop_thread.join(timeout=1.0)
        finally:
            rtc_call._service_active = old_active

        self.assertFalse(stop_thread.is_alive())
        sdk_stop.assert_not_called()
        sdk_uninit.assert_not_called()

    def test_stale_device_call_disconnect_does_not_stop_current_media(self):
        old_state = rtc_call._session_state
        old_hconn = rtc_call._active_hconn
        rtc_call._session_state = "IN_CALL"
        rtc_call._active_hconn = 0x2222
        try:
            with mock.patch.object(rtc_call._media, "stop") as media_stop:
                rtc_call._handle_disconnect(0x1111)
                media_stop.assert_not_called()
        finally:
            rtc_call._session_state = old_state
            rtc_call._active_hconn = old_hconn

    def test_file_media_source_reports_dynamic_video_fps(self):
        from pathlib import Path
        import media_source

        assets = Path(__file__).resolve().parent.parent / "assets"
        audio_path = str(assets / "audio.g711a")
        video_path = str(assets / "video.h264")

        file_src = media_source.FileMediaSource(video_path, audio_path)
        try:
            self.assertAlmostEqual(file_src.video_fps(), 15.0)
        finally:
            file_src.close()

        fake_camera = mock.Mock(fps=25)
        with mock.patch.object(media_source, "open_video_source", return_value=fake_camera):
            cam_src = media_source.FileMediaSource("camera://0", audio_path)
            try:
                self.assertEqual(cam_src.video_fps(), 25.0)
            finally:
                cam_src.close()

    def test_stream_worker_uses_dynamic_video_frame_interval_and_caps_catchup_burst(self):
        old_connections = rtc_stream._connections.copy()
        old_stop_requested = rtc_stream._stop_event.is_set()
        old_key_requested = rtc_stream._force_key_frame.is_set()
        source = mock.Mock(live_video=True, live_audio=False)
        source.has_video.return_value = True
        source.video_fps.return_value = 25.0
        source.next_audio_packet.return_value = (b"audio", 40.0)
        source.get_audio_format.return_value = mock.Mock(media=1, flags=0)
        source.next_video.return_value = (b"frame", True)
        source.get_video_format.return_value = mock.Mock(media=9)

        now_ms = 0.0
        sent_timestamps = []
        stalled = False

        def current_time():
            return int(now_ms)

        def sleep(seconds):
            nonlocal now_ms
            now_ms += seconds * 1000.0

        def send_video(_hconn, fi_ptr, _data):
            nonlocal now_ms, stalled
            ts = fi_ptr._obj.ts
            sent_timestamps.append(ts)
            if len(sent_timestamps) == 3 and not stalled:
                # Simulate a 500ms stall; next frame must realign to elapsed instead of bursting.
                stalled = True
                now_ms += 500.0
            elif len(sent_timestamps) >= 5:
                rtc_stream._stop_event.set()
            return 0

        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False, send_video_subscribed=True)
        rtc_stream._stop_event.clear()
        rtc_stream._force_key_frame.clear()
        try:
            with mock.patch.object(rtc_stream, "_now_ms", side_effect=current_time), \
                    mock.patch.object(rtc_stream.time, "sleep", side_effect=sleep), \
                    mock.patch.object(rtc_stream.sdk, "TiRtcSendVideoStream", side_effect=send_video):
                rtc_stream._stream_worker(source)
            # First three frames step cleanly by 40ms (25fps); after 500ms stall at t=80 -> 580,
            # video_pts_ms realigns to 580 and then steps by 40ms to 620 (no burst of intermediate frames).
            self.assertEqual(sent_timestamps, [0, 40, 80, 580, 620])
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            if old_stop_requested:
                rtc_stream._stop_event.set()
            else:
                rtc_stream._stop_event.clear()
            if old_key_requested:
                rtc_stream._force_key_frame.set()
            else:
                rtc_stream._force_key_frame.clear()

    def test_stream_worker_decouples_slow_live_audio_from_video_and_cleans_up_threads(self):
        old_connections = rtc_stream._connections.copy()
        old_stop_requested = rtc_stream._stop_event.is_set()
        old_key_requested = rtc_stream._force_key_frame.is_set()
        audio_entered = threading.Event()
        release_audio = threading.Event()
        audio_sent = threading.Event()
        video_during_audio_block = 0

        source = mock.Mock(live_video=True, live_audio=True)
        source.has_video.return_value = True
        source.video_fps.return_value = 25.0
        source.get_audio_format.return_value = mock.Mock(media=1, flags=0)
        source.get_video_format.return_value = mock.Mock(media=9)
        source.next_video.side_effect = lambda force_key=False: (b"video", force_key)

        def slow_audio():
            audio_entered.set()
            release_audio.wait(2.0)
            return b"audio", 20.0

        source.next_audio_packet.side_effect = slow_audio

        def send_video(_hconn, _fi, _data):
            nonlocal video_during_audio_block
            if audio_entered.is_set() and not release_audio.is_set():
                video_during_audio_block += 1
                if video_during_audio_block >= 4:
                    release_audio.set()
            return 0

        def send_audio(_hconn, _fi, _data):
            audio_sent.set()
            rtc_stream._stop_event.set()
            return 0

        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False, send_audio_subscribed=True, send_video_subscribed=True)
        rtc_stream._stop_event.clear()
        rtc_stream._force_key_frame.clear()
        try:
            with mock.patch.object(rtc_stream.sdk, "TiRtcSendVideoStream", side_effect=send_video), \
                    mock.patch.object(rtc_stream.sdk, "TiRtcSendAudioStream", side_effect=send_audio):
                timer = threading.Timer(3.0, lambda: (release_audio.set(), rtc_stream._stop_event.set()))
                timer.start()
                try:
                    rtc_stream._stream_worker(source)
                finally:
                    timer.cancel()

            self.assertTrue(audio_entered.is_set())
            self.assertGreaterEqual(video_during_audio_block, 4)
            self.assertTrue(audio_sent.is_set())
            source.close.assert_called_once_with()
            leaked = [t for t in threading.enumerate() if t.name == "tirtc-stream-audio" and t.is_alive()]
            self.assertEqual(leaked, [])
        finally:
            release_audio.set()
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            if old_stop_requested:
                rtc_stream._stop_event.set()
            else:
                rtc_stream._stop_event.clear()
            if old_key_requested:
                rtc_stream._force_key_frame.set()
            else:
                rtc_stream._force_key_frame.clear()

    def test_stream_busy_waits_for_backoff_and_send_buffer_drain_before_keyframe(self):
        old_connections = rtc_stream._connections.copy()
        old_stop_requested = rtc_stream._stop_event.is_set()
        old_key_requested = rtc_stream._force_key_frame.is_set()
        source = mock.Mock(live_video=True, live_audio=False)
        source.has_video.return_value = True
        source.video_fps.return_value = 30.0
        source.next_audio_packet.return_value = (b"audio", 40.0)
        source.get_audio_format.return_value = mock.Mock(media=1, flags=0)
        source.get_video_format.return_value = mock.Mock(media=66)
        force_key_history = []
        now_ms = [0]
        buffer_used = [rtc_stream.sdk.TIRTC_MAX_SEND_BUFFER_BYTES]

        def current_time():
            return now_ms[0]

        def sleep(seconds):
            now_ms[0] += int(round(seconds * 1000.0))

        def next_video(force_key=False):
            force_key_history.append((now_ms[0], force_key))
            if len(force_key_history) == 2:
                # Advance past 250ms backoff, while buffer is still >= 50%.
                now_ms[0] = 300
            elif len(force_key_history) == 3:
                # Buffer drains below 50% -> next frame must request a keyframe.
                buffer_used[0] = rtc_stream.sdk.TIRTC_MAX_SEND_BUFFER_BYTES // 4
                now_ms[0] = 340
            elif len(force_key_history) >= 5:
                rtc_stream._stop_event.set()
            return b"frame", force_key

        send_calls = []

        def send_video(_hconn, fi_ptr, _data):
            is_key = bool(fi_ptr._obj.flags & rtc_stream.TIRTC_FRAME_FLAG_KEY_FRAME)
            send_calls.append((now_ms[0], is_key))
            if len(send_calls) == 1:
                now_ms[0] = 100  # Frame 1 -> BUSY at t=0; next frame at t=100 (< 250ms backoff)
                return rtc_stream.TIRTC_E_BUSY
            return 100

        source.next_video.side_effect = next_video
        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False, send_video_subscribed=True)
        rtc_stream._stop_event.clear()
        rtc_stream._force_key_frame.clear()
        try:
            with mock.patch.object(rtc_stream, "_now_ms", side_effect=current_time), \
                    mock.patch.object(rtc_stream.time, "sleep", side_effect=sleep), \
                    mock.patch.object(rtc_stream.sdk, "TiRtcGetSendBufferUsed",
                                      side_effect=lambda _h: buffer_used[0]), \
                    mock.patch.object(rtc_stream.sdk, "TiRtcSendVideoStream",
                                      side_effect=send_video):
                rtc_stream._stream_worker(source)
            # Frame 1: initial keyframe -> BUSY
            # Frame 2 (t=100ms < 250ms): no immediate IDR
            # Frame 3 (t=300ms >= 250ms, buffer=100%): still no IDR
            # Frame 4 (t=340ms >= 250ms, buffer=25%): requests keyframe and recovers!
            # Frame 5: normal P-frame
            self.assertEqual([fk for _, fk in force_key_history], [True, False, False, True, False])
            self.assertFalse(rtc_stream._connections[0x101].video_waiting_for_key_frame)
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            if old_stop_requested:
                rtc_stream._stop_event.set()
            else:
                rtc_stream._stop_event.clear()
            if old_key_requested:
                rtc_stream._force_key_frame.set()
            else:
                rtc_stream._force_key_frame.clear()

    def test_stream_live_audio_worker_has_no_software_sleep_and_recovers_from_transient_error(self):
        old_connections = rtc_stream._connections.copy()
        old_stop_requested = rtc_stream._stop_event.is_set()
        old_key_requested = rtc_stream._force_key_frame.is_set()
        source = mock.Mock(live_video=True, live_audio=True)
        source.has_video.return_value = True
        source.video_fps.return_value = 30.0
        source.get_audio_format.return_value = mock.Mock(media=1, flags=0)
        source.get_video_format.return_value = mock.Mock(media=66)
        source.next_video.side_effect = lambda force_key=False: (time.sleep(0.01), (b"v", force_key))[1]

        calls = 0
        sent_audio_ts = []

        def flaky_audio():
            nonlocal calls
            calls += 1
            if calls == 2:
                raise RuntimeError("transient mic hiccup")
            return b"audio", 20.0

        source.next_audio_packet.side_effect = flaky_audio

        def send_audio(_hconn, fi_ptr, _data):
            sent_audio_ts.append(fi_ptr._obj.ts)
            if len(sent_audio_ts) >= 3:
                rtc_stream._stop_event.set()
            return 0

        rtc_stream._connections.clear()
        rtc_stream._connections[0x101] = rtc_stream._StreamConnection(
            pending=False, send_audio_subscribed=True, send_video_subscribed=True)
        rtc_stream._stop_event.clear()
        rtc_stream._force_key_frame.clear()
        try:
            with mock.patch.object(rtc_stream.sdk, "TiRtcSendVideoStream", return_value=0), \
                    mock.patch.object(rtc_stream.sdk, "TiRtcSendAudioStream", side_effect=send_audio), \
                    mock.patch.object(rtc_stream, "_err") as log_err:
                t0 = time.monotonic()
                rtc_stream._stream_worker(source)
                elapsed = time.monotonic() - t0
            self.assertEqual(len(sent_audio_ts), 3)
            self.assertEqual(sent_audio_ts, sorted(sent_audio_ts))
            self.assertTrue(any("transient mic hiccup" in str(c) for c in log_err.call_args_list))
            # Even with 1 transient retry (50ms), live audio had no wall-clock sleep pacing.
            self.assertLess(elapsed, 0.5)
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_connections)
            if old_stop_requested:
                rtc_stream._stop_event.set()
            else:
                rtc_stream._stop_event.clear()
            if old_key_requested:
                rtc_stream._force_key_frame.set()
            else:
                rtc_stream._force_key_frame.clear()


if __name__ == "__main__":
    unittest.main()
