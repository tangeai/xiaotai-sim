#include "xiaotai_scene2d.h"
#include "xiaotai_script_host.h"

#include <stdlib.h>
#include <string.h>
#include <time.h>

#ifdef _WIN32
#include <windows.h>
#define EXPORT __declspec(dllexport)
#else
#define EXPORT __attribute__((visibility("default")))
#endif

/* The desktop ABI belongs to the simulator. The firmware structs stay in C. */
enum {
    DESKTOP_ABI_VERSION = 3,
    DESKTOP_CONTACTS_MAX = 8,
    DESKTOP_CONTACT_NAME_MAX = 32,
};

typedef struct {
    int32_t ms, x, y, gesture;
    int32_t pointer, key, lifecycle;
    int32_t generation, guest, remote, has_remote, can_send;
    int32_t phase, invite, session, mic, authorized;
    int32_t intent, consent, receipt, receipt_status;
    int32_t capabilities, layout_epoch, rotation;
    int32_t platform_event, event_value;
    int32_t ai_state, local_audio, peer_audio;
    int32_t scene_seed, standard_call_role;
    int32_t contacts_count;
    char contacts[DESKTOP_CONTACTS_MAX][DESKTOP_CONTACT_NAME_MAX];
} desktop_input_t;

typedef struct {
    int32_t x, y, width, height, rgb, rounded;
} desktop_rect_t;

typedef struct {
    int32_t x, y, rgb;
    char value[33];
} desktop_text_t;

typedef struct {
    int32_t saved[4], send, message;
    int32_t request_action, request_handle, request_ticket;
    int32_t recomputable_save;
    int32_t rect_count, text_count;
    desktop_rect_t rects[64];
    desktop_text_t texts[8];
} desktop_frame_t;

_Static_assert(LUA_APP_SAVE_WORDS == 4 && LUA_APP_SHAPES <= 64, "desktop frame capacity");
_Static_assert(sizeof(((lua_app_frame_t *)0)->texts) / sizeof(((lua_app_frame_t *)0)->texts[0]) <= 8,
               "desktop text capacity");

typedef struct {
    lua_app_t app;
    lua_app_t render;
    lua_app_checkpoint_t checkpoint;
    script_host_pointer_t pointer;
    bool started;
    bool has_scene2d;
    uint8_t *pack_bytes;
    scene2d_pack_t pack;
    scene2d_fb_t fb;
    uint16_t *fb_pixels;
    uint16_t *fb_bg_cache;
} desktop_app_t;

static uint64_t monotonic_us(void *context)
{
    (void) context;
#ifdef _WIN32
    LARGE_INTEGER counter, frequency;
    QueryPerformanceCounter(&counter);
    QueryPerformanceFrequency(&frequency);
    return (counter.QuadPart / frequency.QuadPart) * UINT64_C(1000000) +
           (counter.QuadPart % frequency.QuadPart) * UINT64_C(1000000) / frequency.QuadPart;
#else
    struct timespec now;
    clock_gettime(CLOCK_MONOTONIC, &now);
    return (uint64_t)now.tv_sec * UINT64_C(1000000) + now.tv_nsec / 1000;
#endif
}

static bool parse_app(lua_app_package_t *package, const uint8_t *data, size_t size, bool source)
{
    if (!source)
        return script_host_parse(package, data, size) || lua_app_package(package, data, size);
    if (!size || size > LUA_APP_SOURCE_MAX || memchr(data, 0, size)) return false;
    *package = (lua_app_package_t){.source = (const char *)data, .length = size,
                                  .rtc = true,
                                  .permissions = SCRIPT_HOST_PERMISSION_MASK};
    return true;
}

EXPORT int desktop_abi_version(void)
{
    return DESKTOP_ABI_VERSION;
}

