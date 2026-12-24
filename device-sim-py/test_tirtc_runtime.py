#!/usr/bin/env python3

import ctypes
import threading
import unittest
from unittest import mock

import tirtc_runtime
from tirtc_runtime import ServiceKind, TiRtcRuntime
from tirtc_sdk import (
    OnAudioCB,
    OnCmdCB,
    OnConnAcceptCB,
    OnDisconnCB,
    TIRTCCALLBACKS,
    TIRTCFRAMEINFO,
)


def _handler(counts, *, accepts=False):
    callbacks = TIRTCCALLBACKS()

    if accepts:
        def accepted(_hconn):
            counts["accepted"] += 1
        callbacks.on_conn_accepted = OnConnAcceptCB(accepted)

    def disconnected(_hconn):
        counts["disconnected"] += 1

    def audio(_hconn, _frame, _data):
        counts["audio"] += 1

    def command(_hconn, _command, _data, _length):
        counts["command"] += 1

    callbacks.on_disconnected = OnDisconnCB(disconnected)
    callbacks.on_audio = OnAudioCB(audio)
    callbacks.on_command = OnCmdCB(command)
    callbacks._cb_refs = [
        callbacks.on_conn_accepted,
        callbacks.on_disconnected,
        callbacks.on_audio,
        callbacks.on_command,
    ]
    return callbacks


