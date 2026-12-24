/** \file device_flow.c
 * \brief Device provisioning — HTTP + MQTT + OpenSSL signing.
 *
 * Linux reference: demonstrates how a device communicates with the server
 * using Linux/POSIX libraries.
 *
 * Libraries used:
 *   - libcurl       (HTTP GET/POST, TLS)
 *   - libmosquitto  (MQTT 3.1.1 client, TLS)
 *   - OpenSSL       (HMAC-SHA256, Base64)
 *   - pthread       (heartbeat thread, temp-mqtt wait)
 */

#include "device_flow.h"

#include <assert.h>
#include <limits.h>
#include <math.h>
#include <signal.h>
#include <stdlib.h>

#include <curl/curl.h>
#include <mosquitto.h>
#include <openssl/crypto.h>
#include <openssl/evp.h>
#include <openssl/hmac.h>

#include <cjson/cJSON.h>

#include "common.h"
#include "device_adapter.h"
#include "http_tls.h"
#include "media_format.h"

#ifndef DEVICE_SIM_CHIP_MODEL
#define DEVICE_SIM_CHIP_MODEL "unknown"
#endif
#ifndef DEVICE_SIM_BOARD_MODEL
#define DEVICE_SIM_BOARD_MODEL "thingconnect-device-sim-c"
#endif
#ifndef DEVICE_SIM_FIRMWARE_VERSION
#define DEVICE_SIM_FIRMWARE_VERSION "1.0.0"
#endif

/* ── Global stop flag (shared across modules, defined in main.c) ──── */
extern volatile sig_atomic_t g_stop;

/* ── CA certificate path (set by main) ─────────────────────────────── */
static char g_ca_cert[512] = "../assets/ca-certificates.crt";
static int g_mqtt_insecure;

void set_mqtt_ca_cert(const char *path) {
    if (path && path[0]) {
        STR_COPY(g_ca_cert, path);
    }
}

void set_mqtt_insecure(int insecure) {
    g_mqtt_insecure = insecure ? 1 : 0;
}

/* Configure broker TLS once and fail fast on a missing/unreadable CA bundle.
 * Continuing without this check leaves a TLS broker unreachable while the UI
 * only reports the device as offline. */
static int _configure_mqtt_tls(struct mosquitto *mq, int use_tls) {
    if (!use_tls) return 0;
    if (access(g_ca_cert, R_OK) != 0) {
        LOG_E("MQTT CA 证书不可读: %s (%s)", g_ca_cert, strerror(errno));
        device_recovery_report(DEVICE_RECOVERY_SECURITY, errno,
                               "MQTT CA 证书不可读");
        return -1;
    }
    int rc = mosquitto_tls_set(mq, g_ca_cert, NULL, NULL, NULL, NULL);
    if (rc != MOSQ_ERR_SUCCESS) {
        LOG_E("mosquitto_tls_set 失败: %s (cert=%s)", mosquitto_strerror(rc), g_ca_cert);
        device_recovery_report(DEVICE_RECOVERY_SECURITY, rc,
                               "MQTT TLS 配置失败");
        return -1;
    }
    if (g_mqtt_insecure) {
        rc = mosquitto_tls_insecure_set(mq, true);
        if (rc != MOSQ_ERR_SUCCESS) {
            LOG_E("mosquitto_tls_insecure_set 失败: %s", mosquitto_strerror(rc));
            return -1;
        }
    }
    return 0;
}

/* =========================================================================
 *  HTTP helpers (libcurl)
 * ========================================================================= */

/** Write callback: append received data to a StrBuf. */
static size_t _write_cb(void *ptr, size_t size, size_t nmemb, void *user) {
    StrBuf *sb = (StrBuf *)user;
    size_t total = size * nmemb;
    if (sb->len + total >= sb->cap) {
        LOG_E("HTTP 响应过大 (%zu + %zu >= %zu)", sb->len, total, sb->cap);
        return 0;  /* signal error to libcurl */
    }
    memcpy(sb->buf + sb->len, ptr, total);
    sb->len += total;
    sb->buf[sb->len] = '\0';
    return total;
}

/** Perform a synchronous HTTP GET, store body in `body`. */
static int http_get(const char *url, StrBuf *body, long *http_code) {
    CURL *curl = curl_easy_init();
    if (!curl) return -1;

    curl_easy_setopt(curl, CURLOPT_URL, url);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT, 10L);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, _write_cb);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, body);
    http_tls_apply(curl);

    CURLcode res = curl_easy_perform(curl);
    if (res != CURLE_OK) {
        LOG_E("HTTP GET %s 失败: %s", url, curl_easy_strerror(res));
        device_recovery_report(DEVICE_RECOVERY_NETWORK, (int)res,
                               "HTTP GET 失败");
        curl_easy_cleanup(curl);
        return -1;
    }
    curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, http_code);
    curl_easy_cleanup(curl);
    return 0;
}

/** Perform a synchronous HTTP POST with JSON body and optional headers.
 *  response body stored in `body`. */
static int http_post(const char *url, const char *json_body,
                     const char **headers, int nheaders,
                     StrBuf *body, long *http_code) {
    CURL *curl = curl_easy_init();
    if (!curl) return -1;

    struct curl_slist *hlist = NULL;
    if (headers) {
        for (int i = 0; i < nheaders; i++)
            hlist = curl_slist_append(hlist, headers[i]);
    }
    hlist = curl_slist_append(hlist, "Content-Type: application/json");

    curl_easy_setopt(curl, CURLOPT_URL, url);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT, 10L);
    curl_easy_setopt(curl, CURLOPT_POSTFIELDS, json_body);
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, hlist);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, _write_cb);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, body);
    http_tls_apply(curl);

    CURLcode res = curl_easy_perform(curl);
    curl_slist_free_all(hlist);
    if (res != CURLE_OK) {
        LOG_E("HTTP POST %s 失败: %s", url, curl_easy_strerror(res));
        device_recovery_report(DEVICE_RECOVERY_NETWORK, (int)res,
                               "HTTP POST 失败");
        curl_easy_cleanup(curl);
        return -1;
    }
    curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, http_code);
    curl_easy_cleanup(curl);
    return 0;
}

/** Helper: extract code field from JSON response, return as int.
 *  Returns -1 if not found. */
static int json_code(const char *json_str) {
    cJSON *root = cJSON_Parse(json_str);
    if (!root) return -1;
    cJSON *code = cJSON_GetObjectItem(root, "code");
    int val = code && cJSON_IsNumber(code) ? code->valueint : -1;
    cJSON_Delete(root);
    return val;
}

