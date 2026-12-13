/* VrApi 1.x for 32-bit games (Gear VR / Oculus Mobile SDK 1.0-1.5: vrapi_SubmitFrame with ovrFrameParms,
 * vrapi_GetPredictedTracking), translated to the 64-bit VrApi -> OpenXR bridge (native/vrapi-bridge, shipped in the
 * APK as libfp_vrapi64.so), which implements the later API (vrapi_SubmitFrame2, vrapi_GetPredictedTracking2).
 *
 * The 32-bit layouts are VrApi 1.5's (VrApi_Types.h asserts them; OVRPlugin 1.12's 1856-byte ovrFrameParms
 * matches). Host objects (ovrMobile, swap chains) are handles; EGL objects in the mode parameters are the handles the
 * guest got from the GL thunks. Each frame's layers become projection layers (the old API had no other kind). */
#include <android/asset_manager_jni.h>
#include <dlfcn.h>
#include <limits.h>
#include <math.h>
#include <time.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "imports_internal.h"

/* ---------------------------------------------------------------- the 64-bit API (native/vrapi-bridge/abi.h) */

typedef struct { JavaVM *Vm; JNIEnv *Env; jobject ActivityObject; } j64;
typedef struct { int32_t Type, ProductVersion, MajorVersion, MinorVersion, PatchVersion, GraphicsAPI; j64 Java; } init64;
typedef struct { int32_t Type; uint32_t Flags; j64 Java; uint64_t Display, WindowSurface, ShareContext; } mode64;
typedef struct {
    float Orientation[4], Position[3];
    float AngularVelocity[3], LinearVelocity[3], AngularAcceleration[3], LinearAcceleration[3];
    uint32_t Padding;
    double TimeInSeconds, PredictionInSeconds;
} pose64; /* ovrRigidBodyPosef: the same in both ABIs */
typedef struct { float Orientation[4], Position[3]; } posef64;
typedef struct {
    uint32_t Status, Padding;
    pose64 HeadPose;
    struct { float Projection[16], View[16]; } Eye[2];
} tracking2;
typedef struct {
    int32_t Type;
    uint32_t Flags;
    float ColorScale[4];
    int32_t SrcBlend, DstBlend;
    void *Reserved;
} header2;
typedef struct {
    header2 Header;
    pose64 HeadPose;
    struct {
        void *ColorSwapChain;
        int32_t SwapChainIndex;
        float TexCoordsFromTanAngles[16];
        float TextureRect[4];
    } Textures[2];
} projection2;
typedef struct {
    uint32_t Flags, SwapInterval;
    uint64_t FrameIndex;
    double DisplayTime;
    uint8_t Pad[8];
    uint32_t LayerCount;
    const header2 *const *Layers;
} submit2;
_Static_assert(sizeof(init64) == 48 && sizeof(mode64) == 56 && sizeof(pose64) == 96, "VrApi ABI");
_Static_assert(sizeof(tracking2) == 360 && sizeof(header2) == 40 && sizeof(projection2) == 328, "VrApi ABI");
_Static_assert(sizeof(submit2) == 48, "VrApi ABI");

/* ---------------------------------------------------------------- the old 32-bit layouts (offsets) */

/* ovrFrameParms. VrApi 1.5 (Type 3, 1856 bytes): Layers at 8. What OVRPlugin 1.12 (VrApi loader 1.0.4.5) passes
 * has Type 0x10000001 and 140 more bytes before the same layers (found from a dump: the layers' swap chain handles,
 * head pose times and the trailing PerformanceParms/Java fields line up), 1996 bytes. */
typedef struct { uint32_t layers, count, flags, frame_index; } fp_layout;
static const fp_layout FP_15 = {8, 1736, 1740, 1744}, FP_104 = {148, 1876, 1880, 1884};
#define FP_LAYER_SIZE 432
#define FP_MAX_LAYERS 4
/* ovrFrameLayer: Textures[2] (200 bytes each), SpinSpeed, SpinScale, ColorScale, pad, SrcBlend, DstBlend, Flags */
#define FL_TEXTURE_SIZE 200
#define FL_COLOR_SCALE 408
#define FL_SRC_BLEND 416
#define FL_DST_BLEND 420
#define FL_FLAGS 424
/* ovrFrameLayerTexture */
#define FT_COLOR 0
#define FT_INDEX 8
#define FT_TEXCOORDS 12
#define FT_RECT 76
#define FT_HEAD_POSE 96

#define DEFAULT_SWAPCHAIN_MAX 2u /* VRAPI_DEFAULT_TEXTURE_SWAPCHAIN_BLACK / _LOADING_ICON: not real chains */

/* ---------------------------------------------------------------- the bridge */

static struct {
    void *lib;
    int (*Initialize)(const init64 *);
    void (*Shutdown)(void);
    const char *(*GetVersionString)(void);
    double (*GetTimeInSeconds)(void);
    int (*GetSystemPropertyInt)(const j64 *, int);
    float (*GetSystemPropertyFloat)(const j64 *, int);
    int (*GetSystemStatusInt)(const j64 *, int);
    void *(*EnterVrMode)(const mode64 *);
    void (*LeaveVrMode)(void *);
    double (*GetPredictedDisplayTime)(void *, int64_t);
    tracking2 (*GetPredictedTracking2)(void *, double);
    void (*RecenterPose)(void *);
    posef64 (*GetTrackingTransform)(void *, int);
    void (*SetTrackingTransform)(void *, posef64);
    void *(*CreateTextureSwapChain2)(int32_t, int32_t, int, int, int, int);
    void (*DestroyTextureSwapChain)(void *);
    int (*GetTextureSwapChainLength)(void *);
    unsigned (*GetTextureSwapChainHandle)(void *, int);
    int (*SubmitFrame2)(void *, const submit2 *);
    void (*SetPropertyInt)(const j64 *, int, int);
    void *EnumerateInputDevices, *GetInputDeviceCapabilities, *GetCurrentInputState;
    int (*GetInputTrackingState)(void *, uint32_t, double, void *);
    void *(*CreateTextureSwapChain3)(int32_t, int64_t, int, int, int, int);
    int (*SetDisplayRefreshRate)(void *, float);
    int (*PollEvent)(void *);
    int (*GetSystemPropertyFloatArray)(const j64 *, int, float *, int);
    int (*SetTrackingSpace)(void *, int);
    int (*SetHapticVibrationSimple)(void *, uint32_t, float);
} B;
static jobject activity; /* the app's activity (global reference), for input.c */

/* input.c */
void input_start(void *mobile, void *enumerate, void *caps, void *state, jobject activity);
void input_stop(void);

static int bridge_ok;

static void bridge_init(void)
{
    B.lib = dlopen("libfp_vrapi64.so", RTLD_NOW | RTLD_LOCAL);
    if (!B.lib) {
        bridge_log(ANDROID_LOG_ERROR, "VrApi: the 64-bit bridge libfp_vrapi64.so is missing: %s", dlerror());
        return;
    }
#define L(f) *(void **)&B.f = dlsym(B.lib, "vrapi_" #f)
    L(Initialize); L(Shutdown); L(GetVersionString); L(GetTimeInSeconds); L(GetSystemPropertyInt);
    L(GetSystemPropertyFloat); L(GetSystemStatusInt); L(EnterVrMode); L(LeaveVrMode); L(GetPredictedDisplayTime);
    L(GetPredictedTracking2); L(RecenterPose); L(CreateTextureSwapChain2); L(DestroyTextureSwapChain);
    L(GetTextureSwapChainLength); L(GetTextureSwapChainHandle); L(SubmitFrame2); L(SetPropertyInt);
    L(EnumerateInputDevices); L(GetInputDeviceCapabilities); L(GetCurrentInputState); L(GetInputTrackingState);
    L(CreateTextureSwapChain3); L(SetDisplayRefreshRate); L(PollEvent); L(GetSystemPropertyFloatArray);
    L(SetTrackingSpace); L(SetHapticVibrationSimple); L(GetTrackingTransform); L(SetTrackingTransform);
#undef L
    bridge_ok = B.Initialize && B.EnterVrMode && B.SubmitFrame2 && B.GetPredictedTracking2 && B.GetPredictedDisplayTime &&
                B.LeaveVrMode && B.CreateTextureSwapChain2 && B.DestroyTextureSwapChain && B.GetTextureSwapChainLength &&
                B.GetTextureSwapChainHandle;
    bridge_log(bridge_ok ? ANDROID_LOG_INFO : ANDROID_LOG_ERROR, "VrApi 1.x -> %s",
               B.GetVersionString ? B.GetVersionString() : "?");
}

static int bridge(void)
{
    static pthread_once_t once = PTHREAD_ONCE_INIT;
    pthread_once(&once, bridge_init);
    return bridge_ok;
}

/* ovrJava (32-bit: 12 bytes) -> the host's */
static j64 java_of(uint32_t g)
{
    j64 j = {g_vm, host_env(), g ? h2o(ld32(g + 8)) : NULL};
    return j;
}

static void *chain(uint32_t h) { return h <= DEFAULT_SWAPCHAIN_MAX ? (void *)(uintptr_t)h : h2ptr(h); }

/* ---------------------------------------------------------------- wrapped swap chains */

/* OVRPlugin 1.12 creates empty (0x0) swap chains and puts Unity's own eye textures into them with
 * vrapi_SetTextureSwapChainHandle. Such a chain is ours: at each submit the texture in use is copied into a real
 * bridge chain of its size (created on demand), which is what the layer then shows. */
#define WRAP_MAGIC 0x57524150u
#define GL_TEXTURE_2D_ 0x0DE1
#define GL_TEXTURE_BINDING_2D_ 0x8069
#define GL_TEXTURE_WIDTH_ 0x1000
#define GL_TEXTURE_HEIGHT_ 0x1001

typedef struct {
    uint32_t magic;
    int type, format, count;
    unsigned tex[8];
    void *real;
    int w, h;
} wrap;

static struct {
    void (*GetIntegerv)(unsigned, int *);
    void (*BindTexture)(unsigned, unsigned);
    void (*GetTexLevelParameteriv)(unsigned, int, unsigned, int *);
    void (*CopyImageSubData)(unsigned, unsigned, int, int, int, int, unsigned, unsigned, int, int, int, int, int, int,
                             int);
    unsigned (*GetError)(void);
    void (*GenFramebuffers)(int, unsigned *);
    void (*DeleteFramebuffers)(int, const unsigned *);
    void (*BindFramebuffer)(unsigned, unsigned);
    void (*FramebufferTexture2D)(unsigned, unsigned, unsigned, unsigned, int);
    void (*ReadPixels)(int, int, int, int, unsigned, unsigned, void *);
    void (*BlitFramebuffer)(int, int, int, int, int, int, int, int, unsigned, unsigned);
} G;

