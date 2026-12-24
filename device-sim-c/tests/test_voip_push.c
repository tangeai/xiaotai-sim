/* Exercise VoIP push-thread BUSY exemption and stop_session call-ended reporting
 * using an in-process SDK double (same pattern as test_room.c). */
#ifndef DEVICE_SIM_TESTING
#define DEVICE_SIM_TESTING
#endif
#include "linux_device_adapter.h"
#include "../src/tirtc_voip.c"
#include <assert.h>

static _Atomic int g_audio_calls;
static _Atomic int g_video_calls;
static _Atomic int g_video_key_requests;
static _Atomic int g_disconnects;
static _Atomic int g_hangup_cmds;
static _Atomic int g_mode; /* 0 = BUSY then ok, 1 = fatal non-BUSY errors */
static _Atomic int g_busy_remaining;
static _Atomic int g_ended_posts;
static char g_ended_body[256];

static const unsigned char k_audio_pkt[320] = {0xd5};
static const unsigned char k_video_pkt[16] = {0, 0, 0, 1, 0x65, 1, 2, 3};

int TiRtcSendAudioStream(tirtc_conn_t conn, const TIRTCFRAMEINFO *frame,
                         const void *data) {
    assert(conn && frame && data);
    int call = atomic_fetch_add(&g_audio_calls, 1) + 1;
    if (atomic_load(&g_mode) == 1)
        return -1;
    if (atomic_load(&g_busy_remaining) > 0) {
        atomic_fetch_sub(&g_busy_remaining, 1);
        return TIRTC_E_BUSY;
    }
    return call > 0 ? 0 : 0;
}

int TiRtcSendVideoStream(tirtc_conn_t conn, const TIRTCFRAMEINFO *frame,
                         const void *data) {
    assert(conn && frame && data);
    atomic_fetch_add(&g_video_calls, 1);
    if (atomic_load(&g_mode) == 1)
        return -1;
    if (atomic_load(&g_busy_remaining) > 0) {
        atomic_fetch_sub(&g_busy_remaining, 1);
        return TIRTC_E_BUSY;
    }
    return 0;
}

int TiRtcSendCommand(tirtc_conn_t conn, uint32_t cmdw, const void *data,
                     uint32_t len) {
    assert(conn && data && len > 0);
    if (cmdw == CMD_VOIP_HANGUP)
        atomic_fetch_add(&g_hangup_cmds, 1);
    return 0;
}

int TiRtcDisconnect(tirtc_conn_t conn) {
    assert(conn);
    atomic_fetch_add(&g_disconnects, 1);
    return 0;
}

static int mock_source_open(void *ctx, const DeviceMediaSourceConfig *cfg,
                            void **handle_out) {
    (void)ctx;
    assert(cfg->business == DEVICE_BUSINESS_VOIP);
    *handle_out = (void *)k_audio_pkt;
    return 0;
}

static int mock_source_has_video(void *ctx, void *handle) {
    (void)ctx; (void)handle;
    return 1;
}

static int mock_source_next_audio(void *ctx, void *handle,
                                  DeviceMediaPacket *pkt) {
    (void)ctx; (void)handle;
    *pkt = (DeviceMediaPacket){
        .data = k_audio_pkt,
        .length = sizeof(k_audio_pkt),
        .duration_ms = 5.0,
        .key_frame = 0,
    };
    return 1;
}

static int mock_source_next_video(void *ctx, void *handle, int force_key,
                                  DeviceMediaPacket *pkt) {
    (void)ctx; (void)handle;
    if (force_key)
        atomic_fetch_add(&g_video_key_requests, 1);
    *pkt = (DeviceMediaPacket){
        .data = k_video_pkt,
        .length = sizeof(k_video_pkt),
        .duration_ms = 0.0,
        .key_frame = force_key ? 1 : 0,
    };
    return 1;
}

static void mock_source_close(void *ctx, void *handle) {
    (void)ctx; (void)handle;
}

static int mock_call_ended(const char *url, const char *bearer,
                           const char *json_body, char *body_buf,
                           size_t body_cap, long *http_code) {
    assert(strstr(url, "/v1/voip/device/call-ended") != NULL);
    assert(strcmp(bearer, "tok-voip") == 0);
    STR_COPY(g_ended_body, json_body);
    atomic_fetch_add(&g_ended_posts, 1);
    *http_code = 200;
    str_copy(body_buf, body_cap, "{\"code\":0}");
    return 0;
}

