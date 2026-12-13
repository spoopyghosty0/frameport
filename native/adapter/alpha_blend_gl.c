// SPDX-License-Identifier: GPL-3.0-only
// Included by frame_adapter.c next to srgb_twin.c. alpha_blend_emul for OpenGL ES sessions (alpha_blend_vk.c is the
// Vulkan path; GitHub #710, #329).
//
// Same conditions as Vulkan: passthrough is emulated (the projection layer goes over the Frame's cameras with its
// texture alpha) and the projection layer chains an XrCompositionLayerAlphaBlendFB asking for colour factors
// ONE_MINUS_SRC_ALPHA / SRC_ALPHA (Unreal's mobile renderer keeps 1 - coverage in the scene alpha; the Frame's runtime
// ignores the struct, so the room showed on the game's objects and black where the room belongs). The alpha of the
// view's image rectangle is inverted in place, once per acquired image, in the game's GL context inside xrEndFrame,
// before the runtime's xrEndFrame: a full-rect triangle, only alpha written, blend ONE_MINUS_DST_ALPHA / ZERO
// (a' = 1 - a). Every GL state it changes is restored, and its own GL errors are cleared (the runtime's GL interop
// fails on pending errors). Swapchain images are tracked from xrEnumerateSwapchainImages/xrAcquireSwapchainImage
// (GLES sessions with the setting on only).
// Not verified on a device: whether the runtime has already taken the image at xrReleaseSwapchainImage (then the
// inversion is too late and the log still shows "inverting"; snapshot=N then shows the inverted alpha).
#include <GLES3/gl3.h>

#define ABGL_SWAPCHAINS 16
#define ABGL_IMAGES 8

typedef struct { XrStructureType type; void *next; uint32_t image; } abgl_image;  // XrSwapchainImageOpenGLESKHR

static struct {
    struct {
        XrSwapchain handle;
        uint32_t width, height, array_size, count;
        int last_acquired;
        GLuint images[ABGL_IMAGES];
        uint32_t inverted[ABGL_IMAGES];  // array layers inverted since the image's acquire
    } chains[ABGL_SWAPCHAINS];
    void *context;  // where program/VAO were made
    int state;      // 0 not set up, 1 ready, -1 failed
    GLuint program, vao;
    void (*GetIntegerv)(GLenum, GLint *);
    void (*GetBooleanv)(GLenum, GLboolean *);
    GLboolean (*IsEnabled)(GLenum);
    void (*Enable)(GLenum), (*Disable)(GLenum);
    void (*BlendFuncSeparate)(GLenum, GLenum, GLenum, GLenum);
    void (*BlendEquationSeparate)(GLenum, GLenum);
    void (*ColorMask)(GLboolean, GLboolean, GLboolean, GLboolean);
    void (*Viewport)(GLint, GLint, GLsizei, GLsizei);
    void (*UseProgram)(GLuint);
    void (*BindVertexArray)(GLuint);
    void (*GenVertexArrays)(GLsizei, GLuint *);
    void (*BindFramebuffer)(GLenum, GLuint);
    void (*GenFramebuffers)(GLsizei, GLuint *);
    void (*DeleteFramebuffers)(GLsizei, const GLuint *);
    void (*FramebufferTexture2D)(GLenum, GLenum, GLenum, GLuint, GLint);
    void (*FramebufferTextureLayer)(GLenum, GLenum, GLuint, GLint, GLint);
    GLenum (*CheckFramebufferStatus)(GLenum);
    void (*DrawArrays)(GLenum, GLint, GLsizei);
    GLenum (*GetError)(void);
    GLuint (*CreateShader)(GLenum);
    void (*ShaderSource)(GLuint, GLsizei, const GLchar *const *, const GLint *);
    void (*CompileShader)(GLuint);
    void (*DeleteShader)(GLuint);
    GLuint (*CreateProgram)(void);
    void (*AttachShader)(GLuint, GLuint);
    void (*LinkProgram)(GLuint);
    void (*GetProgramiv)(GLuint, GLenum, GLint *);
    void *(*CurrentContext)(void);
} abgl;
static pthread_mutex_t abgl_lock = PTHREAD_MUTEX_INITIALIZER;

static int abgl_tracking(void) { return alpha_blend_emul && passthrough_emul && gles_session; }