/** Helper: extract a string field from the root JSON object. */
static int json_root_str(const char *json_str, const char *key,
                         char *out, size_t out_size) {
    cJSON *root = cJSON_Parse(json_str);
    if (!root) return -1;
    cJSON *item = cJSON_GetObjectItem(root, key);
    int ret = -1;
    if (item && cJSON_IsString(item) && item->valuestring[0] != '\0') {
        str_copy(out, out_size, item->valuestring);
        ret = 0;
    }
    cJSON_Delete(root);
    return ret;
}

/** Helper: extract data object from JSON response, return as string.
 *  Writes into out buffer. Returns 0 on success, -1 on error. */
static int json_data_str(const char *json_str, const char *key,
                         char *out, size_t out_size) {
    cJSON *root = cJSON_Parse(json_str);
    if (!root) return -1;
    cJSON *data = cJSON_GetObjectItem(root, "data");
    int ret = -1;
    if (data) {
        cJSON *item = cJSON_GetObjectItem(data, key);
        if (item && cJSON_IsString(item)) {
            str_copy(out, out_size, item->valuestring);
            ret = 0;
        }
    }
    cJSON_Delete(root);
    return ret;
}

/* =========================================================================
 *  Crypto: HMAC-SHA256 + Base64 (OpenSSL libcrypto)
 * ========================================================================= */

int hmac_sha256_b64(const char *key, const char *data,
                    char *out, size_t out_size) {
    if (!key || !data || !out || out_size < 45U || strlen(key) > INT_MAX) {
        LOG_E("HMAC-SHA256 签名参数无效");
        return -1;
    }
    unsigned char digest[EVP_MAX_MD_SIZE];
    unsigned int digest_len = 0;
    if (!HMAC(EVP_sha256(), key, (int)strlen(key),
              (const unsigned char *)data, strlen(data),
              digest, &digest_len) || digest_len != 32U) {
        LOG_E("HMAC-SHA256 签名失败");
        OPENSSL_cleanse(digest, sizeof(digest));
        return -1;
    }

    int encoded_len = EVP_EncodeBlock((unsigned char *)out, digest,
                                      (int)digest_len);
    OPENSSL_cleanse(digest, sizeof(digest));
    if (encoded_len != 44 || (size_t)encoded_len >= out_size) {
        LOG_E("Base64 编码失败");
        return -1;
    }
    out[encoded_len] = '\0';
    return 0;
}

/* =========================================================================
 *  Service discovery
 * ========================================================================= */

int device_services_parse_json(DeviceServices *svc, const char *json) {
    if (!svc || !json) return -1;
    memset(svc, 0, sizeof(*svc));
    cJSON *root = cJSON_ParseWithOpts(json, NULL, 1);
    if (!root || !cJSON_IsObject(root)) {
        LOG_E("服务发现响应非有效 JSON 对象");
        cJSON_Delete(root);
        return -1;
    }

    const char *fields[] = {
        "device-srv", "voip-srv", "ai-srv", "call-srv",
        "mqtt-srv", "tirtc-srv"
    };
    for (int i = 0; i < 6; i++) {
        cJSON *item = cJSON_GetObjectItemCaseSensitive(root, fields[i]);
        if (!cJSON_IsString(item) || !item->valuestring[0]) {
            LOG_E("服务发现缺失字段: %s", fields[i]);
            cJSON_Delete(root);
            return -1;
        }
        const char *val = item->valuestring;
        char *destination = NULL;
        size_t capacity = 0;
        if (i == 0) {
            destination = svc->device_server;
            capacity = sizeof(svc->device_server);
        } else if (i == 1) {
            destination = svc->voip_server;
            capacity = sizeof(svc->voip_server);
        } else if (i == 2) {
            destination = svc->ai_server;
            capacity = sizeof(svc->ai_server);
        } else if (i == 3) {
            destination = svc->call_server;
            capacity = sizeof(svc->call_server);
        } else if (i == 5) {
            destination = svc->tirtc_endpoint;
            capacity = sizeof(svc->tirtc_endpoint);
        }
        if (destination) {
            if (strlen(val) >= capacity) {
                LOG_E("服务发现字段过长: %s", fields[i]);
                cJSON_Delete(root);
                return -1;
            }
            str_copy(destination, capacity, val);
        }
        if (i == 4) {
            const char *hp = val;
            int is_tls = 0;
            if (strncmp(hp, "mqtts://", 8) == 0) {
                hp += 8;
                is_tls = 1;
            } else if (strncmp(hp, "mqtt://", 7) == 0) {
                hp += 7;
            } else {
                LOG_E("mqtt-srv scheme 异常: %s", val);
                cJSON_Delete(root);
                return -1;
            }
            const char *colon = strrchr(hp, ':');
            if (!colon || colon == hp) {
                LOG_E("mqtt-srv 格式异常: %s", val);
                cJSON_Delete(root);
                return -1;
            }
            size_t host_len = (size_t)(colon - hp);
            if (host_len >= sizeof(svc->mqtt_host)) {
                LOG_E("mqtt-srv 主机名过长");
                cJSON_Delete(root);
                return -1;
            }
            memcpy(svc->mqtt_host, hp, host_len);
            svc->mqtt_host[host_len] = '\0';
            errno = 0;
            char *port_end = NULL;
            long parsed_port = strtol(colon + 1, &port_end, 10);
            if (errno != 0 || port_end == colon + 1 || *port_end != '\0' ||
                parsed_port < 1 || parsed_port > 65535) {
                LOG_E("mqtt-srv 端口异常: %s", val);
                cJSON_Delete(root);
                return -1;
            }
            svc->mqtt_port = (int)parsed_port;
            svc->mqtt_tls = is_tls;
        }
    }

    cJSON_Delete(root);
    return 0;
}

int fetch_services(DeviceServices *svc, const char *base_url) {
    if (!svc) return -1;
    memset(svc, 0, sizeof(*svc));
    char url[512];
    if (base_url && base_url[0]) {
        size_t base_length = strlen(base_url);
        int written = snprintf(
            url, sizeof(url), "%s%sservices", base_url,
            base_url[base_length - 1] == '/' ? "" : "/");
        if (written < 0 || (size_t)written >= sizeof(url)) {
            LOG_E("服务发现入口地址过长");
            return -1;
        }
    } else {
        snprintf(url, sizeof(url), "https://ep-open.tangeopen.com/services");
    }
    LOG_D("fetch_services  GET %s", url);

    char body_buf[4096];
    StrBuf body;
    sb_init(&body, body_buf, sizeof(body_buf));

    long http_code = 0;
    if (http_get(url, &body, &http_code) != 0 || http_code != 200) {
        LOG_E("服务发现失败 HTTP %ld", http_code);
        return -1;
    }

    if (device_services_parse_json(svc, body.buf) != 0)
        return -1;

    LOG_I("服务发现完成: device=%s mqtt=%s:%d tirtc=%s",
          svc->device_server, svc->mqtt_host, svc->mqtt_port,
          svc->tirtc_endpoint);
    return 0;
}

