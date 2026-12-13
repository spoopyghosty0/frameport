// SPDX-License-Identifier: GPL-3.0-only
// Included by frame_adapter.c right after gl_state.c (GL_GUARDED calls these). srgb_twin_linear (per game, off by
// default; GitHub #603 Audica, #400 flycast, #747 SUPERHOT).
//
// The Frame's runtime refuses GL_RGBA8 swapchains; swapchain_fix creates them as GL_SRGB8_ALPHA8 instead. A game that
// asked for RGBA8 writes gamma-encoded colours (Unity in Gamma colour space), but GL ES encodes every write into an
// sRGB image once more (sRGB write is on by default), so the compositor gets them encoded twice: colours washed out.
// With the setting, sRGB write is turned off (GL_EXT_sRGB_write_control, glDisable(GL_FRAMEBUFFER_SRGB_EXT)) in the
// session's GL context while the game renders, so its values land in the twin unchanged, as they would in RGBA8.
//
// sRGB write is context state, so it is switched only where that is exact:
//  * only in the GL context the game handed to xrCreateSession, and only after at least one of its colour
//    swapchains was created as such a twin;
//  * never when the game also created a swapchain in an sRGB format itself (it expects the encoding there);
//  * FrameBridge's own GL work and the runtime's GL interop in the game's context (xrEndFrame, xrBeginFrame,
//    xrCreateSwapchain, xrAcquire/Wait/ReleaseSwapchainImage) run with sRGB write back on, as before; it is turned off
//    again when the call returns to the game;
//  * if the game turns sRGB write on itself (found on again at the next call), FrameBridge stands down for good;
//  * without the extension nothing is changed.
// Risk: the game's own sRGB render targets in that context (none in a Gamma-space Unity game) would no longer be
// encoded either. Hence opt-in, per game.

#define SRGB_FRAMEBUFFER_SRGB_EXT 0x8DB9

// srgb_twin_linear (the setting) and gles_session are frame_adapter.c's.
static void *srgb_session_context;  // XrGraphicsBindingOpenGLESAndroidKHR::context of the GLES session
static struct {
    int resolved, ok;
    int twins, natives, stood_down;
    int off;  // sRGB write is off in srgb_session_context, set so by FrameBridge
    void (*enable)(unsigned), (*disable)(unsigned);
    unsigned char (*is_enabled)(unsigned);
    const unsigned char *(*get_string)(unsigned);
    void *(*current_context)(void);
} srgbt;
static __thread int srgbt_depth;

static void srgb_twin_stand_down(const char *why) {
    if (srgbt.stood_down) return;
    srgbt.stood_down = 1;
    LOG("srgb_twin_linear: off: %s", why);
}

// xrCreateSwapchain succeeded: requested = the app's format, created = the format the runtime took.
static void srgb_note_swapchain(int64_t requested, int64_t created) {
    if (!srgb_twin_linear || !gles_session) return;
    if (requested == 0x8C43 || requested == 0x8C41) {  // GL_SRGB8_ALPHA8, GL_SRGB8: the app wants the encoding
        if (!srgbt.natives++)
            LOG("srgb_twin_linear: the game also renders into its own sRGB swapchain (format %lld)", (long long)requested);
        if (srgbt.twins) srgb_twin_stand_down("the game uses sRGB swapchains as well");
        return;
    }
    if ((requested == 0x8058 || requested == 0x8051) && created == 0x8C43 && !srgbt.twins++)  // GL_RGBA8 / GL_RGB8
        LOG("srgb_twin_linear: the game's format %lld swapchain is GL_SRGB8_ALPHA8: sRGB write off in its GL context "
            "while it renders%s", (long long)requested, srgbt.natives ? " (not done: it uses sRGB swapchains too)" : "");
    if (srgbt.twins && srgbt.natives) srgb_twin_stand_down("the game uses sRGB swapchains as well");
}

static int srgb_twin_ready(void) {
    if (!srgb_twin_linear || !gles_session || !srgbt.twins || !srgb_session_context) return 0;
    if (!srgbt.resolved) {
        srgbt.resolved = 1;
        void *gl = dlopen("libGLESv3.so", RTLD_NOW | RTLD_NOLOAD), *egl = dlopen("libEGL.so", RTLD_NOW | RTLD_NOLOAD);
        if (!gl) gl = dlopen("libGLESv2.so", RTLD_NOW | RTLD_NOLOAD);
        if (gl && egl) {  // the system's GL, never RTLD_DEFAULT (gl4es games: see gl_state.c)
            srgbt.enable = (void (*)(unsigned))dlsym(gl, "glEnable");
            srgbt.disable = (void (*)(unsigned))dlsym(gl, "glDisable");
            srgbt.is_enabled = (unsigned char (*)(unsigned))dlsym(gl, "glIsEnabled");
            srgbt.get_string = (const unsigned char *(*)(unsigned))dlsym(gl, "glGetString");
            srgbt.current_context = (void *(*)(void))dlsym(egl, "eglGetCurrentContext");
        }
        srgbt.ok = srgbt.enable && srgbt.disable && srgbt.is_enabled && srgbt.get_string && srgbt.current_context;
        if (!srgbt.ok) srgb_twin_stand_down("GL entry points missing");
    }
    return srgbt.ok;
}

// Before FrameBridge's / the runtime's GL work: sRGB write back on (GL's default) in the session's context. After a
// stand-down this also leaves it on for the game.
static void srgb_twin_enter(void) {
    if (srgbt_depth++ || !srgb_twin_ready() || !srgbt.off) return;
    if (srgbt.current_context() != srgb_session_context) return;
    if (srgbt.is_enabled(SRGB_FRAMEBUFFER_SRGB_EXT)) {  // FrameBridge left it off: the game turned it on itself
        srgbt.off = 0;
        srgb_twin_stand_down("the game turns sRGB write on itself");
        return;
    }
    srgbt.enable(SRGB_FRAMEBUFFER_SRGB_EXT);
    srgbt.off = 0;
}

// Back to the game: sRGB write off in the session's context.
static void srgb_twin_leave(void) {
    if (--srgbt_depth > 0 || !srgb_twin_ready() || srgbt.stood_down || srgbt.off) return;
    if (srgbt.current_context() != srgb_session_context) return;
    static int checked;
    if (!checked) {
        checked = 1;
        const unsigned char *ext = srgbt.get_string(0x1F03);  // GL_EXTENSIONS
        if (!ext || !strstr((const char *)ext, "GL_EXT_sRGB_write_control")) {
            srgb_twin_stand_down("the GL driver lacks GL_EXT_sRGB_write_control");
            return;
        }
    }
    srgbt.disable(SRGB_FRAMEBUFFER_SRGB_EXT);
    srgbt.off = 1;
    static int logged;
    if (!logged++) LOG("srgb_twin_linear: sRGB write off in the game's GL context %p", srgb_session_context);
}

// xrEndFrame's scope (__attribute__((cleanup)), so every return path leaves): enter on entry, leave on return.
static int srgb_twin_enter_scope(void) {
    srgb_twin_enter();
    return 1;
}
static void srgb_twin_scope_end(int *scope) {
    if (*scope) srgb_twin_leave();
}