static int gl_ready(void)
{
    static int done, ok;
    if (!done) {
        done = 1;
        void *gles = dlopen("libGLESv3.so", RTLD_NOW);
        void *egl = dlopen("libEGL.so", RTLD_NOW);
        void *(*gpa)(const char *) = egl ? (void *(*)(const char *))dlsym(egl, "eglGetProcAddress") : NULL;
#define G_(f, n) *(void **)&G.f = gles ? dlsym(gles, n) : NULL; if (!G.f && gpa) *(void **)&G.f = gpa(n)
        G_(GetIntegerv, "glGetIntegerv"); G_(BindTexture, "glBindTexture");
        G_(GetTexLevelParameteriv, "glGetTexLevelParameteriv"); G_(CopyImageSubData, "glCopyImageSubData");
        G_(GetError, "glGetError"); G_(GenFramebuffers, "glGenFramebuffers");
        G_(DeleteFramebuffers, "glDeleteFramebuffers"); G_(BindFramebuffer, "glBindFramebuffer");
        G_(FramebufferTexture2D, "glFramebufferTexture2D"); G_(ReadPixels, "glReadPixels");
        G_(BlitFramebuffer, "glBlitFramebuffer");
#undef G_
        ok = G.GetIntegerv && G.BindTexture && G.GetTexLevelParameteriv && G.GetError && G.GenFramebuffers &&
             G.BindFramebuffer && G.FramebufferTexture2D && G.BlitFramebuffer;
        if (!ok) bridge_log(ANDROID_LOG_ERROR, "VrApi: GLES functions for wrapped swap chains are missing");
    }
    return ok;
}

/* A32_PROBE_EYES=1: every 5 s, the average of a 64x64 block in the middle of the app's eye texture (w 0: its size) */
static void probe(unsigned tex, int w, int h)
{
    static int on = -1;
    static double next;
    if (on < 0) on = getenv("A32_PROBE_EYES") != NULL;
    if (!on || !G.GenFramebuffers || !G.ReadPixels) return;
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    double now = ts.tv_sec + ts.tv_nsec * 1e-9;
    if (now < next) return;
    next = now + 5;
    if (!w) { /* the size of the texture itself */
        int b = 0;
        G.GetIntegerv(GL_TEXTURE_BINDING_2D_, &b);
        G.BindTexture(GL_TEXTURE_2D_, tex);
        G.GetTexLevelParameteriv(GL_TEXTURE_2D_, 0, GL_TEXTURE_WIDTH_, &w);
        G.GetTexLevelParameteriv(GL_TEXTURE_2D_, 0, GL_TEXTURE_HEIGHT_, &h);
        G.BindTexture(GL_TEXTURE_2D_, (unsigned)b);
    }
    int old = 0;
    G.GetIntegerv(0x8CAA /* GL_READ_FRAMEBUFFER_BINDING */, &old);
    unsigned fb;
    G.GenFramebuffers(1, &fb);
    G.BindFramebuffer(0x8CA8 /* GL_READ_FRAMEBUFFER */, fb);
    G.FramebufferTexture2D(0x8CA8, 0x8CE0 /* COLOR_ATTACHMENT0 */, GL_TEXTURE_2D_, tex, 0);
    static unsigned char px[64 * 64 * 4];
    G.ReadPixels(w / 2 - 32, h / 2 - 32, 64, 64, 0x1908 /* GL_RGBA */, 0x1401 /* UNSIGNED_BYTE */, px);
    G.BindFramebuffer(0x8CA8, (unsigned)old);
    G.DeleteFramebuffers(1, &fb);
    unsigned long sum[3] = {0, 0, 0};
    for (int k = 0; k < 64 * 64; k++) sum[0] += px[4 * k], sum[1] += px[4 * k + 1], sum[2] += px[4 * k + 2];
    bridge_log(ANDROID_LOG_INFO, "eye texture %u: middle average rgb %lu %lu %lu (GL error 0x%x)", tex, sum[0] / 4096,
               sum[1] / 4096, sum[2] / 4096, G.GetError());
}

/* VrApi's built-in chains (1 = black, 2 = loading icon) are handles, not memory (GitHub #625: Smash Hit VR) */
static wrap *as_wrap(void *p)
{
    return (uintptr_t)p > DEFAULT_SWAPCHAIN_MAX && ((wrap *)p)->magic == WRAP_MAGIC ? p : NULL;
}

/* the real chain + index showing the wrapped chain's texture `index` this frame */
static void *wrap_resolve(wrap *w, int index, int32_t *out_index)
{
    *out_index = 0;
    if (index < 0 || index >= w->count || !w->tex[index] || !gl_ready()) return NULL;
    unsigned src = w->tex[index];
    int old = 0, width = 0, height = 0;
    G.GetIntegerv(GL_TEXTURE_BINDING_2D_, &old);
    G.BindTexture(GL_TEXTURE_2D_, src);
    G.GetTexLevelParameteriv(GL_TEXTURE_2D_, 0, GL_TEXTURE_WIDTH_, &width);
    G.GetTexLevelParameteriv(GL_TEXTURE_2D_, 0, GL_TEXTURE_HEIGHT_, &height);
    G.BindTexture(GL_TEXTURE_2D_, (unsigned)old);
    if (width <= 0 || height <= 0) return NULL;
    if (!w->real || w->w != width || w->h != height) {
        if (w->real) B.DestroyTextureSwapChain(w->real);
        w->real = B.CreateTextureSwapChain2(0, w->format ? w->format : 5, width, height, 1, 1);
        w->w = width, w->h = height;
        bridge_log(ANDROID_LOG_INFO, "wrapped swap chain: the app's %dx%d texture is copied into %p", width, height,
                   w->real);
    }
    if (!w->real) return NULL;
    probe(src, width, height);
    unsigned dst = B.GetTextureSwapChainHandle(w->real, 0);
    /* a framebuffer blit, not glCopyImageSubData: that needs complete textures, and Unity's render textures have
     * a mipmapping filter without mipmaps (GL_INVALID_OPERATION) */
    static unsigned fbs[2];
    if (!fbs[0]) G.GenFramebuffers(2, fbs);
    int old_read = 0, old_draw = 0;
    G.GetIntegerv(0x8CAA /* GL_READ_FRAMEBUFFER_BINDING */, &old_read);
    G.GetIntegerv(0x8CA6 /* GL_DRAW_FRAMEBUFFER_BINDING */, &old_draw);
    G.BindFramebuffer(0x8CA8 /* GL_READ_FRAMEBUFFER */, fbs[0]);
    G.FramebufferTexture2D(0x8CA8, 0x8CE0, GL_TEXTURE_2D_, src, 0);
    G.BindFramebuffer(0x8CA9 /* GL_DRAW_FRAMEBUFFER */, fbs[1]);
    G.FramebufferTexture2D(0x8CA9, 0x8CE0, GL_TEXTURE_2D_, dst, 0);
    G.BlitFramebuffer(0, 0, width, height, 0, 0, width, height, 0x4000 /* COLOR_BUFFER_BIT */, 0x2600 /* NEAREST */);
    G.BindFramebuffer(0x8CA8, (unsigned)old_read);
    G.BindFramebuffer(0x8CA9, (unsigned)old_draw);
    static int errors;
    unsigned e = G.GetError();
    if (e && errors++ < 5) bridge_log(ANDROID_LOG_ERROR, "wrapped swap chain blit failed: 0x%x", e);
    return w->real;
}

/* ---------------------------------------------------------------- call statistics (every 2 s, first minute) */

enum { S_TRACK, S_DISPLAY_TIME, S_SUBMIT, S_SUBMIT_EMPTY, S_STATUS, S_PROP, S_WAIT, S_BEGIN, S_OTHER, S_N };
static const char *const stat_names[S_N] = {"GetPredictedTracking", "GetPredictedDisplayTime", "SubmitFrame",
                                            "SubmitFrame(no layers)", "GetSystemStatus", "GetSystemProperty", "WaitFrame",
                                            "BeginFrame", "other"};
static unsigned stats[S_N];
static double last_display_time;
static int64_t last_frame_index; /* the app's frame counter, as given to vrapi_GetPredictedDisplayTime */

static void stat(int k)
{
    static double next;
    static int reports;
    __atomic_add_fetch(&stats[k], 1, __ATOMIC_RELAXED);
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    double now = ts.tv_sec + ts.tv_nsec * 1e-9;
    if (!next) next = now + 2;
    if (now < next || reports >= 30) return;
    next = now + 2;
    reports++;
    char buf[400];
    size_t n = 0;
    for (int i = 0; i < S_N; i++)
        if (stats[i]) n += (size_t)snprintf(buf + n, sizeof buf - n, " %s=%u", stat_names[i], stats[i]);
    bridge_log(ANDROID_LOG_INFO, "vrapi calls in 2 s:%s (last display time %.3f)", buf, last_display_time);
    memset(stats, 0, sizeof stats);
}

/* Only the a32 path: one fully tracked answer per (mobile, requested time), shared by both tracking APIs.
 * Render/update/submit must agree on the head for a display time. xrLocateSpace bypasses FrameBridge's
 * xrLocateViews consistency cache. Invalidate on session/origin changes, never cache untracked startup poses. */
/* OVRPlugin keeps 64 frame slots, with update/render queries at different times. */
#define TRACK_CACHE 128
static struct { void *mobile; double time, sample_time; tracking2 value; } track_cache[TRACK_CACHE];
static pthread_mutex_t track_lock = PTHREAD_MUTEX_INITIALIZER;
static unsigned track_next, track_hits;
static struct { void *mobile; int64_t index; double time; } display_queries[32];
static unsigned display_next;
static void display_record(void *m, int64_t index, double time)
{
    pthread_mutex_lock(&track_lock);
    unsigned i = display_next++ % 32;
    display_queries[i].mobile = m; display_queries[i].index = index; display_queries[i].time = time;
    pthread_mutex_unlock(&track_lock);
}
static void tracking_reset(void)
{
    pthread_mutex_lock(&track_lock);
    memset(track_cache, 0, sizeof track_cache);
    memset(display_queries, 0, sizeof display_queries);
    pthread_mutex_unlock(&track_lock);
}
/* The runtime can successfully locate an untracked identity in LOCAL. In floor space that
 * becomes (0, 1.6, 0), not a usable render pose. A tracked identity is legitimate. */
