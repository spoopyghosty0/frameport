// Host test of native/glshim/glshim.c's textureLod(samplerExternalOES) rewrite against glshim_fake_gles.c: through the
// shim's glShaderSource export (Unreal imports it directly) and through eglGetProcAddress("glShaderSource").
// Usage: glshim_external_host_test <shim> <fake GL>
#define GL_GLES_PROTOTYPES 0
#include <EGL/egl.h>
#include <GLES3/gl32.h>
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>

typedef __eglMustCastToProperFunctionPointerType (*GPA)(const char *);
typedef void (*FAKE_SHADER)(GLuint, GLenum);
typedef const char *(*FAKE_SOURCE)(GLuint, int *);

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

// in three strings, split inside "samplerExternalOES" and inside "textureLod"
static const char *PART_A =
    "#version 310 es\n"
    "#extension GL_OES_EGL_image_external_essl3 : require\n"
    "precision mediump float;\n"
    "uniform mediump samplerExt";
static const char *PART_B =
    "ernalOES ps0;\n"
    "layout(binding = 1) uniform samplerExternalOES ext1, ext2 [ 2 ], ext3;\n"
    "uniform sampler2D ps1;\n"
    "uniform sampler2D ps01;\n"
    "// uniform samplerExternalOES ps2;\n"
    "/* uniform samplerExternalOES ps3; */\n"
    "uniform sampler2D ps2;\n"
    "uniform sampler2D ps3;\n"
    "uniform vec4 pc3_h[1];\n"
    "in vec2 v4;\n"
    "layout(location = 0) out vec4 o;\n"
    "void main()\n"
    "{\n"
    "    o.xyz = pow(textureL";
static const char *PART_C =
    "od(ps0,(v4+pc3_h[0].xy),0.000000e+00).xyz,vec3(2.2,2.2,2.2));\n"
    "    o += textureLod (ext1, vec2(dot(v4, v4), pc3_h[int(min(v4.x, 0.0))].y), max(0.0, float(1)));\n"
    "    o += textureLod(ext2[int(mod(v4.x, 2.0))], v4, 0.0) + textureLod( ext3 , v4 , 0.0 );\n"
    "    o += textureLod(ps0, textureLod(ps1, textureLod(ps0, v4, 0.0).xy, 2.0).xy, 0.0);\n"
    "    o += textureLod(ps1, textureLod(ps0, v4, 0.0).xy, 3.0);\n"
    "    o += textureLod(ps0,\n"
    "                    v4,\n"
    "                    0.0);\n"
    "    o += textureLod(ps01, v4, 1.0) + textureLod(ps2, v4, 1.0) + textureLod(ps3, v4, 1.0);\n"
    "    o += textureLodOffset(ps1, v4, 1.0, ivec2(1, 0));\n"
    "    // textureLod(ps0, v4, 0.0)\n"
    "}\n";

static const char *FIXED_BODY =
    "    o.xyz = pow(texture(ps0,(v4+pc3_h[0].xy)).xyz,vec3(2.2,2.2,2.2));\n"
    "    o += texture (ext1, vec2(dot(v4, v4), pc3_h[int(min(v4.x, 0.0))].y));\n"
    "    o += texture(ext2[int(mod(v4.x, 2.0))], v4) + texture( ext3 , v4 );\n"
    "    o += texture(ps0, textureLod(ps1, texture(ps0, v4).xy, 2.0).xy);\n"
    "    o += textureLod(ps1, texture(ps0, v4).xy, 3.0);\n"
    "    o += texture(ps0,\n"
    "                    v4\n"  // the removed lod's line break stays, so Mesa's line numbers do
    ");\n"
    "    o += textureLod(ps01, v4, 1.0) + textureLod(ps2, v4, 1.0) + textureLod(ps3, v4, 1.0);\n"
    "    o += textureLodOffset(ps1, v4, 1.0, ivec2(1, 0));\n"
    "    // textureLod(ps0, v4, 0.0)\n"
    "}\n";

