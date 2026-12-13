// Host test of native/glshim/glshim.c's gl_gamma_space against glshim_fake_gles.c: GL_FRAMEBUFFER_SRGB_EXT is switched
// off at eglMakeCurrent and glBindFramebuffer and the game's glEnable of it is dropped, but only in contexts that have
// GL_EXT_sRGB_write_control (checked once per context): elsewhere glDisable would leave GL_INVALID_ENUM pending (#237).
// Usage: glshim_gamma_host_test <shim> <fake GL> on|off   (settings: FRAMEBRIDGE_CONFIG)
#define GL_GLES_PROTOTYPES 0
#include <EGL/egl.h>
#include <GLES3/gl32.h>
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>

#define SRGB 0x8DB9
struct fake_srgb { int disables, enables, other_enables, invalid, binds, ext_queries; };
typedef EGLBoolean (*MAKE_CURRENT)(EGLDisplay, EGLSurface, EGLSurface, EGLContext);
typedef void (*FAKE_EXTENSIONS)(const char *);
typedef struct fake_srgb *(*FAKE_SRGB)(void);

static int failures;
#define CHECK(cond, ...)                                 \
    do {                                                 \
        if (!(cond)) {                                   \
            ++failures;                                  \
            fprintf(stderr, "FAIL line %d: ", __LINE__); \
            fprintf(stderr, __VA_ARGS__);                \
            fputc('\n', stderr);                         \
        }                                                \
    } while (0)

int main(int argc, char **argv) {
    if (argc < 4) return 2;
    int on = !strcmp(argv[3], "on");
    void *shim = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!shim) { fprintf(stderr, "%s\n", dlerror()); return 2; }
    void *fake = dlopen(argv[2], RTLD_NOW | RTLD_NOLOAD);
    if (!fake) { fprintf(stderr, "fake GL not loaded with the shim: %s\n", dlerror()); return 2; }
    MAKE_CURRENT make_current = (MAKE_CURRENT)dlsym(shim, "eglMakeCurrent");
    PFNGLBINDFRAMEBUFFERPROC bind_fb = (PFNGLBINDFRAMEBUFFERPROC)dlsym(shim, "glBindFramebuffer");
    PFNGLENABLEPROC enable = (PFNGLENABLEPROC)dlsym(shim, "glEnable");
    FAKE_EXTENSIONS fake_extensions = (FAKE_EXTENSIONS)dlsym(fake, "fake_extensions");
    FAKE_SRGB fake_srgb = (FAKE_SRGB)dlsym(fake, "fake_srgb");
    if (!make_current || !bind_fb || !enable || !fake_extensions || !fake_srgb) return 2;
    struct fake_srgb *s = fake_srgb();

    // a context with the extension: off at make-current and after every framebuffer bind; the game's enable dropped
    fake_extensions("GL_EXT_a GL_EXT_sRGB_write_control GL_EXT_b");
    CHECK(make_current(NULL, NULL, NULL, (EGLContext)0x1000), "make current");
    CHECK(s->disables == on, "make current: %d disables", s->disables);
    bind_fb(GL_FRAMEBUFFER, 3);
    CHECK(s->binds == 1 && s->disables == 2 * on, "bind: %d binds, %d disables", s->binds, s->disables);
    enable(SRGB);
    CHECK(s->enables == !on, "the game's enable: %d", s->enables);
    enable(GL_BLEND);
    CHECK(s->other_enables == 1, "other caps pass: %d", s->other_enables);
    CHECK(s->ext_queries == on, "extensions read once for the context: %d", s->ext_queries);

    // a context without it (a longer name that only starts like it doesn't count): nothing switched, no GL error
    fake_extensions("GL_EXT_a GL_EXT_sRGB_write_control_x");
    CHECK(make_current(NULL, NULL, NULL, (EGLContext)0x2000), "make current 2");
    bind_fb(GL_FRAMEBUFFER, 4);
    CHECK(s->disables == 2 * on, "no extension: %d disables", s->disables);
    CHECK(s->invalid == 0, "GL_INVALID_ENUM left pending %d time(s)", s->invalid);
    CHECK(s->ext_queries == 2 * on, "second context read once: %d", s->ext_queries);

    // back to the first context: its cached answer is used (the list isn't read again)
    fake_extensions("GL_EXT_a GL_EXT_sRGB_write_control GL_EXT_b");
    CHECK(make_current(NULL, NULL, NULL, (EGLContext)0x1000), "make current 3");
    CHECK(s->disables == 3 * on && s->ext_queries == 2 * on, "cached: %d disables, %d queries", s->disables,
          s->ext_queries);
    CHECK(s->invalid == 0, "GL_INVALID_ENUM left pending %d time(s)", s->invalid);
    fprintf(stderr, "glshim gamma host test (%s): %d failure(s)\n", argv[3], failures);
    return failures ? 1 : 0;
}
