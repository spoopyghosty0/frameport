// SPDX-License-Identifier: GPL-3.0-only
// Pure helpers of the GL shim's per-game fixes (no GL calls; tests/test_blazerush.py builds them for the host).
//
// gl_highp_markers: vertex shaders whose source contains every '|'-separated marker get their calculation precision
//   raised: whole-word "mediump" becomes "highp" on every line that has none of the words in / out / uniform, so the
//   shader's interface (inputs, outputs to the fragment shader, uniforms and their blocks' declarations) keeps its
//   precision. BlazeRush's particle vertex shaders (markers "in uvec2 inBoneIndices;", "uniform InstanceData",
//   "void main()") computed with large encoded values at mediump and drew big coloured streaks and flashes on the
//   Frame's GPU (Klownicle's guide, GitHub #57).
// gl_int_attribs: the attribute type helpers for the integer vertex-attribute fix in glshim.c.
// External textures (always on): Mesa has no textureLod(samplerExternalOES, vec2, float), which Quest's driver accepts,
//   so calls on a samplerExternalOES uniform become texture(sampler, uv); such a texture has one level anyway (Realms
//   of Flow, Unreal: the shader failed to compile and the game crashed with the unlinked program).
#pragma once
#include <stdlib.h>
#include <string.h>

static inline int glfix_ident(char c) {
    return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_';
}

// `word` as a whole word in s[0..n)
static inline int glfix_has_word(const char *s, size_t n, const char *word) {
    size_t w = strlen(word);
    for (size_t i = 0; i + w <= n; ++i)
        if (!memcmp(s + i, word, w) && (i == 0 || !glfix_ident(s[i - 1])) && (i + w == n || !glfix_ident(s[i + w])))
            return 1;
    return 0;
}

// every non-empty '|'-separated marker occurs in src (and there is at least one)
static inline int glfix_markers_match(const char *src, const char *markers) {
    if (!src || !markers || !*markers) return 0;
    int any = 0;
    char piece[256];
    for (const char *p = markers; *p;) {
        const char *bar = strchr(p, '|');
        size_t n = bar ? (size_t)(bar - p) : strlen(p);
        if (n >= sizeof(piece)) return 0;
        if (n) {
            memcpy(piece, p, n);
            piece[n] = 0;
            if (!strstr(src, piece)) return 0;
            any = 1;
        }
        p += n + (bar ? 1 : 0);
    }
    return any;
}

// A copy of src with the calculation precision raised (see above), or NULL when nothing changed. *count = number of
// "mediump" replaced.
static inline char *glfix_promote_highp(const char *src, int *count) {
    if (count) *count = 0;
    if (!src) return NULL;
    size_t len = strlen(src);
    char *out = malloc(len + 1);
    if (!out) return NULL;
    size_t o = 0;
    int n = 0;
    for (const char *line = src; *line;) {
        const char *end = strchr(line, '\n');
        size_t ll = end ? (size_t)(end - line + 1) : strlen(line);
        int interface = glfix_has_word(line, ll, "in") || glfix_has_word(line, ll, "out") ||
                        glfix_has_word(line, ll, "uniform");
        for (size_t i = 0; i < ll;) {
            if (!interface && i + 7 <= ll && !memcmp(line + i, "mediump", 7) && (i == 0 || !glfix_ident(line[i - 1])) &&
                (i + 7 == ll || !glfix_ident(line[i + 7]))) {
                memcpy(out + o, "highp", 5);
                o += 5;
                i += 7;
                ++n;
            } else {
                out[o++] = line[i++];
            }
        }
        line += ll;
    }
    out[o] = 0;
    if (!n) {
        free(out);
        return NULL;
    }
    if (count) *count = n;
    return out;
}

// ---- textureLod on samplerExternalOES uniforms
#define GLFIX_MAX_EXTERNAL 64

// `word` as a whole word at s[at] (s is null-terminated)
static inline int glfix_word_at(const char *s, size_t at, const char *word) {
    size_t w = strlen(word);
    return !strncmp(s + at, word, w) && (at == 0 || !glfix_ident(s[at - 1])) && !glfix_ident(s[at + w]);
}

static inline size_t glfix_skip_space(const char *s, size_t i) {
    while (s[i] == ' ' || s[i] == '\t' || s[i] == '\r' || s[i] == '\n') ++i;
    return i;
}

static inline size_t glfix_skip_ident(const char *s, size_t i) {
    while (glfix_ident(s[i])) ++i;
    return i;
}