static int default_pose(const pose64 *p)
{
    return p && fabsf(p->Orientation[0]) < 1e-5f && fabsf(p->Orientation[1]) < 1e-5f &&
        fabsf(p->Orientation[2]) < 1e-5f && fabsf(fabsf(p->Orientation[3])-1) < 1e-5f &&
        fabsf(p->Position[0]) < 1e-5f && fabsf(p->Position[2]) < 1e-5f &&
        (fabsf(p->Position[1]) < 1e-5f || fabsf(p->Position[1]-1.6f) < 1e-5f);
}
/* track_lock held. Bounded hold, never reuse a pose across an origin/session reset. */
static int recent_tracking(void *m, double t, tracking2 *out, double *sample_time)
{
    double best = 0.1;
    int found = 0;
    for (int i = 0; i < TRACK_CACHE; ++i) {
        double age = fabs(track_cache[i].sample_time-t);
        if (track_cache[i].mobile == m && age < best) {
            *out = track_cache[i].value; *sample_time = track_cache[i].sample_time; best = age; found = 1;
        }
    }
    return found;
}
static tracking2 tracking_of(void *m, double t)
{
    tracking2 tr = {0};
    tr.HeadPose.Orientation[3] = 1;
    if (!bridge() || !m) return tr;
    pthread_mutex_lock(&track_lock);
    for (int i = 0; i < TRACK_CACHE; ++i) {
        if (track_cache[i].mobile == m && track_cache[i].time == t) {
            tr = track_cache[i].value;
            if (!track_hits++) bridge_log(ANDROID_LOG_INFO, "a32 pose_consistency: repeated time uses first tracked head and eyes");
            pthread_mutex_unlock(&track_lock);
            return tr;
        }
    }
    tr = B.GetPredictedTracking2(m, t);
    static double source_next;
    static unsigned source_bad, source_default, source_held, source_details;
    struct timespec source_ts;
    clock_gettime(CLOCK_MONOTONIC, &source_ts);
    double source_now = source_ts.tv_sec + source_ts.tv_nsec * 1e-9;
    int untracked = (tr.Status & 15) != 15;
    int identity = default_pose(&tr.HeadPose);
    source_bad += untracked; source_default += identity;
    if ((untracked || identity) && source_details++ < 3)
        bridge_log(ANDROID_LOG_WARN, "a32 tracking anomaly: requested=%.6f returned=%.6f status=0x%x default=%d pos=%.6f,%.6f,%.6f quat=%.6f,%.6f,%.6f,%.6f",
                   t, tr.HeadPose.TimeInSeconds, tr.Status, identity,
                   tr.HeadPose.Position[0], tr.HeadPose.Position[1], tr.HeadPose.Position[2],
                   tr.HeadPose.Orientation[0], tr.HeadPose.Orientation[1], tr.HeadPose.Orientation[2], tr.HeadPose.Orientation[3]);
    tracking2 held;
    double sample_time = t;
    if (untracked && isfinite(t) && t > 0 && recent_tracking(m, t, &held, &sample_time)) {
        tr = held;
        /* Hold head+eyes together, retaining the original sample time so caching
         * this consistent answer cannot renew the hold during a tracking outage. */
        tr.HeadPose.TimeInSeconds = t;
        tr.HeadPose.PredictionInSeconds = 0;
        ++source_held;
    }
    if (source_now >= source_next) {
        bridge_log(ANDROID_LOG_INFO, "a32 tracking window: untracked=%u default=%u held=%u", source_bad, source_default, source_held);
        source_bad = source_default = source_held = source_details = 0;
        source_next = source_now + 2;
    }

    /* HeadPose comes from xrLocateSpace; Eye.View comes from a separate xrLocateViews. Log the positional
     * disagreement without another locate (which would itself change the runtime's pose sample). */
    static double diag_next;
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    double now = ts.tv_sec + ts.tv_nsec * 1e-9;
    if (now >= diag_next && (tr.Status & 15) == 15) {
        diag_next = now + 2;
        float center[3] = {0}, sum = 0;
        for (int e = 0; e < 2; ++e) {
            const float *v = tr.Eye[e].View;
            for (int j = 0; j < 3; ++j)
                center[j] -= 0.5f*(v[j]*v[3] + v[4+j]*v[7] + v[8+j]*v[11]);
        }
        for (int j = 0; j < 3; ++j) { float d = center[j]-tr.HeadPose.Position[j]; sum += d*d; }
        bridge_log(ANDROID_LOG_INFO, "a32 tracking: requested=%.6f returned=%.6f status=0x%x head_y=%.3f head_eye_mm=%.3f",
                   t, tr.HeadPose.TimeInSeconds, tr.Status, tr.HeadPose.Position[1], sqrtf(sum)*1000);
    }
    if (isfinite(t) && t > 0 && (tr.Status & 15) == 15) {
        unsigned i = track_next++ % TRACK_CACHE;
        track_cache[i].mobile = m;
        track_cache[i].time = t;
        track_cache[i].sample_time = sample_time;
        track_cache[i].value = tr;
    }
    pthread_mutex_unlock(&track_lock);
    return tr;
}

/* Rate-limited evidence: submitted render pose versus the exact-time tracking answer, not a fresh locate.
 * Count all frames before rate limiting; a missing match alone never changes a render pose. */
static void submit_diag(void *m, const submit2 *d, const pose64 *pose, int incoming_match, int had_default, int repaired, int dropped)
{
    static pthread_mutex_t diag_lock = PTHREAD_MUTEX_INITIALIZER;
    pthread_mutex_lock(&diag_lock);
    static double next, previous_time;
    static uint64_t previous_index;
    static unsigned repeats, backwards, total, missing, defaults, repairs, drops, details;
    if (d->DisplayTime == previous_time) ++repeats;
    if (d->FrameIndex < previous_index) ++backwards;
    previous_time = d->DisplayTime;
    previous_index = d->FrameIndex;
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    double now = ts.tv_sec + ts.tv_nsec * 1e-9;

    float dp = -1, dq = -1;
    double queried_time = 0;
    pthread_mutex_lock(&track_lock);
    for (unsigned j = 0; j < 32; ++j) {
        unsigned i = (display_next - 1 - j) % 32;
        if (display_queries[i].mobile == m && display_queries[i].index == (int64_t)d->FrameIndex) {
            queried_time = display_queries[i].time;
            break;
        }
    }
    if (pose) for (int i = 0; i < TRACK_CACHE; ++i) {
        if (track_cache[i].mobile != m || fabs(track_cache[i].time - pose->TimeInSeconds) > 1e-6) continue;
        const pose64 *q = &track_cache[i].value.HeadPose;
        float sum = 0, dot = 0;
        for (int j = 0; j < 3; ++j) { float v = pose->Position[j] - q->Position[j]; sum += v*v; }
        for (int j = 0; j < 4; ++j) dot += pose->Orientation[j]*q->Orientation[j];
        dp = sqrtf(sum)*1000;
        dq = 2*acosf(fminf(1, fabsf(dot)))*57.29578f;
        break;
    }
    ++total; missing += pose && !incoming_match; defaults += had_default;
    repairs += repaired; drops += dropped;
    if (pose && (!incoming_match || default_pose(pose)) && details++ < 3)
        bridge_log(ANDROID_LOG_WARN, "a32 submit anomaly: index=%llu display=%.6f render=%.6f cached=%d default=%d repaired=%d dropped=%d pos=%.6f,%.6f,%.6f quat=%.6f,%.6f,%.6f,%.6f",
                   (unsigned long long)d->FrameIndex, d->DisplayTime, pose->TimeInSeconds, incoming_match, default_pose(pose), repaired, dropped,
                   pose->Position[0], pose->Position[1], pose->Position[2], pose->Orientation[0], pose->Orientation[1], pose->Orientation[2], pose->Orientation[3]);
    if (now < next) { pthread_mutex_unlock(&track_lock); pthread_mutex_unlock(&diag_lock); return; }
    next = now + 2;
    bridge_log(ANDROID_LOG_INFO, "a32 submit window: submits=%u no_cached_match=%u default=%u repaired=%u dropped=%u", total, missing, defaults, repairs, drops);
    total = missing = defaults = repairs = drops = details = 0;
    bridge_log(ANDROID_LOG_INFO, "a32 submit: index=%llu predicted_index=%lld display=%.6f queried=%.6f render=%.6f age_ms=%.2f head_y=%.3f delta_mm=%.3f delta_deg=%.3f cache_hits=%u repeated_display=%u backwards_index=%u",
               (unsigned long long)d->FrameIndex, (long long)last_frame_index, d->DisplayTime, queried_time,
               pose ? pose->TimeInSeconds : 0, pose ? (d->DisplayTime-pose->TimeInSeconds)*1000 : 0,
               pose ? pose->Position[1] : 0, dp, dq, track_hits, repeats, backwards);
    pthread_mutex_unlock(&track_lock);
    repeats = backwards = 0;
    pthread_mutex_unlock(&diag_lock);
}

/* Repair only a default without matching tracked provenance on a world projection, never an arbitrary render pose,
 * head-locked layer or cylinder placement. If no tracked answer exists, end an empty frame
 * rather than reproject an image around the origin. No additional WaitFrame/time advance. */
/* OVP_HEADLESS_TEST=1 (automated tests without a worn headset, as for the VrApi bridge): no head is ever tracked, so
 * submit_prepare would drop every frame; it keeps the game's own pose instead, so FrameBridge's snapshots show what the
 * game draws (-1: not read yet) */
static int headless_test = -1;
static void submit_prepare(void *m, submit2 *d)
{
    if (headless_test < 0) headless_test = getenv("OVP_HEADLESS_TEST") != NULL;
    pose64 original = {0};
    int have_pose = 0, incoming_match = 1, had_default = 0, repaired = 0, dropped = 0;
    /* Inspect all incoming world projections before any locate adds a cache entry. */
    for (uint32_t k = 0; k < d->LayerCount; ++k) {
        if (d->Layers[k]->Type != 1 || (d->Layers[k]->Flags & (1u << 2))) continue;
        const projection2 *p = (const projection2 *)d->Layers[k];
        int matched = 0;
        pthread_mutex_lock(&track_lock);
        for (int i = 0; i < TRACK_CACHE; ++i)
            if (track_cache[i].mobile == m && fabs(track_cache[i].time-p->HeadPose.TimeInSeconds) <= 1e-6) matched = 1;
        pthread_mutex_unlock(&track_lock);
        if (!have_pose || (!had_default && default_pose(&p->HeadPose))) original = p->HeadPose;
        have_pose = 1;
        incoming_match &= matched;
        had_default |= default_pose(&p->HeadPose);
    }
    for (uint32_t k = 0; k < d->LayerCount; ++k) {
        if (d->Layers[k]->Type != 1 || (d->Layers[k]->Flags & (1u << 2))) continue;
        projection2 *p = (projection2 *)d->Layers[k];
        int matched = 0;
        tracking2 tr = {0};
        pthread_mutex_lock(&track_lock);
        for (int i = 0; i < TRACK_CACHE; ++i)
            if (track_cache[i].mobile == m && fabs(track_cache[i].time-p->HeadPose.TimeInSeconds) <= 1e-6) { matched = 1; tr = track_cache[i].value; }
        pthread_mutex_unlock(&track_lock);
        if (!default_pose(&p->HeadPose) || (matched && default_pose(&tr.HeadPose))) continue; /* a real tracked identity */
        if (!matched) tr = tracking_of(m, d->DisplayTime);
        /* A late render thread may submit a time outside the runtime's locatable
         * window. Zero requests the already-begun frame's prediction, without
         * another WaitFrame or changing the application's display time. */
        if ((tr.Status & 15) != 15) tr = tracking_of(m, 0);
        if ((tr.Status & 15) == 15) {
            p->HeadPose = tr.HeadPose; repaired = 1;
        } else if (!headless_test) { dropped = 1; break; }
    }
    /* Record the incoming pose, not the repaired pose. */
    submit_diag(m, d, have_pose ? &original : NULL, incoming_match, had_default, repaired, dropped);
    if (dropped) d->LayerCount = 0;
}