EXPORT desktop_app_t *desktop_open(const uint8_t *data, size_t size, bool source,
                                     const uint8_t *render, size_t render_size, bool render_source,
                                     char app_id[6], int *result)
{
    lua_app_package_t package, render_package;
    *result = LUA_APP_INVALID;
    if (!parse_app(&package, data, size, source) ||
        (render && !parse_app(&render_package, render, render_size, render_source)))
        return NULL;

    desktop_app_t *desktop = calloc(1, sizeof(*desktop));
    if (!desktop) {
        *result = LUA_APP_MEMORY;
        return NULL;
    }
    script_load_stats_t load = {.checkpoint_role = render ? LUA_APP_CHECKPOINT_BUSINESS :
                                                            LUA_APP_CHECKPOINT_LEGACY};
    *result = lua_app_open_measured(&desktop->app, &package, monotonic_us, NULL, &load);
    if (*result == LUA_APP_OK && render) {
        load = (script_load_stats_t){.checkpoint_role = LUA_APP_CHECKPOINT_RENDER};
        *result = lua_app_open_measured(&desktop->render, &render_package, monotonic_us, NULL, &load);
        desktop->checkpoint.version = LUA_APP_CHECKPOINT_VERSION;
    }
    if (*result != LUA_APP_OK) {
        lua_app_close(&desktop->app);
        free(desktop);
        return NULL;
    }
    memcpy(app_id, package.id, sizeof(package.id));
    return desktop;
}

EXPORT desktop_app_t *desktop_open_scene2d(const uint8_t *data, size_t size, bool source,
                                             const uint8_t *spk1, size_t spk1_size,
                                             uint32_t scene_seed, char app_id[6], int *result)
{
    lua_app_package_t package;
    *result = LUA_APP_INVALID;
    if (!spk1 || !spk1_size || !parse_app(&package, data, size, source))
        return NULL;

    desktop_app_t *desktop = calloc(1, sizeof(*desktop));
    if (!desktop) {
        *result = LUA_APP_MEMORY;
        return NULL;
    }
    desktop->pack_bytes = malloc(spk1_size);
    desktop->fb_pixels = calloc((size_t)LUA_APP_WIDTH * LUA_APP_HEIGHT, sizeof(uint16_t));
    desktop->fb_bg_cache = calloc((size_t)LUA_APP_WIDTH * LUA_APP_HEIGHT, sizeof(uint16_t));
    if (!desktop->pack_bytes || !desktop->fb_pixels || !desktop->fb_bg_cache) {
        free(desktop->pack_bytes);
        free(desktop->fb_pixels);
        free(desktop->fb_bg_cache);
        free(desktop);
        *result = LUA_APP_MEMORY;
        return NULL;
    }
    memcpy(desktop->pack_bytes, spk1, spk1_size);
    if (!scene2d_pack_load(&desktop->pack, desktop->pack_bytes, spk1_size, false)) {
        free(desktop->pack_bytes);
        free(desktop->fb_pixels);
        free(desktop->fb_bg_cache);
        free(desktop);
        return NULL;
    }
    scene2d_pack_set_seed(&desktop->pack, scene_seed);
    scene2d_fb_init(&desktop->fb, desktop->fb_pixels, desktop->fb_bg_cache,
                    LUA_APP_WIDTH, LUA_APP_HEIGHT, false);

    script_load_stats_t load = {.checkpoint_role = LUA_APP_CHECKPOINT_BUSINESS};
    *result = lua_app_open_measured(&desktop->app, &package, monotonic_us, NULL, &load);
    if (*result != LUA_APP_OK) {
        lua_app_close(&desktop->app);
        free(desktop->pack_bytes);
        free(desktop->fb_pixels);
        free(desktop->fb_bg_cache);
        free(desktop);
        return NULL;
    }
    desktop->checkpoint.version = LUA_APP_CHECKPOINT_VERSION;
    desktop->has_scene2d = true;
    memcpy(app_id, package.id, sizeof(package.id));
    return desktop;
}

EXPORT void desktop_close(desktop_app_t *desktop)
{
    if (!desktop) return;
    lua_app_close(&desktop->render);
    lua_app_close(&desktop->app);
    free(desktop->pack_bytes);
    free(desktop->fb_pixels);
    free(desktop->fb_bg_cache);
    free(desktop);
}

EXPORT const char *desktop_error(int result)
{
    return lua_app_result_name(result);
}