// nothing here may change: no external sampler, an external sampler without textureLod on it, and
// "#define samplerExternalOES sampler2D" (Unreal's fallback: those samplers really are 2D)
static const char *const UNTOUCHED[] = {
    "#version 310 es\nuniform sampler2D ps0;\nin vec2 v;\nout vec4 o;\nvoid main() { o = textureLod(ps0, v, 0.0); }\n",
    "#version 310 es\n// samplerExternalOES\nuniform sampler2D ps0;\nvoid main() { textureLod(ps0, v, 0.0); }\n",
    "#version 310 es\nuniform samplerExternalOES e;\nuniform sampler2D s;\nvoid main() { texture(e, v); textureLod(s, v, 0.0); }\n",
    "#version 310 es\n#define samplerExternalOES sampler2D\nuniform samplerExternalOES ps0;\n"
    "void main() { textureLod(ps0, v, 0.0); }\n",
    "#version 310 es\nvec4 f(samplerExternalOES s);\nuniform sampler2D s;\nvoid main() { textureLod(s, v, 0.0); }\n",
};

static void check_path(const char *path, PFNGLSHADERSOURCEPROC source, FAKE_SHADER fake_shader, FAKE_SOURCE fake_source) {
    const GLchar *parts[3] = {PART_A, PART_B, PART_C};
    GLint lens[3] = {(GLint)strlen(PART_A), -1, (GLint)strlen(PART_C)};
    fake_shader(5, GL_FRAGMENT_SHADER);
    source(5, 3, parts, lens);
    int count = 0;
    const char *out = fake_source(5, &count);
    CHECK(count == 1, "%s: the fixed source is one string (%d)", path, count);
    const char *body = strstr(out, "    o.xyz");
    CHECK(body && !strcmp(body, FIXED_BODY), "%s: rewritten body:\n%s", path, out);
    CHECK(strstr(out, "uniform mediump samplerExternalOES ps0;\n"), "%s: declarations kept:\n%s", path, out);

    for (unsigned i = 0; i < sizeof UNTOUCHED / sizeof *UNTOUCHED; ++i) {
        const char *src = UNTOUCHED[i];
        const GLchar *two[2] = {src, src + 20};
        GLint two_lens[2] = {20, -1};
        fake_shader(6, GL_FRAGMENT_SHADER);
        source(6, 2, two, two_lens);
        out = fake_source(6, &count);
        const char *want = strstr(src, "void main");
        CHECK(want && strstr(out, want), "%s: shader %u unchanged:\n%s", path, i, out);
        if (!strcmp(path, "export"))  // nothing to fix: the game's own strings reach the driver
            CHECK(count == 2 && !strcmp(out, src), "%s: shader %u passed through (%d strings)", path, i, count);
    }
}

int main(int argc, char **argv) {
    if (argc < 3) return 2;
    void *shim = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!shim) { fprintf(stderr, "%s\n", dlerror()); return 2; }
    void *fake = dlopen(argv[2], RTLD_NOW | RTLD_NOLOAD);
    if (!fake) { fprintf(stderr, "fake GL not loaded with the shim: %s\n", dlerror()); return 2; }
    PFNGLSHADERSOURCEPROC glShaderSource = (PFNGLSHADERSOURCEPROC)dlsym(shim, "glShaderSource");
    GPA eglGetProcAddress = (GPA)dlsym(shim, "eglGetProcAddress");
    FAKE_SHADER fake_shader = (FAKE_SHADER)dlsym(fake, "fake_shader");
    FAKE_SOURCE fake_source = (FAKE_SOURCE)dlsym(fake, "fake_source");
    if (!glShaderSource || !eglGetProcAddress || !fake_shader || !fake_source) return 2;
    check_path("export", glShaderSource, fake_shader, fake_source);
    PFNGLSHADERSOURCEPROC looked_up = (PFNGLSHADERSOURCEPROC)eglGetProcAddress("glShaderSource");
    CHECK(looked_up != NULL, "glShaderSource found");
    if (looked_up) check_path("eglGetProcAddress", looked_up, fake_shader, fake_source);
    fprintf(stderr, "glshim external texture test: %d failure(s)\n", failures);
    return failures ? 1 : 0;
}
