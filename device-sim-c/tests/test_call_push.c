/* Exercise device-call push-thread BUSY exemption (P1-5) and first_video
 * preservation when audio sends succeed before video subscription (P2-6). */
#include "linux_device_adapter.h"
#include "../src/tirtc_call.c"
#include <assert.h>
#include <stdatomic.h>

static _Atomic int g_audio_calls;
static _Atomic int g_video_calls;
static _Atomic int g_first_video_was_forced_key;
static _Atomic int g_video_key_requests;
static _Atomic int g_disconnects;
static _Atomic int g_mode; /* 0 = ok, 1 = BUSY, 2 = non-BUSY error */
static _Atomic int g_busy_remaining;

static const unsigned char k_audio_pkt[320] = {0xd5};
static const unsigned char k_video_pkt[16] = {0, 0, 0, 1, 0x65, 1, 2, 3};

int TiRtcSendAudioStream(tirtc_conn_t conn, const TIRTCFRAMEINFO *frame,
                         const void *data) {
    assert(conn && frame && data);
    atomic_fetch_add(&g_audio_calls, 1);
    int mode = atomic_load(&g_mode);
    if (mode == 2) return -1;
    if (mode == 1 && atomic_load(&g_busy_remaining) > 0) {
        atomic_fetch_sub(&g_busy_remaining, 1);
        return TIRTC_E_BUSY;
    }
    return 0;
}

int TiRtcSendVideoStream(tirtc_conn_t conn, const TIRTCFRAMEINFO *frame,
                         const void *data) {
    assert(conn && frame && data);
    atomic_fetch_add(&g_video_calls, 1);
    int mode = atomic_load(&g_mode);
    if (mode == 2) return -1;
    if (mode == 1 && atomic_load(&g_busy_remaining) > 0) {
        atomic_fetch_sub(&g_busy_remaining, 1);
        return TIRTC_E_BUSY;
    }
    return 0;
}

int TiRtcDisconnect(tirtc_conn_t conn) {
    assert(conn);
    atomic_fetch_add(&g_disconnects, 1);
    return 0;
}

static int mock_open(void *ctx, const DeviceMediaSourceConfig *cfg,
                     void **handle_out) {
    (void)ctx;
    assert(cfg->business == DEVICE_BUSINESS_CALL);
    *handle_out = (void *)k_audio_pkt;
    return 0;
}

static int mock_has_video(void *ctx, void *handle) {
    (void)ctx; (void)handle;
    return 1;
}

static int mock_next_audio(void *ctx, void *handle, DeviceMediaPacket *pkt) {
    (void)ctx; (void)handle;
    *pkt = (DeviceMediaPacket){
        .data = k_audio_pkt,
        .length = sizeof(k_audio_pkt),
        .duration_ms = 5.0,
        .key_frame = 0,
    };
    return 1;
}

static int mock_next_video(void *ctx, void *handle, int force_key,
                           DeviceMediaPacket *pkt) {
    (void)ctx; (void)handle;
    int prev = atomic_fetch_add(&g_video_key_requests, force_key ? 1 : 0);
    if (atomic_load(&g_video_calls) == 0 && prev == 0 && force_key)
        atomic_store(&g_first_video_was_forced_key, 1);
    *pkt = (DeviceMediaPacket){
        .data = k_video_pkt,
        .length = sizeof(k_video_pkt),
        .duration_ms = 0.0,
        .key_frame = force_key ? 1 : 0,
    };
    return 1;
}

static void mock_close(void *ctx, void *handle) {
    (void)ctx; (void)handle;
}

int main(void) {
    g_log_level = 100;
    DeviceAdapterV1 adapter;
    assert(linux_device_adapter_build(&adapter) == 0);
    adapter.media_source.open = mock_open;
    adapter.media_source.has_video = mock_has_video;
    adapter.media_source.next_audio = mock_next_audio;
    adapter.media_source.next_video = mock_next_video;
    adapter.media_source.close = mock_close;
    assert(device_adapter_install(&adapter) == 0);

    DeviceMediaSourceConfig cfg = {
        .audio_locator = "audio.g711a",
        .audio_format = "alaw_8khz",
        .video_locator = "video.h264",
        .video_format = "h264",
        .audio_packet_ms = 40,
        .business = DEVICE_BUSINESS_CALL,
    };
    assert(device_media_source_open(&s_media_src, &cfg) == 0);
    s_send_audio_format = audio_format_find("alaw_8khz");
    s_send_video_format = video_format_find("h264");
    s_active_conn = (tirtc_conn_t)(uintptr_t)0x2222;
    s_force_key = 0;

    /* P2-6: Both audio and video subscribed; audio_pts_ms <= video_pts_ms so
     * audio sends first. Successful audio send must NOT clear first_video, so
     * the very first video frame still requests force_key=1. */
    media_subscription_policy_prepare(&s_media_policy, 1);
    assert(media_subscription_policy_subscribe_audio(&s_media_policy));
    assert(media_subscription_policy_subscribe_video(&s_media_policy));
    s_media_running = 1;
    atomic_store(&g_mode, 0);

    pthread_t tid;
    assert(pthread_create(&tid, NULL, _media_worker, NULL) == 0);
    for (int i = 0; i < 100 &&
         (atomic_load(&g_audio_calls) < 1 || atomic_load(&g_video_calls) < 1);
         ++i)
        sleep_ms(5);
    assert(atomic_load(&g_audio_calls) >= 1);
    assert(atomic_load(&g_video_calls) >= 1);
    assert(atomic_load(&g_first_video_was_forced_key) == 1);

    /* P1-5: 6 consecutive TIRTC_E_BUSY frames must NOT disconnect. */
    atomic_store(&g_busy_remaining, 6);
    atomic_store(&g_mode, 1);
    for (int i = 0; i < 200 && atomic_load(&g_busy_remaining) > 0; ++i)
        sleep_ms(10);
    assert(atomic_load(&g_busy_remaining) == 0);
    assert(atomic_load(&g_disconnects) == 0);

    /* Non-BUSY error still disconnects after 3 consecutive failures. */
    atomic_store(&g_mode, 2);
    for (int i = 0; i < 100 && atomic_load(&g_disconnects) == 0; ++i)
        sleep_ms(5);
    assert(atomic_load(&g_disconnects) == 1);
    pthread_join(tid, NULL);

    device_media_source_close(&s_media_src);
    puts("device-sim-c call push tests passed");
    return 0;
}
