// SPDX-License-Identifier: GPL-3.0-only
// Included by frame_adapter.c. Emulates Meta's scene / spatial-entity extensions (XR_FB_spatial_entity,
// _query, _storage, _container, XR_FB_scene, XR_FB_scene_capture) for mixed-reality apps on runtimes that
// lack them (Steam Frame). Room files use STAGE coordinates; absent/invalid files retain the guardian box.
// Entity spaces are fake handles; every function that consumes a space is intercepted for them.

static float scene_min_size = 1.5f;  // smallest room edge if the guardian is tiny or unavailable
static int emulate_scene;            // app requested the scene extensions and the runtime lacks them
static int scene_app_mesh;           // app enabled XR_META_spatial_entity_mesh: only then is the global mesh an entity
                                     // (an older SDK's scene loader fails on an anchor it can't place)

static const char *const scene_extensions[] = {
    "XR_FB_spatial_entity", "XR_FB_spatial_entity_query", "XR_FB_spatial_entity_storage",
    "XR_FB_spatial_entity_container", "XR_FB_scene", "XR_FB_scene_capture",
    "XR_META_spatial_entity_mesh", "XR_META_spatial_entity_discovery", "XR_META_spatial_entity_persistence",
    "XR_META_boundary_visibility",  // MR games hide the guardian before starting (NOPE asks every frame)
};
#define SCENE_EXTENSION_COUNT (sizeof(scene_extensions) / sizeof(scene_extensions[0]))

static int is_scene_extension(const char *name) {
    for (size_t i = 0; i < SCENE_EXTENSION_COUNT; ++i)
        if (!strcmp(name, scene_extensions[i])) return 1;
    return 0;
}

// ---------------------------------------------------------------- pose math
static XrQuaternionf quat_mul(XrQuaternionf a, XrQuaternionf b) {
    return (XrQuaternionf){a.w * b.x + a.x * b.w + a.y * b.z - a.z * b.y, a.w * b.y - a.x * b.z + a.y * b.w + a.z * b.x,
                           a.w * b.z + a.x * b.y - a.y * b.x + a.z * b.w, a.w * b.w - a.x * b.x - a.y * b.y - a.z * b.z};
}
static XrVector3f quat_rotate(XrQuaternionf q, XrVector3f v) {
    XrQuaternionf p = {v.x, v.y, v.z, 0}, c = {-q.x, -q.y, -q.z, q.w};
    XrQuaternionf r = quat_mul(quat_mul(q, p), c);
    return (XrVector3f){r.x, r.y, r.z};
}
static XrPosef pose_mul(XrPosef a, XrPosef b) {  // a * b: b expressed in a's frame
    XrVector3f t = quat_rotate(a.orientation, b.position);
    return (XrPosef){quat_mul(a.orientation, b.orientation), {a.position.x + t.x, a.position.y + t.y, a.position.z + t.z}};
}
static XrPosef pose_inv(XrPosef a) {
    XrQuaternionf c = {-a.orientation.x, -a.orientation.y, -a.orientation.z, a.orientation.w};
    XrVector3f t = quat_rotate(c, a.position);
    return (XrPosef){c, {-t.x, -t.y, -t.z}};
}

// ---------------------------------------------------------------- entities
enum { ENT_ROOM, ENT_FLOOR, ENT_CEILING, ENT_WALL0, ENT_WALL1, ENT_WALL2, ENT_WALL3, ENT_FIXED_COUNT };
#define MAX_ENTITIES 2048
#define MAX_OUTLINE 1024

typedef struct {
    XrSpace handle;       // fake handle given to the app
    XrUuidEXT uuid;
    XrPosef pose_in_stage;
    char label[256];      // comma-separated Meta semantic labels
    XrRect2Df bounds;     // 2D bounds in the entity's local XY plane
    XrRect3DfFB bounds3;
    XrVector2f *boundary;
    uint32_t boundary_count;
    XrVector3f *vertices;
    uint32_t *indices, vertex_count, index_count;
    int has_bounds, has_bounds3, is_room, is_anchor, is_wall, erased, saved;
} scene_entity;

static pthread_mutex_t scene_lock = PTHREAD_MUTEX_INITIALIZER;
static scene_entity entities[MAX_ENTITIES];
static int entity_count, room_entity_count, wall_count, room_from_file;
static char room_source[32];
static uint64_t room_universe;
static XrSpace scene_stage = XR_NULL_HANDLE;  // real STAGE space used to anchor everything
static XrSession scene_session = XR_NULL_HANDLE;
static uint64_t next_request = 0x5ce0000001ull;

// Fit the tag in uintptr_t as the adapter is also built for AArch32. Session generations prevent stale
// handles from aliasing new room entities when an engine recreates its session in the same process.
#if UINTPTR_MAX > 0xffffffffu
#define FAKE_SPACE_TAG ((uintptr_t)0x5ce0000000000000ull)
#define FAKE_SPACE_MASK ((uintptr_t)0xfff0000000000000ull)
#else
#define FAKE_SPACE_TAG ((uintptr_t)0x5ce00000u)
#define FAKE_SPACE_MASK ((uintptr_t)0xfff00000u)
#endif
static unsigned scene_generation;

static int is_fake_space(XrSpace space) { return ((uintptr_t)space & FAKE_SPACE_MASK) == FAKE_SPACE_TAG; }
static int fake_space_index(XrSpace space) {
    uintptr_t v = (uintptr_t)space;
    if ((v & FAKE_SPACE_MASK) != FAKE_SPACE_TAG || ((v >> 12) & 255) != scene_generation) return -1;
    int i = (int)(v & 4095);
    return i < entity_count && !entities[i].erased ? i : -1;
}
static XrSpace fake_space(int index) { return (XrSpace)(FAKE_SPACE_TAG | ((uintptr_t)scene_generation << 12) | (uintptr_t)index); }

static XrUuidEXT make_uuid(int index) {
    XrUuidEXT u;
    for (int i = 0; i < XR_UUID_SIZE_EXT; ++i) u.data[i] = (uint8_t)(0x5c ^ (i * 37) ^ (index * 101));
    u.data[6] = (uint8_t)((u.data[6] & 0x0f) | 0x40);  // version 4 style
    u.data[15] = (uint8_t)index;
    u.data[14] ^= (uint8_t)((unsigned)index >> 8);
    return u;
}
static int uuid_equal(const XrUuidEXT *a, const XrUuidEXT *b) { return !memcmp(a->data, b->data, XR_UUID_SIZE_EXT); }