/* =========================================================================
 *  Device report
 * ========================================================================= */

int report_device(const char *server,
                  const char *mac, const char *device_id,
                  const char *device_key,
                  ReportResult *result) {
    char url[512];
    snprintf(url, sizeof(url), "%s/v1/device/report", server);

    char payload[512];
    cJSON *root = cJSON_CreateObject();
    if (!root) { LOG_E("设备上报 JSON 分配失败"); return -1; }
    if (!cJSON_AddStringToObject(root, "mac", mac ? mac : "")) {
        cJSON_Delete(root);
        LOG_E("设备上报 JSON 字段分配失败");
        return -1;
    }

    int n_hdrs = 0;
    const char *hdrs[4];
    char h_id[320], h_ts[320], h_nonce[320], h_sig[320];

    if (device_key && device_key[0]) {
        /* Signed report (scenario 1): prove identity via HMAC signature.
         * device_id goes in X-Device-Id header, NOT in body. */
        char ts_str[32];
        snprintf(ts_str, sizeof(ts_str), "%ld", (long)time(NULL));

        char nonce[17];
        if (rand_hex(nonce, 8) != 0) {
            LOG_E("无法生成 Report 签名随机数");
            cJSON_Delete(root);
            return -1;
        }

        char raw[320];
        snprintf(raw, sizeof(raw), "%s%s%s",
                 device_id ? device_id : "", ts_str, nonce);

        char sig[64];
        if (hmac_sha256_b64(device_key, raw, sig, sizeof(sig)) != 0) {
            LOG_E("HMAC-SHA256 签名失败");
            cJSON_Delete(root);
            return -1;
        }

        snprintf(h_id,   sizeof(h_id),   "X-Device-Id: %s", device_id);
        snprintf(h_ts,   sizeof(h_ts),   "X-Timestamp: %s",  ts_str);
        snprintf(h_nonce, sizeof(h_nonce), "X-Nonce: %s",     nonce);
        snprintf(h_sig,  sizeof(h_sig),  "X-Signature: %s",   sig);

        hdrs[0] = h_id;  hdrs[1] = h_ts;
        hdrs[2] = h_nonce; hdrs[3] = h_sig;
        n_hdrs = 4;
        LOG_D("step 1  POST %s (signed) device_id=%s", url, device_id);
    } else if (device_id && device_id[0]) {
        /* Scenario 2 but caller passed device_id without key —
         * don't put it in body or it'll be rejected (scenario 3, 6014). */
        LOG_D("step 1  POST %s payload (device_key not provided; device_id omitted)", url);
    } else {
        LOG_D("step 1  POST %s payload=%s", url, "...");
    }

    char *json_str = cJSON_PrintUnformatted(root);
    cJSON_Delete(root);
    if (!json_str) { LOG_E("设备上报 JSON 序列化失败"); return -1; }
    STR_COPY(payload, json_str);
    free(json_str);

    char body_buf[4096];
    StrBuf body;
    sb_init(&body, body_buf, sizeof(body_buf));

    long http_code = 0;
    if (http_post(url, payload, hdrs, n_hdrs, &body, &http_code) != 0) {
        LOG_E("report_device HTTP 请求失败");
        return -1;
    }

    LOG_D("step 1  response HTTP:%ld code=%d", http_code, json_code(body.buf));

    int code = json_code(body.buf);
    if (code == 429 || http_code == 429) {
        LOG_E("请求频率限制 (429)，请稍后重试");
        return -1;
    }
    if (code == 40901) {
        LOG_E("上一验证码仍有效 (40901)，请等待");
        return -1;
    }
    if (code == 6014) {
        LOG_E("设备ID不可信 (6014) — 需提供 device_key 以启用签名上报");
        return -1;
    }
    if (code != 200) {
        /* Try to get msg from response */
        cJSON *r = cJSON_Parse(body.buf);
        cJSON *msg = r ? cJSON_GetObjectItem(r, "msg") : NULL;
        LOG_E("设备上报失败 code=%d msg=%s", code,
              (msg && cJSON_IsString(msg)) ? msg->valuestring : "?");
        cJSON_Delete(r);
        return -1;
    }

    /* Extract data fields */
    memset(result, 0, sizeof(*result));
    json_data_str(body.buf, "code",            result->code, sizeof(result->code));
    json_data_str(body.buf, "temp_token",      result->temp_token, sizeof(result->temp_token));
    json_data_str(body.buf, "temp_client_id",  result->temp_client_id, sizeof(result->temp_client_id));

    if (!result->temp_client_id[0]) {
        LOG_E("服务端未返回 temp_client_id，请升级 device-server");
        return -1;
    }
    LOG_I("Verification code: %s", result->code);
    LOG_D("临时 MQTT 凭证已获取（敏感内容已隐藏）");
    LOG_I("temp_client  : %s", result->temp_client_id);
    return 0;
}

/* =========================================================================
 *  Token exchange
 * ========================================================================= */

