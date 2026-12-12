// Feeds an IVF AV1 stream to FFmpeg's av1_v4l2m2m (Iris) and to libdav1d, and
// prints per-picture error flags and a luma hash for each, so the two can be
// compared. Usage: av1_iris_probe <file.ivf> <hw|sw> [strip-td] [max-frames]
#include <libavcodec/avcodec.h>
#include <libavutil/opt.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

static uint64_t luma_hash(const AVFrame *f) {
    uint64_t h = 1469598103934665603ull;
    for (int y = 0; y < f->height; y++) {
        const uint8_t *row = f->data[0] + (size_t)y * f->linesize[0];
        for (int x = 0; x < f->width; x++) { h ^= row[x]; h *= 1099511628211ull; }
    }
    return h;
}

static int drain(AVCodecContext *c, AVFrame *f, int *count, int *errors) {
    for (;;) {
        int r = avcodec_receive_frame(c, f);
        if (r == AVERROR(EAGAIN) || r == AVERROR_EOF) return r;
        if (r < 0) { fprintf(stderr, "receive: %s\n", av_err2str(r)); return r; }
        printf("pic %d pts=%lld %dx%d fmt=%d err=0x%x hash=%016llx\n", *count, (long long)f->pts, f->width,
               f->height, f->format, f->decode_error_flags, (unsigned long long)luma_hash(f));
        if (f->decode_error_flags) (*errors)++;
        (*count)++;
        av_frame_unref(f);
    }
}

// Remove temporal delimiter OBUs (type 2) as MP4 samples carry none.
static size_t strip_td(uint8_t *d, size_t n) {
    size_t in = 0, out = 0;
    while (in < n) {
        uint8_t h = d[in];
        int type = (h >> 3) & 0xF, ext = (h >> 2) & 1, has_size = (h >> 1) & 1;
        if (!has_size) { memmove(d + out, d + in, n - in); out += n - in; break; }
        size_t p = in + 1 + ext, size = 0; int shift = 0;
        while (p < n) { uint8_t b = d[p++]; size |= (size_t)(b & 0x7F) << shift; shift += 7; if (!(b & 0x80)) break; }
        size_t end = p + size; if (end > n) end = n;
        if (type != 2) { memmove(d + out, d + in, end - in); out += end - in; }
        in = end;
    }
    return out;
}

int main(int argc, char **argv) {
    if (argc < 3) { fprintf(stderr, "usage: %s file.ivf hw|sw [strip-td] [max]\n", argv[0]); return 2; }
    int hw = !strcmp(argv[2], "hw"), strip = argc > 3 && !strcmp(argv[3], "strip-td");
    int max = argc > 4 ? atoi(argv[4]) : 1000000;
    FILE *in = fopen(argv[1], "rb");
    if (!in) { perror(argv[1]); return 1; }
    uint8_t hdr[32];
    if (fread(hdr, 1, 32, in) != 32 || memcmp(hdr, "DKIF", 4)) { fprintf(stderr, "not IVF\n"); return 1; }
    int w = hdr[12] | hdr[13] << 8, h = hdr[14] | hdr[15] << 8;
    const AVCodec *codec = avcodec_find_decoder_by_name(hw ? "av1_v4l2m2m" : "libdav1d");
    if (!codec) { fprintf(stderr, "no decoder\n"); return 1; }
    AVCodecContext *c = avcodec_alloc_context3(codec);
    c->width = c->coded_width = w; c->height = c->coded_height = h;
    c->pix_fmt = AV_PIX_FMT_NV12; c->pkt_timebase = (AVRational){1, 1000};
    AVDictionary *o = NULL;
    if (hw) { av_dict_set(&o, "num_output_buffers", "4", 0); av_dict_set(&o, "num_capture_buffers", "16", 0); }
    int r = avcodec_open2(c, codec, &o); av_dict_free(&o);
    if (r < 0) { fprintf(stderr, "open: %s\n", av_err2str(r)); return 1; }
    printf("stream %dx%d decoder %s strip-td=%d\n", w, h, codec->name, strip);
    AVFrame *f = av_frame_alloc(); AVPacket *p = av_packet_alloc();
    int count = 0, errors = 0, sent = 0;
    uint8_t fh[12];
    while (sent < max && fread(fh, 1, 12, in) == 12) {
        uint32_t size = fh[0] | fh[1] << 8 | fh[2] << 16 | (uint32_t)fh[3] << 24;
        if (av_new_packet(p, size) < 0 || fread(p->data, 1, size, in) != size) break;
        if (strip) p->size = (int)strip_td(p->data, size);
        p->pts = p->dts = sent++;
        for (;;) {
            r = avcodec_send_packet(c, p);
            if (r != AVERROR(EAGAIN)) break;
            drain(c, f, &count, &errors);
        }
        av_packet_unref(p);
        if (r < 0) { fprintf(stderr, "send: %s\n", av_err2str(r)); break; }
        drain(c, f, &count, &errors);
    }
    avcodec_send_packet(c, NULL);
    while (drain(c, f, &count, &errors) == AVERROR(EAGAIN)) {}
    printf("done: sent %d, pictures %d, flagged %d\n", sent, count, errors);
    avcodec_free_context(&c); av_frame_free(&f); av_packet_free(&p); fclose(in);
    return 0;
}
