// SPDX-License-Identifier: GPL-3.0-only
// Pure decisions on submitted layers, without OpenXR headers (host-tested: tests/fixtures/src/layer_rules_test.c).
#pragma once

#include <stdint.h>

#define LR_BLEND_TEXTURE_SOURCE_ALPHA 0x2u  // XR_COMPOSITION_LAYER_BLEND_TEXTURE_SOURCE_ALPHA_BIT
#define LR_UNPREMULTIPLIED_ALPHA 0x4u       // XR_COMPOSITION_LAYER_UNPREMULTIPLIED_ALPHA_BIT

// color_fade_drop (GitHub #686): the Frame's runtime ignores XR_KHR_composition_layer_color_scale_bias, so a layer
// the game hides by fading its colour scale to 0 stays visible there (Arken Age's loading spinner stuck in the
// level). 1 when the scale/bias make the layer invisible for every texel value (texels in [0, 1]):
//  * the layer blends with its texture's alpha (without that flag it is opaque: a scaled-to-0 layer shows black);
//  * the resulting alpha, a * scale.a + bias.a, is at most ~0 for every a;
//  * a premultiplied layer also adds its colour: c * scale + bias must be at most ~0 per channel for every c.
// scale and bias are {r, g, b, a}.
static inline int lr_faded_out(uint64_t layer_flags, const float scale[4], const float bias[4]) {
    const float zero = 1.0f / 512;  // below half a step of an 8-bit channel
    if (!(layer_flags & LR_BLEND_TEXTURE_SOURCE_ALPHA)) return 0;
    for (int ch = layer_flags & LR_UNPREMULTIPLIED_ALPHA ? 3 : 0; ch < 4; ++ch) {
        float at_one = scale[ch] + bias[ch];  // the largest value is at texel 0 or texel 1
        if (!(bias[ch] <= zero) || !(at_one <= zero)) return 0;  // also NaN
    }
    return 1;
}