/* ---------------------------------------------------------------- the functions */

/* One VrApi instance per process, as on a Gear VR/Go (the system driver kept it): OVRPlugin 1.46 initializes in
 * PreInitialize and again when VR starts. Re-creating the OpenXR instance made the loader unload the runtime while
 * another thread still ran in it (SIGSEGV in UnityMain, Spunky Dungeon), so later calls reuse the first. */
static int vrapi_initialized;
static uint32_t app_api; /* the app's VrApi as major << 16 | minor (1.0.4.5 -> 0x00004, 1.1.31.0 -> 0x1001f) */

/* the app's input structs have the fields added in VrApi 1.1.<minor> (they end before them in older apps: writing
 * them overwrote AFFECTED's stack, VrApi 1.0.4) */
static int api_has(uint32_t minor) { return app_api >= (1u << 16 | minor); }

/* A Quest game (the conversion writes assets/fp_a32_headset.txt = "quest" for apps that require 6DoF head tracking,
 * e.g. Sports Scramble's Santa Cruz build): its OVRPlugin reads two Touch controllers, so the Frame's controllers
 * are passed through as they are instead of the Gear VR Controller below. A32_TOUCH=1/0 overrides it. */
static int quest_touch;

extern __typeof__(AAssetManager_fromJava) AAssetManager_fromJava __attribute__((weak));
extern __typeof__(AAssetManager_open) AAssetManager_open __attribute__((weak));
extern __typeof__(AAsset_read) AAsset_read __attribute__((weak));
extern __typeof__(AAsset_close) AAsset_close __attribute__((weak));

static void load_headset(JNIEnv *env, jobject act)
{
    const char *force = getenv("A32_TOUCH");
    if (force) {
        quest_touch = atoi(force) != 0;
    } else if (env && act && AAssetManager_fromJava && AAssetManager_open) {
        jclass k = (*env)->GetObjectClass(env, act);
        jmethodID mid = k ? (*env)->GetMethodID(env, k, "getAssets", "()Landroid/content/res/AssetManager;") : NULL;
        jobject jam = mid ? (*env)->CallObjectMethod(env, act, mid) : NULL;
        if ((*env)->ExceptionCheck(env)) (*env)->ExceptionClear(env);
        AAssetManager *am = jam ? AAssetManager_fromJava(env, jam) : NULL;
        AAsset *a = am ? AAssetManager_open(am, "fp_a32_headset.txt", AASSET_MODE_BUFFER) : NULL;
        char buf[16] = {0};
        if (a) {
            AAsset_read(a, buf, sizeof buf - 1);
            AAsset_close(a);
        }
        quest_touch = strncmp(buf, "quest", 5) == 0;
        if (jam) (*env)->DeleteLocalRef(env, jam);
        if (k) (*env)->DeleteLocalRef(env, k);
    }
    bridge_log(ANDROID_LOG_INFO, quest_touch ? "controllers: a Quest game, the Frame's controllers as Touch controllers"
                                             : "controllers: a Gear VR / Go game, the Frame's right controller as its remote");
}

void imp_vrapi_Initialize(a32_cpu *c, argreader *R)
{
    uint32_t p = rd32(R);
    if (!bridge() || !p) {
        ret32(c, (uint32_t)-1);
        return;
    }
    if (vrapi_initialized) {
        bridge_log(ANDROID_LOG_INFO, "vrapi_Initialize again: the instance is kept");
        ret32(c, 0);
        return;
    }
    init64 in = {1, (int32_t)ld32(p + 4), 1, 50, 0, (int32_t)ld32(p + 20), java_of(p + 24)};
    if (!activity && in.Java.ActivityObject && in.Java.Env)
        activity = (*in.Java.Env)->NewGlobalRef(in.Java.Env, in.Java.ActivityObject);
    load_headset(in.Java.Env, in.Java.ActivityObject);
    int r = B.Initialize(&in);
    if (r == 0) vrapi_initialized = 1;
    app_api = ld32(p + 8) << 16 | (ld32(p + 12) & 0xffff);
    bridge_log(ANDROID_LOG_INFO, "vrapi_Initialize(app VrApi %u.%u.%u, graphics 0x%x) -> %d", ld32(p + 8), ld32(p + 12),
               ld32(p + 16), ld32(p + 20), r);
    ret32(c, (uint32_t)r);
}

/* kept until the process ends (see vrapi_Initialize) */
void imp_vrapi_Shutdown(a32_cpu *c, argreader *R) {}

void imp_vrapi_GetVersionString(a32_cpu *c, argreader *R)
{
    ret32(c, guest_cstr("1.5.0 (FramePort a32 bridge)"));
}

void imp_vrapi_GetTimeInSeconds(a32_cpu *c, argreader *R)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    retd(c, bridge() && B.GetTimeInSeconds ? B.GetTimeInSeconds() : ts.tv_sec + ts.tv_nsec * 1e-9);
}

void imp_vrapi_GetSystemPropertyInt(a32_cpu *c, argreader *R)
{
    uint32_t jp = rd32(R);
    int prop = (int)rd32(R);
    j64 j = java_of(jp);
    int v = bridge() && B.GetSystemPropertyInt ? B.GetSystemPropertyInt(&j, prop) : 0;
    static int seen[256]; /* once per property: some games ask every frame */
    if (prop < 0 || prop >= 256 || !seen[prop]++) bridge_log(ANDROID_LOG_INFO, "vrapi_GetSystemPropertyInt(%d) -> %d", prop, v);
    ret32(c, (uint32_t)v);
}

const char *g_lib_dir;

/* a per-game setting of the bridge (fp.a32.<key> in lib/<abi>/libfp_a32_props.so, written by a game patch), or NULL.
 * The file is read once; the guest runtime reads the same file for its property answers (guest/compat.c). */
static const char *game_setting(const char *key)
{
    static char lines[16][96];
    static int n = -1;
    if (n < 0) {
        n = 0;
        char path[PATH_MAX];
        FILE *f = g_lib_dir ? (snprintf(path, sizeof path, "%s/libfp_a32_props.so", g_lib_dir), fopen(path, "re")) : NULL;
        while (f && n < 16 && fgets(lines[n], sizeof lines[n], f)) {
            lines[n][strcspn(lines[n], "\r\n")] = 0;
            if (!strncmp(lines[n], "fp.a32.", 7) && strchr(lines[n], '=')) n++;
        }
        if (f) fclose(f);
    }
    size_t k = strlen(key);
    for (int i = 0; i < n; i++)
        if (!strncmp(lines[i] + 7, key, k) && lines[i][7 + k] == '=') return lines[i] + 8 + k;
    return NULL;
}

void imp_vrapi_GetSystemPropertyFloat(a32_cpu *c, argreader *R)
{
    uint32_t jp = rd32(R);
    int prop = (int)rd32(R);
    j64 j = java_of(jp);
    float v = bridge() && B.GetSystemPropertyFloat ? B.GetSystemPropertyFloat(&j, prop) : 0.0f;
    /* VRAPI_SYS_PROP_BACK_BUTTON_SHORTPRESS_TIME: the 64-bit bridge answers 0, so a game that times its back button
     * against it never sees a short press. Per game (fp.a32.back_short_press, Oculus' runtime: 0.25 s): Smash Hit VR
     * Remastered's pause */
    const char *sp = prop == 13 ? game_setting("back_short_press") : NULL;
    if (sp && v <= 0) v = strtof(sp, NULL);
    bridge_log(ANDROID_LOG_INFO, "vrapi_GetSystemPropertyFloat(%d) -> %g", prop, (double)v);
    retf(c, v);
}

void imp_vrapi_GetSystemPropertyString(a32_cpu *c, argreader *R)
{
    rd32(R);
    int prop = (int)rd32(R);
    ret32(c, guest_cstr(prop == 15 /* VRAPI_SYS_PROP_EXT_SDCARD_PATH */ ? "/sdcard" : ""));
}

void imp_vrapi_GetSystemStatusInt(a32_cpu *c, argreader *R)
{
    stat(S_STATUS);
    uint32_t jp = rd32(R);
    int st = (int)rd32(R);
    j64 j = java_of(jp);
    int v = bridge() && B.GetSystemStatusInt ? B.GetSystemStatusInt(&j, st) : 0;
    static int seen[64];
    if (st >= 0 && st < 64 && seen[st]++ == 0) bridge_log(ANDROID_LOG_INFO, "vrapi_GetSystemStatusInt(%d) -> %d", st, v);
    ret32(c, (uint32_t)v);
}

void imp_vrapi_GetSystemStatusFloat(a32_cpu *c, argreader *R) { retf(c, 0.0f); }

void imp_vrapi_EnterVrMode(a32_cpu *c, argreader *R)
{
    uint32_t p = rd32(R);
    if (!bridge() || !p) {
        ret32(c, 0);
        return;
    }
    /* ovrModeParms (32-bit): Type, Flags, Java (12), pad, Display, WindowSurface, ShareContext (u64 each) */
    mode64 m = {2, ld32(p + 4), java_of(p + 8), (uint64_t)(uintptr_t)h2ptr((uint32_t)ld64(p + 24)),
                (uint64_t)(uintptr_t)h2ptr((uint32_t)ld64(p + 32)), (uint64_t)(uintptr_t)h2ptr((uint32_t)ld64(p + 40))};
    bridge_log(ANDROID_LOG_INFO, "vrapi_EnterVrMode: display 0x%llx -> %p, window 0x%llx -> %p, context 0x%llx -> %p",
               (unsigned long long)ld64(p + 24), (void *)(uintptr_t)m.Display, (unsigned long long)ld64(p + 32),
               (void *)(uintptr_t)m.WindowSurface, (unsigned long long)ld64(p + 40), (void *)(uintptr_t)m.ShareContext);
    {
        void *egl = dlopen("libEGL.so", RTLD_NOW);
        unsigned (*query)(void *, void *, int, int *) = egl ? dlsym(egl, "eglQueryContext") : NULL;
        int (*error)(void) = egl ? dlsym(egl, "eglGetError") : NULL;
        void *(*current)(void) = egl ? dlsym(egl, "eglGetCurrentContext") : NULL;
        void *(*current_dpy)(void) = egl ? dlsym(egl, "eglGetCurrentDisplay") : NULL;
        int id = -1;
        unsigned ok = query ? query((void *)(uintptr_t)m.Display, (void *)(uintptr_t)m.ShareContext, 0x3028, &id) : 0;
        bridge_log(ANDROID_LOG_INFO, "EnterVrMode: eglQueryContext(CONFIG_ID) ok %u id %d error 0x%x; current %p on %p", ok,
                   id, error ? error() : 0, current ? current() : NULL, current_dpy ? current_dpy() : NULL);
    }
    tracking_reset();
    void *mobile = B.EnterVrMode(&m);
    bridge_log(ANDROID_LOG_INFO, "vrapi_EnterVrMode(flags 0x%x) -> %p", m.Flags, mobile);
    if (mobile && quest_touch) bridge_log(ANDROID_LOG_INFO, "controllers: no touchpad/back events (the game reads Touch)");
    if (mobile && !quest_touch) input_start(mobile, B.EnumerateInputDevices, B.GetInputDeviceCapabilities, B.GetCurrentInputState, activity);
    ret32(c, ptr2h(mobile));
}