int main(void) {
    g_log_level = 100;
    DeviceAdapterV1 adapter;
    assert(linux_device_adapter_build(&adapter) == 0);
    adapter.media_source.open = mock_source_open;
    adapter.media_source.has_video = mock_source_has_video;
    adapter.media_source.next_audio = mock_source_next_audio;
    adapter.media_source.next_video = mock_source_next_video;
    adapter.media_source.close = mock_source_close;
    assert(device_adapter_install(&adapter) == 0);

    voip_test_set_http_post_hook(mock_call_ended);
    VoipState *vs = voip_create("https://voip.test", "dev-1", "tok-voip",
                                "audio.g711a");
    assert(vs != NULL);

    /* P1-5: 6 consecutive TIRTC_E_BUSY must NOT trigger TiRtcDisconnect, and
     * video BUSY must request keyframe recovery. */
    atomic_store(&g_mode, 0);
    atomic_store(&g_busy_remaining, 6);
    atomic_store(&g_audio_calls, 0);
    atomic_store(&g_video_calls, 0);
    atomic_store(&g_video_key_requests, 0);
    atomic_store(&g_disconnects, 0);
    atomic_store(&g_hangup_cmds, 0);
    atomic_store(&g_ended_posts, 0);

    pthread_mutex_lock(&vs->lock);
    vs->active_hconn = (tirtc_conn_t)(uintptr_t)0x1234;
    vs->active_hconn_set = 1;
    vs->session_state = SESS_IN_CALL;
    vs->session_with_video = 1;
    STR_COPY(vs->audio_path, "audio.g711a");
    STR_COPY(vs->active_app_id, "wxapp-push");
    STR_COPY(vs->active_room_id, "wxroom-push");
    vs->push_running = 1;
    assert(pthread_create(&vs->push_thread, NULL, _voip_push_thread, vs) == 0);
    vs->push_thread_created = 1;
    pthread_mutex_unlock(&vs->lock);

    for (int i = 0; i < 200 &&
         (atomic_load(&g_busy_remaining) > 0 || atomic_load(&g_video_calls) < 2);
         ++i)
        sleep_ms(10);

    assert(atomic_load(&g_busy_remaining) == 0);
    assert(atomic_load(&g_disconnects) == 0);
    /* Initial force_key + at least one keyframe recovery after video BUSY. */
    assert(atomic_load(&g_video_key_requests) >= 2);

    /* P1-3: voip_stop_session sends 0x2001, disconnects, and posts call-ended. */
    voip_stop_session(vs);
    voip_test_wait_call_ended_idle(vs);
    assert(atomic_load(&g_hangup_cmds) == 1);
    assert(atomic_load(&g_disconnects) == 1);
    assert(atomic_load(&g_ended_posts) == 1);
    assert(strstr(g_ended_body, "\"wx_app_id\":\"wxapp-push\"") != NULL);
    assert(strstr(g_ended_body, "\"wx_room_id\":\"wxroom-push\"") != NULL);

    /* Non-BUSY failures still disconnect after 3 consecutive errors. */
    atomic_store(&g_mode, 1);
    atomic_store(&g_disconnects, 0);
    pthread_mutex_lock(&vs->lock);
    vs->active_hconn = (tirtc_conn_t)(uintptr_t)0x5678;
    vs->active_hconn_set = 1;
    vs->session_state = SESS_IN_CALL;
    vs->session_with_video = 0;
    vs->push_running = 1;
    assert(pthread_create(&vs->push_thread, NULL, _voip_push_thread, vs) == 0);
    vs->push_thread_created = 1;
    pthread_mutex_unlock(&vs->lock);

    for (int i = 0; i < 100 && atomic_load(&g_disconnects) == 0; ++i)
        sleep_ms(5);
    assert(atomic_load(&g_disconnects) == 1);

    voip_destroy(vs);
    voip_test_set_http_post_hook(NULL);
    puts("device-sim-c voip push tests passed");
    return 0;
}
