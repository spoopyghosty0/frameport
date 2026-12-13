// FramePort FrameBridge: tells FramePort's foveation centring layer (native/foveation/centre.h, in
// libVkLayer_fdm_darken.so, which this library links on arm64) where each eye's view is (GitHub #394). Every
// xrEndFrame: the first projection layer's views as swapchain size, array layer, imageRect and the eye's optical
// centre (the straight-ahead direction from the view's FOV angles; not the rect's centre when the FOV is
// asymmetric), in the rows of the Vulkan image the density map covers (GLES through Zink: GL's bottom row is the
// image's first row). Sent only when something changed.
#include <stddef.h>

typedef struct {
    uint32_t width, height, layer;
    int32_t x, y, w, h;
    float cx, cy;
} fdm_view_info;

// The eyes' FOV as the runtime's latest xrLocateViews gave it (Valve's gaze is measured in it).
static XrFovf fdm_located_fov[2];
static int fdm_located_count;

static void fdm_note_located(uint32_t count, const XrView *views) {
    if (!views) return;
    for (uint32_t v = 0; v < count && v < 2; ++v) fdm_located_fov[v] = views[v].fov;
    fdm_located_count = count < 2 ? (int)count : 2;
}

// One eye's view; 0 when the swapchain or the FOV is unusable. *rebased: x/y/w/h are the eye's real FOV in the image.
static int fdm_view_of(const XrCompositionLayerProjectionView *pv, uint32_t index, int gles, fdm_view_info *o,
                       int *rebased) {
    uint32_t w = 0, h = 0;
    *rebased = 0;
    if (!swapchain_size(pv->subImage.swapchain, &w, &h)) return 0;
    const XrRect2Di *r = &pv->subImage.imageRect;
    float l = tanf(pv->fov.angleLeft), rt = tanf(pv->fov.angleRight);
    float up = tanf(pv->fov.angleUp), dn = tanf(pv->fov.angleDown);
    if (!(rt - l > 1e-4f) || !(up - dn > 1e-4f) || r->extent.width <= 0 || r->extent.height <= 0) return 0;
    o->width = w, o->height = h, o->layer = pv->subImage.imageArrayIndex;
    o->x = r->offset.x, o->y = r->offset.y, o->w = r->extent.width, o->h = r->extent.height;
    o->cx = (float)r->offset.x + (float)r->extent.width * (-l / (rt - l));
    o->cy = (float)r->offset.y + (float)r->extent.height * ((gles ? -dn : up) / (up - dn));
    // Valve's gaze offset is the gaze in the eye's real FOV (the runtime's; NDC x half the render area), and the
    // centring layer places it in x/y/w/h. A game that renders another FOV than the eye's (Unity's symmetric
    // projection, Demeo: submitted -1.03/+1.03, the eye -1.03/+0.88) needs the eye's real FOV as it lies in the image;
    // with the rect itself the gaze landed at the asymmetric eye's centre, towards the nose (GitHub #520).
    if ((int)index < fdm_located_count) {
        const XrFovf *f = &fdm_located_fov[index];
        float el = tanf(f->angleLeft), er = tanf(f->angleRight), eu = tanf(f->angleUp), ed = tanf(f->angleDown);
        if (er - el > 1e-4f && eu - ed > 1e-4f &&
            fabsf(el - l) + fabsf(er - rt) + fabsf(eu - up) + fabsf(ed - dn) > 0.01f) {
            float fx = (float)r->extent.width / (rt - l), fy = (float)r->extent.height / (up - dn);
            o->x = r->offset.x + (int32_t)lroundf((el - l) * fx);
            o->w = (int32_t)lroundf((er - el) * fx);
            o->y = r->offset.y + (int32_t)lroundf((gles ? ed - dn : up - eu) * fy);
            o->h = (int32_t)lroundf((eu - ed) * fy);
            if (o->w > 0 && o->h > 0) *rebased = 1;
            else o->x = r->offset.x, o->y = r->offset.y, o->w = r->extent.width, o->h = r->extent.height;
        }
    }
    return 1;
}

// In libVkLayer_fdm_darken.so (a DT_NEEDED of the arm64 build); NULL without it (32-bit builds).
extern void fp_fdm_set_views(const fdm_view_info *views, uint32_t count) __attribute__((weak));
// Settings fdm_bin_w/fdm_bin_h (per game): the bin size Turnip uses for the eye passes, for when the layer's own
// computation of it (centre.h) is wrong or undecided.
extern void fp_fdm_set_bin(uint32_t width, uint32_t height) __attribute__((weak));

static void fdm_views_end_frame(const XrFrameEndInfo *info) {
    void (*set_views)(const fdm_view_info *, uint32_t) = fp_fdm_set_views;
    if (!set_views || !info) return;
    static int bin_sent;
    if (!bin_sent && fdm_bin_w && fdm_bin_h && fp_fdm_set_bin) {
        fp_fdm_set_bin(fdm_bin_w, fdm_bin_h);
        LOG("fdm views: bin size %ux%u from fdm_bin_w/fdm_bin_h", fdm_bin_w, fdm_bin_h);
    }
    bin_sent = 1;
    const XrCompositionLayerProjection *proj = NULL;
    for (uint32_t i = 0; i < info->layerCount && !proj; ++i)
        if (info->layers[i] && info->layers[i]->type == XR_TYPE_COMPOSITION_LAYER_PROJECTION)
            proj = (const XrCompositionLayerProjection *)info->layers[i];
    if (!proj) return;  // keep the last views (a frame of quads only doesn't move the eyes)
    fdm_view_info views[4];
    int rebased[4] = {0};
    uint32_t n = 0;
    for (uint32_t v = 0; v < proj->viewCount && n < 4; ++v)
        n += (uint32_t)fdm_view_of(&proj->views[v], v, !vk.device, &views[n], &rebased[n]);
    static fdm_view_info last[4];
    static uint32_t last_n;
    // the FOV moves a little every frame: resend when a centre moved by a pixel or more
    int changed = n != last_n;
    for (uint32_t i = 0; i < n && !changed; ++i)
        changed = memcmp(&views[i], &last[i], offsetof(fdm_view_info, cx)) || fabsf(views[i].cx - last[i].cx) >= 1.0f ||
                  fabsf(views[i].cy - last[i].cy) >= 1.0f;
    if (!changed) return;
    memcpy(last, views, sizeof(views));
    last_n = n;
    set_views(views, n);
    static int logged;
    for (uint32_t i = 0; i < n && logged < 8; ++i, ++logged)
        LOG("fdm views: %ux%u layer %u %s=%d,%d %dx%d optical centre %.0f,%.0f", views[i].width, views[i].height,
            views[i].layer, rebased[i] ? "eye's FOV in the image (game renders another FOV)" : "rect", views[i].x,
            views[i].y, views[i].w, views[i].h, views[i].cx, views[i].cy);
}