static int add_entity(XrPosef pose, const char *label, float w, float h, int is_room, int is_anchor) {
    if (entity_count >= MAX_ENTITIES) return -1;
    int i = entity_count++;
    scene_entity *e = &entities[i];
    memset(e, 0, sizeof(*e));
    e->handle = fake_space(i);
    e->uuid = make_uuid(i);
    e->pose_in_stage = pose;
    if (label) snprintf(e->label, sizeof(e->label), "%s", label);
    e->has_bounds = w > 0 && h > 0;
    e->bounds = (XrRect2Df){{-w / 2, -h / 2}, {w, h}};
    e->is_room = is_room;
    e->is_anchor = is_anchor;
    return i;
}

static void reset_room(void) {
    for (int i = 0; i < entity_count; ++i) {
        free(entities[i].boundary);
        free(entities[i].vertices);
        free(entities[i].indices);
    }
    memset(entities, 0, sizeof(entities));
    entity_count = room_entity_count = wall_count = room_from_file = 0;
    room_universe = 0;
}

#include "scene_room.c"

// Build the room once the session exists: guardian rectangle -> floor/ceiling/walls.
static void build_room(void) {
    if (entity_count) return;
    if (load_room_file()) return;
    float width = 0, depth = 0;
    PFN_xrGetReferenceSpaceBoundsRect bounds_fn =
        (PFN_xrGetReferenceSpaceBoundsRect)lookup(active_instance, "xrGetReferenceSpaceBoundsRect");
    XrExtent2Df bounds = {0, 0};
    if (bounds_fn && scene_session &&
        bounds_fn(scene_session, XR_REFERENCE_SPACE_TYPE_STAGE, &bounds) == XR_SUCCESS) {
        width = bounds.width;
        depth = bounds.height;
    }
    int from_guardian = width > 0 && depth > 0;
    LOG("scene: guardian STAGE bounds %.2f x %.2f m", width, depth);
    if (scene_width > 0) { width = scene_width; from_guardian = 0; }
    if (scene_depth > 0) { depth = scene_depth; from_guardian = 0; }
    if (width < scene_min_size) width = scene_min_size;
    if (depth < scene_min_size) depth = scene_min_size;
    float h = scene_height, s = 0.70710678f;
    LOG("scene: room %.2f x %.2f x %.2f m (%s)", width, depth, h, from_guardian ? "from guardian" : "configured/default size");
    add_entity((XrPosef){{0, 0, 0, 1}, {0, 0, 0}}, NULL, 0, 0, 1, 0);                         // ENT_ROOM
    add_entity((XrPosef){{-s, 0, 0, s}, {0, 0, 0}}, "FLOOR", width, depth, 0, 0);             // +Z (normal) -> +Y
    add_entity((XrPosef){{s, 0, 0, s}, {0, h, 0}}, "CEILING", width, depth, 0, 0);            // +Z -> -Y
    // Walls in loop order around the floor, as Meta's ROOM_LAYOUT lists them (Demeter walks them as an outline).
    add_entity((XrPosef){{0, 0, 0, 1}, {0, h / 2, -depth / 2}}, "WALL_FACE", width, h, 0, 0); // faces +Z
    add_entity((XrPosef){{0, -s, 0, s}, {width / 2, h / 2, 0}}, "WALL_FACE", depth, h, 0, 0); // faces -X
    add_entity((XrPosef){{0, 1, 0, 0}, {0, h / 2, depth / 2}}, "WALL_FACE", width, h, 0, 0);  // faces -Z
    add_entity((XrPosef){{0, s, 0, s}, {-width / 2, h / 2, 0}}, "WALL_FACE", depth, h, 0, 0); // faces +X
    wall_count = 4;
    room_entity_count = entity_count;
    for (int i = ENT_WALL0; i < entity_count; ++i) entities[i].is_wall = 1;
}

// Supported components per entity.
static int entity_components(const scene_entity *e, XrSpaceComponentTypeFB *out) {
    int n = 0;
    out[n++] = XR_SPACE_COMPONENT_TYPE_LOCATABLE_FB;
    out[n++] = XR_SPACE_COMPONENT_TYPE_STORABLE_FB;
    out[n++] = XR_SPACE_COMPONENT_TYPE_SHARABLE_FB;  // Meta's runtime lists it; nothing is shared from here
    if (e->is_room) {
        out[n++] = XR_SPACE_COMPONENT_TYPE_ROOM_LAYOUT_FB;
        out[n++] = XR_SPACE_COMPONENT_TYPE_SPACE_CONTAINER_FB;
    } else if (!e->is_anchor) {
        if (e->has_bounds) {
            out[n++] = XR_SPACE_COMPONENT_TYPE_BOUNDED_2D_FB;
        }
        if (e->has_bounds3) out[n++] = XR_SPACE_COMPONENT_TYPE_BOUNDED_3D_FB;
        if (e->vertex_count) out[n++] = XR_SPACE_COMPONENT_TYPE_TRIANGLE_MESH_META;
        if (e->label[0]) out[n++] = XR_SPACE_COMPONENT_TYPE_SEMANTIC_LABELS_FB;
    }
    return n;
}
static int entity_has_component(const scene_entity *e, XrSpaceComponentTypeFB type) {
    XrSpaceComponentTypeFB list[8];
    int n = entity_components(e, list);
    for (int i = 0; i < n; ++i) if (list[i] == type) return 1;
    return 0;
}

// ---------------------------------------------------------------- queued events
#define MAX_EVENTS 64
static XrEventDataBuffer scene_events[MAX_EVENTS];
static int event_head, event_tail;
static int event_free(void) { return (event_head - event_tail - 1 + MAX_EVENTS) % MAX_EVENTS; }
static void push_event(const void *event, size_t size) {
    if ((event_tail + 1) % MAX_EVENTS == event_head) return;
    memset(&scene_events[event_tail], 0, sizeof(XrEventDataBuffer));
    memcpy(&scene_events[event_tail], event, size);
    event_tail = (event_tail + 1) % MAX_EVENTS;
}
// A real scan takes a while; an answer in the same frame may be missed by a game's prompt logic (Pinball FX asked
// again at once). The completion waits this long in its own slot. Caller of both holds scene_lock.
static int scene_capture_delay_ms = 1500;
static XrEventDataSceneCaptureCompleteFB pending_capture;
static uint64_t pending_capture_at;  // CLOCK_MONOTONIC ns, 0 = none
static uint64_t scene_now_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}
static int scan_waiting;
static uint64_t scan_started_at, scan_poll_at;
static int scan_acked;
static void poll_scan(uint64_t now);
static int pop_event(XrEventDataBuffer *out) {  // caller holds scene_lock
    uint64_t now = scene_now_ns();
    if (scan_waiting) poll_scan(now);
    if (!scan_waiting && pending_capture_at && now >= pending_capture_at) {
        memset(out, 0, sizeof(*out));
        memcpy(out, &pending_capture, sizeof(pending_capture));
        pending_capture_at = 0;
        LOG("scene: capture complete delivered (request %llu)", (unsigned long long)pending_capture.requestId);
        return 1;
    }
    if (event_head == event_tail) return 0;
    memcpy(out, &scene_events[event_head], sizeof(XrEventDataBuffer));
    event_head = (event_head + 1) % MAX_EVENTS;
    return 1;
}