static int step_common(desktop_app_t *desktop, const desktop_input_t *input,
                       const int32_t saved[4], desktop_frame_t *output,
                       uint16_t *rgb565_out)
{
    if (!desktop || !input || !saved || !output) return LUA_APP_INVALID;

    bool online = input->generation != 0;
    bool authorized = input->authorized != 0;
    unsigned phase = input->phase >= 0 ? (unsigned)input->phase : 0U;
    bool input_enabled = !authorized || phase == 0U || phase == 4U;
    bool in_canvas = input->x >= 0 && input->x < LUA_APP_WIDTH &&
                     input->y >= 0 && input->y < LUA_APP_HEIGHT;
    unsigned pointer_id = input->pointer > 0 ? (unsigned)input->pointer : 1U;
    unsigned gesture = input->gesture >= 0 ? (unsigned)input->gesture : 0U;
    bool tap = gesture != 0U &&
               script_host_pointer(&desktop->pointer, gesture, pointer_id,
                                   input->x, input->y, in_canvas ? 1U : 0U) != 0U;
    if (!input_enabled) tap = false;

    unsigned lifecycle;
    if (input->lifecycle == SCRIPT_PAUSE || input->lifecycle == SCRIPT_EXIT) {
        lifecycle = (unsigned)input->lifecycle;
    } else {
        lifecycle = desktop->started ? SCRIPT_RESUME : SCRIPT_START;
    }

    char names[DESKTOP_CONTACTS_MAX][DESKTOP_CONTACT_NAME_MAX];
    unsigned contacts_count = 0U;
    if (input->contacts_count > 0) {
        contacts_count = (unsigned)input->contacts_count;
        if (contacts_count > DESKTOP_CONTACTS_MAX) contacts_count = DESKTOP_CONTACTS_MAX;
        for (unsigned i = 0; i < contacts_count; ++i) {
            memcpy(names[i], input->contacts[i], DESKTOP_CONTACT_NAME_MAX - 1);
            names[i][DESKTOP_CONTACT_NAME_MAX - 1] = '\0';
        }
    }

    unsigned capabilities = input->capabilities > 0
        ? (unsigned)input->capabilities
        : (SCRIPT_HOST_RTC | SCRIPT_HOST_EVENTS);
    unsigned layout_epoch = input->layout_epoch > 0 ? (unsigned)input->layout_epoch : 1U;
    bool has_remote = online && (input->has_remote >= 0 ? input->has_remote != 0 : input->remote != -1);

    lua_app_input_t snapshot = {
        .ms = input->ms,
        .x = tap ? input->x : -1,
        .y = tap ? input->y : -1,
        .remote = input->remote,
        .generation = (uint32_t)input->generation,
        .online = online,
        .has_remote = has_remote,
        .guest = online && input->guest != 0,
        .can_send = online && input->can_send != 0,
        .mic = input->mic != 0,
        .authorized = authorized,
        .phase = phase,
        .invite = input->invite > 0 ? (uint32_t)input->invite : 0U,
        .session = input->session > 0 ? (uint32_t)input->session : 0U,
        .consent = input->consent > 0 ? (uint32_t)input->consent : 0U,
        .receipt = input->receipt > 0 ? (uint32_t)input->receipt : 0U,
        .intent = (input->intent >= LUA_APP_NO_ACTION && input->intent <= LUA_APP_AI_STOP)
            ? (lua_app_action_t)input->intent : LUA_APP_NO_ACTION,
        .receipt_status = input->receipt_status,
        .contacts = contacts_count,
        .names = contacts_count ? (const char (*)[32])names : NULL,
        .capabilities = capabilities,
        .width = LUA_APP_WIDTH,
        .height = LUA_APP_HEIGHT,
        .physical_width = LUA_APP_WIDTH,
        .physical_height = LUA_APP_HEIGHT,
        .rotation = input->rotation > 0 ? (unsigned)input->rotation : 0U,
        .layout_epoch = layout_epoch,
        .gesture = gesture,
        .pointer = gesture ? pointer_id : 0U,
        .key = input->key > 0 ? (unsigned)input->key : 0U,
        .lifecycle = lifecycle,
        .pointer_x = input->x,
        .pointer_y = input->y,
        .event_value = input->event_value,
        .platform_event = input->platform_event > 0 ? (unsigned)input->platform_event : 0U,
        .ai_state = input->ai_state > 0 ? (unsigned)input->ai_state : 0U,
        .local_audio = input->local_audio > 0 ? (unsigned)input->local_audio : 0U,
        .peer_audio = input->peer_audio > 0 ? (unsigned)input->peer_audio : 0U,
        .scene_seed = (uint32_t)input->scene_seed,
        .standard_call_role = input->standard_call_role > 0 ? (unsigned)input->standard_call_role : 0U,
    };

    lua_app_frame_t frame, rendered;
    const lua_app_frame_t *display = &frame;
    lua_app_result_t result;
    if (desktop->has_scene2d) {
        lua_app_checkpoint_t proposal;
        script_load_stats_t budget = {0};
        result = lua_app_checkpoint_step_measured(&desktop->app, &snapshot, saved,
                 &desktop->checkpoint, &proposal, &frame, &budget);
        if (result != LUA_APP_OK) return result;
        if (lifecycle != SCRIPT_PAUSE && lifecycle != SCRIPT_EXIT) {
            desktop->checkpoint = proposal;
            lua_app_checkpoint_t present = desktop->checkpoint;
            present.words[59] = (phase == 4U && snapshot.mic) ? (int32_t)snapshot.local_audio : 0;
            present.words[60] = (phase == 4U) ? (int32_t)snapshot.peer_audio : 0;
            scene2d_fb_render_pack_full(&desktop->fb, &desktop->pack, &present, (uint32_t)input->ms);
            if (rgb565_out) {
                memcpy(rgb565_out, desktop->fb_pixels,
                       (size_t)LUA_APP_WIDTH * LUA_APP_HEIGHT * sizeof(uint16_t));
            }
        }
    } else if (desktop->checkpoint.version) {
        lua_app_checkpoint_t proposal;
        script_load_stats_t budget = {0};
        result = lua_app_checkpoint_step_measured(&desktop->app, &snapshot, saved,
                 &desktop->checkpoint, &proposal, &frame, &budget);
        if (result != LUA_APP_OK) return result;
        budget = (script_load_stats_t){0};
        result = lua_app_checkpoint_step_measured(&desktop->render, &snapshot, frame.state,
                 &proposal, NULL, &rendered, &budget);
        if (result == LUA_APP_OK) desktop->checkpoint = proposal;
        display = &rendered;
    } else {
        result = lua_app_step(&desktop->app, &snapshot, saved, &frame);
    }
    if (result != LUA_APP_OK) return result;

    if (lifecycle == SCRIPT_PAUSE || lifecycle == SCRIPT_EXIT) {
        memcpy(output->saved, saved, sizeof(output->saved));
        output->send = 0;
        output->message = -1;
        output->request_action = 0;
        output->request_handle = 0;
        output->request_ticket = 0;
        output->recomputable_save = 0;
        output->rect_count = 0;
        output->text_count = 0;
        return LUA_APP_OK;
    }

    desktop->started = true;
    memcpy(output->saved, frame.state, sizeof(output->saved));
    output->send = frame.send ? 1 : 0;
    output->message = frame.send ? frame.message : -1;
    output->request_action = (int32_t)frame.request.action;
    output->request_handle = (int32_t)frame.request.handle;
    output->request_ticket = (int32_t)frame.request.ticket;
    output->recomputable_save = (int32_t)frame.recomputable_save;
    if (desktop->has_scene2d) {
        output->rect_count = 0;
        output->text_count = 0;
        return LUA_APP_OK;
    }
    output->rect_count = display->count;
    output->text_count = display->text_count;
    for (unsigned i = 0; i < display->count; ++i) {
        const lua_app_shape_t *r = &display->scene[i];
        output->rects[i] = (desktop_rect_t){r->x, r->y, r->w, r->h, r->color, r->rounded};
    }
    for (unsigned i = 0; i < display->text_count; ++i) {
        output->texts[i] = (desktop_text_t){display->texts[i].x, display->texts[i].y,
                                          display->texts[i].color, {0}};
        memcpy(output->texts[i].value, display->texts[i].text, sizeof(output->texts[i].value));
    }
    return LUA_APP_OK;
}

EXPORT int desktop_step(desktop_app_t *desktop, const desktop_input_t *input,
                        const int32_t saved[4], desktop_frame_t *output)
{
    return step_common(desktop, input, saved, output, NULL);
}

EXPORT int desktop_step_scene2d(desktop_app_t *desktop, const desktop_input_t *input,
                                const int32_t saved[4], desktop_frame_t *output,
                                uint16_t *rgb565_out)
{
    return step_common(desktop, input, saved, output, rgb565_out);
}
