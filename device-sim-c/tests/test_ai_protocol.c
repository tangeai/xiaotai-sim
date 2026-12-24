/* Exercise AI start_session negotiated audio format validation and
 * device_action {"ok": true} reply (P1-6) with an in-process SDK double. */
#ifndef DEVICE_SIM_TESTING
#define DEVICE_SIM_TESTING
#endif
#include "linux_device_adapter.h"
#include "../src/tirtc_ai.c"
#include <assert.h>
#include <stdatomic.h>

static _Atomic int g_disconnects;
static _Atomic int g_cmd_sends;
static char g_last_cmd_json[1024];

int TiRtcSendCommand(tirtc_conn_t conn, uint32_t cmdw, const void *data,
                     uint32_t len) {
    assert(conn && cmdw == CMD_AI && data && len > 0);
    size_t copy = len < sizeof(g_last_cmd_json) - 1 ? len : sizeof(g_last_cmd_json) - 1;
    memcpy(g_last_cmd_json, data, copy);
    g_last_cmd_json[copy] = '\0';
    atomic_fetch_add(&g_cmd_sends, 1);
    return (int)len;
}

int TiRtcDisconnect(tirtc_conn_t conn) {
    assert(conn);
    atomic_fetch_add(&g_disconnects, 1);
    return 0;
}

int main(void) {
    g_log_level = 100;
    assert(linux_device_adapter_install_default() == 0);
    assert(sdk_callback_guard_start(&s_ai_callback_guard) == 0);

    AiState *ai = ai_create_ex("https://ai.test", "DEV001", "tok",
                               "audio.g711a", "alaw_8khz", "opus_16khz");
    assert(ai != NULL);
    assert(ai_service_start(ai) == 0);

    tirtc_conn_t conn = (tirtc_conn_t)(uintptr_t)0x3333;

    /* 1. Mismatched input_audio sample_rate is rejected and triggers disconnect. */
    atomic_store(&g_disconnects, 0);
    pthread_mutex_lock(&ai->lock);
    ai->session_state = SESS_CONNECTING;
    ai->hconn = conn;
    ai->active = 0;
    ai->push_needed = 0;
    pthread_mutex_unlock(&ai->lock);

    _ai_handle_message(
        ai, conn,
        "{\"jsonrpc\":\"2.0\",\"id\":\"req-1\",\"result\":{"
        "\"session_id\":\"s1\","
        "\"input_audio\":{\"codec\":\"alaw\",\"sample_rate\":16000,\"channels\":1},"
        "\"output_audio\":{\"codec\":\"opus\",\"sample_rate\":16000,\"channels\":1}}}");
    sdk_callback_wait_all(&s_ai_callback_guard);
    assert(atomic_load(&g_disconnects) == 1);
    assert(ai->push_needed == 0);
    assert(ai->session_state == SESS_IDLE);

    /* 2. Missing output_audio is rejected and triggers disconnect. */
    atomic_store(&g_disconnects, 0);
    pthread_mutex_lock(&ai->lock);
    ai->session_state = SESS_CONNECTING;
    ai->hconn = conn;
    ai->active = 0;
    ai->push_needed = 0;
    pthread_mutex_unlock(&ai->lock);

    _ai_handle_message(
        ai, conn,
        "{\"jsonrpc\":\"2.0\",\"id\":\"req-2\",\"result\":{"
        "\"session_id\":\"s2\","
        "\"input_audio\":{\"codec\":\"alaw\",\"sample_rate\":8000,\"channels\":1}}}");
    sdk_callback_wait_all(&s_ai_callback_guard);
    assert(atomic_load(&g_disconnects) == 1);
    assert(ai->push_needed == 0);

    /* 3. Matching format (with g711a synonym for alaw) succeeds and schedules push. */
    atomic_store(&g_disconnects, 0);
    pthread_mutex_lock(&ai->lock);
    ai->session_state = SESS_CONNECTING;
    ai->hconn = conn;
    ai->active = 0;
    ai->push_needed = 0;
    pthread_mutex_unlock(&ai->lock);

    _ai_handle_message(
        ai, conn,
        "{\"jsonrpc\":\"2.0\",\"id\":\"req-3\",\"result\":{"
        "\"session_id\":\"s3\","
        "\"input_audio\":{\"codec\":\"g711a\",\"sample_rate\":8000,\"channels\":1},"
        "\"output_audio\":{\"codec\":\"opus\",\"sample_rate\":16000,\"channels\":1}}}");
    assert(atomic_load(&g_disconnects) == 0);
    assert(ai->session_state == SESS_IN_CALL);
    assert(ai->push_needed == 1);

    /* 4. device_action response includes {"ok": true} and echoes id. */
    atomic_store(&g_cmd_sends, 0);
    g_last_cmd_json[0] = '\0';
    _ai_handle_message(
        ai, conn,
        "{\"jsonrpc\":\"2.0\",\"id\":\"act-42\",\"method\":\"device_action\","
        "\"params\":{\"action\":\"beep\"}}");
    assert(atomic_load(&g_cmd_sends) == 1);
    cJSON *reply = cJSON_Parse(g_last_cmd_json);
    assert(reply != NULL);
    assert(strcmp(cJSON_GetStringValue(cJSON_GetObjectItem(reply, "jsonrpc")),
                  "2.0") == 0);
    assert(strcmp(cJSON_GetStringValue(cJSON_GetObjectItem(reply, "id")),
                  "act-42") == 0);
    cJSON *res = cJSON_GetObjectItem(reply, "result");
    assert(cJSON_IsObject(res));
    assert(cJSON_IsTrue(cJSON_GetObjectItem(res, "ok")));
    cJSON_Delete(reply);

    /* Reset hconn before destroy so ai_stop_session doesn't send extra commands. */
    pthread_mutex_lock(&ai->lock);
    ai->hconn = NULL;
    ai->session_state = SESS_IDLE;
    ai->push_needed = 0;
    pthread_mutex_unlock(&ai->lock);

    ai_service_stop(ai);
    ai_destroy(ai);
    sdk_callback_guard_stop(&s_ai_callback_guard);
    puts("device-sim-c ai protocol tests passed");
    return 0;
}