void imp_vrapi_LeaveVrMode(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    guest_backtrace(c, "vrapi_LeaveVrMode"); /* games that leave VR by themselves: where from */
    tracking_reset();
    input_stop();
    if (bridge() && m) B.LeaveVrMode(m);
}

void imp_vrapi_GetPredictedDisplayTime(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    int64_t index = (int64_t)rd64(R);
    stat(S_DISPLAY_TIME);
    last_frame_index = index;
    last_display_time = bridge() && m ? B.GetPredictedDisplayTime(m, index) : 0.0;
    display_record(m, index, last_display_time);
    retd(c, last_display_time);
}

/* ovrTracking (104 bytes) is returned through a hidden pointer (r0); it is the start of ovrTracking2 */
void imp_vrapi_GetPredictedTracking(a32_cpu *c, argreader *R)
{
    uint32_t out = rd32(R);
    void *m = h2ptr(rd32(R));
    double t = rdd(R);
    stat(S_TRACK);
    tracking2 tr = tracking_of(m, t);
    if (out) memcpy(g2p(out), &tr, 104);
    ret32(c, out);
}

void imp_vrapi_RecenterPose(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    tracking_reset();
    if (bridge() && m && B.RecenterPose) B.RecenterPose(m);
}

static void create_chain(a32_cpu *c, argreader *R, int buffered_flag)
{
    int32_t type = (int32_t)rd32(R), format = (int32_t)rd32(R);
    int w = (int)rd32(R), h = (int)rd32(R), levels = (int)rd32(R), last = (int)rd32(R);
    /* vrapi_CreateTextureSwapChain's last argument is "buffered" (3 images), CreateTextureSwapChain2's a count */
    int count = buffered_flag ? (last ? 3 : 1) : last;
    if (w <= 0 || h <= 0) {
        /* an empty chain for the app's own textures (vrapi_SetTextureSwapChainHandle) */
        wrap *wr = calloc(1, sizeof *wr);
        wr->magic = WRAP_MAGIC;
        wr->type = type, wr->format = format, wr->count = count < 1 ? 1 : count > 8 ? 8 : count;
        ret32(c, ptr2h(wr));
        return;
    }
    void *ch = bridge() && B.CreateTextureSwapChain2 ? B.CreateTextureSwapChain2(type, format, w, h, levels, count) : NULL;
    bridge_log(ANDROID_LOG_INFO, "swap chain %dx%d type %d format %d levels %d x%d -> %p", w, h, type, format, levels,
               count, ch);
    ret32(c, ptr2h(ch));
}

void imp_vrapi_CreateTextureSwapChain(a32_cpu *c, argreader *R) { create_chain(c, R, 1); }
void imp_vrapi_CreateTextureSwapChain2(a32_cpu *c, argreader *R) { create_chain(c, R, 0); }

void imp_vrapi_DestroyTextureSwapChain(a32_cpu *c, argreader *R)
{
    uint32_t h = rd32(R);
    if (h <= DEFAULT_SWAPCHAIN_MAX || !bridge()) return;
    wrap *w = as_wrap(h2ptr(h));
    if (w) {
        if (w->real) B.DestroyTextureSwapChain(w->real);
        w->magic = 0;
        free(w);
        return;
    }
    B.DestroyTextureSwapChain(h2ptr(h));
}

void imp_vrapi_GetTextureSwapChainLength(a32_cpu *c, argreader *R)
{
    uint32_t h = rd32(R);
    wrap *w = h > DEFAULT_SWAPCHAIN_MAX ? as_wrap(h2ptr(h)) : NULL;
    ret32(c, w ? (uint32_t)w->count : h > DEFAULT_SWAPCHAIN_MAX && bridge() ? (uint32_t)B.GetTextureSwapChainLength(h2ptr(h)) : 0);
}

void imp_vrapi_GetTextureSwapChainHandle(a32_cpu *c, argreader *R)
{
    uint32_t h = rd32(R);
    int index = (int)rd32(R);
    wrap *w = h > DEFAULT_SWAPCHAIN_MAX ? as_wrap(h2ptr(h)) : NULL;
    if (w) ret32(c, index >= 0 && index < w->count ? w->tex[index] : 0);
    else ret32(c, h > DEFAULT_SWAPCHAIN_MAX && bridge() ? B.GetTextureSwapChainHandle(h2ptr(h), index) : 0);
}

void imp_vrapi_SetTextureSwapChainHandle(a32_cpu *c, argreader *R)
{
    uint32_t h = rd32(R);
    int index = (int)rd32(R);
    unsigned tex = rd32(R);
    wrap *w = h > DEFAULT_SWAPCHAIN_MAX ? as_wrap(h2ptr(h)) : NULL;
    static int logged;
    if (logged++ < 12) bridge_log(ANDROID_LOG_INFO, "vrapi_SetTextureSwapChainHandle(0x%x%s, %d, %u)", h, w ? " wrapped" : "", index, tex);
    if (w && index >= 0 && index < w->count) w->tex[index] = tex;
    else {
        static int once;
        if (!once++) bridge_log(ANDROID_LOG_WARN, "vrapi_SetTextureSwapChainHandle on a chain the bridge made (ignored)");
    }
}

void imp_vrapi_SubmitFrame(a32_cpu *c, argreader *R)
{
    uint32_t mh = rd32(R);
    void *m = h2ptr(mh);
    uint32_t fp = rd32(R);
    stat(S_SUBMIT);
    if (!bridge() || !m || !fp) {
        static int bad;
        if (bad++ < 5) bridge_log(ANDROID_LOG_WARN, "vrapi_SubmitFrame(ovr 0x%x -> %p, parms 0x%x) skipped", mh, m, fp);
        return;
    }
    projection2 layers[FP_MAX_LAYERS];
    const header2 *list[FP_MAX_LAYERS];
    const fp_layout *F = ld32(fp) == 3 ? &FP_15 : &FP_104;
    static int announced;
    if (!announced++) bridge_log(ANDROID_LOG_INFO, "ovrFrameParms type 0x%x: %s layout", ld32(fp), F == &FP_15 ? "VrApi 1.5" : "VrApi 1.0.4");
    uint32_t n = 0, count = ld32(fp + F->count);
    if (count > FP_MAX_LAYERS) count = FP_MAX_LAYERS;
    static int frames_logged;
    if (frames_logged < 3 || (frames_logged < 600 && frames_logged % 200 == 0)) {
        for (uint32_t k = 0; k < count; k++) {
            uint32_t L = fp + F->layers + k * FP_LAYER_SIZE;
            uint32_t c0 = ld32(L + FT_COLOR), c1 = ld32(L + FL_TEXTURE_SIZE + FT_COLOR);
            bridge_log(ANDROID_LOG_INFO, "frame %llu layer %u/%u: chains 0x%x%s 0x%x%s index %u %u flags 0x%x blend %u/%u",
                       (unsigned long long)ld64(fp + F->frame_index), k, count, c0,
                       c0 > DEFAULT_SWAPCHAIN_MAX && as_wrap(h2ptr(c0)) ? "(w)" : "", c1,
                       c1 > DEFAULT_SWAPCHAIN_MAX && as_wrap(h2ptr(c1)) ? "(w)" : "", ld32(L + FT_INDEX),
                       ld32(L + FL_TEXTURE_SIZE + FT_INDEX), ld32(L + FL_FLAGS), ld32(L + FL_SRC_BLEND), ld32(L + FL_DST_BLEND));
        }
    }
    frames_logged++;
    for (uint32_t k = 0; k < count; k++) {
        uint32_t L = fp + F->layers + k * FP_LAYER_SIZE;
        uint32_t c0 = ld32(L + FT_COLOR), c1 = ld32(L + FL_TEXTURE_SIZE + FT_COLOR);
        if (c0 <= DEFAULT_SWAPCHAIN_MAX) continue; /* empty, black or the loading icon */
        projection2 *p = &layers[n];
        memset(p, 0, sizeof *p);
        p->Header.Type = 1; /* VRAPI_LAYER_TYPE_PROJECTION2 */
        p->Header.Flags = ld32(L + FL_FLAGS);
        float scale;
        memcpy(&scale, g2p(L + FL_COLOR_SCALE), 4);
        if (scale == 0) scale = 1;
        p->Header.ColorScale[0] = p->Header.ColorScale[1] = p->Header.ColorScale[2] = p->Header.ColorScale[3] = scale;
        p->Header.SrcBlend = (int32_t)ld32(L + FL_SRC_BLEND);
        p->Header.DstBlend = (int32_t)ld32(L + FL_DST_BLEND);
        memcpy(&p->HeadPose, g2p(L + FT_HEAD_POSE), sizeof p->HeadPose);
        for (int e = 0; e < 2; e++) {
            uint32_t T = L + (uint32_t)e * FL_TEXTURE_SIZE;
            uint32_t ch = e ? (c1 > DEFAULT_SWAPCHAIN_MAX ? c1 : c0) : c0;
            if (e && c1 <= DEFAULT_SWAPCHAIN_MAX) T = L; /* one texture for both eyes */
            p->Textures[e].ColorSwapChain = chain(ch);
            p->Textures[e].SwapChainIndex = (int32_t)ld32(T + FT_INDEX);
            wrap *w = as_wrap(p->Textures[e].ColorSwapChain);
            if (w) {
                /* both eyes may show one wrapped texture: copy it once */
                if (e && ch == c0 && T == L) p->Textures[1].ColorSwapChain = p->Textures[0].ColorSwapChain,
                                              p->Textures[1].SwapChainIndex = p->Textures[0].SwapChainIndex;
                else p->Textures[e].ColorSwapChain = wrap_resolve(w, p->Textures[e].SwapChainIndex,
                                                                  &p->Textures[e].SwapChainIndex);
            }
            memcpy(p->Textures[e].TexCoordsFromTanAngles, g2p(T + FT_TEXCOORDS), 64);
            memcpy(p->Textures[e].TextureRect, g2p(T + FT_RECT), 16);
        }
        if (!p->Textures[0].ColorSwapChain || !p->Textures[1].ColorSwapChain) continue;
        list[n++] = &p->Header;
    }
    if (!n) stat(S_SUBMIT_EMPTY);
    submit2 d;
    memset(&d, 0, sizeof d);
    d.Flags = ld32(fp + F->flags) & 2; /* VRAPI_FRAME_FLAG_FLUSH: the only one the bridge takes */
    d.SwapInterval = 1;
    d.FrameIndex = ld64(fp + F->frame_index);
    if (!d.FrameIndex) d.FrameIndex = (uint64_t)last_frame_index; /* not filled in by OVRPlugin 1.12 */
    d.DisplayTime = B.GetPredictedDisplayTime(m, (int64_t)d.FrameIndex);
    d.LayerCount = n;
    d.Layers = list;
    submit_prepare(m, &d);
    int r = B.SubmitFrame2(m, &d);
    static int fails;
    if (r && fails++ < 10) bridge_log(ANDROID_LOG_WARN, "vrapi_SubmitFrame: frame %llu, %u layers -> %d",
                                      (unsigned long long)d.FrameIndex, n, r);
}