// ---------------------------------------------------------------- locating fake spaces
// Pose of a space in STAGE: fake spaces are stored in stage; real ones are located through the runtime.
static int stage_pose(XrSpace space, XrTime time, XrPosef *pose, XrSpaceLocationFlags *flags) {
    int i = fake_space_index(space);
    if (i >= 0) {
        *pose = entities[i].pose_in_stage;
        *flags = XR_SPACE_LOCATION_ORIENTATION_VALID_BIT | XR_SPACE_LOCATION_POSITION_VALID_BIT |
                 XR_SPACE_LOCATION_ORIENTATION_TRACKED_BIT | XR_SPACE_LOCATION_POSITION_TRACKED_BIT;
        return 1;
    }
    if (is_fake_space(space)) return 0;  // erased or from a prior session: never pass a fake handle to SteamVR
    PFN_xrLocateSpace locate = (PFN_xrLocateSpace)lookup(active_instance, "xrLocateSpace");
    if (!locate || !scene_stage) return 0;
    XrSpaceLocation loc = {XR_TYPE_SPACE_LOCATION, NULL, 0, {{0, 0, 0, 1}, {0, 0, 0}}};
    if (XR_FAILED(locate(space, scene_stage, time, &loc))) return 0;
    *pose = loc.pose;
    *flags = loc.locationFlags;
    return 1;
}
// Locate `space` in `base` when either is fake. Returns 0 if neither is fake (caller forwards).
static int locate_fake(XrSpace space, XrSpace base, XrTime time, XrPosef *pose, XrSpaceLocationFlags *flags) {
    if (!is_fake_space(space) && !is_fake_space(base)) return 0;
    XrPosef s, b;
    XrSpaceLocationFlags fs = 0, fb = 0;
    if (!stage_pose(space, time, &s, &fs) || !stage_pose(base, time, &b, &fb)) {
        *flags = 0;
        *pose = (XrPosef){{0, 0, 0, 1}, {0, 0, 0}};
        return 1;
    }
    *pose = pose_mul(pose_inv(b), s);
    *flags = fs & fb;
    return 1;
}

// ---------------------------------------------------------------- emulated entry points
// Results are snapshotted before their available event is queued, so callers on another thread cannot
// observe a half-stored filter. A bounded request history supports the count/data calls independently.
#define MAX_QUERIES 64
typedef struct {
    XrAsyncRequestIdFB id;
    uint32_t count;
    XrSpaceQueryResultFB *results;
} scene_query;
static scene_query queries[MAX_QUERIES];
static unsigned query_next;
static scene_query *new_query(void) {
    scene_query *q = &queries[query_next % MAX_QUERIES];
    XrSpaceQueryResultFB *results = malloc((size_t)entity_count * sizeof(*results));
    if (!results) return NULL;
    ++query_next;
    free(q->results);
    *q = (scene_query){next_request++, 0, results};
    return q;
}
static scene_query *find_query(XrAsyncRequestIdFB id) {
    for (int i = 0; i < MAX_QUERIES; ++i) if (queries[i].id == id) return &queries[i];
    return NULL;
}
static int uuid_matches(uint32_t n, const XrUuidEXT *uuids, const scene_entity *e) {
    for (uint32_t i = 0; i < n; ++i) if (uuid_equal(&uuids[i], &e->uuid)) return 1;
    return 0;
}
#include "scene_anchors.c"
#include "scene_scan.c"

static int fb_filter_matches(const XrSpaceFilterInfoBaseHeaderFB *f, const scene_entity *e) {
    if (!f) return 1;
    if (f->type == XR_TYPE_SPACE_COMPONENT_FILTER_INFO_FB)
        return entity_has_component(e, ((const XrSpaceComponentFilterInfoFB *)f)->componentType);
    if (f->type == XR_TYPE_SPACE_UUID_FILTER_INFO_FB) {
        const XrSpaceUuidFilterInfoFB *u = (const XrSpaceUuidFilterInfoFB *)f;
        return u->uuids && uuid_matches(u->uuidCount, u->uuids, e);
    }
    return 1;
}
static void log_head_in_room(void);  // scene_meta.c
static XRAPI_ATTR XrResult XRAPI_CALL emu_query_spaces_filtered(XrSession session, const XrSpaceQueryInfoBaseHeaderFB *info,
                                                                XrAsyncRequestIdFB *request) {
    if (!info || !request || info->type != XR_TYPE_SPACE_QUERY_INFO_FB) return XR_ERROR_VALIDATION_FAILURE;
    const XrSpaceQueryInfoFB *info_fb = (const XrSpaceQueryInfoFB *)info;
    pthread_mutex_lock(&scene_lock);
    scene_session = session;
    build_room();
    if (event_free() < 2) { pthread_mutex_unlock(&scene_lock); return XR_ERROR_LIMIT_REACHED; }
    scene_query *q = new_query();
    if (!q) { pthread_mutex_unlock(&scene_lock); return XR_ERROR_OUT_OF_MEMORY; }
    for (int i = 0; i < entity_count && q->count < info_fb->maxResultCount; ++i) {
        scene_entity *e = &entities[i];
        if (!e->erased && fb_filter_matches(info_fb->filter, e))
            q->results[q->count++] = (XrSpaceQueryResultFB){e->handle, e->uuid};
    }
    *request = q->id;
    XrEventDataSpaceQueryResultsAvailableFB avail = {XR_TYPE_EVENT_DATA_SPACE_QUERY_RESULTS_AVAILABLE_FB, NULL, *request};
    XrEventDataSpaceQueryCompleteFB done = {XR_TYPE_EVENT_DATA_SPACE_QUERY_COMPLETE_FB, NULL, *request, XR_SUCCESS};
    push_event(&avail, sizeof(avail)); push_event(&done, sizeof(done));
    LOG("scene: query request=%llu results=%u", (unsigned long long)*request, q->count);
    log_head_in_room();
    pthread_mutex_unlock(&scene_lock);
    return XR_SUCCESS;
}
static XRAPI_ATTR XrResult XRAPI_CALL emu_retrieve_results(XrSession session, XrAsyncRequestIdFB request,
                                                           XrSpaceQueryResultsFB *results) {
    (void)session;
    if (!results) return XR_ERROR_VALIDATION_FAILURE;
    pthread_mutex_lock(&scene_lock);
    scene_query *q = find_query(request);
    XrResult r = XR_SUCCESS;
    if (!q) r = XR_ERROR_VALIDATION_FAILURE;
    else {
        results->resultCountOutput = q->count;
        if (results->resultCapacityInput && results->resultCapacityInput < q->count) r = XR_ERROR_SIZE_INSUFFICIENT;
        else if (results->resultCapacityInput) {
            if (!results->results) r = XR_ERROR_VALIDATION_FAILURE;
            else memcpy(results->results, q->results, q->count * sizeof(*q->results));
        }
    }
    pthread_mutex_unlock(&scene_lock);
    return r;
}