int get_mqtt_token(const char *server,
                   const char *device_id, const char *device_key,
                   const char *mac,
                   char *token_out, size_t token_size) {
    char url[512];
    snprintf(url, sizeof(url), "%s/v1/device/token", server);

    /* Build signature */
    char ts_str[32];
    snprintf(ts_str, sizeof(ts_str), "%ld", (long)time(NULL));

    char nonce[17];
    if (rand_hex(nonce, 8) != 0) {
        LOG_E("无法生成 Token 签名随机数");
        return -1;
    }

    char raw[320];
    snprintf(raw, sizeof(raw), "%s%s%s", device_id, ts_str, nonce);

    char sig[64];
    if (hmac_sha256_b64(device_key, raw, sig, sizeof(sig)) != 0) {
        LOG_E("HMAC-SHA256 签名失败");
        return -1;
    }

    /* Build headers */
    char h_id[320], h_ts[320], h_nonce[320], h_mac[320], h_sig[320];
    snprintf(h_id,   sizeof(h_id),   "X-Device-Id: %s", device_id);
    snprintf(h_ts,   sizeof(h_ts),   "X-Timestamp: %s", ts_str);
    snprintf(h_nonce, sizeof(h_nonce),"X-Nonce: %s", nonce);
    snprintf(h_mac,  sizeof(h_mac),  "X-Mac: %s", mac ? mac : "");
    snprintf(h_sig,  sizeof(h_sig),  "X-Signature: %s", sig);

    const char *hdrs[] = { h_id, h_ts, h_nonce, h_mac, h_sig };
    LOG_D("step 1/4  POST %s  headers={X-Device-Id:%s X-Timestamp:%s X-Nonce:%s X-Signature:<hidden>}",
          url, device_id, ts_str, nonce);

    char body_buf[4096];
    StrBuf body;
    sb_init(&body, body_buf, sizeof(body_buf));

    long http_code = 0;
    if (http_post(url, "", hdrs, 5, &body, &http_code) != 0) {
        LOG_E("get_mqtt_token HTTP 请求失败");
        return -1;
    }

    LOG_D("step 1/4  response HTTP:%ld code=%d", http_code, json_code(body.buf));

    int code = json_code(body.buf);
    if (code == 6006) {
        LOG_W("设备已被解绑 (6006)，需重新通过验证码绑定");
        return -2;  /* special: caller should restart unbound flow */
    }
    if (code != 200) {
        char server_msg[512] = {0};
        const char *msg = json_root_str(body.buf, "msg", server_msg,
                                        sizeof(server_msg)) == 0
                              ? server_msg
                              : "服务器未返回错误说明";
        LOG_E("get_mqtt_token 失败 code=%d: %s", code, msg);
        return -1;
    }

    json_data_str(body.buf, "mqtt_token", token_out, token_size);
    LOG_I("mqtt_token 获取成功 (有效期 7 天)");
    LOG_D("MQTT 凭证已获取（敏感内容已隐藏）");
    return 0;
}

/* =========================================================================
 *  Temporary MQTT (wait for auth_grant)
 * ========================================================================= */

/** Shared state between main thread and mosquitto callbacks for temp MQTT. */
typedef struct {
    char            client_id[64];
    char            device_id[64];
    char            device_key[256];
    pthread_mutex_t mtx;
    pthread_cond_t  cond;
    int             done;
    int             grant_ready;
    int             grant_processed;
    int             connect_rc;
    int             ack_mid;      /* mid of the in-flight ack publish, -1 if none */
} TempMqttCtx;

static void _temp_on_connect(struct mosquitto *mq, void *obj, int rc) {
    TempMqttCtx *ctx = (TempMqttCtx *)obj;
    if (rc == 0) {
        LOG_I("step 2  临时 MQTT 连接成功");
        char topic[128];
        snprintf(topic, sizeof(topic), "device/%s/cmd", ctx->client_id);
        mosquitto_subscribe(mq, NULL, topic, 1);
        LOG_D("已订阅 %s，等待 auth_grant...", topic);
    } else {
        LOG_E("临时 MQTT 连接被拒绝 rc=%d (temp_token 已过期?)", rc);
        device_recovery_report(DEVICE_RECOVERY_MQTT, rc,
                               "临时 MQTT 连接被拒绝");
        pthread_mutex_lock(&ctx->mtx);
        ctx->connect_rc = rc;
        ctx->done = 1;
        pthread_cond_signal(&ctx->cond);
        pthread_mutex_unlock(&ctx->mtx);
    }
}

/* Fires once the broker has PUBACK'd a QoS1 publish. Only the ack publish
 * sets ctx->ack_mid, so a match here means the ack has actually left the
 * device — safe to let the main thread disconnect. */
static void _temp_on_publish(struct mosquitto *mq, void *obj, int mid) {
    (void)mq;
    TempMqttCtx *ctx = (TempMqttCtx *)obj;
    pthread_mutex_lock(&ctx->mtx);
    if (ctx->ack_mid == mid) {
        ctx->done = 1;
        pthread_cond_signal(&ctx->cond);
    }
    pthread_mutex_unlock(&ctx->mtx);
}

static void _temp_on_message(struct mosquitto *mq, void *obj,
                             const struct mosquitto_message *msg) {
    (void)mq;
    TempMqttCtx *ctx = (TempMqttCtx *)obj;
    const char *raw = (const char *)msg->payload;
    cJSON *root = cJSON_ParseWithLength(raw, (size_t)msg->payloadlen);
    if (!root) {
        LOG_E("MQTT JSON 解析失败 [%s]，响应体已省略 (%d bytes)",
              msg->topic, msg->payloadlen);
        return;
    }

    cJSON *type = cJSON_GetObjectItem(root, "type");
    if (!type || !cJSON_IsString(type)) {
        cJSON_Delete(root);
        return;
    }
    LOG_D("MQTT received [%s] type=%s bytes=%d",
          msg->topic, type->valuestring, msg->payloadlen);

    if (strcmp(type->valuestring, "auth_grant") == 0) {
        cJSON *payload = cJSON_GetObjectItem(root, "payload");
        cJSON *did = cJSON_GetObjectItem(payload, "device_id");
        cJSON *key = cJSON_GetObjectItem(payload, "device_key");
        const char *id_value = cJSON_IsString(did) ? did->valuestring : "";
        const char *key_value = cJSON_IsString(key) ? key->valuestring : "";
        if ((payload && !cJSON_IsNull(payload) && !cJSON_IsObject(payload)) ||
            (did && !cJSON_IsNull(did) && !cJSON_IsString(did)) ||
            (key && !cJSON_IsNull(key) && !cJSON_IsString(key)) ||
            (!!id_value[0] != !!key_value[0]) ||
            strlen(id_value) >= sizeof(ctx->device_id) ||
            strlen(key_value) >= sizeof(ctx->device_key)) {
            LOG_W("绑定凭证结构无效，已忽略");
            cJSON_Delete(root);
            return;
        }
        pthread_mutex_lock(&ctx->mtx);
        if (!ctx->grant_ready) {
            STR_COPY(ctx->device_id, id_value);
            STR_COPY(ctx->device_key, key_value);
            ctx->grant_ready = 1;
            pthread_cond_signal(&ctx->cond);
        }
        pthread_mutex_unlock(&ctx->mtx);
    } else {
        LOG_E("未知消息类型: %s", type->valuestring);
    }
    cJSON_Delete(root);
}

/* Called with mtx held; filesystem work deliberately releases it so MQTT
 * callbacks remain responsive. The first grant is immutable until teardown. */