/* ---------------------------------------------------------------- input: the Gear VR Controller */

/* The game sees one Gear VR Controller (ovrControllerType_TrackedRemote), made from the Frame's right controller:
 *   index trigger -> the remote's trigger (ovrButton_A)        stick -> its touchpad (touched + position)
 *   stick click, A -> touchpad click (ovrButton_Enter)          B -> back (ovrButton_Back)
 *   the controller's pose -> the remote's orientation (vrapi_GetInputTrackingState)
 * VrApi 1.5 layouts (32-bit = 64-bit here): caps header {Type, DeviceID}; tracked remote caps + ControllerCaps,
 * ButtonCaps, TrackpadMaxX/Y (u16), TrackpadSizeX/Y; state header {Type, pad, double Time}; tracked remote state +
 * Buttons, TrackpadStatus, TrackpadPosition (x, y), battery, recenter count. */
#define REMOTE_ID 0x52454d31u /* the guest's device ID for it */
#define TRACKED_REMOTE 4
#define RB_A 0x00000001u
#define RB_B 0x00000002u
#define RB_RTHUMB 0x00000004u
#define RB_LTHUMB 0x00000400u
#define TURN_PULSE 0.06   /* s: one turn's click at the touchpad's edge */
#define TURN_REPEAT 0.35  /* s: the next turn while the right stick stays pushed */
#define RB_ENTER 0x00100000u
#define RB_BACK 0x00200000u
#define TRACKPAD_MAX 320

int a32_remote_in_use; /* input.c: once the game reads the remote, the right controller isn't sent as touch */

typedef struct { int32_t Type; uint32_t DeviceID; } caps_header;
typedef struct {
    caps_header Header;
    uint32_t ControllerCapabilities, ButtonCapabilities;
    uint16_t TrackpadMaxX, TrackpadMaxY;
    float TrackpadSizeX, TrackpadSizeY;
    uint32_t HapticSamplesMax, HapticSampleDurationMS, TouchCapabilities, Reserved4, Reserved5;
} remote_caps64;
typedef struct {
    int32_t ControllerType;
    double TimeInSeconds;
    uint32_t Buttons, TrackpadStatus;
    float TrackpadPosition[2];
    uint8_t Battery, RecenterCount;
    uint16_t Reserved;
    float IndexTrigger, GripTrigger;
    uint32_t Touches, Reserved5a;
    float Joystick[2], JoystickNoDeadZone[2];
} remote_state64;

/* the bridge's device ID of the Frame's right controller, 0xffffffff if none */
/* the bridge's Touch controller for one hand (caps bit 4 left, 8 right) */
static uint32_t hand_controller(void *m, uint32_t hand)
{
    int (*en)(void *, uint32_t, caps_header *) = B.EnumerateInputDevices;
    int (*caps)(void *, caps_header *) = B.GetInputDeviceCapabilities;
    if (!en || !caps) return 0xffffffffu;
    for (uint32_t i = 0; i < 4; i++) {
        caps_header h = {0, 0};
        if (en(m, i, &h) < 0) break;
        if (h.Type != TRACKED_REMOTE) continue;
        remote_caps64 rc;
        memset(&rc, 0, sizeof rc);
        rc.Header = h;
        if (caps(m, &rc.Header) >= 0 && (rc.ControllerCapabilities & hand)) return h.DeviceID;
    }
    return 0xffffffffu;
}

static uint32_t right_controller(void *m) { return hand_controller(m, 8u); }

void imp_vrapi_EnumerateInputDevices(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    uint32_t index = rd32(R), out = rd32(R);
    if (quest_touch) { /* the index-th Touch controller (the bridge's other device types have other structs) */
        int (*en)(void *, uint32_t, caps_header *) = B.EnumerateInputDevices;
        uint32_t n = 0;
        for (uint32_t i = 0; bridge() && m && en && i < 8; i++) {
            caps_header h = {0, 0};
            if (en(m, i, &h) < 0) break;
            if (h.Type != TRACKED_REMOTE || n++ != index) continue;
            st32(out, TRACKED_REMOTE);
            st32(out + 4, h.DeviceID);
            ret32(c, 0);
            return;
        }
        ret32(c, (uint32_t)-1);
        return;
    }
    if (!bridge() || !m || index != 0 || right_controller(m) == 0xffffffffu) {
        ret32(c, (uint32_t)-1);
        return;
    }
    st32(out, TRACKED_REMOTE);
    st32(out + 4, REMOTE_ID);
    if (!a32_remote_in_use++) bridge_log(ANDROID_LOG_INFO, "the game uses the Gear VR Controller (Frame right controller)");
    ret32(c, 0);
}

void imp_vrapi_GetInputDeviceCapabilities(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    uint32_t p = rd32(R);
    if (quest_touch) { /* the bridge's caps, only as far as the app's struct goes */
        int (*caps)(void *, caps_header *) = B.GetInputDeviceCapabilities;
        remote_caps64 rc;
        memset(&rc, 0, sizeof rc);
        rc.Header.Type = (int32_t)ld32(p), rc.Header.DeviceID = ld32(p + 4);
        int r = bridge() && m && caps && rc.Header.Type == TRACKED_REMOTE ? caps(m, &rc.Header) : -1;
        if (r >= 0) memcpy(g2p(p), &rc, api_has(15) ? 40 : 28); /* HapticSamplesMax.. TouchCapabilities: 1.1.15 */
        ret32(c, (uint32_t)r);
        return;
    }
    if (ld32(p) != TRACKED_REMOTE || ld32(p + 4) != REMOTE_ID) {
        ret32(c, (uint32_t)-1);
        return;
    }
    /* orientation tracking, right hand, the Oculus Go Controller, a trackpad (OVRPlugin reads the touchpad only with it) */
    st32(p + 8, 0x1u | 0x8u | 0x10u | 0x1000u);
    st32(p + 12, RB_A | RB_ENTER | RB_BACK);
    st16(p + 16, TRACKPAD_MAX);
    st16(p + 18, TRACKPAD_MAX);
    float size = 0.04f;
    memcpy(g2p(p + 20), &size, 4);
    memcpy(g2p(p + 24), &size, 4);
    if (api_has(15)) st32(p + 36, 0x10u | 0x40u); /* TouchCapabilities: trackpad, index trigger */
    ret32(c, 0);
}

void imp_vrapi_GetCurrentInputState(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    uint32_t id = rd32(R), out = rd32(R);
    if (quest_touch) {
        remote_state64 q;
        memset(&q, 0, sizeof q);
        q.ControllerType = TRACKED_REMOTE; /* the bridge refuses queries of any other type */
        int (*qs)(void *, uint32_t, remote_state64 *) = B.GetCurrentInputState;
        int r = bridge() && m && qs && ld32(out) == TRACKED_REMOTE ? qs(m, id, &q) : -1;
        if (r >= 0) {
            /* the struct grew with VrApi: triggers 1.1.13, touches 1.1.15, sticks 1.1.16 */
            memcpy(g2p(out + 8), (char *)&q + 8, 28);
            if (api_has(13)) memcpy(g2p(out + 36), &q.IndexTrigger, 8);
            if (api_has(15)) memcpy(g2p(out + 44), &q.Touches, 8);
            if (api_has(16)) memcpy(g2p(out + 52), q.Joystick, 16);
        }
        ret32(c, (uint32_t)r);
        return;
    }
    uint32_t dev = bridge() && m && id == REMOTE_ID ? right_controller(m) : 0xffffffffu;
    remote_state64 st;
    memset(&st, 0, sizeof st);
    st.ControllerType = TRACKED_REMOTE;
    int (*state)(void *, uint32_t, remote_state64 *) = B.GetCurrentInputState;
    if (dev == 0xffffffffu || !state || state(m, dev, &st) < 0) {
        ret32(c, (uint32_t)-1);
        return;
    }
    /* the left stick walks and strafes (touch position), the right stick only turns: Go games turn on a click of
     * the touchpad's left/right edge (OVRInput's DpadLeft/Right), but a thumb there also strafes, so a turn is a
     * short click pulse at the edge (TURN_PULSE), repeated every TURN_REPEAT while the stick stays pushed */
    remote_state64 left;
    memset(&left, 0, sizeof left);
    left.ControllerType = TRACKED_REMOTE; /* the bridge refuses queries of any other type */
    uint32_t ldev = hand_controller(m, 4u);
    if (ldev == 0xffffffffu || state(m, ldev, &left) < 0) memset(left.Joystick, 0, sizeof left.Joystick);
    uint32_t buttons = 0;
    if (st.IndexTrigger > 0.5f) buttons |= RB_A;
    if (st.Buttons & (RB_RTHUMB | RB_A) || left.Buttons & RB_LTHUMB) buttons |= RB_ENTER;
    if (st.Buttons & RB_B) buttons |= RB_BACK;
    float x = left.Joystick[0], y = left.Joystick[1], turn = st.Joystick[0];
    if (x * x + y * y < 0.15f * 0.15f) x = y = 0; /* sticks at rest aren't exactly 0 */
    static double turn_until, next_turn;
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    double now = ts.tv_sec + ts.tv_nsec * 1e-9;
    if (fabsf(turn) > 0.6f) {
        if (now >= next_turn) {
            turn_until = now + TURN_PULSE;
            next_turn = now + TURN_REPEAT;
        }
    } else if (fabsf(turn) < 0.3f) {
        next_turn = 0; /* back to the middle: the next push turns at once */
    }
    if (now < turn_until) { /* the click at the edge, alone */
        buttons |= RB_ENTER;
        x = turn > 0 ? 1.0f : turn < 0 ? -1.0f : x;
        y = 0;
    }
    int touched = x != 0 || y != 0 || (buttons & RB_ENTER);
    /* the touchpad's origin is its top-left corner: stick forward = the top edge */
    float px = (x + 1) * 0.5f * TRACKPAD_MAX, py = (1 - (y + 1) * 0.5f) * TRACKPAD_MAX;
    st32(out, TRACKED_REMOTE);
    double t = st.TimeInSeconds;
    memcpy(g2p(out + 8), &t, 8);
    st32(out + 16, buttons);
    st32(out + 20, touched ? 1 : 0);
    memcpy(g2p(out + 24), &px, 4);
    memcpy(g2p(out + 28), &py, 4);
    st8(out + 32, 100);
    st8(out + 33, 0);
    /* trigger value (VrApi 1.1.13+) and touches (1.1.15+) */
    if (api_has(13)) memcpy(g2p(out + 36), &st.IndexTrigger, 4);
    if (api_has(15)) st32(out + 44, (touched ? 0x10u /* ovrTouch_TrackPad */ : 0) | (st.IndexTrigger > 0.05f ? 0x40u : 0));
    ret32(c, 0);
}