static XRAPI_ATTR XrResult XRAPI_CALL scene_get_uuid(XrSpace space, XrUuidEXT *uuid) {
    int i = fake_space_index(space);
    if (i < 0 || !uuid) return XR_ERROR_HANDLE_INVALID;
    *uuid = entities[i].uuid;
    return XR_SUCCESS;
}

static XRAPI_ATTR XrResult XRAPI_CALL scene_enumerate_components(XrSpace space, uint32_t capacity, uint32_t *count,
                                                               XrSpaceComponentTypeFB *types) {
    int i = fake_space_index(space);
    if (i < 0 || !count) return XR_ERROR_HANDLE_INVALID;
    XrSpaceComponentTypeFB list[8];
    int n = entity_components(&entities[i], list);
    *count = (uint32_t)n;
    if (!capacity) return XR_SUCCESS;
    if (capacity < (uint32_t)n) return XR_ERROR_SIZE_INSUFFICIENT;
    if (!types) return XR_ERROR_VALIDATION_FAILURE;
    for (int k = 0; k < n; ++k) types[k] = list[k];
    return XR_SUCCESS;
}

// Which entity refused which component (the first ones only): an app's scene loader gives up on the whole room over
// one of these, and OVRPlugin's own error line doesn't name the component (Demeter, 2026-10-16).
static void log_refused_component(const char *op, int i, XrSpaceComponentTypeFB type) {
    static int logged;
    if (logged >= 20) return;
    ++logged;
    const scene_entity *e = &entities[i];
    LOG("scene: %s component %d refused on %s (entity %d)", op, (int)type,
        e->is_room ? "room" : e->is_anchor ? "app anchor" : e->label[0] ? e->label : "unlabelled", i);
}

static XRAPI_ATTR XrResult XRAPI_CALL emu_set_component_status(XrSpace space, const XrSpaceComponentStatusSetInfoFB *info,
                                                               XrAsyncRequestIdFB *request) {
    pthread_mutex_lock(&scene_lock);
    int i = fake_space_index(space);
    if (i < 0 || !info || !request) { pthread_mutex_unlock(&scene_lock); return XR_ERROR_HANDLE_INVALID; }
    if (!entity_has_component(&entities[i], info->componentType)) {
        log_refused_component("set", i, info->componentType);
        pthread_mutex_unlock(&scene_lock);
        return XR_ERROR_SPACE_COMPONENT_NOT_SUPPORTED_FB;
    }
    if (!event_free()) { pthread_mutex_unlock(&scene_lock); return XR_ERROR_LIMIT_REACHED; }
    *request = next_request++;
    XrEventDataSpaceSetStatusCompleteFB e = {XR_TYPE_EVENT_DATA_SPACE_SET_STATUS_COMPLETE_FB, NULL, *request, XR_SUCCESS,
                                             space, entities[i].uuid, info->componentType, info->enabled};
    push_event(&e, sizeof(e));
    pthread_mutex_unlock(&scene_lock);
    return XR_SUCCESS;
}

static XRAPI_ATTR XrResult XRAPI_CALL scene_get_component_status(XrSpace space, XrSpaceComponentTypeFB type,
                                                               XrSpaceComponentStatusFB *status) {
    int i = fake_space_index(space);
    if (i < 0 || !status) return XR_ERROR_HANDLE_INVALID;
    if (!entity_has_component(&entities[i], type)) {
        log_refused_component("get", i, type);
        return XR_ERROR_SPACE_COMPONENT_NOT_SUPPORTED_FB;
    }
    status->enabled = XR_TRUE;
    status->changePending = XR_FALSE;
    return XR_SUCCESS;
}

static XRAPI_ATTR XrResult XRAPI_CALL scene_get_container(XrSession session, XrSpace space, XrSpaceContainerFB *container) {
    (void)session;
    int i = fake_space_index(space);
    if (i < 0 || !container) return XR_ERROR_HANDLE_INVALID;
    if (!entities[i].is_room) return XR_ERROR_SPACE_COMPONENT_NOT_ENABLED_FB;
    uint32_t n = room_entity_count - 1;  // everything except the room itself
    container->uuidCountOutput = n;
    if (!container->uuidCapacityInput) return XR_SUCCESS;
    if (container->uuidCapacityInput < n) return XR_ERROR_SIZE_INSUFFICIENT;
    if (!container->uuids) return XR_ERROR_VALIDATION_FAILURE;
    for (uint32_t k = 0; k < n; ++k) container->uuids[k] = entities[ENT_FLOOR + k].uuid;
    return XR_SUCCESS;
}

