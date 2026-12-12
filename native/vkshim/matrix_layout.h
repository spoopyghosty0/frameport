// SPDX-License-Identifier: GPL-3.0-only
// Matrix-layout decorations on non-matrix struct members (GitHub #349, found and headset-tested by johnny9 in
// Transformers Beyond Reality: Redux). Google's spiregg (DXC's SPIR-V back end) puts MatrixStride / RowMajor /
// ColMajor member decorations on scalar and vector members (and arrays of them). The Vulkan spec only allows them on
// matrix members (or arrays of matrices); Quest's driver ignores them, the Frame's Turnip refuses every pipeline that
// uses such a module, so the blank-shader fallback drew black. Only those decorations are removed: matrix members,
// offsets, types and every instruction stay as they are. A valid module never has one, so it passes through untouched
// (no copy), whichever engine or compiler made it.
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define ML_OP_TYPE_BOOL 20
#define ML_OP_TYPE_VECTOR 23
#define ML_OP_TYPE_MATRIX 24
#define ML_OP_TYPE_ARRAY 28
#define ML_OP_TYPE_RUNTIME_ARRAY 29
#define ML_OP_TYPE_STRUCT 30
#define ML_OP_MEMBER_DECORATE 72
#define ML_DEC_ROW_MAJOR 4
#define ML_DEC_COL_MAJOR 5
#define ML_DEC_MATRIX_STRIDE 7

static int ml_layout_decoration(uint32_t d) {
    return d == ML_DEC_ROW_MAJOR || d == ML_DEC_COL_MAJOR || d == ML_DEC_MATRIX_STRIDE;
}

// 1 when `id` is a scalar/vector type or an array (of arrays) of them; matrices, structs and unknown ids are 0.
static int ml_nonmatrix(const uint32_t *code, const uint32_t *types, uint32_t bound, uint32_t id) {
    for (unsigned depth = 0; depth < 32; depth++) {
        if (id >= bound || !types[id]) return 0;
        const uint32_t *t = code + types[id];
        uint32_t op = t[0] & 0xffff, n = t[0] >> 16;
        if (op >= ML_OP_TYPE_BOOL && op <= ML_OP_TYPE_VECTOR) return 1;  // bool, int, float, vector
        if ((op != ML_OP_TYPE_ARRAY && op != ML_OP_TYPE_RUNTIME_ARRAY) || n < 3) return 0;
        id = t[2];  // element type
    }
    return 0;
}

// A copy of `code` without matrix-layout decorations on non-matrix members (caller frees), or NULL when the module has
// none (or isn't SPIR-V the scan understands). `*removed` = number of decorations dropped.
static uint32_t *strip_matrix_layout(const uint32_t *code, size_t size, size_t *out_size, unsigned *removed) {
    *removed = 0;
    if (!code || size < 20 || size % 4 || code[0] != 0x07230203 || !code[3] || code[3] > (1u << 22)) return NULL;
    size_t count = size / 4;
    uint32_t bound = code[3];
    int candidates = 0;  // cheap first pass: most modules have no layout member decoration worth a type table
    for (size_t i = 5; i < count;) {
        uint32_t n = code[i] >> 16, op = code[i] & 0xffff;
        if (!n || n > count - i) return NULL;
        if (op == ML_OP_MEMBER_DECORATE && n >= 4 && ml_layout_decoration(code[i + 3])) candidates = 1;
        i += n;
    }
    if (!candidates) return NULL;
    uint32_t *types = calloc(bound, sizeof *types);  // type id -> word index of its declaration
    if (!types) return NULL;
    for (size_t i = 5; i < count;) {
        uint32_t n = code[i] >> 16, op = code[i] & 0xffff;
        if (op >= ML_OP_TYPE_BOOL && op <= ML_OP_TYPE_STRUCT && n >= 2 && code[i + 1] < bound)
            types[code[i + 1]] = (uint32_t)i;
        i += n;
    }
    uint32_t *copy = NULL;
    size_t out = 5;
    for (size_t i = 5; i < count;) {
        uint32_t n = code[i] >> 16, op = code[i] & 0xffff;
        int drop = 0;
        if (op == ML_OP_MEMBER_DECORATE && n >= 4 && ml_layout_decoration(code[i + 3])) {
            uint32_t id = code[i + 1], member = code[i + 2];
            if (id < bound && types[id]) {
                const uint32_t *t = code + types[id];
                uint32_t members = (t[0] >> 16) - 2;
                if ((t[0] & 0xffff) == ML_OP_TYPE_STRUCT && member < members)
                    drop = ml_nonmatrix(code, types, bound, t[2 + member]);
            }
        }
        if (drop && !copy) {  // first drop: copy everything before it
            copy = malloc(size);
            if (!copy) { free(types); return NULL; }
            memcpy(copy, code, i * 4);
            out = i;
        }
        if (drop) ++*removed;
        else if (copy) { memcpy(copy + out, code + i, n * 4); out += n; }
        i += n;
    }
    free(types);
    if (!copy) return NULL;
    *out_size = out * 4;
    return copy;
}