static void _temp_save_and_ack(TempMqttCtx *ctx, struct mosquitto *mq,
                               const char *creds_file,
                               const char *device_id_out, size_t id_size,
                               const char *device_key_out, size_t key_size) {
    if (!ctx->grant_ready || ctx->grant_processed) return;
    ctx->grant_processed = 1;
    const char *did = ctx->device_id[0] ? ctx->device_id : device_id_out;
    const char *key = ctx->device_key[0] ? ctx->device_key : device_key_out;
    pthread_mutex_unlock(&ctx->mtx);
    int saved = did && key && did[0] && key[0] &&
            strlen(did) < id_size && strlen(key) < key_size &&
            device_identity_save(creds_file, did, key) == 0;
    pthread_mutex_lock(&ctx->mtx);
    if (!saved) {
        LOG_E("绑定凭证保存失败，未发送确认");
        ctx->connect_rc = -1;
        ctx->done = 1;
        return;
    }
    char topic[128];
    snprintf(topic, sizeof(topic), "device/%s/ack", ctx->client_id);
    const char *ack = "{\"ack\":true}";
    int publish_rc = mosquitto_publish(mq, &ctx->ack_mid, topic,
                               (int)strlen(ack), ack, 1, false);
    if (publish_rc != MOSQ_ERR_SUCCESS) {
        ctx->connect_rc = publish_rc;
        ctx->done = 1;
    }
}

int connect_temp_mqtt_with_identity(const char *host, int port,
                      const char *temp_client_id, const char *temp_token,
                      int timeout_sec, int use_tls,
                      char *device_id_out, size_t id_size,
                      char *device_key_out, size_t key_size,
                      const char *creds_file) {
    TempMqttCtx ctx;
    memset(&ctx, 0, sizeof(ctx));
    STR_COPY(ctx.client_id, temp_client_id);
    ctx.device_id[0]  = '\0';
    ctx.device_key[0] = '\0';
    ctx.done          = 0;
    ctx.connect_rc    = 0;
    ctx.ack_mid       = -1;  /* no ack published yet; mosquitto mids start at 1 */
    pthread_mutex_init(&ctx.mtx, NULL);
    if (monotonic_cond_init(&ctx.cond) != 0) {
        pthread_mutex_destroy(&ctx.mtx);
        return -1;
    }

    mosquitto_lib_init();

    struct mosquitto *mq = mosquitto_new(temp_client_id, true, &ctx);
    if (!mq) {
        LOG_E("mosquitto_new 失败");
        mosquitto_lib_cleanup();
        pthread_cond_destroy(&ctx.cond);
        pthread_mutex_destroy(&ctx.mtx);
        return -1;
    }

    mosquitto_int_option(mq, MOSQ_OPT_PROTOCOL_VERSION, MQTT_PROTOCOL_V311);
    mosquitto_username_pw_set(mq, temp_client_id, temp_token);
    if (_configure_mqtt_tls(mq, use_tls) != 0) {
        mosquitto_destroy(mq);
        mosquitto_lib_cleanup();
        pthread_mutex_destroy(&ctx.mtx);
        pthread_cond_destroy(&ctx.cond);
        return -1;
    }

    mosquitto_connect_callback_set(mq, _temp_on_connect);
    mosquitto_message_callback_set(mq, _temp_on_message);
    mosquitto_publish_callback_set(mq, _temp_on_publish);

    LOG_D("MQTT connect params: ClientID=%s Username=%s PasswordLen=%zu",
          temp_client_id, temp_client_id, strlen(temp_token));

    int rc = mosquitto_connect(mq, host, port, 60);
    if (rc != MOSQ_ERR_SUCCESS) {
        LOG_E("mosquitto_connect 失败: %s", mosquitto_strerror(rc));
        mosquitto_destroy(mq);
        mosquitto_lib_cleanup();
        pthread_cond_destroy(&ctx.cond);
        pthread_mutex_destroy(&ctx.mtx);
        return -1;
    }

    rc = mosquitto_loop_start(mq);
    if (rc != MOSQ_ERR_SUCCESS) {
        LOG_E("mosquitto_loop_start 失败: %s", mosquitto_strerror(rc));
        mosquitto_destroy(mq);
        mosquitto_lib_cleanup();
        pthread_cond_destroy(&ctx.cond);
        pthread_mutex_destroy(&ctx.mtx);
        return -1;
    }

    /* Wait for auth_grant */
    struct timespec deadline;
    clock_gettime(CLOCK_MONOTONIC, &deadline);
    deadline.tv_sec += timeout_sec;

    pthread_mutex_lock(&ctx.mtx);
    int timed_out = 0;
    while (!ctx.done && !timed_out && !g_stop) {
        _temp_save_and_ack(&ctx, mq, creds_file, device_id_out, id_size,
                            device_key_out, key_size);
        if (ctx.done) break;
        struct timespec ts;
        clock_gettime(CLOCK_MONOTONIC, &ts);
        ts.tv_sec += 1;
        if (pthread_cond_timedwait(&ctx.cond, &ctx.mtx, &ts) == ETIMEDOUT) {
            struct timespec now;
            clock_gettime(CLOCK_MONOTONIC, &now);
            if (now.tv_sec >= deadline.tv_sec) timed_out = 1;
        }
    }
    pthread_mutex_unlock(&ctx.mtx);

    /* disconnect first so the network thread can exit cleanly, then join it */
    mosquitto_disconnect(mq);
    mosquitto_loop_stop(mq, true);  /* force stop — don't wait for blocked TLS socket */
    mosquitto_destroy(mq);
    mosquitto_lib_cleanup();

    pthread_mutex_destroy(&ctx.mtx);
    pthread_cond_destroy(&ctx.cond);

    if (timed_out || !ctx.done) {
        LOG_E("等待 auth_grant 超时 (%ds)", timeout_sec);
        return -1;
    }
    if (ctx.connect_rc != 0) {
        return -1;
    }

    /* Copy results back — only if auth_grant carried new credentials.
     * Pre-burned devices receive an empty-payload auth_grant meaning
     * "your existing credentials remain valid"; do not overwrite them. */
    if (device_id_out && ctx.device_id[0])
        str_copy(device_id_out, id_size, ctx.device_id);
    if (device_key_out && ctx.device_key[0])
        str_copy(device_key_out, key_size, ctx.device_key);
    return 0;
}

int connect_temp_mqtt(const char *host, int port,
                      const char *temp_client_id, const char *temp_token,
                      int timeout_sec, int use_tls,
                      char *device_id_out, size_t id_size,
                      char *device_key_out, size_t key_size) {
    return connect_temp_mqtt_with_identity(host, port, temp_client_id, temp_token,
        timeout_sec, use_tls, device_id_out, id_size, device_key_out, key_size,
        "device_creds.json");
}

