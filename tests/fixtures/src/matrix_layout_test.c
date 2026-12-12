// Host harness for native/vkshim/matrix_layout.h: SPIR-V on stdin -> the stripped module on stdout (the input
// unchanged when nothing is removed); the number of removed decorations on stderr.
#include <stdio.h>
#include "matrix_layout.h"

int main(void) {
    static uint32_t in[1 << 16];
    size_t size = fread(in, 1, sizeof in, stdin);
    size_t out_size = 0;
    unsigned removed = 0;
    uint32_t *out = strip_matrix_layout(in, size, &out_size, &removed);
    fprintf(stderr, "%u\n", removed);
    if (out) {
        fwrite(out, 1, out_size, stdout);
        free(out);
    } else {
        fwrite(in, 1, size, stdout);
    }
    return 0;
}