/* Oculus' 1.1.x loader also exports vrapi_GetCurrentInputState2, the same call (both are trampolines into one runtime
 * entry); Smash Hit VR Remastered's patched libvrapi.so resolves it next to vrapi_GetCurrentInputState */
void imp_vrapi_GetCurrentInputState2(a32_cpu *c, argreader *R) { imp_vrapi_GetCurrentInputState(c, R); }

/* (ovr, deviceID, double time, ovrTracking *): the double takes r2:r3, the pointer is on the stack */
void imp_vrapi_GetInputTrackingState(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    uint32_t id = rd32(R);
    double t = rdd(R);
    uint32_t out = rd32(R);
    uint32_t dev = !bridge() || !m ? 0xffffffffu : quest_touch ? id : id == REMOTE_ID ? right_controller(m) : 0xffffffffu;
    if (dev == 0xffffffffu || !B.GetInputTrackingState || !out) {
        ret32(c, (uint32_t)-1);
        return;
    }
    static uint8_t tr[104];
    memset(tr, 0, sizeof tr);
    int r = B.GetInputTrackingState(m, dev, t, tr);
    if (r >= 0) memcpy(g2p(out), tr, 104); /* ovrTracking: the same layout in both ABIs */
    ret32(c, (uint32_t)r);
}

void imp_vrapi_RecenterInputPose(a32_cpu *c, argreader *R) {}
void imp_vrapi_SetRemoteEmulation(a32_cpu *c, argreader *R) { ret32(c, 0); }

void imp_vrapi_SetPropertyInt(a32_cpu *c, argreader *R)
{
    uint32_t jp = rd32(R);
    int prop = (int)rd32(R), value = (int)rd32(R);
    j64 j = java_of(jp);
    if (bridge() && B.SetPropertyInt) B.SetPropertyInt(&j, prop, value);
}

void imp_vrapi_SetPropertyFloat(a32_cpu *c, argreader *R) {}
void imp_vrapi_GetPropertyInt(a32_cpu *c, argreader *R) { ret32(c, 0); }
void imp_vrapi_ShowSystemUI(a32_cpu *c, argreader *R) { ret32(c, 0); }
void imp_vrapi_ShowSystemUIWithExtra(a32_cpu *c, argreader *R) { ret32(c, 0); }

void imp_vrapi_ShowFatalError(a32_cpu *c, argreader *R)
{
    rd32(R);
    uint32_t title = rd32(R), msg = rd32(R);
    bridge_log(ANDROID_LOG_ERROR, "vrapi_ShowFatalError: %s: %s", title ? (const char *)g2p(title) : "",
               msg ? (const char *)g2p(msg) : "");
}

void imp_vrapi_ReturnToHome(a32_cpu *c, argreader *R) {}

/* the loader's own preference store: nothing stored, the default comes back */
void imp_ovr_GetLocalPreferenceValueForKey(a32_cpu *c, argreader *R)
{
    rd32(R);
    ret32(c, rd32(R));
}

void imp_ovr_SetLocalPreferenceValueForKey(a32_cpu *c, argreader *R) {}

/* ---------------------------------------------------------------- VrApi 1.2x-1.4x: vrapi_SubmitFrame2 and friends */

/* 32-bit layouts (VrApi 1.42's VrApi_Types.h asserts them): ovrLayerHeader2 36 bytes {Type, Flags, ColorScale[4],
 * SrcBlend, DstBlend, Reserved}; ovrLayerProjection2 312 {header, pad, HeadPose @40, Textures @136, 88 bytes each:
 * ColorSwapChain, SwapChainIndex, TexCoordsFromTanAngles @8, TextureRect @72}; ovrLayerCylinder2 440 (textures 152
 * bytes: + TextureMatrix @88); ovrSubmitFrameDescription2 40 {Flags, SwapInterval, FrameIndex @8, DisplayTime @16,
 * Pad, LayerCount @32, Layers @36}. */
#define L2_TYPE 0
#define L2_FLAGS 4
#define L2_COLOR_SCALE 8
#define L2_SRC_BLEND 24
#define L2_DST_BLEND 28
#define L2_HEAD_POSE 40
#define L2_TEXTURES 136
#define L2_PROJ_TEX 88
#define L2_CYL_TEX 152
#define LAYER_PROJECTION2 1
#define LAYER_CYLINDER2 3
#define LAYER_LOADING_ICON2 6
#define MAX_LAYERS2 16

typedef struct {
    header2 Header;
    pose64 HeadPose;
    struct {
        void *ColorSwapChain;
        int32_t SwapChainIndex;
        float TexCoordsFromTanAngles[16];
        float TextureRect[4];
        float TextureMatrix[16];
    } Textures[2];
} cylinder2;
_Static_assert(sizeof(cylinder2) == 456, "VrApi ABI");

static void header_of(uint32_t g, header2 *h)
{
    memset(h, 0, sizeof *h);
    h->Type = (int32_t)ld32(g + L2_TYPE);
    h->Flags = ld32(g + L2_FLAGS);
    memcpy(h->ColorScale, g2p(g + L2_COLOR_SCALE), 16);
    h->SrcBlend = (int32_t)ld32(g + L2_SRC_BLEND);
    h->DstBlend = (int32_t)ld32(g + L2_DST_BLEND);
}

/* a guest swap chain handle -> what the bridge takes (wrapped chains get their app texture copied in) */
static void *chain_for_bridge(uint32_t h, int32_t *index)
{
    void *p = chain(h);
    wrap *w = as_wrap(p);
    return w ? wrap_resolve(w, *index, index) : p;
}

void imp_vrapi_SubmitFrame2(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    uint32_t d32 = rd32(R);
    stat(S_SUBMIT);
    if (!bridge() || !m || !d32) {
        ret32(c, (uint32_t)-1005);
        return;
    }
    union { header2 h; projection2 p; cylinder2 cy; } layers[MAX_LAYERS2];
    const header2 *list[MAX_LAYERS2];
    uint32_t count = ld32(d32 + 32), arr = ld32(d32 + 36), n = 0;
    for (uint32_t k = 0; k < count && n < MAX_LAYERS2 && arr; k++) {
        uint32_t g = ld32(arr + 4 * k);
        if (!g) continue;
        int32_t type = (int32_t)ld32(g + L2_TYPE);
        if (type == LAYER_PROJECTION2) {
            projection2 *p = &layers[n].p;
            memset(p, 0, sizeof *p);
            header_of(g, &p->Header);
            memcpy(&p->HeadPose, g2p(g + L2_HEAD_POSE), sizeof p->HeadPose);
            uint32_t c0 = ld32(g + L2_TEXTURES), c1 = ld32(g + L2_TEXTURES + L2_PROJ_TEX);
            if (c0 <= DEFAULT_SWAPCHAIN_MAX || c1 <= DEFAULT_SWAPCHAIN_MAX) {
                /* vrapi_DefaultLayerBlackProjection2 (built-in black chain) or the loading icon's chain: nothing to
                 * show, and OpenXR's background is black already. The 64-bit bridge takes built-in chains only in
                 * an explicitly black (colour scale 0) layer, so the layer is left out here. */
                static int logged;
                if (!logged++)
                    bridge_log(ANDROID_LOG_INFO, "vrapi_SubmitFrame2: projection layer with VrApi's built-in chains "
                               "0x%x 0x%x (black / loading icon): left out", c0, c1);
                continue;
            }
            for (int e = 0; e < 2; e++) {
                uint32_t T = g + L2_TEXTURES + (uint32_t)e * L2_PROJ_TEX;
                p->Textures[e].SwapChainIndex = (int32_t)ld32(T + 4);
                p->Textures[e].ColorSwapChain = chain_for_bridge(ld32(T), &p->Textures[e].SwapChainIndex);
                memcpy(p->Textures[e].TexCoordsFromTanAngles, g2p(T + 8), 64);
                memcpy(p->Textures[e].TextureRect, g2p(T + 72), 16);
            }
            if (!p->Textures[0].ColorSwapChain || !p->Textures[1].ColorSwapChain) continue;
            if (!as_wrap(chain(ld32(g + L2_TEXTURES))) && gl_ready() && B.GetTextureSwapChainHandle)
                probe(B.GetTextureSwapChainHandle(p->Textures[0].ColorSwapChain, p->Textures[0].SwapChainIndex), 0, 0);
        } else if (type == LAYER_CYLINDER2) {
            cylinder2 *cy = &layers[n].cy;
            memset(cy, 0, sizeof *cy);
            header_of(g, &cy->Header);
            memcpy(&cy->HeadPose, g2p(g + L2_HEAD_POSE), sizeof cy->HeadPose);
            for (int e = 0; e < 2; e++) {
                uint32_t T = g + L2_TEXTURES + (uint32_t)e * L2_CYL_TEX;
                cy->Textures[e].SwapChainIndex = (int32_t)ld32(T + 4);
                cy->Textures[e].ColorSwapChain = chain_for_bridge(ld32(T), &cy->Textures[e].SwapChainIndex);
                memcpy(cy->Textures[e].TexCoordsFromTanAngles, g2p(T + 8), 64);
                memcpy(cy->Textures[e].TextureRect, g2p(T + 72), 16);
                memcpy(cy->Textures[e].TextureMatrix, g2p(T + 88), 64);
            }
            if ((uintptr_t)cy->Textures[0].ColorSwapChain <= DEFAULT_SWAPCHAIN_MAX) continue; /* none or built-in */
        } else if (type == LAYER_LOADING_ICON2) {
            header_of(g, &layers[n].h); /* the bridge shows nothing for it */
        } else {
            static int logged[16];
            if (type >= 0 && type < 16 && !logged[type]++)
                bridge_log(ANDROID_LOG_WARN, "vrapi_SubmitFrame2: layer type %d isn't supported (left out)", type);
            continue;
        }
        list[n] = &layers[n].h;
        n++;
    }
    submit2 d;
    memset(&d, 0, sizeof d);
    d.Flags = ld32(d32) & 2;
    d.SwapInterval = 1;
    d.FrameIndex = ld64(d32 + 8);
    memcpy(&d.DisplayTime, g2p(d32 + 16), 8);
    d.LayerCount = n;
    d.Layers = list;
    if (!n) stat(S_SUBMIT_EMPTY);
    submit_prepare(m, &d);
    int r = B.SubmitFrame2(m, &d);
    static int fails;
    if (r && fails++ < 10) bridge_log(ANDROID_LOG_WARN, "vrapi_SubmitFrame2: frame %llu, %u layers -> %d",
                                      (unsigned long long)d.FrameIndex, n, r);
    ret32(c, (uint32_t)r);
}