/* =========================================================================
 *  Permanent MQTT (long-lived connection)
 * ========================================================================= */

typedef struct {
    struct mosquitto   *mq;
    const MqttMsgHandler *handler;
    void                 *ctx;
    volatile sig_atomic_t *stop_flag;
    char                  device_id[64];
} PermMqttCtx;

static void _perm_on_connect(struct mosquitto *mq, void *obj, int rc) {
    PermMqttCtx *ctx = (PermMqttCtx *)obj;
    if (rc == 0) {
        LOG_I("step 2/4  永久 MQTT 连接成功  ClientID=sn_%s",
              ctx->device_id);

        char cmd_topic[128], notify_topic[128];
        snprintf(cmd_topic,    sizeof(cmd_topic),    "device/sn_%s/cmd",    ctx->device_id);
        snprintf(notify_topic, sizeof(notify_topic), "device/sn_%s/notify", ctx->device_id);
        mosquitto_subscribe(mq, NULL, cmd_topic, 1);
        mosquitto_subscribe(mq, NULL, notify_topic, 1);
        if(ctx->handler && ctx->handler->on_room_assignment_changed)ctx->handler->on_room_assignment_changed(ctx->ctx);
        LOG_I("step 3/4  设备已上线，长连接已建立 (Ctrl+C 退出)");
    } else {
        LOG_E("永久 MQTT 连接被拒绝 rc=%d", rc);
        device_recovery_report(DEVICE_RECOVERY_MQTT, rc,
                               "正式 MQTT 连接被拒绝");
        *ctx->stop_flag = 1;
    }
}

static void _perm_on_disconnect(struct mosquitto *mq, void *obj, int rc) {
    PermMqttCtx *ctx = (PermMqttCtx *)obj;
    (void)mq;
    if (*ctx->stop_flag) return;
    if (rc == 0x98 || rc == 0x99 || rc == 152 || rc == 153) {
        LOG_W("Token 已过期 (rc=%#x)，请重新获取 mqtt_token 并重连", rc);
        device_recovery_report(DEVICE_RECOVERY_MQTT, rc,
                               "MQTT Token 已过期");
    } else if (rc != 0) {
        LOG_W("MQTT 断开 rc=%d，自动重连中...", rc);
        device_recovery_report(DEVICE_RECOVERY_MQTT, rc,
                               "MQTT 非主动断开");
    }
}

static void _perm_on_message(struct mosquitto *mq, void *obj,
                             const struct mosquitto_message *msg) {
    PermMqttCtx *ctx = (PermMqttCtx *)obj;
    const char *raw = (const char *)msg->payload;
    /* Auto-ACK for /cmd topics */
    if (strstr(msg->topic, "/cmd")) {
        char ack_topic[128];
        snprintf(ack_topic, sizeof(ack_topic), "device/sn_%s/ack", ctx->device_id);
        const char *ack = "{\"ack\":true}";
        mosquitto_publish(mq, NULL, ack_topic, (int)strlen(ack), ack, 1, 0);
        LOG_D("MQTT sent ACK [%s]", ack_topic);
    }

    cJSON *root = cJSON_ParseWithLength(raw, (size_t)msg->payloadlen);
    if (!root) {
        LOG_E("MQTT JSON parse failed [%s], body omitted (%d bytes)",
              msg->topic, msg->payloadlen);
        return;
    }

    cJSON *type    = cJSON_GetObjectItem(root, "type");
    cJSON *channel = cJSON_GetObjectItem(root, "channel");
    cJSON *payload = cJSON_GetObjectItem(root, "payload");

    const char *t = type    && cJSON_IsString(type)    ? type->valuestring    : "";
    const char *ch = channel && cJSON_IsString(channel) ? channel->valuestring : "";
    LOG_D("MQTT message [%s] type=%s channel=%s bytes=%d",
          msg->topic, t, ch, msg->payloadlen);

    if (strcmp(t,"room_assignment_changed")==0 || strcmp(t,"room_closed")==0) {
        if(ctx->handler && ctx->handler->on_room_assignment_changed)ctx->handler->on_room_assignment_changed(ctx->ctx);
    } else if (strcmp(t, "unbind") == 0) {
        LOG_W("收到解绑通知，断开连接（凭证已保留）...");
        *ctx->stop_flag = 1;
    } else if (strcmp(t, "call_incoming") == 0 && strcmp(ch, "wx") == 0) {
        if (ctx->handler && ctx->handler->on_call_incoming)
            ctx->handler->on_call_incoming(ctx->ctx, payload);
    } else if (strcmp(t, "callers_update") == 0 && strcmp(ch, "wx") == 0) {
        if (ctx->handler && ctx->handler->on_callers_update)
            ctx->handler->on_callers_update(ctx->ctx);
    } else if (strcmp(t, "call_cancel") == 0 && strcmp(ch, "wx") == 0) {
        if (ctx->handler && ctx->handler->on_call_cancel)
            ctx->handler->on_call_cancel(ctx->ctx, payload);
    }

    /* channel=device (device-to-device P2P call) */
    if (strcmp(ch, "device") == 0) {
        if (strcmp(t, "call_incoming") == 0) {
            if (ctx->handler && ctx->handler->on_device_call_incoming)
                ctx->handler->on_device_call_incoming(ctx->ctx, payload);
        } else if (strcmp(t, "room_cancel") == 0) {
            if (ctx->handler && ctx->handler->on_device_room_cancel)
                ctx->handler->on_device_room_cancel(ctx->ctx, payload);
        } else if (strcmp(t, "call_reject") == 0) {
            if (ctx->handler && ctx->handler->on_device_call_reject)
                ctx->handler->on_device_call_reject(ctx->ctx, payload);
        } else if (strcmp(t, "callers_update") == 0) {
            if (ctx->handler && ctx->handler->on_device_callers_update_ex)
                ctx->handler->on_device_callers_update_ex(ctx->ctx, payload);
            else if (ctx->handler && ctx->handler->on_device_callers_update)
                ctx->handler->on_device_callers_update(ctx->ctx);
        } else if (strcmp(t, "callee_answered") == 0) {
            if (ctx->handler && ctx->handler->on_device_callee_answered)
                ctx->handler->on_device_callee_answered(ctx->ctx, payload);
        }
    }

    cJSON_Delete(root);
}