static int abgl_find(XrSwapchain handle, int create) {
    for (int i = 0; i < ABGL_SWAPCHAINS; ++i)
        if (abgl.chains[i].handle == handle) return i;
    if (!create) return -1;
    for (int i = 0; i < ABGL_SWAPCHAINS; ++i)
        if (!abgl.chains[i].handle) {
            memset(&abgl.chains[i], 0, sizeof(abgl.chains[i]));
            abgl.chains[i].handle = handle;
            abgl.chains[i].last_acquired = -1;
            return i;
        }
    return -1;
}

static void abgl_on_create(XrSwapchain handle, const XrSwapchainCreateInfo *info) {
    if (!abgl_tracking() || !info || info->faceCount != 1 || info->sampleCount > 1 ||
        !(info->usageFlags & XR_SWAPCHAIN_USAGE_COLOR_ATTACHMENT_BIT)) return;
    pthread_mutex_lock(&abgl_lock);
    int i = abgl_find(handle, 1);
    if (i >= 0) {
        abgl.chains[i].width = info->width;
        abgl.chains[i].height = info->height;
        abgl.chains[i].array_size = info->arraySize ? info->arraySize : 1;
    }
    pthread_mutex_unlock(&abgl_lock);
}

static void abgl_on_enumerate(XrSwapchain handle, uint32_t count, const XrSwapchainImageBaseHeader *images) {
    if (!abgl_tracking() || !images || images->type != XR_TYPE_SWAPCHAIN_IMAGE_OPENGL_ES_KHR) return;
    pthread_mutex_lock(&abgl_lock);
    int i = abgl_find(handle, 0);
    if (i >= 0) {
        abgl.chains[i].count = count < ABGL_IMAGES ? count : ABGL_IMAGES;
        for (uint32_t k = 0; k < abgl.chains[i].count; ++k) abgl.chains[i].images[k] = ((const abgl_image *)images)[k].image;
    }
    pthread_mutex_unlock(&abgl_lock);
}

static void abgl_on_acquire(XrSwapchain handle, uint32_t index) {
    if (!abgl_tracking()) return;
    pthread_mutex_lock(&abgl_lock);
    int i = abgl_find(handle, 0);
    if (i >= 0 && index < ABGL_IMAGES) {
        abgl.chains[i].last_acquired = (int)index;
        abgl.chains[i].inverted[index] = 0;  // the game draws it anew
    }
    pthread_mutex_unlock(&abgl_lock);
}

static void abgl_on_destroy(XrSwapchain handle) {
    pthread_mutex_lock(&abgl_lock);
    int i = abgl_find(handle, 0);
    if (i >= 0) memset(&abgl.chains[i], 0, sizeof(abgl.chains[i]));
    pthread_mutex_unlock(&abgl_lock);
}

static int abgl_resolve(void) {
    void *gl = dlopen("libGLESv3.so", RTLD_NOW | RTLD_NOLOAD), *egl = dlopen("libEGL.so", RTLD_NOW | RTLD_NOLOAD);
    if (!gl || !egl) return 0;  // the system's GL, never RTLD_DEFAULT (gl4es games: see gl_state.c)
    int ok = 1;
#define ABGL_SYM(field, name) ok &= (*(void **)&abgl.field = dlsym(gl, name)) != NULL;
    ABGL_SYM(GetIntegerv, "glGetIntegerv") ABGL_SYM(GetBooleanv, "glGetBooleanv") ABGL_SYM(IsEnabled, "glIsEnabled")
    ABGL_SYM(Enable, "glEnable") ABGL_SYM(Disable, "glDisable") ABGL_SYM(BlendFuncSeparate, "glBlendFuncSeparate")
    ABGL_SYM(BlendEquationSeparate, "glBlendEquationSeparate") ABGL_SYM(ColorMask, "glColorMask")
    ABGL_SYM(Viewport, "glViewport") ABGL_SYM(UseProgram, "glUseProgram") ABGL_SYM(BindVertexArray, "glBindVertexArray")
    ABGL_SYM(GenVertexArrays, "glGenVertexArrays") ABGL_SYM(BindFramebuffer, "glBindFramebuffer")
    ABGL_SYM(GenFramebuffers, "glGenFramebuffers") ABGL_SYM(DeleteFramebuffers, "glDeleteFramebuffers")
    ABGL_SYM(FramebufferTexture2D, "glFramebufferTexture2D")
    ABGL_SYM(FramebufferTextureLayer, "glFramebufferTextureLayer")
    ABGL_SYM(CheckFramebufferStatus, "glCheckFramebufferStatus") ABGL_SYM(DrawArrays, "glDrawArrays")
    ABGL_SYM(GetError, "glGetError") ABGL_SYM(CreateShader, "glCreateShader") ABGL_SYM(ShaderSource, "glShaderSource")
    ABGL_SYM(CompileShader, "glCompileShader") ABGL_SYM(DeleteShader, "glDeleteShader")
    ABGL_SYM(CreateProgram, "glCreateProgram") ABGL_SYM(AttachShader, "glAttachShader")
    ABGL_SYM(LinkProgram, "glLinkProgram") ABGL_SYM(GetProgramiv, "glGetProgramiv")
#undef ABGL_SYM
    *(void **)&abgl.CurrentContext = dlsym(egl, "eglGetCurrentContext");
    return ok && abgl.CurrentContext;
}