// s[i] opens a ( or [ group: the index after its closing bracket, or 0 when it is never closed
static inline size_t glfix_skip_group(const char *s, size_t i) {
    int depth = 0;
    for (; s[i]; ++i) {
        if (s[i] == '(' || s[i] == '[') ++depth;
        else if ((s[i] == ')' || s[i] == ']') && !--depth) return i + 1;
    }
    return 0;
}

// a copy of src with comments turned into spaces (same length, line breaks kept), for parsing
static inline char *glfix_blank_comments(const char *src, size_t len) {
    char *m = malloc(len + 1);
    if (!m) return NULL;
    memcpy(m, src, len + 1);
    for (size_t i = 0; i < len; ++i) {
        if (m[i] != '/') continue;
        if (m[i + 1] == '/') {
            while (i < len && m[i] != '\n') m[i++] = ' ';
        } else if (m[i + 1] == '*') {
            m[i] = m[i + 1] = ' ';
            for (i += 2; i < len && !(m[i] == '*' && m[i + 1] == '/'); ++i)
                if (m[i] != '\n') m[i] = ' ';
            if (i < len) {
                m[i] = m[i + 1] = ' ';
                ++i;
            }
        }
    }
    return m;
}

// "#define samplerExternalOES ..." outside any #if: those samplers are not external (Unreal's 2D fallback)
static inline int glfix_external_redefined(const char *m) {
    int depth = 0;
    for (const char *line = m; line; line = strchr(line, '\n'), line = line ? line + 1 : NULL) {
        size_t i = 0;
        while (line[i] == ' ' || line[i] == '\t') ++i;
        if (line[i] != '#') continue;
        ++i;
        while (line[i] == ' ' || line[i] == '\t') ++i;
        if (!strncmp(line + i, "if", 2)) ++depth;
        else if (!strncmp(line + i, "endif", 5)) --depth;
        else if (depth <= 0 && !strncmp(line + i, "define", 6)) {
            i += 6;
            while (line[i] == ' ' || line[i] == '\t') ++i;
            if (!strncmp(line + i, "samplerExternalOES", 18) && !glfix_ident(line[i + 18])) return 1;
        }
    }
    return 0;
}

struct glfix_name { size_t at, len; };

// names of the uniforms declared as samplerExternalOES (also lists and arrays)
static inline int glfix_external_uniforms(const char *m, struct glfix_name *names, int cap) {
    int n = 0;
    for (const char *p = m; (p = strstr(p, "samplerExternalOES")); p += 18) {
        size_t at = (size_t)(p - m);
        if (!glfix_word_at(m, at, "samplerExternalOES")) continue;
        size_t start = at;
        while (start && m[start - 1] != ';' && m[start - 1] != '{' && m[start - 1] != '}') --start;
        if (!glfix_has_word(m + start, at - start, "uniform")) continue;
        for (size_t i = at + 18;;) {
            size_t name = glfix_skip_space(m, i);
            size_t end = glfix_skip_ident(m, name);
            if (end == name) break;
            i = glfix_skip_space(m, end);
            if (m[i] == '[') {
                size_t after = glfix_skip_group(m, i);
                if (!after) break;
                i = glfix_skip_space(m, after);
            }
            if (m[i] != ',' && m[i] != ';') break;
            if (n < cap) names[n++] = (struct glfix_name){name, end - name};
            if (m[i++] == ';') break;
        }
    }
    return n;
}