/** Heartbeat thread: publish every 30 seconds. */
static void *_heartbeat_thread(void *arg) {
    PermMqttCtx *ctx = (PermMqttCtx *)arg;
    int seq = 0;
    int ticks = 0;  /* count 1s ticks, publish every 30 */

    while (!*ctx->stop_flag) {
        sleep_ms(1000);
        if (*ctx->stop_flag) break;
        if (++ticks < 30) continue;
        ticks = 0;

        seq++;
        char hb_topic[128];
        snprintf(hb_topic, sizeof(hb_topic), "device/sn_%s/up", ctx->device_id);

        char payload[128];
        snprintf(payload, sizeof(payload),
                 "{\"type\":\"heartbeat\",\"seq\":%d,\"ts\":%ld}", seq, (long)time(NULL));

        mosquitto_publish(ctx->mq, NULL, hb_topic, (int)strlen(payload), payload, 0, 0);
        LOG_D("heartbeat seq=%d -> %s", seq, hb_topic);
    }
    return NULL;
}

void mqtt_reconnect_policy(unsigned int entropy,
                           unsigned int *base_seconds, unsigned int *max_seconds) {
    *base_seconds = 1 + entropy % 4;
    *max_seconds = 60 + (entropy / 4) % 61;
}

int connect_mqtt_blocking(const char *host, int port,
                          const char *device_id, const char *mqtt_token,
                          const MqttMsgHandler *handler, void *ctx_ptr,
                          volatile sig_atomic_t *stop_flag, int use_tls) {
    char client_id[128];
    snprintf(client_id, sizeof(client_id), "sn_%s", device_id);

    PermMqttCtx ctx_obj;
    memset(&ctx_obj, 0, sizeof(ctx_obj));
    ctx_obj.handler   = handler;
    ctx_obj.ctx       = ctx_ptr;
    ctx_obj.stop_flag = stop_flag;
    STR_COPY(ctx_obj.device_id, device_id);

    mosquitto_lib_init();

    struct mosquitto *mq = mosquitto_new(client_id, true, &ctx_obj);
    if (!mq) {
        LOG_E("mosquitto_new 失败");
        mosquitto_lib_cleanup();
        return -1;
    }

    mosquitto_int_option(mq, MOSQ_OPT_PROTOCOL_VERSION, MQTT_PROTOCOL_V311);
    mosquitto_username_pw_set(mq, device_id, mqtt_token);
    if (_configure_mqtt_tls(mq, use_tls) != 0) {
        mosquitto_destroy(mq);
        mosquitto_lib_cleanup();
        return -1;
    }

    unsigned char seed[2] = {0, 0};
    if (device_security_random_bytes(seed, sizeof(seed)) != 0)
        LOG_W("随机数不可用，使用固定重连间隔");
    unsigned int reconnect_base = 0, reconnect_max = 0;
    mqtt_reconnect_policy((unsigned int)seed[0] << 8 | seed[1],
                          &reconnect_base, &reconnect_max);
    /* libmosquitto grows the delay quadratically from base up to max. */
    mosquitto_reconnect_delay_set(mq, reconnect_base, reconnect_max, true);

    mosquitto_connect_callback_set(mq, _perm_on_connect);
    mosquitto_disconnect_callback_set(mq, _perm_on_disconnect);
    mosquitto_message_callback_set(mq, _perm_on_message);

    LOG_D("MQTT connect params: ClientID=%s Username=%s TLS=%d", client_id, device_id, use_tls);

    int rc = mosquitto_connect(mq, host, port, 60);
    if (rc != MOSQ_ERR_SUCCESS) {
        LOG_E("mosquitto_connect 失败: %s", mosquitto_strerror(rc));
        device_recovery_report(DEVICE_RECOVERY_MQTT, rc,
                               "正式 MQTT 初始连接失败");
        mosquitto_destroy(mq);
        mosquitto_lib_cleanup();
        return -1;
    }

    ctx_obj.mq = mq;
    rc = mosquitto_loop_start(mq);
    if (rc != MOSQ_ERR_SUCCESS) {
        LOG_E("mosquitto_loop_start 失败: %s", mosquitto_strerror(rc));
        mosquitto_destroy(mq);
        mosquitto_lib_cleanup();
        return -1;
    }

    /* Start heartbeat thread — joined before cleanup so it never outlives ctx_obj/mq */
    pthread_t hb_tid;
    if (pthread_create(&hb_tid, NULL, _heartbeat_thread, &ctx_obj) != 0) {
        LOG_E("无法创建 MQTT 心跳线程");
        mosquitto_loop_stop(mq, true);
        mosquitto_destroy(mq);
        mosquitto_lib_cleanup();
        return -1;
    }

    /* Block until stop */
    while (!*stop_flag)
        sleep_ms(500);

    pthread_join(hb_tid, NULL);  /* wait for heartbeat to exit before destroying mq */
    mosquitto_loop_stop(mq, true);  /* force stop — don't wait for blocked TLS socket */
    mosquitto_disconnect(mq);
    mosquitto_destroy(mq);
    mosquitto_lib_cleanup();

    LOG_I("MQTT 已断开");
    return 0;
}


/* Parse an optional boolean profile value; empty returns 0. */
static int presentation_bool(const char *name, const char *value, int *out) {
    if (!value || value[0] == '\0') return 0;
    if (strcmp(value, "1") == 0 || strcasecmp(value, "true") == 0 ||
        strcasecmp(value, "yes") == 0 || strcasecmp(value, "on") == 0) {
        *out = 1;
        return 1;
    }
    if (strcmp(value, "0") == 0 || strcasecmp(value, "false") == 0 ||
        strcasecmp(value, "no") == 0 || strcasecmp(value, "off") == 0) {
        *out = 0;
        return 1;
    }
    LOG_W("%s 必须是 true/false，已忽略", name);
    return 0;
}

/* Whether an aspect ratio uses the width:height (1-9999) form. */
static int aspect_wh_valid(const char *s) {
    if (!s) return 0;
    const char *colon = strchr(s, ':');
    if (!colon || colon == s || colon[1] == '\0' || strchr(colon + 1, ':'))
        return 0;
    size_t width_len = (size_t)(colon - s);
    size_t height_len = strlen(colon + 1);
    if (width_len > 4 || height_len > 4 || s[0] == '0' || colon[1] == '0')
        return 0;
    for (const char *p = s; p < colon; ++p)
        if (*p < '0' || *p > '9') return 0;
    for (const char *p = colon + 1; *p; ++p)
        if (*p < '0' || *p > '9') return 0;
    return 1;
}

/* 按 STREAM_* 环境变量生成实时查看画布呈现字段；片段以逗号开头，
 * 供 stream 场景 JSON 直接拼接，未设置任何字段时为空串。 */