static XRAPI_ATTR XrResult XRAPI_CALL scene_get_room_layout(XrSession session, XrSpace space, XrRoomLayoutFB *layout) {
    (void)session;
    int i = fake_space_index(space);
    if (i < 0 || !layout) return XR_ERROR_HANDLE_INVALID;
    if (!entities[i].is_room) return XR_ERROR_SPACE_COMPONENT_NOT_ENABLED_FB;
    layout->floorUuid = entities[ENT_FLOOR].uuid;
    layout->ceilingUuid = entities[ENT_CEILING].uuid;
    layout->wallUuidCountOutput = (uint32_t)wall_count;
    if (!layout->wallUuidCapacityInput) return XR_SUCCESS;
    if (layout->wallUuidCapacityInput < (uint32_t)wall_count) return XR_ERROR_SIZE_INSUFFICIENT;
    if (!layout->wallUuids) return XR_ERROR_VALIDATION_FAILURE;
    for (int k = 0; k < wall_count; ++k) layout->wallUuids[k] = entities[ENT_WALL0 + k].uuid;
    return XR_SUCCESS;
}

static XRAPI_ATTR XrResult XRAPI_CALL scene_get_bounding_box_2d(XrSession session, XrSpace space, XrRect2Df *rect) {
    (void)session;
    int i = fake_space_index(space);
    if (i < 0 || !rect) return XR_ERROR_HANDLE_INVALID;
    if (!entities[i].has_bounds) return XR_ERROR_SPACE_COMPONENT_NOT_ENABLED_FB;
    *rect = entities[i].bounds;
    return XR_SUCCESS;
}

static XRAPI_ATTR XrResult XRAPI_CALL scene_get_bounding_box_3d(XrSession session, XrSpace space, XrRect3DfFB *box) {
    (void)session;
    int i = fake_space_index(space);
    if (i < 0 || !box) return XR_ERROR_HANDLE_INVALID;
    if (!entities[i].has_bounds3) return XR_ERROR_SPACE_COMPONENT_NOT_ENABLED_FB;
    *box = entities[i].bounds3;
    return XR_SUCCESS;
}

static XRAPI_ATTR XrResult XRAPI_CALL scene_get_boundary_2d(XrSession session, XrSpace space, XrBoundary2DFB *boundary) {
    (void)session;
    int i = fake_space_index(space);
    if (i < 0 || !boundary) return XR_ERROR_HANDLE_INVALID;
    if (!entities[i].has_bounds) return XR_ERROR_SPACE_COMPONENT_NOT_ENABLED_FB;
    uint32_t n = entities[i].boundary_count ? entities[i].boundary_count : 4;
    boundary->vertexCountOutput = n;
    if (!boundary->vertexCapacityInput) return XR_SUCCESS;
    if (boundary->vertexCapacityInput < n) return XR_ERROR_SIZE_INSUFFICIENT;
    if (!boundary->vertices) return XR_ERROR_VALIDATION_FAILURE;
    if (entities[i].boundary_count) {
        memcpy(boundary->vertices, entities[i].boundary, n * sizeof(*boundary->vertices));
        return XR_SUCCESS;
    }
    const XrRect2Df b = entities[i].bounds;
    boundary->vertices[0] = (XrVector2f){b.offset.x, b.offset.y};
    boundary->vertices[1] = (XrVector2f){b.offset.x + b.extent.width, b.offset.y};
    boundary->vertices[2] = (XrVector2f){b.offset.x + b.extent.width, b.offset.y + b.extent.height};
    boundary->vertices[3] = (XrVector2f){b.offset.x, b.offset.y + b.extent.height};
    return XR_SUCCESS;
}

static XRAPI_ATTR XrResult XRAPI_CALL scene_get_triangle_mesh(XrSpace space, const XrSpaceTriangleMeshGetInfoMETA *info,
                                                          XrSpaceTriangleMeshMETA *mesh) {
    (void)info;
    int i = fake_space_index(space);
    if (i < 0 || !mesh) return XR_ERROR_HANDLE_INVALID;
    const scene_entity *e = &entities[i];
    if (!e->vertex_count) return XR_ERROR_SPACE_COMPONENT_NOT_ENABLED_FB;
    mesh->vertexCountOutput = e->vertex_count;
    mesh->indexCountOutput = e->index_count;
    if ((mesh->vertexCapacityInput && mesh->vertexCapacityInput < e->vertex_count) ||
        (mesh->indexCapacityInput && mesh->indexCapacityInput < e->index_count)) return XR_ERROR_SIZE_INSUFFICIENT;
    if ((mesh->vertexCapacityInput && !mesh->vertices) || (mesh->indexCapacityInput && !mesh->indices))
        return XR_ERROR_VALIDATION_FAILURE;
    if (mesh->vertexCapacityInput) memcpy(mesh->vertices, e->vertices, e->vertex_count * sizeof(*e->vertices));
    if (mesh->indexCapacityInput) memcpy(mesh->indices, e->indices, e->index_count * sizeof(*e->indices));
    return XR_SUCCESS;
}

// Labels as Meta's runtime hands them to an app (XR_FB_scene): an app that sends no XrSemanticLabelsSupportInfoFB
// knows only the first label set; one that does gets "OTHER" for labels missing from its recognizedLabels, WALL_FACE
// for invisible walls unless it accepts them, and DESK for TABLE unless it accepts that migration. Older Meta SDKs
// (Demeter, 2026-10-16) rejected a whole scanned room over one INVISIBLE_WALL_FACE and kept asking for Space Setup.
static const char *const scene_legacy_labels = "DESK,COUCH,FLOOR,CEILING,WALL_FACE,DOOR_FRAME,WINDOW_FRAME,OTHER";

static int label_listed(const char *list, const char *label, size_t len) {
    for (const char *p = list; p && *p;) {
        const char *end = strchr(p, ',');
        size_t n = end ? (size_t)(end - p) : strlen(p);
        if (n == len && !strncmp(p, label, len)) return 1;
        p = end ? end + 1 : NULL;
    }
    return 0;
}

static void scene_app_labels(const char *label, const XrSemanticLabelsFB *labels, char *out, size_t size) {
    const XrSemanticLabelsSupportInfoFB *support = NULL;
    for (const XrBaseInStructure *n = labels->next; n; n = n->next)
        if (n->type == XR_TYPE_SEMANTIC_LABELS_SUPPORT_INFO_FB) support = (const XrSemanticLabelsSupportInfoFB *)n;
    const char *known = support ? support->recognizedLabels : scene_legacy_labels;
    XrSemanticLabelsSupportFlagsFB flags = support ? support->flags : 0;
    out[0] = 0;
    for (const char *p = label; *p;) {
        const char *end = strchr(p, ',');
        size_t len = end ? (size_t)(end - p) : strlen(p);
        char one[64];
        snprintf(one, sizeof(one), "%.*s", (int)len, p);
        if (!strcmp(one, "INVISIBLE_WALL_FACE") && !(flags & XR_SEMANTIC_LABELS_SUPPORT_ACCEPT_INVISIBLE_WALL_FACE_BIT_FB))
            snprintf(one, sizeof(one), "WALL_FACE");
        if (!strcmp(one, "TABLE") && !(flags & XR_SEMANTIC_LABELS_SUPPORT_ACCEPT_DESK_TO_TABLE_MIGRATION_BIT_FB))
            snprintf(one, sizeof(one), "DESK");
        if (known && *known && !label_listed(known, one, strlen(one))) snprintf(one, sizeof(one), "OTHER");
        if (!label_listed(out, one, strlen(one)))
            snprintf(out + strlen(out), size - strlen(out), "%s%s", out[0] ? "," : "", one);
        p = end ? end + 1 : p + len;
    }
}