// A copy of src in which every textureLod(<external sampler uniform>[index], uv, lod) is texture(<the sampler>, uv),
// or NULL when nothing changed. Line numbers stay. *count = number of calls rewritten.
static inline char *glfix_external_texture_lod(const char *src, int *count) {
    if (count) *count = 0;
    if (!src || !strstr(src, "samplerExternalOES") || !strstr(src, "textureLod")) return NULL;
    size_t len = strlen(src);
    char *m = glfix_blank_comments(src, len);
    char *drop = calloc(len + 1, 1);
    struct glfix_name names[GLFIX_MAX_EXTERNAL];
    int n = 0, calls = 0;
    if (m && drop && !glfix_external_redefined(m)) n = glfix_external_uniforms(m, names, GLFIX_MAX_EXTERNAL);
    for (const char *p = m; n && (p = strstr(p, "textureLod")); p += 10) {
        size_t at = (size_t)(p - m);
        if (!glfix_word_at(m, at, "textureLod")) continue;
        size_t open = glfix_skip_space(m, at + 10);
        if (m[open] != '(') continue;
        size_t comma[2] = {0, 0}, close = 0;
        int depth = 0, commas = 0;
        for (size_t i = open + 1; m[i] && m[i] != ';' && m[i] != '#'; ++i) {
            if (m[i] == '(' || m[i] == '[') {
                ++depth;
            } else if (m[i] == ')' || m[i] == ']') {
                if (!depth) {
                    close = m[i] == ')' ? i : 0;
                    break;
                }
                --depth;
            } else if (m[i] == ',' && !depth) {
                if (commas < 2) comma[commas] = i;
                ++commas;
            }
        }
        if (!close || commas != 2) continue;
        // the first argument is exactly one of the external samplers, or an element of one
        size_t arg = glfix_skip_space(m, open + 1);
        size_t end = glfix_skip_ident(m, arg);
        int external = 0;
        for (int k = 0; k < n && !external; ++k)
            external = names[k].len == end - arg && !memcmp(m + names[k].at, m + arg, end - arg);
        if (!external) continue;
        size_t after = glfix_skip_space(m, end);
        if (m[after] == '[') {
            after = glfix_skip_group(m, after);
            if (!after) continue;
            after = glfix_skip_space(m, after);
        }
        if (after != comma[0]) continue;
        memset(drop + at + 7, 1, 3);  // "Lod"
        for (size_t i = comma[1]; i < close; ++i)
            if (src[i] != '\n') drop[i] = 1;
        ++calls;
    }
    char *out = calls ? malloc(len + 1) : NULL;
    if (out) {
        size_t o = 0;
        for (size_t i = 0; i < len; ++i)
            if (!drop[i]) out[o++] = src[i];
        out[o] = 0;
        if (count) *count = calls;
    }
    free(m);
    free(drop);
    return out;
}

// GL enums (numeric, so this header needs no GL headers)
#define GLFIX_BYTE 0x1400
#define GLFIX_UNSIGNED_BYTE 0x1401
#define GLFIX_SHORT 0x1402
#define GLFIX_UNSIGNED_SHORT 0x1403
#define GLFIX_INT 0x1404
#define GLFIX_UNSIGNED_INT 0x1405
#define GLFIX_INT_VEC2 0x8B53
#define GLFIX_INT_VEC3 0x8B54
#define GLFIX_INT_VEC4 0x8B55
#define GLFIX_UNSIGNED_INT_VEC2 0x8DC6
#define GLFIX_UNSIGNED_INT_VEC3 0x8DC7
#define GLFIX_UNSIGNED_INT_VEC4 0x8DC8
#define GLFIX_FLOAT_MAT2 0x8B5A
#define GLFIX_FLOAT_MAT3 0x8B5B
#define GLFIX_FLOAT_MAT4 0x8B5C
#define GLFIX_FLOAT_MAT2x3 0x8B65
#define GLFIX_FLOAT_MAT2x4 0x8B66
#define GLFIX_FLOAT_MAT3x2 0x8B67
#define GLFIX_FLOAT_MAT3x4 0x8B68
#define GLFIX_FLOAT_MAT4x2 0x8B69
#define GLFIX_FLOAT_MAT4x3 0x8B6A

// an active attribute's GLSL type: 1 signed integer (int, ivecN), 2 unsigned (uint, uvecN), 0 floating point
static inline int glfix_int_attrib_kind(unsigned type) {
    switch (type) {
        case GLFIX_INT: case GLFIX_INT_VEC2: case GLFIX_INT_VEC3: case GLFIX_INT_VEC4: return 1;
        case GLFIX_UNSIGNED_INT: case GLFIX_UNSIGNED_INT_VEC2: case GLFIX_UNSIGNED_INT_VEC3:
        case GLFIX_UNSIGNED_INT_VEC4: return 2;
        default: return 0;
    }
}

// attribute locations an active attribute uses per array element (matrices take one per column)
static inline int glfix_attrib_columns(unsigned type) {
    switch (type) {
        case GLFIX_FLOAT_MAT2: case GLFIX_FLOAT_MAT2x3: case GLFIX_FLOAT_MAT2x4: return 2;
        case GLFIX_FLOAT_MAT3: case GLFIX_FLOAT_MAT3x2: case GLFIX_FLOAT_MAT3x4: return 3;
        case GLFIX_FLOAT_MAT4: case GLFIX_FLOAT_MAT4x2: case GLFIX_FLOAT_MAT4x3: return 4;
        default: return 1;
    }
}

// vertex data glVertexAttribIPointer accepts (integer component types only)
static inline int glfix_int_component_type(unsigned type) {
    return type == GLFIX_BYTE || type == GLFIX_UNSIGNED_BYTE || type == GLFIX_SHORT || type == GLFIX_UNSIGNED_SHORT ||
           type == GLFIX_INT || type == GLFIX_UNSIGNED_INT;
}