// Program + VAO in the current context (a new session's context gets its own).
static int abgl_ready(void *context) {
    if (abgl.state && abgl.context == context) return abgl.state > 0;
    abgl.context = context;
    abgl.state = -1;
    static const char *const vs_src =
        "#version 300 es\n"
        "void main() {\n"  // one triangle covering the viewport: (-1,-1) (3,-1) (-1,3)
        "    gl_Position = vec4(float((gl_VertexID & 1) << 2) - 1.0, float((gl_VertexID & 2) << 1) - 1.0, 0.0, 1.0);\n"
        "}\n";
    static const char *const fs_src =
        "#version 300 es\n"
        "precision mediump float;\n"
        "out vec4 colour;\n"
        "void main() { colour = vec4(1.0); }\n";
    GLuint vs = abgl.CreateShader(GL_VERTEX_SHADER), fs = abgl.CreateShader(GL_FRAGMENT_SHADER);
    abgl.ShaderSource(vs, 1, &vs_src, NULL);
    abgl.ShaderSource(fs, 1, &fs_src, NULL);
    abgl.CompileShader(vs);
    abgl.CompileShader(fs);
    GLuint program = abgl.CreateProgram();
    abgl.AttachShader(program, vs);
    abgl.AttachShader(program, fs);
    abgl.LinkProgram(program);
    abgl.DeleteShader(vs);
    abgl.DeleteShader(fs);
    GLint linked = 0;
    abgl.GetProgramiv(program, GL_LINK_STATUS, &linked);
    if (!linked) {
        LOG("alpha_blend: GLES program didn't link; the eye image's alpha stays as it is");
        return 0;
    }
    abgl.program = program;
    abgl.GenVertexArrays(1, &abgl.vao);
    abgl.state = 1;
    LOG("alpha_blend: GLES alpha inversion ready");
    return 1;
}