static int stream_presentation_json(char *out, size_t capacity,
                                    const StreamPresentation *presentation) {
    if (!out || capacity == 0) return -1;
    out[0] = '\0';
    size_t pos = 0;
    if (!presentation) return 0;
    const char *aspect = presentation->aspect_ratio;
    if (aspect && aspect[0] != '\0') {
        char *end = NULL;
        double parsed = strtod(aspect, &end);
        if (end != aspect && *end == '\0' && isfinite(parsed) && parsed > 0) {
            pos += (size_t)snprintf(out + pos, capacity - pos,
                                    ",\"aspect_ratio\":%.10g", parsed);
        } else if (aspect_wh_valid(aspect)) {
            pos += (size_t)snprintf(out + pos, capacity - pos,
                                    ",\"aspect_ratio\":\"%s\"", aspect);
        } else {
            LOG_W("STREAM_ASPECT_RATIO 仅支持正数或 宽:高，已忽略");
        }
    }
    const char *object_fit = presentation->object_fit;
    if (object_fit && object_fit[0] != '\0') {
        if (strcmp(object_fit, "fill") == 0 || strcmp(object_fit, "contain") == 0 ||
            strcmp(object_fit, "cover") == 0) {
            pos += (size_t)snprintf(out + pos, capacity - pos,
                                    ",\"object_fit\":\"%s\"", object_fit);
        } else {
            LOG_W("STREAM_OBJECT_FIT 仅支持 fill/contain/cover，已忽略");
        }
    }
    const char *rotation_env = presentation->camera_rotation;
    if (rotation_env && rotation_env[0] != '\0') {
        char *end = NULL;
        long parsed = strtol(rotation_env, &end, 10);
        if (end != rotation_env && *end == '\0' &&
            (parsed == 0 || parsed == 90 || parsed == 180 || parsed == 270)) {
            pos += (size_t)snprintf(out + pos, capacity - pos,
                                    ",\"camera_rotation\":%ld", parsed);
        } else {
            LOG_W("STREAM_CAMERA_ROTATION 仅支持 0/90/180/270，已忽略");
        }
    }
    int mirror = 0;
    if (presentation_bool("STREAM_HOR_MIRROR", presentation->hor_mirror, &mirror))
        pos += (size_t)snprintf(out + pos, capacity - pos,
                                ",\"hor_mirror\":%s", mirror ? "true" : "false");
    if (presentation_bool("STREAM_VERT_MIRROR", presentation->vert_mirror, &mirror))
        pos += (size_t)snprintf(out + pos, capacity - pos,
                                ",\"vert_mirror\":%s", mirror ? "true" : "false");
    if (pos >= capacity) { out[0] = '\0'; return -1; }
    return 0;
}

int device_media_profile_json(char *out, size_t capacity,
                              const char *up_audio, const char *down_audio,
                              const char *up_video, const char *down_video,
                              int has_video, const char *voip_profile,
                              const StreamPresentation *presentation) {
    const AudioFormat *up = audio_format_find(up_audio);
    const AudioFormat *down = audio_format_find(down_audio);
    const VideoFormat *up_v = video_format_find(up_video);
    const VideoFormat *down_v = video_format_find(down_video);
    if (!out || capacity == 0 || !up || !down ||
        (has_video && (!up_v || !down_v)) || !voip_profile) return -1;
    /* STREAM_* 画布呈现字段（可选）；片段以逗号开头，未设置时为空串。 */
    char stream_pres[256];
    if (stream_presentation_json(stream_pres, sizeof(stream_pres), presentation) != 0) return -1;
    /* Only constant codec names from the format registry enter the JSON. */
    int n = snprintf(out, capacity,
        "{\"hardware\":{\"chip_model\":\"%s\",\"board_model\":\"%s\"},"
        "\"firmware_version\":\"%s\",\"profiles\":{"
        "\"stream\":{\"up_audio_streamid\":%d,\"up_video_streamid\":%d,"
        "\"down_audio_streamid\":14,\"down_video_streamid\":15,\"up_audio_mt\":[\"%s\"],\"up_video_mt\":%s%s%s,"
        "\"down_audio_mt\":[\"alaw\"],\"down_video_mt\":[],"
        "\"audio_rate\":%d,\"audio_channels\":1%s},"
        "\"call\":{\"up_audio_mt\":[\"%s\"],\"up_video_mt\":%s%s%s,"
        "\"down_audio_mt\":[\"%s\"],\"down_video_mt\":%s%s%s,"
        "\"audio_rate\":%d,\"audio_channels\":1,\"no_video\":%s},"
        "\"voip\":%s}}",
        DEVICE_SIM_CHIP_MODEL, DEVICE_SIM_BOARD_MODEL, DEVICE_SIM_FIRMWARE_VERSION,
        STREAM_ID_AUDIO, STREAM_ID_VIDEO,
        up->codec, has_video ? "[\"" : "[", has_video ? up_v->codec : "", has_video ? "\"]" : "]",
        up->sample_rate, stream_pres,
        up->codec, has_video ? "[\"" : "[", has_video ? up_v->codec : "", has_video ? "\"]" : "]",
        down->codec, has_video ? "[\"" : "[", has_video ? down_v->codec : "", has_video ? "\"]" : "]",
        down->sample_rate, has_video ? "false" : "true", voip_profile);
    if (n < 0 || (size_t)n >= capacity) { out[0] = '\0'; return -1; }
    return 0;
}

int report_device_media(const char *server, const char *mqtt_token,
                         const char *json) {
    if (!server || !mqtt_token || !json) return -1;
    char url[512], auth[1024], buffer[4096];
    int n = snprintf(url, sizeof(url), "%s/v1/device/profile", server);
    if (n < 0 || (size_t)n >= sizeof(url)) return -1;
    n = snprintf(auth, sizeof(auth), "Authorization: Bearer %s", mqtt_token);
    if (n < 0 || (size_t)n >= sizeof(auth)) return -1;
    const char *headers[] = {auth};
    for (int attempt = 0; attempt < 3 && !g_stop; attempt++) {
        StrBuf body;
        sb_init(&body, buffer, sizeof(buffer));
        long status = 0;
        int rc = http_post(url, json, headers, 1, &body, &status);
        int code = rc == 0 ? json_code(body.buf) : -1;
        if (rc == 0 && status == 200 && code == 200) {
            LOG_I("设备媒体能力上报成功");
            return 0;
        }
        LOG_W("媒体能力上报未完成 (HTTP %ld code=%d)", status, code);
        if (rc == 0 && status < 500 && status != 429) break;
        if (attempt < 2) {
            for (int i = 0; i < (1 << attempt) * 10 && !g_stop; i++)
                device_platform_sleep_ms(100);
        }
    }
    return -1;
}