void imp_vrapi_CreateTextureSwapChain3(a32_cpu *c, argreader *R)
{
    int32_t type = (int32_t)rd32(R);
    int64_t format = (int64_t)rd64(R);
    int w = (int)rd32(R), h = (int)rd32(R), levels = (int)rd32(R), count = (int)rd32(R);
    /* GLES apps pass a GL internal format; the bridge takes those only through CreateTextureSwapChain2's VrApi
     * formats (its CreateTextureSwapChain3 is Vulkan only) */
    int vrformat = format == 0x8C43 ? 5 /* GL_SRGB8_ALPHA8: 8888_sRGB */ : format == 0x8058 ? 4 /* GL_RGBA8 */
                 : format == 0x881A ? 6 /* GL_RGBA16F */ : 0;
    void *ch = NULL;
    if (bridge() && vrformat && B.CreateTextureSwapChain2) ch = B.CreateTextureSwapChain2(type, vrformat, w, h, levels, count);
    else if (bridge() && B.CreateTextureSwapChain3) ch = B.CreateTextureSwapChain3(type, format, w, h, levels, count);
    bridge_log(ANDROID_LOG_INFO, "swap chain3 %dx%d type %d format 0x%llx levels %d x%d -> %p", w, h, type,
               (unsigned long long)format, levels, count, ch);
    ret32(c, ptr2h(ch));
}

/* ovrTracking2 (360 bytes, no pointers) through a hidden result pointer */
void imp_vrapi_GetPredictedTracking2(a32_cpu *c, argreader *R)
{
    uint32_t out = rd32(R);
    void *m = h2ptr(rd32(R));
    double t = rdd(R);
    stat(S_TRACK);
    tracking2 tr = tracking_of(m, t);
    if (out) memcpy(g2p(out), &tr, sizeof tr);
    ret32(c, out);
}

/* the bridge paces frames in vrapi_GetPredictedDisplayTime (its xrWaitFrame/xrBeginFrame) */
void imp_vrapi_WaitFrame(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    int64_t index = (int64_t)rd64(R);
    stat(S_WAIT);
    last_frame_index = index;
    if (bridge() && m) last_display_time = B.GetPredictedDisplayTime(m, index);
    display_record(m, index, last_display_time);
    ret32(c, 0);
}

void imp_vrapi_BeginFrame(a32_cpu *c, argreader *R)
{
    stat(S_BEGIN);
    ret32(c, 0);
}

void imp_vrapi_SetDisplayRefreshRate(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    float hz = rdf(R);
    ret32(c, bridge() && m && B.SetDisplayRefreshRate ? (uint32_t)B.SetDisplayRefreshRate(m, hz) : 0);
}

/* events have no pointers: the same layout in both ABIs */
void imp_vrapi_PollEvent(a32_cpu *c, argreader *R)
{
    uint32_t ev = rd32(R);
    ret32(c, bridge() && ev && B.PollEvent ? (uint32_t)B.PollEvent(g2p(ev)) : (uint32_t)-1005);
}

void imp_vrapi_GetSystemPropertyFloatArray(a32_cpu *c, argreader *R)
{
    uint32_t jp = rd32(R);
    int prop = (int)rd32(R);
    uint32_t values = rd32(R);
    int count = (int)rd32(R);
    j64 j = java_of(jp);
    ret32(c, bridge() && B.GetSystemPropertyFloatArray && values
                 ? (uint32_t)B.GetSystemPropertyFloatArray(&j, prop, g2p(values), count) : 0);
}

/* VrApi's spaces: 0 LOCAL (eye level), 1 LOCAL_FLOOR, 2 LOCAL_TILTED, 3 STAGE. The 64-bit bridge starts in LOCAL:
 * reporting 1 here told Quest builds they already had a floor-level origin, so they never asked for one and put the
 * player's eyes on the floor (Shadow Point). */
static int tracking_space = 0; /* VRAPI_TRACKING_SPACE_LOCAL */
static int floor_space(int space) { return space == 1 || space == 3; }

void imp_vrapi_SetTrackingSpace(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    int space = (int)rd32(R);
    int r = bridge() && m && B.SetTrackingSpace ? B.SetTrackingSpace(m, space) : 0;
    if (!r && tracking_space != space) { tracking_space = space; tracking_reset(); }
    bridge_log(ANDROID_LOG_INFO, "a32 SetTrackingSpace(%d) -> %d", space, r);
    ret32(c, (uint32_t)r);
}

/* Older OVRPlugin (Shadow Point 1.16) selects its origin with these APIs, not SetTrackingSpace.
 * Get returns ovrPosef via hidden r0. Set passes its 28-byte aggregate in r1-r3 then four stack words;
 * it has 4-byte alignment (reading doublewords would incorrectly skip r1). */
void imp_vrapi_GetTrackingTransform(a32_cpu *c, argreader *R)
{
    uint32_t out = rd32(R);
    void *m = h2ptr(rd32(R));
    int which = (int)rd32(R);
    posef64 pose = {{0, 0, 0, 1}, {0, 0, 0}};
    if (bridge() && m && B.GetTrackingTransform) pose = B.GetTrackingTransform(m, which);
    static unsigned logged[4];
    if (which >= 0 && which < 4 && logged[which]++ < 4)
        bridge_log(ANDROID_LOG_INFO, "a32 GetTrackingTransform(%d) -> q=%.3f,%.3f,%.3f,%.3f p=%.3f,%.3f,%.3f",
                   which, pose.Orientation[0], pose.Orientation[1], pose.Orientation[2], pose.Orientation[3],
                   pose.Position[0], pose.Position[1], pose.Position[2]);
    if (out) memcpy(g2p(out), &pose, sizeof pose);
    ret32(c, out);
}
void imp_vrapi_SetTrackingTransform(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    posef64 pose;
    for (int i = 0; i < 4; ++i) pose.Orientation[i] = rdf(R);
    for (int i = 0; i < 3; ++i) pose.Position[i] = rdf(R);
    tracking_reset();
    if (bridge() && m && B.SetTrackingTransform) B.SetTrackingTransform(m, pose);
    bridge_log(ANDROID_LOG_INFO, "a32 SetTrackingTransform: q=%.3f,%.3f,%.3f,%.3f p=%.3f,%.3f,%.3f",
               pose.Orientation[0], pose.Orientation[1], pose.Orientation[2], pose.Orientation[3],
               pose.Position[0], pose.Position[1], pose.Position[2]);
}

void imp_vrapi_GetTrackingSpace(a32_cpu *c, argreader *R)
{
    static unsigned logged;
    if (logged++ < 4) bridge_log(ANDROID_LOG_INFO, "a32 GetTrackingSpace -> %d", tracking_space);
    ret32(c, (uint32_t)tracking_space);
}

/* ovrPosef (28 bytes) through a hidden result pointer: the transform between the current space and `target`. The
 * eye-level (LOCAL) and floor (LOCAL_FLOOR / STAGE) origins differ by the standing eye height the 64-bit bridge also
 * uses when the runtime reports no stage floor (1.6 m); otherwise the spaces share their origin. Sign from the
 * headset (Shadow Point's floor-level camera rig): the identity put the eyes on the floor, -1.6 m put them 1.6 m
 * below it, so games apply this as the offset that lifts the floor-relative rig to eye level. */
void imp_vrapi_LocateTrackingSpace(a32_cpu *c, argreader *R)
{
    uint32_t out = rd32(R);
    rd32(R); /* ovrMobile* */
    int target = (int)rd32(R);
    float pose[7] = {0, 0, 0, 1, 0, 0, 0}; /* orientation x,y,z,w; position x,y,z */
    if (floor_space(target) && !floor_space(tracking_space)) pose[5] = 1.6f;
    else if (!floor_space(target) && floor_space(tracking_space)) pose[5] = -1.6f;
    static unsigned logged;
    if (logged++ < 4) bridge_log(ANDROID_LOG_INFO, "a32 LocateTrackingSpace(current=%d target=%d) -> y=%.3f",
                               tracking_space, target, pose[5]);
    if (out) memcpy(g2p(out), pose, sizeof pose);
    ret32(c, out);
}

/* no Guardian boundary is reported (the Frame's play area isn't exposed to VrApi apps) */
void imp_vrapi_GetBoundaryGeometry(a32_cpu *c, argreader *R) { ret32(c, (uint32_t)-1005); }
void imp_vrapi_GetBoundaryOrientedBoundingBox(a32_cpu *c, argreader *R) { ret32(c, (uint32_t)-1005); }
void imp_vrapi_TestPointIsInBoundary(a32_cpu *c, argreader *R) { ret32(c, (uint32_t)-1005); }
void imp_vrapi_GetBoundaryTriggerState(a32_cpu *c, argreader *R) { ret32(c, (uint32_t)-1005); }
void imp_vrapi_RequestBoundaryVisible(a32_cpu *c, argreader *R) { ret32(c, 0); }

void imp_vrapi_GetBoundaryVisible(a32_cpu *c, argreader *R)
{
    rd32(R);
    uint32_t out = rd32(R);
    if (out) st8(out, 0);
    ret32(c, 0);
}

/* the Gear VR/Go controllers had no vibration */
/* (ovr, deviceID, float intensity): Touch controllers only (a Gear VR remote has no motor) */
void imp_vrapi_SetHapticVibrationSimple(a32_cpu *c, argreader *R)
{
    void *m = h2ptr(rd32(R));
    uint32_t id = rd32(R);
    float v = rdf(R);
    ret32(c, quest_touch && bridge() && m && B.SetHapticVibrationSimple ? (uint32_t)B.SetHapticVibrationSimple(m, id, v) : 0);
}
void imp_vrapi_SetHapticVibrationBuffer(a32_cpu *c, argreader *R) { ret32(c, 0); }

void imp_vrapi_SetClockLevels(a32_cpu *c, argreader *R) { ret32(c, 0); }
void imp_vrapi_SetPerfThread(a32_cpu *c, argreader *R) { ret32(c, 0); }
void imp_vrapi_SetExtraLatencyMode(a32_cpu *c, argreader *R) { ret32(c, 0); }

/* not yet: Android surface swap chains (video layers) and Vulkan (32-bit games here use GLES) */
void imp_vrapi_CreateAndroidSurfaceSwapChain(a32_cpu *c, argreader *R) { ret32(c, 0); }
void imp_vrapi_CreateAndroidSurfaceSwapChain2(a32_cpu *c, argreader *R) { ret32(c, 0); }
void imp_vrapi_GetTextureSwapChainAndroidSurface(a32_cpu *c, argreader *R) { ret32(c, 0); }
void imp_vrapi_CreateSystemVulkan(a32_cpu *c, argreader *R) { ret32(c, (uint32_t)-1050); }
void imp_vrapi_DestroySystemVulkan(a32_cpu *c, argreader *R) {}
void imp_vrapi_GetInstanceExtensionsVulkan(a32_cpu *c, argreader *R) { ret32(c, (uint32_t)-1050); }
void imp_vrapi_GetDeviceExtensionsVulkan(a32_cpu *c, argreader *R) { ret32(c, (uint32_t)-1050); }
void imp_vrapi_GetTextureSwapChainBufferVulkan(a32_cpu *c, argreader *R) { ret32(c, 0); }
void imp_vrapi_GetTextureSwapChainBufferFoveationVulkan(a32_cpu *c, argreader *R) { ret32(c, (uint32_t)-1050); }

#ifdef A32B_TEST
#include "../test/vrapi_test.c"
#endif