class TiRtcRuntimeTests(unittest.TestCase):
    def test_four_h5_viewers_share_frames_and_reuse_a_released_slot(self):
        from pathlib import Path
        import rtc_stream
        from media_source import FileMediaSource

        assets = Path(__file__).resolve().parents[1] / "assets"
        def media_source():
            return FileMediaSource(str(assets / "video_192x192.h264"), str(assets / "audio.g711a"))

        runtime = TiRtcRuntime()
        runtime.register_service(ServiceKind.STREAM, rtc_stream.runtime_callbacks(), accepts_inbound=True)
        runtime._started = True
        runtime.activate(ServiceKind.STREAM)
        callbacks = runtime._build_callbacks()
        delivered = threading.Condition()
        recipients = {}
        def send(conn, frame, data):
            with delivered:
                recipients.setdefault(frame._obj.ts, set()).add(conn.value)
                delivered.notify_all()
            return 0

        def wait_for_shared_frame(viewers):
            with delivered:
                return delivered.wait_for(lambda: viewers in recipients.values(), timeout=5)

        stop = threading.Event()
        with mock.patch.object(rtc_stream, "_connections", {}), \
                mock.patch.object(rtc_stream, "_active_thread", None), \
                mock.patch.object(rtc_stream, "_stop_event", stop), \
                mock.patch.object(rtc_stream, "_service_active", True), \
                mock.patch.object(rtc_stream, "_media_factory", side_effect=media_source) as factory, \
                mock.patch.object(rtc_stream.sdk, "TiRtcSubscribeVideo", return_value=0), \
                mock.patch.object(rtc_stream.sdk, "TiRtcSubscribeAudio", return_value=0), \
                mock.patch.object(rtc_stream._callback_guard, "defer", return_value=True) as deferred, \
                mock.patch.object(rtc_stream.sdk, "TiRtcSendVideoStream", side_effect=send):
            def accept(handle):
                callbacks.on_conn_accepted(handle)
                activate, connection = deferred.call_args.args
                activate(connection)

            try:
                viewers = {1, 2, 3, 4}
                for handle in sorted(viewers):
                    self.assertEqual(callbacks.on_subscribe_video(handle, 11), 0)
                for handle in sorted(viewers):
                    accept(handle)
                self.assertTrue(wait_for_shared_frame(viewers))
                self.assertEqual(callbacks.on_subscribe_video(5, 11), -1)
                callbacks.on_disconnected(2)
                self.assertEqual(callbacks.on_subscribe_video(5, 11), 0)
                accept(5)
                self.assertTrue(wait_for_shared_frame({1, 3, 4, 5}))
                factory.assert_called_once()
            finally:
                worker = rtc_stream._active_thread
                stop.set()
                if worker is not None:
                    worker.join(2)

    def test_early_device_call_audio_subscription_waits_for_connection_owner(self):
        from tirtc_sdk import AUDIO_STREAM_ID, OnSubAudioCB

        runtime = TiRtcRuntime()
        received = []

        def subscribe(handle, stream):
            received.append((handle, stream))
            return 0

        handler = TIRTCCALLBACKS()
        handler.on_subscribe_audio = OnSubAudioCB(subscribe)
        runtime.register_service(ServiceKind.CALL, handler, accepts_inbound=True)
        runtime._started = True
        runtime.activate(ServiceKind.CALL)

        for handle in (0x1111, 0x2222):
            self.assertEqual(runtime._on_subscribe_audio(handle, AUDIO_STREAM_ID), 0)
        runtime._on_unsubscribe_audio(0x2222, AUDIO_STREAM_ID)
        self.assertEqual(received, [])
        self.assertTrue(runtime.bind_active_connection(ServiceKind.CALL, 0x1111))
        runtime._on_conn_accepted(0x2222)
        self.assertEqual(received, [(0x1111, AUDIO_STREAM_ID)])

    def test_h5_subscription_before_accept_delivers_first_keyframe(self):
        import rtc_stream
        from pathlib import Path
        from camera_video_source import open_video_source
        runtime = TiRtcRuntime()
        runtime.register_service(ServiceKind.STREAM, rtc_stream.runtime_callbacks(), accepts_inbound=True)
        runtime._started = True
        generation = runtime.activate(ServiceKind.STREAM)
        callbacks = runtime._build_callbacks()
        handle = 0x288b969c100
        source = mock.Mock(live_audio=True, live_video=True)
        source.has_video.return_value = True
        fixture = Path(__file__).resolve().parents[1] / "assets/video_192x192.h264"
        source.next_video.side_effect = open_video_source(str(fixture), "h264").next_frame
        source.get_video_format.return_value.media = 9
        stop = threading.Event()
        finished = threading.Event()
        source.close.side_effect = finished.set
        def send(conn, frame, data):
            stop.set()
            return 0
        with mock.patch.object(rtc_stream, "_connections", {}), \
                mock.patch.object(rtc_stream, "_stop_event", stop), \
                mock.patch.object(rtc_stream, "_service_active", True), \
                mock.patch.object(rtc_stream, "_media_factory", return_value=source), \
                mock.patch.object(rtc_stream.sdk, "TiRtcSubscribeVideo", return_value=0), \
                mock.patch.object(rtc_stream.sdk, "TiRtcSubscribeAudio", return_value=0), \
                mock.patch.object(rtc_stream._callback_guard, "defer", return_value=True) as deferred, \
                mock.patch.object(rtc_stream.sdk, "TiRtcSendVideoStream", side_effect=send) as sent:
            self.assertEqual(callbacks.on_subscribe_video(handle, 11), 0)
            callbacks.on_subscribe_audio(handle, 10)
            callbacks.on_unsubscribe_audio(handle, 10)
            self.assertFalse(rtc_stream._connections)
            callbacks.on_conn_accepted(handle)
            viewer = rtc_stream._connections[handle]
            self.assertTrue(viewer.send_video_subscribed)
            self.assertFalse(viewer.send_audio_subscribed)
            activate, connection = deferred.call_args.args
            activate(connection)
            try:
                self.assertTrue(finished.wait(2), "首个 H5 视频关键帧未发出")
            finally:
                stop.set()
                worker = rtc_stream._active_thread
                if worker is not None:
                    worker.join(2)
            sent.assert_called_once()
            conn, frame, _data = sent.call_args.args
            self.assertEqual(conn.value, handle)
            self.assertEqual(frame._obj.stream_id, 11)
            self.assertEqual(frame._obj.flags, rtc_stream.TIRTC_FRAME_FLAG_KEY_FRAME)
            source.next_audio_packet.assert_not_called()

            other = handle + 1
            self.assertEqual(callbacks.on_subscribe_video(other, 99), -1)
            self.assertEqual(callbacks.on_subscribe_video(other, 11), 0)
            runtime.deactivate(ServiceKind.STREAM, generation)
            runtime.activate(ServiceKind.STREAM)
            callbacks.on_conn_accepted(other)
            self.assertFalse(rtc_stream._connections[other].send_video_subscribed)

    def test_stop_waits_for_connection_release_before_stopping_sdk(self):
        runtime = TiRtcRuntime()
        runtime._callback_guard.start()
        runtime._initialized = True
        runtime._start_submitted = True
        runtime._started = True
        runtime._connections[0x303] = tirtc_runtime._ConnectionOwner(
            ServiceKind.ROOM, 1)
        drained = threading.Event()
        errors = []

        def stop():
            try:
                runtime.stop()
            except Exception as exc:
                errors.append(exc)

        def stop_sdk():
            runtime._stopped_event.set()
            return 0

        with mock.patch.object(runtime._callback_guard, 'wait_for_all',
                               side_effect=drained.set), \
                mock.patch.object(tirtc_runtime.sdk, 'TiRtcStop',
                                  side_effect=stop_sdk) as native_stop, \
                mock.patch.object(tirtc_runtime.sdk, 'TiRtcUninit') as uninit:
            worker = threading.Thread(target=stop)
            worker.start()
            try:
                self.assertTrue(drained.wait(1))
                worker.join(.05)
                native_stop.assert_not_called()
                uninit.assert_not_called()
            finally:
                runtime._on_disconnected(0x303)
                worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            native_stop.assert_called_once()
            uninit.assert_called_once()

    def test_inbound_during_stop_waits_for_release_before_uninit(self):
        runtime = TiRtcRuntime()
        runtime._callback_guard.start()
        runtime._started = runtime._initialized = runtime._start_submitted = True
        disconnect_started = threading.Event()
        errors = []

        def stop_sdk():
            runtime._on_conn_accepted(0x505)
            runtime._stopped_event.set()
            return 0

        def stop():
            try:
                runtime.stop()
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(tirtc_runtime.sdk, 'TiRtcStop', side_effect=stop_sdk), \
                mock.patch.object(tirtc_runtime.sdk, 'TiRtcDisconnect',
                                  side_effect=lambda _: disconnect_started.set()), \
                mock.patch.object(tirtc_runtime.sdk, 'TiRtcUninit') as uninit:
            worker = threading.Thread(target=stop)
            worker.start()
            try:
                self.assertTrue(disconnect_started.wait(1))
                worker.join(.05)
                uninit.assert_not_called()
            finally:
                runtime._on_disconnected(0x505)
                worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            uninit.assert_called_once()

    def test_release_timeout_preserves_native_callback_resources(self):
        runtime = TiRtcRuntime()
        runtime._initialized = True
        runtime._start_submitted = True
        callbacks = runtime._build_callbacks()
        runtime._sdk_callbacks = callbacks
        with mock.patch.object(runtime._connections_changed, 'wait_for',
                               return_value=False), \
                mock.patch.object(tirtc_runtime.sdk, 'TiRtcStop') as stop, \
                mock.patch.object(tirtc_runtime.sdk, 'TiRtcUninit') as uninit:
            with self.assertRaisesRegex(RuntimeError, '连接释放超时'):
                runtime.stop()
            stop.assert_not_called()
            uninit.assert_not_called()
            self.assertIs(runtime._sdk_callbacks, callbacks)
            self.assertTrue(runtime._initialized)
        runtime._initialized = runtime._start_submitted = False
        runtime.stop()

    def test_stop_timeout_does_not_uninitialize_or_release_callbacks(self):
        runtime = TiRtcRuntime()
        runtime._initialized = True
        runtime._start_submitted = True
        callbacks = runtime._build_callbacks()
        runtime._sdk_callbacks = callbacks
        with mock.patch.object(runtime._stopped_event, 'wait', return_value=False), \
                mock.patch.object(tirtc_runtime.sdk, 'TiRtcStop', return_value=0), \
                mock.patch.object(tirtc_runtime.sdk, 'TiRtcUninit') as uninit:
            with self.assertRaisesRegex(RuntimeError, 'SYS_STOPPED 超时'):
                runtime.stop()
            uninit.assert_not_called()
            self.assertIs(runtime._sdk_callbacks, callbacks)
        runtime._initialized = runtime._start_submitted = False
        runtime.stop()

    def test_rejected_inbound_is_tracked_until_release_and_closed_once(self):
        runtime = TiRtcRuntime()
        runtime._callback_guard.start()
        runtime._test_mark_started()
        self.addCleanup(runtime.stop)
        with mock.patch.object(tirtc_runtime.sdk, 'TiRtcDisconnect') as disconnect:
            runtime._on_conn_accepted(0x404)
            runtime._on_conn_accepted(0x404)
            runtime._callback_guard.wait_for_all()
            self.assertEqual(runtime._rejected_connections, {0x404})
            disconnect.assert_called_once()
            runtime._on_disconnected(0x404)
            self.assertEqual(runtime._rejected_connections, set())

    def test_late_error_after_adapter_stop_never_disconnects_again(self):
        runtime = TiRtcRuntime()
        runtime._callback_guard.start()
        self.addCleanup(runtime.stop)
        counts = {'accepted': 0, 'disconnected': 0, 'audio': 0, 'command': 0}
        runtime.register_service(ServiceKind.STREAM, _handler(counts, accepts=True),
                                 accepts_inbound=True)
        runtime._test_mark_started()
        generation = runtime.activate(ServiceKind.STREAM)
        connection = ctypes.c_void_p(0x101)
        runtime._on_conn_accepted(connection)
        with mock.patch.object(tirtc_runtime.sdk, 'TiRtcDisconnect') as disconnect:
            # The adapter stops its connection before releasing its generation.
            tirtc_runtime.sdk.TiRtcDisconnect(connection)
            runtime.deactivate(ServiceKind.STREAM, generation)
            runtime.activate(ServiceKind.STREAM)
            runtime._on_conn_error(connection, -9001)
            runtime._callback_guard.wait_for_all()
            runtime._on_disconnected(connection)
            runtime._on_conn_error(connection, -9001)
            runtime._callback_guard.wait_for_all()
            disconnect.assert_called_once_with(connection)

    def test_current_connection_error_is_forwarded_to_owner(self):
        runtime = TiRtcRuntime()
        self.addCleanup(runtime.stop)
        errors = []
        callbacks = TIRTCCALLBACKS()
        callbacks.on_conn_error = tirtc_runtime.OnConnErrCB(
            lambda handle, error: errors.append((handle, error)))
        callbacks._cb_refs = [callbacks.on_conn_error]
        runtime.register_service(ServiceKind.CALL, callbacks, accepts_inbound=False)
        runtime._test_mark_started()
        runtime.activate(ServiceKind.CALL)
        runtime.bind_active_connection(ServiceKind.CALL, 0x202)
        with mock.patch.object(tirtc_runtime.sdk, 'TiRtcDisconnect') as disconnect:
            runtime._on_conn_error(0x202, -9001)
            self.assertEqual(errors, [(0x202, -9001)])
            disconnect.assert_not_called()

    def test_callbacks_match_tirtc_2_5_abi(self):
        self.assertEqual(
            tirtc_runtime.sdk.TiRtcGetVersion(),
            f"v{tirtc_runtime.sdk._SDK_VERSION}".encode(),
        )
        self.assertEqual(TIRTCCALLBACKS._fields_[-1][0], "on_sleep_wakeup_info")
        self.assertEqual(
            ctypes.sizeof(TIRTCCALLBACKS),
            15 * ctypes.sizeof(ctypes.c_void_p),
        )
        self.assertFalse(TIRTCCALLBACKS().on_sleep_wakeup_info)

    def test_removed_file_log_api_is_not_called(self):
        self.assertIsNone(tirtc_runtime.sdk._legacy_log_config)
        tirtc_runtime.sdk.disable_file_logging()

    def test_binding_keeps_sdk_version_compatibility_internal(self):
        with mock.patch.object(
                tirtc_runtime.sdk, "HAS_CLIENT_ID_OPT", False), \
                mock.patch.object(
                    tirtc_runtime.sdk, "TiRtcSetOption") as set_option:
            self.assertEqual(
                0, tirtc_runtime.sdk.set_client_id(b"client-1"))
            self.assertEqual(
                b"device-1,secret",
                tirtc_runtime.sdk.device_id_for_start(
                    "device-1", "secret"),
            )
        set_option.assert_not_called()

    def test_generation_dispatch_drops_every_stale_callback(self):
        runtime = TiRtcRuntime()
        runtime._callback_guard.start()
        self.addCleanup(runtime.stop)
        stream_counts = {
            "accepted": 0, "disconnected": 0, "audio": 0, "command": 0}
        voip_counts = {
            "accepted": 0, "disconnected": 0, "audio": 0, "command": 0}
        runtime.register_service(
            ServiceKind.STREAM,
            _handler(stream_counts, accepts=True),
            accepts_inbound=True,
        )
        runtime.register_service(
            ServiceKind.VOIP,
            _handler(voip_counts),
            accepts_inbound=False,
        )
        runtime._test_mark_started()

        frame = TIRTCFRAMEINFO()
        payload = ctypes.c_uint8(0xD5)
        stream_conn = ctypes.c_void_p(0x101)
        stream_generation = runtime.activate(ServiceKind.STREAM)
        runtime._on_conn_accepted(stream_conn)
        runtime._on_audio(
            stream_conn, ctypes.byref(frame), ctypes.byref(payload))
        runtime._on_command(
            stream_conn, 0x2000, ctypes.byref(payload), 1)
        self.assertEqual(stream_counts["accepted"], 1)
        self.assertEqual(stream_counts["audio"], 1)
        self.assertEqual(stream_counts["command"], 1)

        self.assertTrue(runtime.deactivate(
            ServiceKind.STREAM, stream_generation))
        runtime._on_audio(
            stream_conn, ctypes.byref(frame), ctypes.byref(payload))
        runtime._on_command(
            stream_conn, 0x2000, ctypes.byref(payload), 1)
        runtime._on_disconnected(stream_conn)
        self.assertEqual(stream_counts["audio"], 1)
        self.assertEqual(stream_counts["command"], 1)
        self.assertEqual(stream_counts["disconnected"], 0)

        voip_generation = runtime.activate(ServiceKind.VOIP)
        voip_conn = ctypes.c_void_p(0x202)
        self.assertFalse(runtime.bind_active_connection(
            ServiceKind.STREAM, voip_conn))
        self.assertTrue(runtime.bind_active_connection(
            ServiceKind.VOIP, voip_conn))
        runtime._on_audio(
            voip_conn, ctypes.byref(frame), ctypes.byref(payload))
        self.assertEqual(voip_counts["audio"], 1)
        self.assertTrue(runtime.deactivate(
            ServiceKind.VOIP, voip_generation))

        next_generation = runtime.activate(ServiceKind.VOIP)
        self.assertGreater(next_generation, voip_generation)
        runtime._on_audio(
            voip_conn, ctypes.byref(frame), ctypes.byref(payload))
        self.assertEqual(voip_counts["audio"], 1)
        self.assertTrue(runtime.deactivate(
            ServiceKind.VOIP, next_generation))

    def test_many_business_switches_use_one_sdk_lifecycle(self):
        runtime = TiRtcRuntime()
        runtime.register_service(
            ServiceKind.STREAM,
            _handler({}, accepts=True),
            accepts_inbound=True,
        )
        runtime.register_service(
            ServiceKind.AI,
            _handler({}),
            accepts_inbound=False,
        )

        def start_sdk(_device_id, _callbacks):
            runtime._on_event(
                tirtc_runtime.sdk.TIRTC_EVENT_SYS_STARTED, None, 0)
            return 0

        def stop_sdk():
            runtime._on_event(
                tirtc_runtime.sdk.TIRTC_EVENT_SYS_STOPPED, None, 0)
            return 0

        configured_options = {}

        def set_option(option, data, length):
            if option == tirtc_runtime.sdk.TIRTC_OPT_MAX_CONNECTIONS:
                self.assertEqual(length, ctypes.sizeof(ctypes.c_int))
                configured_options[option] = ctypes.cast(
                    data, ctypes.POINTER(ctypes.c_int)).contents.value
            return 0

        with mock.patch.object(
                tirtc_runtime.sdk, "TiRtcSetOption",
                side_effect=set_option), \
                mock.patch.object(
                    tirtc_runtime.sdk, "TiRtcInit", return_value=0) as init, \
                mock.patch.object(
                    tirtc_runtime.sdk, "TiRtcStart",
                    side_effect=start_sdk) as start, \
                mock.patch.object(
                    tirtc_runtime.sdk, "TiRtcStop",
                    side_effect=stop_sdk) as stop, \
                mock.patch.object(
                    tirtc_runtime.sdk, "TiRtcUninit") as uninit, \
                mock.patch.object(
                    tirtc_runtime.sdk, "disable_file_logging"), \
                mock.patch.object(
                    tirtc_runtime.sdk, "TiRtcLogSetLevel"):
            runtime.set_log_level("error")
            runtime.start("device-1", "secret", "client-1")
            for _ in range(100):
                stream_generation = runtime.activate(ServiceKind.STREAM)
                self.assertTrue(runtime.deactivate(
                    ServiceKind.STREAM, stream_generation))
                ai_generation = runtime.activate(ServiceKind.AI)
                self.assertTrue(runtime.deactivate(
                    ServiceKind.AI, ai_generation))
            runtime.stop()

        init.assert_called_once_with()
        self.assertEqual(
            tirtc_runtime.sdk.TIRTC_REFERENCE_MAX_CONNECTIONS,
            configured_options[tirtc_runtime.sdk.TIRTC_OPT_MAX_CONNECTIONS],
        )
        start.assert_called_once()
        stop.assert_called_once_with()
        uninit.assert_called_once_with()

    def test_failed_start_cleans_up_and_runtime_can_start_again(self):
        runtime = TiRtcRuntime()
        runtime.register_service(
            ServiceKind.STREAM,
            _handler({}, accepts=True),
            accepts_inbound=True,
        )

        start_attempt = 0

        def start_sdk(_device_id, _callbacks):
            nonlocal start_attempt
            start_attempt += 1
            if start_attempt == 1:
                return -40003
            runtime._on_event(
                tirtc_runtime.sdk.TIRTC_EVENT_SYS_STARTED, None, 0)
            return 0

        def stop_sdk():
            runtime._on_event(
                tirtc_runtime.sdk.TIRTC_EVENT_SYS_STOPPED, None, 0)
            return 0

        with mock.patch.object(
                tirtc_runtime.sdk, "TiRtcSetOption", return_value=0), \
                mock.patch.object(
                    tirtc_runtime.sdk, "TiRtcInit", return_value=0), \
                mock.patch.object(
                    tirtc_runtime.sdk, "TiRtcStart",
                    side_effect=start_sdk), \
                mock.patch.object(
                    tirtc_runtime.sdk, "TiRtcStop",
                    side_effect=stop_sdk) as stop, \
                mock.patch.object(
                    tirtc_runtime.sdk, "TiRtcUninit") as uninit, \
                mock.patch.object(
                    tirtc_runtime.sdk, "disable_file_logging"), \
                mock.patch.object(
                    tirtc_runtime.sdk, "TiRtcLogSetLevel"):
            runtime.set_log_level("error")
            with self.assertRaises(RuntimeError):
                runtime.start("device-1", "secret", "client-1")
            self.assertFalse(runtime.started)

            runtime.start("device-1", "secret", "client-1")
            runtime.stop()

        stop.assert_called_once_with()
        self.assertEqual(2, uninit.call_count)

    def test_default_info_log_level_and_512k_send_buffer_with_runtime_tirtc_level_upgrade(self):
        runtime = TiRtcRuntime()
        runtime.register_service(
            ServiceKind.STREAM,
            _handler({}, accepts=True),
            accepts_inbound=True,
        )
        configured_options = {}

        def set_option(option, value, size):
            if option == tirtc_runtime.sdk.TIRTC_OPT_MAX_SEND_BUFFER:
                configured_options[option] = ctypes.cast(
                    value, ctypes.POINTER(ctypes.c_uint32)
                ).contents.value
            return 0

        def start_sdk(_device_id, _callbacks):
            runtime._on_event(tirtc_runtime.sdk.TIRTC_EVENT_SYS_STARTED, None, 0)
            return 0

        def stop_sdk():
            runtime._on_event(tirtc_runtime.sdk.TIRTC_EVENT_SYS_STOPPED, None, 0)
            return 0

        self.assertTrue(callable(tirtc_runtime.sdk.TiRtcGetSendBufferUsed))
        with mock.patch.object(tirtc_runtime.sdk, "TiRtcSetOption", side_effect=set_option), \
                mock.patch.object(tirtc_runtime.sdk, "TiRtcInit", return_value=0), \
                mock.patch.object(tirtc_runtime.sdk, "TiRtcStart", side_effect=start_sdk), \
                mock.patch.object(tirtc_runtime.sdk, "TiRtcStop", side_effect=stop_sdk), \
                mock.patch.object(tirtc_runtime.sdk, "TiRtcUninit"), \
                mock.patch.object(tirtc_runtime.sdk, "disable_file_logging"), \
                mock.patch.object(tirtc_runtime.sdk, "TiRtcLogSetCallback") as set_cb, \
                mock.patch.object(tirtc_runtime.sdk, "TiRtcLogSetLevel") as set_level:
            runtime.start("device-1", "secret", "client-1")
            self.assertEqual(
                configured_options[tirtc_runtime.sdk.TIRTC_OPT_MAX_SEND_BUFFER],
                512 * 1024,
            )
            self.assertEqual(runtime.sdk_log_level, 3)
            set_cb.assert_not_called()
            set_level.assert_called_once_with(3)

            # Upgrading TiRTC level at runtime lazily registers the SDK log callback.
            runtime.set_sdk_log_level(8)
            set_cb.assert_called_once()
            self.assertEqual(runtime.sdk_log_level, 8)
            set_level.assert_called_with(8)
            runtime.stop()

    def test_video_bitrate_params_binding_and_on_update_bitrate_routing(self):
        import rtc_stream

        # 1. SDK 2.6.3 exposes TiRtcConnSetVideoBitrateParams; wrapper degrades cleanly if absent.
        self.assertTrue(callable(tirtc_runtime.sdk.TiRtcConnSetVideoBitrateParams))
        with mock.patch.object(tirtc_runtime.sdk, "TiRtcConnSetVideoBitrateParams", None):
            self.assertEqual(
                tirtc_runtime.sdk.set_video_bitrate_params(ctypes.c_void_p(0x10), 11, 400_000, 1_500_000, 1_200_000),
                0,
            )

        # 2. TiRtcRuntime mounts on_update_bitrate and routes only to active service & generation.
        runtime = tirtc_runtime.TiRtcRuntime()
        received = []
        stream_cbs = tirtc_runtime.sdk.TIRTCCALLBACKS()
        stream_cbs.on_conn_accepted = tirtc_runtime.sdk.OnConnAcceptCB(lambda _h: None)
        stream_cbs.on_update_bitrate = tirtc_runtime.sdk.OnUpdateBitrateCB(
            lambda h, sid, bps: received.append((ctypes.cast(h, ctypes.c_void_p).value, sid, bps))
        )
        runtime.register_service(
            tirtc_runtime.ServiceKind.STREAM,
            stream_cbs,
            accepts_inbound=True,
        )
        runtime._test_mark_started()
        gen = runtime.activate(tirtc_runtime.ServiceKind.STREAM)
        sdk_cbs = runtime._build_callbacks()
        self.assertTrue(bool(sdk_cbs.on_update_bitrate))

        hconn = ctypes.c_void_p(0x9001)
        runtime._on_conn_accepted(hconn)
        runtime._on_update_bitrate(hconn, tirtc_runtime.sdk.VIDEO_STREAM_ID, 750_000)
        self.assertEqual(received, [(0x9001, tirtc_runtime.sdk.VIDEO_STREAM_ID, 750_000)])

        # After deactivation, late bitrate callbacks are dropped.
        runtime.deactivate(tirtc_runtime.ServiceKind.STREAM, gen)
        runtime._on_update_bitrate(hconn, tirtc_runtime.sdk.VIDEO_STREAM_ID, 500_000)
        self.assertEqual(len(received), 1)

        # configure_video_bitrate forwards to sdk.set_video_bitrate_params.
        with mock.patch.object(tirtc_runtime.sdk, "set_video_bitrate_params", return_value=0) as setter:
            rc = runtime.configure_video_bitrate(hconn, 11, 400_000, 1_500_000, 1_200_000)
        self.assertEqual(rc, 0)
        setter.assert_called_once_with(hconn, 11, 400_000, 1_500_000, 1_200_000)

        # 3. rtc_stream routes multi-viewer on_update_bitrate using the bottleneck (min) viewer estimate.
        old_conns = rtc_stream._connections.copy()
        old_source = rtc_stream._active_source
        fake_source = mock.Mock()
        fake_source.video_bitrate_bounds.return_value = (400_000, 1_500_000, 1_200_000)
        try:
            rtc_stream._connections.clear()
            rtc_stream._connections[0xA1] = rtc_stream._StreamConnection(pending=False, send_video_subscribed=True)
            rtc_stream._connections[0xA2] = rtc_stream._StreamConnection(pending=False, send_video_subscribed=True)
            rtc_stream._active_source = fake_source

            with mock.patch.object(tirtc_runtime.sdk, "set_video_bitrate_params", return_value=0) as setter:
                rtc_stream._configure_connection_video_bitrate(0xA1, fake_source)
                rtc_stream._configure_connection_video_bitrate(0xA1, fake_source)  # idempotent
            setter.assert_called_once()
            self.assertEqual(setter.call_args.args[1:], (11, 400_000, 1_500_000, 1_200_000))

            rtc_stream.callback_guard().start()
            cbs = rtc_stream.runtime_callbacks()
            cbs.on_update_bitrate(ctypes.c_void_p(0xA1), 11, 900_000)
            cbs.on_update_bitrate(ctypes.c_void_p(0xA2), 11, 600_000)
            self.assertEqual(fake_source.update_video_bitrate.call_args_list[-2].args, (900_000,))
            self.assertEqual(fake_source.update_video_bitrate.call_args_list[-1].args, (600_000,))

            # Weak viewer 0xA2 leaves -> recovers to remaining viewer 0xA1 (900k).
            cbs.on_disconnected(ctypes.c_void_p(0xA2))
            self.assertEqual(fake_source.update_video_bitrate.call_args_list[-1].args, (900_000,))

            # Last viewer 0xA1 leaves -> resets to initial nominal start_bps (1200k).
            cbs.on_disconnected(ctypes.c_void_p(0xA1))
            self.assertEqual(fake_source.update_video_bitrate.call_args_list[-1].args, (1_200_000,))

            # Good-network viewer 0xB1 (estimated_bitrate_bps==0) + weak viewer 0xB2 (400k);
            # when weak viewer 0xB2 leaves, remaining viewer 0xB1 resets to 1200k.
            rtc_stream._connections[0xB1] = rtc_stream._StreamConnection(pending=False, send_video_subscribed=True)
            rtc_stream._connections[0xB2] = rtc_stream._StreamConnection(pending=False, send_video_subscribed=True)
            cbs.on_update_bitrate(ctypes.c_void_p(0xB2), 11, 400_000)
            self.assertEqual(fake_source.update_video_bitrate.call_args_list[-1].args, (400_000,))
            cbs.on_disconnected(ctypes.c_void_p(0xB2))
            self.assertEqual(fake_source.update_video_bitrate.call_args_list[-1].args, (1_200_000,))
        finally:
            rtc_stream._connections.clear()
            rtc_stream._connections.update(old_conns)
            rtc_stream._active_source = old_source
            rtc_stream.callback_guard().close()

    def test_stream_fatal_send_error_disconnects_under_send_lock(self):
        import rtc_stream

        fatal_rc = next(iter(rtc_stream.CONN_FATAL_ERRORS))
        disconnected = threading.Event()
        lock_state_in_disconnect = []
        audio_sent = threading.Event()
        concurrent_violation = []
        in_sdk_call = threading.Event()

        def fake_send_audio(hconn, fi, buf):
            if in_sdk_call.is_set():
                concurrent_violation.append("audio-overlap")
            in_sdk_call.set()
            audio_sent.set()
            try:
                threading.Event().wait(0.01)
            finally:
                in_sdk_call.clear()
            return 0

        def fake_send_video(hconn, fi, buf):
            return fatal_rc

        def fake_disconnect(hconn):
            lock_state_in_disconnect.append(rtc_stream._send_lock.locked())
            if in_sdk_call.is_set():
                concurrent_violation.append("disconnect-overlap")
            disconnected.set()
            return 0

        source = mock.Mock(live_audio=True, live_video=True)
        source.has_video.return_value = True
        source.video_fps.return_value = 30.0
        source.video_bitrate_bounds.return_value = None
        source.get_video_format.return_value = mock.Mock(media=9)
        source.get_audio_format.return_value = mock.Mock(media=2, flags=0)
        source.next_video.return_value = (b"\x00\x00\x00\x01\x65\xaa", True)
        source.next_audio_packet.return_value = (b"\xd5" * 160, 20.0)

        stop = threading.Event()
        conn = rtc_stream._StreamConnection(
            pending=False,
            send_audio_subscribed=True,
            send_video_subscribed=True,
        )
        with mock.patch.object(rtc_stream, "_connections", {0x777: conn}), \
                mock.patch.object(rtc_stream, "_active_thread", None), \
                mock.patch.object(rtc_stream, "_active_source", None), \
                mock.patch.object(rtc_stream, "_stop_event", stop), \
                mock.patch.object(rtc_stream, "_service_active", True), \
                mock.patch.object(rtc_stream, "_talkback_recorder", None), \
                mock.patch.object(rtc_stream.sdk, "TiRtcSendAudioStream", side_effect=fake_send_audio), \
                mock.patch.object(rtc_stream.sdk, "TiRtcSendVideoStream", side_effect=fake_send_video), \
                mock.patch.object(rtc_stream.sdk, "TiRtcDisconnect", side_effect=fake_disconnect):
            worker = threading.Thread(target=rtc_stream._stream_worker, args=(source,), daemon=True)
            worker.start()
            try:
                self.assertTrue(disconnected.wait(2.0), "致命发送错误未触发 TiRtcDisconnect")
            finally:
                stop.set()
                worker.join(2.0)

        self.assertEqual(lock_state_in_disconnect, [True])
        self.assertEqual(concurrent_violation, [])

    def test_stream_idle_grace_releases_mic_camera_and_talkback_and_supports_reconnect(self):
        import tempfile
        import time
        import rtc_stream
        from audio_recorder import AudioRecorder

        created_sources = []

        def make_source():
            src = mock.Mock(live_audio=True, live_video=True)
            src.has_video.return_value = True
            src.video_fps.return_value = 30.0
            src.video_bitrate_bounds.return_value = None
            src.get_video_format.return_value = mock.Mock(media=9)
            src.get_audio_format.return_value = mock.Mock(media=2, flags=0)
            src.next_video.return_value = (b"\x00\x00\x00\x01\x65\xaa", True)
            src.next_audio_packet.side_effect = lambda: (time.sleep(0.005), (b"\xd5" * 160, 20.0))[1]
            src.closed_event = threading.Event()
            src.mic_released_event = threading.Event()
            src.close.side_effect = src.closed_event.set
            src.release_mic.side_effect = src.mic_released_event.set
            created_sources.append(src)
            return src

        with tempfile.TemporaryDirectory() as tmpdir:
            recorder = AudioRecorder(tmpdir, "dev-idle", "received_audio.raw")
            stop = threading.Event()
            with mock.patch.object(rtc_stream, "_connections", {}), \
                    mock.patch.object(rtc_stream, "_active_thread", None), \
                    mock.patch.object(rtc_stream, "_active_source", None), \
                    mock.patch.object(rtc_stream, "_stop_event", stop), \
                    mock.patch.object(rtc_stream, "_service_active", True), \
                    mock.patch.object(rtc_stream, "_media_factory", side_effect=make_source), \
                    mock.patch.object(rtc_stream, "_talkback_recorder", recorder), \
                    mock.patch.object(rtc_stream, "_talkback_work", None), \
                    mock.patch.object(rtc_stream, "_talkback_speaker", None), \
                    mock.patch.object(rtc_stream, "_MIC_IDLE_RELEASE_SEC", 0.04), \
                    mock.patch.object(rtc_stream, "_VIEWER_IDLE_RELEASE_SEC", 0.12), \
                    mock.patch.object(rtc_stream.sdk, "TiRtcSubscribeVideo", return_value=0), \
                    mock.patch.object(rtc_stream.sdk, "TiRtcSubscribeAudio", return_value=0), \
                    mock.patch.object(rtc_stream.sdk, "TiRtcSendVideoStream", return_value=0), \
                    mock.patch.object(rtc_stream.sdk, "TiRtcSendAudioStream", return_value=0), \
                    mock.patch.object(rtc_stream._callback_guard, "defer", return_value=True) as deferred:
                cbs = rtc_stream.runtime_callbacks()
                rtc_stream.callback_guard().start()
                try:
                    def connect_viewer(hval, with_audio=True):
                        cbs.on_conn_accepted(ctypes.c_void_p(hval))
                        activate, conn_id = deferred.call_args.args
                        activate(conn_id)
                        cbs.on_subscribe_video(ctypes.c_void_p(hval), 11)
                        if with_audio:
                            cbs.on_subscribe_audio(ctypes.c_void_p(hval), 10)

                    # 1) Viewer connects with audio+video -> source created, talkback file opened.
                    connect_viewer(0x1001, with_audio=True)
                    self.assertEqual(len(created_sources), 1)
                    src1 = created_sources[0]
                    self.assertTrue(recorder.is_open)

                    # Wait until at least one audio packet was captured, then unsubscribe audio only.
                    deadline = time.monotonic() + 1.0
                    while src1.next_audio_packet.call_count == 0 and time.monotonic() < deadline:
                        time.sleep(0.005)
                    self.assertGreater(src1.next_audio_packet.call_count, 0)

                    cbs.on_unsubscribe_audio(ctypes.c_void_p(0x1001), 10)
                    self.assertTrue(src1.mic_released_event.wait(1.0), "无音频订阅超过宽限期未释放麦克风")
                    # Viewer still watching video -> source & talkback remain open.
                    self.assertFalse(src1.closed_event.is_set())
                    self.assertTrue(recorder.is_open)

                    # 2) Viewer disconnects and another reconnects WITHIN viewer grace period -> reused.
                    cbs.on_disconnected(ctypes.c_void_p(0x1001))
                    time.sleep(0.03)
                    connect_viewer(0x1002, with_audio=False)
                    self.assertEqual(len(created_sources), 1)
                    self.assertFalse(src1.closed_event.is_set())
                    self.assertTrue(recorder.is_open)

                    # 3) Last viewer disconnects and stays away past grace period -> camera & talkback closed.
                    cbs.on_disconnected(ctypes.c_void_p(0x1002))
                    self.assertTrue(src1.closed_event.wait(2.0), "所有观看者断开超过宽限期未释放视频源")
                    deadline = time.monotonic() + 1.0
                    while (rtc_stream._active_thread is not None or recorder.is_open) and time.monotonic() < deadline:
                        time.sleep(0.005)
                    self.assertIsNone(rtc_stream._active_thread)
                    self.assertIsNone(rtc_stream._active_source)
                    self.assertFalse(recorder.is_open)

                    # 4) New viewer connects AFTER release -> cleanly spawns new source and re-opens talkback.
                    connect_viewer(0x1003, with_audio=True)
                    self.assertEqual(len(created_sources), 2)
                    src2 = created_sources[1]
                    self.assertIsNotNone(rtc_stream._active_thread)
                    self.assertTrue(recorder.is_open)
                    cbs.on_disconnected(ctypes.c_void_p(0x1003))
                    self.assertTrue(src2.closed_event.wait(2.0))
                    deadline = time.monotonic() + 1.0
                    while (rtc_stream._active_thread is not None or recorder.is_open) and time.monotonic() < deadline:
                        time.sleep(0.005)
                    self.assertFalse(recorder.is_open)
                finally:
                    stop.set()
                    worker = rtc_stream._active_thread
                    if worker is not None:
                        worker.join(2.0)
                    recorder.close()
                    rtc_stream.callback_guard().close()


if __name__ == "__main__":
    unittest.main()