static XRAPI_ATTR XrResult XRAPI_CALL scene_get_semantic_labels(XrSession session, XrSpace space, XrSemanticLabelsFB *labels) {
    (void)session;
    int i = fake_space_index(space);
    if (i < 0 || !labels) return XR_ERROR_HANDLE_INVALID;
    if (!entities[i].label[0]) return XR_ERROR_SPACE_COMPONENT_NOT_ENABLED_FB;
    char text[sizeof(entities[0].label)];
    scene_app_labels(entities[i].label, labels, text, sizeof(text));
    // The count is the label text's length without a terminator, as Meta's runtime reports it: Meta's own readers
    // build the string from exactly that many bytes (MRUK's shared library, Meta's Unreal plugin: FString(count,
    // buffer)) and then split it at the commas. With the terminator counted, the last label read "FLOOR\0" and MRUK
    // refused every label ("MRUK Shared: Unrecognized label: FLOOR", then "No floor was found", GitHub #513). A
    // terminator is still written when the buffer has room for it, for readers that take the buffer as a C string.
    uint32_t n = (uint32_t)strlen(text);
    labels->bufferCountOutput = n;
    if (!labels->bufferCapacityInput) return XR_SUCCESS;
    if (labels->bufferCapacityInput < n) return XR_ERROR_SIZE_INSUFFICIENT;
    if (!labels->buffer) return XR_ERROR_VALIDATION_FAILURE;
    memcpy(labels->buffer, text, n);
    if (labels->bufferCapacityInput > n) labels->buffer[n] = 0;
    static unsigned char logged[MAX_ENTITIES];  // diagnostics: what each entity is called for this app, once
    if (!logged[i]) {
        logged[i] = 1;
        const XrSemanticLabelsSupportInfoFB *support = NULL;
        for (const XrBaseInStructure *s = labels->next; s; s = s->next)
            if (s->type == XR_TYPE_SEMANTIC_LABELS_SUPPORT_INFO_FB) support = (const XrSemanticLabelsSupportInfoFB *)s;
        LOG("scene: labels of entity %d: %s -> \"%s\" (%u bytes; app's labels: %s, flags 0x%llx)", i, entities[i].label,
            text, n, support && support->recognizedLabels ? support->recognizedLabels : "none sent, legacy set",
            support ? (unsigned long long)support->flags : 0ULL);
    }
    return XR_SUCCESS;
}

static XRAPI_ATTR XrResult XRAPI_CALL emu_request_scene_capture(XrSession session, const XrSceneCaptureRequestInfoFB *info,
                                                                XrAsyncRequestIdFB *request) {
    (void)info;
    if (!request) return XR_ERROR_VALIDATION_FAILURE;
    pthread_mutex_lock(&scene_lock);
    scene_session = session;
    build_room();
    if (!event_free() || pending_capture_at) { pthread_mutex_unlock(&scene_lock); return XR_ERROR_LIMIT_REACHED; }
    *request = next_request++;
    XrEventDataSceneCaptureCompleteFB e = {XR_TYPE_EVENT_DATA_SCENE_CAPTURE_COMPLETE_FB, NULL, *request, XR_SUCCESS};
    if (scene_scan_request && start_scan(*request)) {
        pending_capture = e;
        pending_capture_at = scan_started_at + (uint64_t)scene_capture_delay_ms * 1000000ull;
    } else if (scene_capture_delay_ms > 0) {
        pending_capture = e;
        pending_capture_at = scene_now_ns() + (uint64_t)scene_capture_delay_ms * 1000000ull;
    } else {
        push_event(&e, sizeof(e));
    }
    if (scan_waiting) LOG("scene: capture requested -> waiting for FramePort");
    else LOG("scene: capture requested -> %s (complete in %d ms)", room_from_file ? "scanned room" : "guardian box",
             scene_capture_delay_ms);
    pthread_mutex_unlock(&scene_lock);
    return XR_SUCCESS;
}

static XRAPI_ATTR XrResult XRAPI_CALL emu_create_anchor(XrSession session, const XrSpatialAnchorCreateInfoFB *info,
                                                        XrAsyncRequestIdFB *request) {
    if (!info || !request) return XR_ERROR_VALIDATION_FAILURE;
    pthread_mutex_lock(&scene_lock);
    scene_session = session;
    build_room();
    XrPosef base = {{0, 0, 0, 1}, {0, 0, 0}};
    XrSpaceLocationFlags flags = 0;
    if (event_free() < 1) { pthread_mutex_unlock(&scene_lock); return XR_ERROR_LIMIT_REACHED; }
    if (!stage_pose(info->space, info->time, &base, &flags) ||
        !(flags & XR_SPACE_LOCATION_POSITION_VALID_BIT) || !(flags & XR_SPACE_LOCATION_ORIENTATION_VALID_BIT)) {
        pthread_mutex_unlock(&scene_lock); return XR_ERROR_POSE_INVALID;
    }
    XrUuidEXT uuid;
    if (!anchor_uuid(&uuid)) { pthread_mutex_unlock(&scene_lock); return XR_ERROR_RUNTIME_FAILURE; }
    int i = add_entity(pose_mul(base, info->poseInSpace), NULL, 0, 0, 0, 1);
    *request = next_request++;
    if (i >= 0) entities[i].uuid = uuid;
    XrEventDataSpatialAnchorCreateCompleteFB e = {XR_TYPE_EVENT_DATA_SPATIAL_ANCHOR_CREATE_COMPLETE_FB, NULL, *request,
        i >= 0 ? XR_SUCCESS : XR_ERROR_LIMIT_REACHED, i >= 0 ? entities[i].handle : XR_NULL_HANDLE,
        i >= 0 ? entities[i].uuid : (XrUuidEXT){{0}}};
    push_event(&e, sizeof(e));
    pthread_mutex_unlock(&scene_lock);
    return XR_SUCCESS;
}