// Inverts the alpha of one projection view's rectangle in the image the game last acquired (GLES; once per acquire).
// Returns 1 when done or already done for this image, 0 when it couldn't be done.
static int abgl_invert_view(const XrSwapchainSubImage *sub) {
    if (!abgl_tracking()) return 0;
    static int resolved = -1;
    if (resolved < 0) {
        resolved = abgl_resolve();
        if (!resolved) LOG("alpha_blend: GLES entry points missing");
    }
    if (!resolved) return 0;
    void *context = abgl.CurrentContext();
    if (!context) return 0;
    pthread_mutex_lock(&abgl_lock);
    int i = abgl_find(sub->swapchain, 0);
    int index = i >= 0 ? abgl.chains[i].last_acquired : -1;
    uint32_t layer = sub->imageArrayIndex;
    XrRect2Di rect = sub->imageRect;
    GLuint tex = 0;
    uint32_t array_size = 1;
    int ok = 0;
    if (i < 0 || index < 0 || (uint32_t)index >= abgl.chains[i].count || layer >= 32 || rect.extent.width <= 0 ||
        rect.extent.height <= 0) goto done;
    if (abgl.chains[i].inverted[index] & (1u << layer)) { ok = 1; goto done; }  // a static frame submitted again
    tex = abgl.chains[i].images[index];
    array_size = abgl.chains[i].array_size;
    if (!tex || !abgl_ready(context)) goto done;
    // the game's state, restored below
    GLint program, vao, draw_fb, viewport[4], src_rgb, dst_rgb, src_a, dst_a, eq_rgb, eq_a;
    GLboolean mask[4];
    static const GLenum caps[] = {GL_BLEND, GL_SCISSOR_TEST, GL_DEPTH_TEST, GL_STENCIL_TEST, GL_CULL_FACE,
                                  GL_RASTERIZER_DISCARD, GL_SAMPLE_ALPHA_TO_COVERAGE, GL_SAMPLE_COVERAGE,
                                  GL_POLYGON_OFFSET_FILL};
    GLboolean enabled[sizeof(caps) / sizeof(caps[0])];
    abgl.GetIntegerv(GL_CURRENT_PROGRAM, &program);
    abgl.GetIntegerv(GL_VERTEX_ARRAY_BINDING, &vao);
    abgl.GetIntegerv(GL_DRAW_FRAMEBUFFER_BINDING, &draw_fb);
    abgl.GetIntegerv(GL_VIEWPORT, viewport);
    abgl.GetIntegerv(GL_BLEND_SRC_RGB, &src_rgb);
    abgl.GetIntegerv(GL_BLEND_DST_RGB, &dst_rgb);
    abgl.GetIntegerv(GL_BLEND_SRC_ALPHA, &src_a);
    abgl.GetIntegerv(GL_BLEND_DST_ALPHA, &dst_a);
    abgl.GetIntegerv(GL_BLEND_EQUATION_RGB, &eq_rgb);
    abgl.GetIntegerv(GL_BLEND_EQUATION_ALPHA, &eq_a);
    abgl.GetBooleanv(GL_COLOR_WRITEMASK, mask);
    for (size_t c = 0; c < sizeof(caps) / sizeof(caps[0]); ++c) enabled[c] = abgl.IsEnabled(caps[c]);
    GLuint fb = 0;
    abgl.GenFramebuffers(1, &fb);
    abgl.BindFramebuffer(GL_DRAW_FRAMEBUFFER, fb);
    if (array_size > 1) abgl.FramebufferTextureLayer(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, tex, 0, (GLint)layer);
    else abgl.FramebufferTexture2D(GL_DRAW_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex, 0);
    if (abgl.CheckFramebufferStatus(GL_DRAW_FRAMEBUFFER) == GL_FRAMEBUFFER_COMPLETE) {
        for (size_t c = 0; c < sizeof(caps) / sizeof(caps[0]); ++c)
            if (caps[c] != GL_BLEND) abgl.Disable(caps[c]);
        abgl.Enable(GL_BLEND);
        abgl.BlendFuncSeparate(GL_ZERO, GL_ONE, GL_ONE_MINUS_DST_ALPHA, GL_ZERO);
        abgl.BlendEquationSeparate(GL_FUNC_ADD, GL_FUNC_ADD);
        abgl.ColorMask(GL_FALSE, GL_FALSE, GL_FALSE, GL_TRUE);
        abgl.Viewport(rect.offset.x, rect.offset.y, rect.extent.width, rect.extent.height);
        abgl.UseProgram(abgl.program);
        abgl.BindVertexArray(abgl.vao);
        abgl.DrawArrays(GL_TRIANGLES, 0, 3);
        ok = 1;
    }
    abgl.BindVertexArray((GLuint)vao);
    abgl.UseProgram((GLuint)program);
    abgl.Viewport(viewport[0], viewport[1], viewport[2], viewport[3]);
    abgl.ColorMask(mask[0], mask[1], mask[2], mask[3]);
    abgl.BlendEquationSeparate((GLenum)eq_rgb, (GLenum)eq_a);
    abgl.BlendFuncSeparate((GLenum)src_rgb, (GLenum)dst_rgb, (GLenum)src_a, (GLenum)dst_a);
    for (size_t c = 0; c < sizeof(caps) / sizeof(caps[0]); ++c)
        if (enabled[c]) abgl.Enable(caps[c]); else abgl.Disable(caps[c]);
    abgl.BindFramebuffer(GL_DRAW_FRAMEBUFFER, (GLuint)draw_fb);
    abgl.DeleteFramebuffers(1, &fb);
    for (int e = 0; e < 8 && abgl.GetError() != GL_NO_ERROR; ++e) {}  // ours must not reach the runtime's GL checks
    if (ok) {
        abgl.chains[i].inverted[index] |= 1u << layer;
        static int logged;
        if (!logged++)
            LOG("alpha_blend: inverting the alpha of GLES swapchain=%p (rect %dx%d at %d,%d, layer %u) for passthrough",
                (void *)(uintptr_t)sub->swapchain, rect.extent.width, rect.extent.height, rect.offset.x,
                rect.offset.y, layer);
    } else {
        static int logged;
        if (!logged++) LOG("alpha_blend: GLES eye image %u not drawable (framebuffer incomplete)", tex);
    }
done:
    pthread_mutex_unlock(&abgl_lock);
    return ok;
}