static XRAPI_ATTR XrResult XRAPI_CALL emu_save_space(XrSession session, const XrSpaceSaveInfoFB *info, XrAsyncRequestIdFB *request) {
    (void)session;
    if (!info || !request) return XR_ERROR_VALIDATION_FAILURE;
    pthread_mutex_lock(&scene_lock);
    int i = fake_space_index(info->space);
    if (i < 0) { pthread_mutex_unlock(&scene_lock); return XR_ERROR_HANDLE_INVALID; }
    if (!event_free()) { pthread_mutex_unlock(&scene_lock); return XR_ERROR_LIMIT_REACHED; }
    XrResult r = persist_spaces(1, &info->space, 0, NULL, 0);
    *request = next_request++;
    XrEventDataSpaceSaveCompleteFB e = {XR_TYPE_EVENT_DATA_SPACE_SAVE_COMPLETE_FB, NULL, *request, r, info->space,
                                        entities[i].uuid, info->location};
    push_event(&e, sizeof(e));
    pthread_mutex_unlock(&scene_lock);
    return XR_SUCCESS;
}
static XRAPI_ATTR XrResult XRAPI_CALL emu_erase_space(XrSession session, const XrSpaceEraseInfoFB *info, XrAsyncRequestIdFB *request) {
    (void)session;
    if (!info || !request) return XR_ERROR_VALIDATION_FAILURE;
    pthread_mutex_lock(&scene_lock);
    int i = fake_space_index(info->space);
    if (i < 0) { pthread_mutex_unlock(&scene_lock); return XR_ERROR_HANDLE_INVALID; }
    if (!event_free()) { pthread_mutex_unlock(&scene_lock); return XR_ERROR_LIMIT_REACHED; }
    XrResult r = persist_spaces(1, &info->space, 0, NULL, 1);
    *request = next_request++;
    XrEventDataSpaceEraseCompleteFB e = {XR_TYPE_EVENT_DATA_SPACE_ERASE_COMPLETE_FB, NULL, *request, r, info->space,
                                         entities[i].uuid, info->location};
    push_event(&e, sizeof(e));
    pthread_mutex_unlock(&scene_lock);
    return XR_SUCCESS;
}

// Reads share the mutation lock: engine worker threads may retrieve geometry while anchors are saved.
static XRAPI_ATTR XrResult XRAPI_CALL emu_get_uuid(XrSpace space, XrUuidEXT *uuid) {
    pthread_mutex_lock(&scene_lock);
    XrResult r = scene_get_uuid(space, uuid);
    pthread_mutex_unlock(&scene_lock);
    return r;
}
static XRAPI_ATTR XrResult XRAPI_CALL emu_enumerate_components(XrSpace space, uint32_t capacity, uint32_t *count, XrSpaceComponentTypeFB *types) {
    pthread_mutex_lock(&scene_lock);
    XrResult r = scene_enumerate_components(space, capacity, count, types);
    pthread_mutex_unlock(&scene_lock);
    return r;
}
static XRAPI_ATTR XrResult XRAPI_CALL emu_get_component_status(XrSpace space, XrSpaceComponentTypeFB type, XrSpaceComponentStatusFB *status) {
    pthread_mutex_lock(&scene_lock);
    XrResult r = scene_get_component_status(space, type, status);
    pthread_mutex_unlock(&scene_lock);
    return r;
}
// Diagnostics for MR games that reject the room (Pinball FX asks for a scan again and again): every kind of room
// query is logged once per entity with its result. Caller holds scene_lock.
enum { TR_CONTAINER, TR_LAYOUT, TR_BOX2D, TR_BOX3D, TR_BOUNDARY, TR_MESH, TR_COUNT };
static void trace_call(XrSpace space, int kind, XrResult r) {
    static const char *const names[TR_COUNT] = {"container", "room layout", "2D box", "3D box", "2D outline", "mesh"};
    static unsigned char seen[MAX_ENTITIES];
    int i = fake_space_index(space);
    if (i < 0 || (seen[i] & (1u << kind))) return;
    seen[i] |= (unsigned char)(1u << kind);
    LOG("scene: %s of entity %d (%s): result %d", names[kind], i,
        entities[i].is_room ? "ROOM" : entities[i].label[0] ? entities[i].label : "anchor", r);
}
static XRAPI_ATTR XrResult XRAPI_CALL emu_get_container(XrSession session, XrSpace space, XrSpaceContainerFB *container) {
    pthread_mutex_lock(&scene_lock);
    XrResult r = scene_get_container(session, space, container);
    trace_call(space, TR_CONTAINER, r);
    pthread_mutex_unlock(&scene_lock);
    return r;
}
static XRAPI_ATTR XrResult XRAPI_CALL emu_get_room_layout(XrSession session, XrSpace space, XrRoomLayoutFB *layout) {
    pthread_mutex_lock(&scene_lock);
    XrResult r = scene_get_room_layout(session, space, layout);
    trace_call(space, TR_LAYOUT, r);
    pthread_mutex_unlock(&scene_lock);
    return r;
}
static XRAPI_ATTR XrResult XRAPI_CALL emu_get_bounding_box_2d(XrSession session, XrSpace space, XrRect2Df *rect) {
    pthread_mutex_lock(&scene_lock);
    XrResult r = scene_get_bounding_box_2d(session, space, rect);
    trace_call(space, TR_BOX2D, r);
    pthread_mutex_unlock(&scene_lock);
    return r;
}
static XRAPI_ATTR XrResult XRAPI_CALL emu_get_bounding_box_3d(XrSession session, XrSpace space, XrRect3DfFB *box) {
    pthread_mutex_lock(&scene_lock);
    XrResult r = scene_get_bounding_box_3d(session, space, box);
    trace_call(space, TR_BOX3D, r);
    pthread_mutex_unlock(&scene_lock);
    return r;
}
static XRAPI_ATTR XrResult XRAPI_CALL emu_get_boundary_2d(XrSession session, XrSpace space, XrBoundary2DFB *boundary) {
    pthread_mutex_lock(&scene_lock);
    XrResult r = scene_get_boundary_2d(session, space, boundary);
    trace_call(space, TR_BOUNDARY, r);
    pthread_mutex_unlock(&scene_lock);
    return r;
}
static XRAPI_ATTR XrResult XRAPI_CALL emu_get_triangle_mesh(XrSpace space, const XrSpaceTriangleMeshGetInfoMETA *info, XrSpaceTriangleMeshMETA *mesh) {
    pthread_mutex_lock(&scene_lock);
    XrResult r = scene_get_triangle_mesh(space, info, mesh);
    trace_call(space, TR_MESH, r);
    pthread_mutex_unlock(&scene_lock);
    return r;
}
static XRAPI_ATTR XrResult XRAPI_CALL emu_get_semantic_labels(XrSession session, XrSpace space, XrSemanticLabelsFB *labels) {
    pthread_mutex_lock(&scene_lock);
    XrResult r = scene_get_semantic_labels(session, space, labels);
    pthread_mutex_unlock(&scene_lock);
    return r;
}

// The app's STAGE bounds: the Frame reports a 1x1 m rect but OVRPlugin can't give its outline ("ovrpBoundary_Outer
// is not supported"), so Unity games that trust a configured boundary index an empty array (Demeter's
// RemoveObjectNotInGuardian). With an emulated room there is no play area for the app; build_room asks the runtime.
static XRAPI_ATTR XrResult XRAPI_CALL emu_stage_bounds(XrSession session, XrReferenceSpaceType type, XrExtent2Df *bounds) {
    if (type == XR_REFERENCE_SPACE_TYPE_STAGE) {
        if (!bounds) return XR_ERROR_VALIDATION_FAILURE;
        static int logged;
        if (!logged++) LOG("scene: STAGE bounds hidden from the app (no play-area outline on this runtime)");
        *bounds = (XrExtent2Df){0, 0};
        return XR_SPACE_BOUNDS_UNAVAILABLE;
    }
    PFN_xrGetReferenceSpaceBoundsRect fn =
        (PFN_xrGetReferenceSpaceBoundsRect)lookup(active_instance, "xrGetReferenceSpaceBoundsRect");
    return fn ? fn(session, type, bounds) : XR_ERROR_FUNCTION_UNSUPPORTED;
}

#include "scene_meta.c"

static PFN_xrVoidFunction scene_emulation(const char *name) {
    if (!emulate_scene) return NULL;
    if (!strcmp(name, "xrGetReferenceSpaceBoundsRect"))  // only for games that trust the 1x1 m rect (NOPE stalled)
        return scene_hide_bounds ? (PFN_xrVoidFunction)emu_stage_bounds : NULL;
    static const struct { const char *name; PFN_xrVoidFunction fn; } table[] = {
        {"xrQuerySpacesFB", (PFN_xrVoidFunction)emu_query_spaces_filtered},
        {"xrRetrieveSpaceQueryResultsFB", (PFN_xrVoidFunction)emu_retrieve_results},
        {"xrGetSpaceUuidFB", (PFN_xrVoidFunction)emu_get_uuid},
        {"xrEnumerateSpaceSupportedComponentsFB", (PFN_xrVoidFunction)emu_enumerate_components},
        {"xrSetSpaceComponentStatusFB", (PFN_xrVoidFunction)emu_set_component_status},
        {"xrGetSpaceComponentStatusFB", (PFN_xrVoidFunction)emu_get_component_status},
        {"xrGetSpaceContainerFB", (PFN_xrVoidFunction)emu_get_container},
        {"xrGetSpaceRoomLayoutFB", (PFN_xrVoidFunction)emu_get_room_layout},
        {"xrGetSpaceBoundingBox2DFB", (PFN_xrVoidFunction)emu_get_bounding_box_2d},
        {"xrGetSpaceBoundingBox3DFB", (PFN_xrVoidFunction)emu_get_bounding_box_3d},
        {"xrGetSpaceBoundary2DFB", (PFN_xrVoidFunction)emu_get_boundary_2d},
        {"xrGetSpaceTriangleMeshMETA", (PFN_xrVoidFunction)emu_get_triangle_mesh},
        {"xrGetSpaceSemanticLabelsFB", (PFN_xrVoidFunction)emu_get_semantic_labels},
        {"xrRequestSceneCaptureFB", (PFN_xrVoidFunction)emu_request_scene_capture},
        {"xrCreateSpatialAnchorFB", (PFN_xrVoidFunction)emu_create_anchor},
        {"xrSaveSpaceFB", (PFN_xrVoidFunction)emu_save_space},
        {"xrEraseSpaceFB", (PFN_xrVoidFunction)emu_erase_space},
        {"xrDiscoverSpacesMETA", (PFN_xrVoidFunction)emu_discover_spaces},
        {"xrRetrieveSpaceDiscoveryResultsMETA", (PFN_xrVoidFunction)emu_retrieve_discovery},
        {"xrSaveSpacesMETA", (PFN_xrVoidFunction)emu_save_spaces},
        {"xrEraseSpacesMETA", (PFN_xrVoidFunction)emu_erase_spaces},
        {"xrRequestBoundaryVisibilityMETA", (PFN_xrVoidFunction)emu_request_boundary_visibility},
    };
    for (size_t i = 0; i < sizeof(table) / sizeof(table[0]); ++i)
        if (!strcmp(name, table[i].name)) return table[i].fn;
    return NULL;
}

// Called from the xrCreateSession hook.
static void scene_on_create_session(XrSession session) {
    if (!emulate_scene) return;
    PFN_xrCreateReferenceSpace create = (PFN_xrCreateReferenceSpace)lookup(active_instance, "xrCreateReferenceSpace");
    XrReferenceSpaceCreateInfo ci = {XR_TYPE_REFERENCE_SPACE_CREATE_INFO, NULL, XR_REFERENCE_SPACE_TYPE_STAGE,
                                     {{0, 0, 0, 1}, {0, 0, 0}}};
    pthread_mutex_lock(&scene_lock);
    if (scan_waiting) clean_scan_files();
    scan_waiting = 0;
    pending_capture_at = 0;
    reset_room();
    scene_generation = (scene_generation + 1) & 255;
    event_head = event_tail = 0;
    for (int i = 0; i < MAX_QUERIES; ++i) { free(queries[i].results); memset(&queries[i], 0, sizeof(queries[i])); }
    query_next = 0;
    scene_session = session;
    scene_stage = XR_NULL_HANDLE;
    if (create && XR_SUCCEEDED(create(session, &ci, &scene_stage))) LOG("scene: emulation active (anchored to STAGE)");
    build_room();
    load_anchors();
    pthread_mutex_unlock(&scene_lock);
}
