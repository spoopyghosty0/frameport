// SPDX-License-Identifier: GPL-3.0-only
// Android OMX integration for Iris stateful V4L2 video decoding. No OpenXR
// layer/pose manipulation, asset rewriting or package-specific behaviour.
#define LOG_TAG "FramePortVideo"
#include <media/stagefright/omx/SoftVideoDecoderOMXComponent.h>
#include <media/hardware/OMXPluginBase.h>
#include <media/openmax/OMX_IndexExt.h>
#include <media/hardware/HardwareAPI.h>
#include <media/stagefright/foundation/ColorUtils.h>
#include <android/hardware_buffer.h>
#include <unistd.h>
#include <fcntl.h>
#include <sys/ioctl.h>
#include <linux/videodev2.h>
#ifndef V4L2_PIX_FMT_AV1
#define V4L2_PIX_FMT_AV1 v4l2_fourcc('A','V','0','1')  // stateful AV1 OBU stream (Iris)
#endif
#include <utils/String8.h>
#include <arm_neon.h>
#include <cstring>
#include <cerrno>
#include <pthread.h>
#include <time.h>
#include <poll.h>
#include "yuv_copy.h"
#include "yuv_color.h"
#include "hevc_profile.h"
#include "hdr_tonemap.h"
extern "C" {
#include <libavcodec/avcodec.h>
#include <libavutil/opt.h>
#include <libavutil/mastering_display_metadata.h>
extern const YuvConstants kYvuH709Constants, kYvuI601Constants;
extern const YuvConstants kYvuJPEGConstants;
void NV21ToARGBRow_Any_NEON(const uint8_t*,const uint8_t*,uint8_t*,const YuvConstants*,int);
void I422ToARGBRow_Any_NEON(const uint8_t*,const uint8_t*,const uint8_t*,uint8_t*,const YuvConstants*,int);
AHardwareBuffer *ANativeWindowBuffer_getHardwareBuffer(ANativeWindowBuffer*);
const native_handle_t *AHardwareBuffer_getNativeHandle(const AHardwareBuffer*);
int frameport_v4l2_export_frame(const AVFrame*);
int frameport_v4l2_frame_buffer(const AVFrame*,const void**,const void**);
}
#include "dma_copy.h"

namespace android {
// Main 10 decodes in software (Iris on the Frame's kernel has no 10-bit
// capture format) and is narrowed to the 8-bit outputs.
static const CodecProfileLevel hevc_profiles[]={{OMX_VIDEO_HEVCProfileMain,OMX_VIDEO_HEVCMainTierLevel62},
    {OMX_VIDEO_HEVCProfileMain10,OMX_VIDEO_HEVCMainTierLevel51}};
// Android reports constrained AVC streams under their own profile values;
// stock decoders list them so format-aware clients can match them.
static const CodecProfileLevel avc_profiles[]={
    {(OMX_U32)OMX_VIDEO_AVCProfileConstrainedBaseline,OMX_VIDEO_AVCLevel62},
    {OMX_VIDEO_AVCProfileBaseline,OMX_VIDEO_AVCLevel62},
    {(OMX_U32)OMX_VIDEO_AVCProfileConstrainedHigh,OMX_VIDEO_AVCLevel62},
    {OMX_VIDEO_AVCProfileMain,OMX_VIDEO_AVCLevel62},
    {OMX_VIDEO_AVCProfileHigh,OMX_VIDEO_AVCLevel62}};
static const CodecProfileLevel vp9_profiles[]={{OMX_VIDEO_VP9Profile0,OMX_VIDEO_VP9Level62}};
#ifdef FRAMEPORT_EXPERIMENTAL_8K
// Experimental 8K build only (build.py --experimental-8k). The platform's
// OMX headers name the AV1 coding type but no AV1 profiles; these are
// MediaCodecInfo.CodecProfileLevel's values (AV1ProfileMain8, AV1Level61),
// which Android passes through from OMX unchanged.
static const CodecProfileLevel av1_profiles[]={{0x1,0x20000}};
#endif
struct DecoderKind {
    const char *name,*role,*mime,*hardware,*software;
    OMX_VIDEO_CODINGTYPE coding;
    uint32_t fourcc;
    const CodecProfileLevel *profiles;
    unsigned profile_count;
    // What Iris returns pictures for on the Frame: VP9 at 7680x3840 opened but
    // never returned one (2026-10-09), so larger VP9 decodes in software.
    unsigned max_width,max_height;
    // hardware == nullptr: a software-only component (FFmpeg's decoder inside
    // this plugin, never Iris). Apps that only accept decoders Android reports
    // as hardware accelerated (YouTube: VP9, the codec of its 1440p/4K streams)
    // take it where they skip Android's own OMX.google software decoders.
};
static const DecoderKind kinds[]={
    {"OMX.frameport.hevc.decoder","video_decoder.hevc","video/hevc","hevc_v4l2m2m","hevc",
        OMX_VIDEO_CodingHEVC,V4L2_PIX_FMT_HEVC,hevc_profiles,2,8192,8192},
    {"OMX.frameport.avc.decoder","video_decoder.avc","video/avc","h264_v4l2m2m","h264",
        OMX_VIDEO_CodingAVC,V4L2_PIX_FMT_H264,avc_profiles,5,8192,8192},
    // VP9 is software only: on the Frame's kernel, closing an Iris VP9 session
    // and opening another (YouTube does it at every video and view change)
    // faulted the kernel (README "VP9 sessions"). FFmpeg's VP9 decoder plays
    // 4K60 in software on the Frame (YouTube VR, 2026-12-07).
    {"OMX.frameport.vp9.decoder","video_decoder.vp9","video/x-vnd.on2.vp9",nullptr,"vp9",
        OMX_VIDEO_CodingVP9,V4L2_PIX_FMT_VP9,vp9_profiles,1,4096,2304},
#ifdef FRAMEPORT_EXPERIMENTAL_8K
    // Experimental: AV1 (YouTube serves 8K as AV1). Iris lists AV1 ("AV01",
    // 96..8192) on the Frame's kernel; it takes only pictures above 4K here
    // (kIrisAv1MinPixels), smaller ones and any Iris failure decode in dav1d.
    {"OMX.frameport.av1.decoder","video_decoder.av1","video/av01","av1_v4l2m2m","libdav1d",
        OMX_VIDEO_CodingAV1,V4L2_PIX_FMT_AV1,av1_profiles,1,8192,8192},
#endif
};
static constexpr unsigned kind_count=sizeof(kinds)/sizeof(kinds[0]);
// Up to 640x480 (e.g. a game's looping UI videos) decodes in software, leaving Iris free.
static constexpr uint64_t kSmallVideoPixels=640ull*480;
#ifdef FRAMEPORT_EXPERIMENTAL_8K
// AV1 on Iris: only above 4K (dav1d plays 4K60 in software), and a new Iris AV1
// session waits until the last one closed at least this long ago. Closing an Iris
// VP9 session and opening another within a second preceded both kernel faults
// seen on this Frame (README "VP9 sessions"); YouTube reopens its decoder at
// every video and view change.
static constexpr uint64_t kIrisAv1MinPixels=3840ull*2160;
static constexpr int64_t kIrisAv1ReopenGapNs=2000000000ll;
// After Iris fails mid-video the session continues in dav1d (an 8K panorama there runs below 60 fps at full CPU).
// It returns to Iris at a keyframe once this long has passed, at most kIrisAv1Returns times per session.
static constexpr int64_t kIrisAv1ReturnAfterNs=5000000000ll;
static constexpr int kIrisAv1Returns=3;
static int64_t iris_av1_closed_ns=0;
static pthread_mutex_t iris_av1_mutex=PTHREAD_MUTEX_INITIALIZER;
#endif
// When the media service loaded the plugin (= the container's start).
static int64_t plugin_loaded_ns=0;
class ColorWorkers {
    struct Worker {ColorWorkers *owner;unsigned band,seen;pthread_t thread;};
    Worker workers[3];unsigned count=0,generation=0,complete=0;
    bool started=false,stopping=false;
    pthread_mutex_t mutex=PTHREAD_MUTEX_INITIALIZER;
    pthread_cond_t work=PTHREAD_COND_INITIALIZER,done=PTHREAD_COND_INITIALIZER;
    AVFrame *frame=nullptr;uint8_t *output=nullptr;size_t stride=0;
    const YuvConstants *matrix=nullptr;
    FramePortYuvPlane planes[3]={};bool native_yuv=false;
    void (*job)(void*,unsigned,unsigned)=nullptr;void *job_context=nullptr;
    void rows(unsigned band) {
        unsigned bands=count+1;
        if(job){job(job_context,band,bands);return;}
        if(frame->format==AV_PIX_FMT_YUV420P || frame->format==AV_PIX_FMT_YUVJ420P){
            unsigned begin=(frame->height/2)*band/bands,end=(frame->height/2)*(band+1)/bands;
            if(native_yuv){
                // Semi-planar output (U and V interleaved, either order): write both chroma
                // planes in one NEON pass. Byte by byte, 8K chroma took most of the 15 ms copy.
                uint8_t *const u_out=planes[1].data,*const v_out=planes[2].data;
                const bool interleaved=planes[1].pixel_stride==2 && planes[2].pixel_stride==2 &&
                    planes[1].row_stride==planes[2].row_stride && (v_out==u_out+1 || u_out==v_out+1);
                for(unsigned plane=0;plane<3;plane++){
                    if(interleaved && plane){
                        const unsigned width=frame->width/2;const bool u_first=v_out==u_out+1;
                        for(unsigned row=begin;row<end;row++){
                            const uint8_t *a=frame->data[u_first?1:2]+row*frame->linesize[u_first?1:2];
                            const uint8_t *b=frame->data[u_first?2:1]+row*frame->linesize[u_first?2:1];
                            uint8_t *dst=(u_first?u_out:v_out)+row*planes[1].row_stride;
                            unsigned x=0;
                            for(;x+16<=width;x+=16){uint8x16x2_t pair={{vld1q_u8(a+x),vld1q_u8(b+x)}};vst2q_u8(dst+2*x,pair);}
                            for(;x<width;x++){dst[2*x]=a[x];dst[2*x+1]=b[x];}
                        }
                        break;
                    }
                    unsigned first=plane?begin:2*begin,last=plane?end:2*end,width=plane?frame->width/2:frame->width;
                    for(unsigned row=first;row<last;row++){
                        const uint8_t *src=frame->data[plane]+row*frame->linesize[plane];
                        uint8_t *dst=planes[plane].data+row*planes[plane].row_stride;
                        if(planes[plane].pixel_stride==1)memcpy(dst,src,width);
                        else for(unsigned x=0;x<width;x++)dst[x*planes[plane].pixel_stride]=src[x];
                    }
                }
            }else for(unsigned row=2*begin;row<2*end;row++)
                I422ToARGBRow_Any_NEON(frame->data[0]+row*frame->linesize[0],
                    frame->data[2]+(row/2)*frame->linesize[2],frame->data[1]+(row/2)*frame->linesize[1],
                    output+row*stride*4,matrix,frame->width);
            return;
        }
        if(native_yuv){
            frameport_yuv_copy_band(frame->data[0],frame->data[1],frame->width,frame->height,
                frame->linesize[0],frame->linesize[1],planes,band,bands);return;
        }
        int begin=frame->height*band/bands,end=frame->height*(band+1)/bands;
        for(int row=begin;row<end;row++)
            NV21ToARGBRow_Any_NEON(frame->data[0]+row*frame->linesize[0],
                frame->data[1]+(row/2)*frame->linesize[1],output+row*stride*4,matrix,frame->width);
    }
    static void *thread(void *arg) {
        auto &worker=*static_cast<Worker*>(arg);auto &pool=*worker.owner;unsigned seen=worker.seen;
        pthread_mutex_lock(&pool.mutex);
        for(;;) {
            while(!pool.stopping && seen==pool.generation)pthread_cond_wait(&pool.work,&pool.mutex);
            if(pool.stopping)break;
            seen=pool.generation;pthread_mutex_unlock(&pool.mutex);
            pool.rows(worker.band);
            pthread_mutex_lock(&pool.mutex);
            if(++pool.complete==pool.count)pthread_cond_signal(&pool.done);
        }
        pthread_mutex_unlock(&pool.mutex);return nullptr;
    }
    void start() {
        if(started)return;
        started=true;
        for(unsigned i=0;i<3;i++) {
            // Only this thread advances the generation, so a helper
            // created now waits for the next picture, never a stale one.
            workers[i]={this,i+1,generation,{}};
            if(pthread_create(&workers[i].thread,nullptr,thread,&workers[i]))break;
            count++;
        }
    }
public:
    /** Run fn(context, band, bands) over every band, this thread taking band 0. */
    void run(void (*fn)(void*,unsigned,unsigned),void *context) {
        start();
        pthread_mutex_lock(&mutex);
        job=fn;job_context=context;complete=0;generation++;
        pthread_cond_broadcast(&work);pthread_mutex_unlock(&mutex);
        rows(0);
        pthread_mutex_lock(&mutex);
        while(complete<count)pthread_cond_wait(&done,&mutex);
        job=nullptr;
        pthread_mutex_unlock(&mutex);
    }
    void convert(AVFrame *source,uint8_t *destination,size_t pitch,const YuvConstants *constants,
        const AHardwareBuffer_Planes *native=nullptr) {
        // Start helpers when a large picture first appears, including after
        // an adaptive stream begins at a lower resolution.
        if(source->width*source->height>=4096*2048)start();
        pthread_mutex_lock(&mutex);
        frame=source;output=destination;stride=pitch;matrix=constants;complete=0;generation++;
        native_yuv=native!=nullptr;
        if(native)for(unsigned i=0;i<3;i++)planes[i]={static_cast<uint8_t*>(native->planes[i].data),
            native->planes[i].rowStride,native->planes[i].pixelStride};
        pthread_cond_broadcast(&work);pthread_mutex_unlock(&mutex);
        rows(0);
        pthread_mutex_lock(&mutex);
        while(complete<count)pthread_cond_wait(&done,&mutex);
        pthread_mutex_unlock(&mutex);
    }
    ~ColorWorkers() {
        pthread_mutex_lock(&mutex);stopping=true;pthread_cond_broadcast(&work);pthread_mutex_unlock(&mutex);
        for(unsigned i=0;i<count;i++)pthread_join(workers[i].thread,nullptr);
        pthread_cond_destroy(&work);pthread_cond_destroy(&done);pthread_mutex_destroy(&mutex);
    }
};
class FramePortVideo final : public SoftVideoDecoderOMXComponent {
    const DecoderKind &kind;
    ColorWorkers color;
    FramePortDmaCopy gpu;
    bool gpu_allowed=true;
    AVCodecContext *codec=nullptr;
    AVCodecParserContext *parser=nullptr;
    AVFrame *frame=av_frame_alloc(),*narrow=av_frame_alloc();
    // HDR pictures are tone mapped to SDR BT.709 while narrowed (hdr_tonemap.h); the output then reports BT.709
    fp_tonemap *tonemap=nullptr;
    bool tone_mapped=false;
    uint8_t *config=nullptr;
    size_t config_size=0;
    bool failed=false,held=false,drained=false,replace_config=false,surface=false;
    bool native_enabled=false,metadata=false;
    bool hardware_active=false,prefer_software=false,eos_submitted=false,replay_eos=false;
    bool prepend_config=false;
    Vector<AVPacket*> history;
    size_t history_bytes=0;
    ssize_t replay_next=-1;
    int64_t last_output_pts=AV_NOPTS_VALUE,discard_until=AV_NOPTS_VALUE;
    static constexpr OMX_INDEXTYPE native_index=(OMX_INDEXTYPE)0x7f010001;
    static constexpr OMX_INDEXTYPE metadata_index=(OMX_INDEXTYPE)0x7f010002;
    static constexpr OMX_INDEXTYPE usage_index=(OMX_INDEXTYPE)0x7f010003;
    int64_t eos_pts=0;
    int64_t iris_lost_ns=0;  // experimental 8K: when Iris failed mid-video (0: it didn't)
    int iris_returns=0;
    // One DMA-buf export per capture buffer, kept while the decoder lives. Each
    // VIDIOC_EXPBUF makes a new DMA-buf, so exporting per frame made the GPU
    // import (and evict) a full picture's buffer for every frame.
    struct Export {int fd=-1;const void *mapping=nullptr;int width=0,height=0;};
    std::vector<Export> exports;const void *exports_context=nullptr;
    void closeExports(){for(auto &e:exports)if(e.fd>=0)close(e.fd);exports.clear();exports_context=nullptr;}
    int exportedFrame(){
        const void *context=nullptr,*mapping=nullptr;
        int index=frameport_v4l2_frame_buffer(frame,&context,&mapping);
        if(index<0 || index>=256)return -1;
        if(context!=exports_context){closeExports();exports_context=context;}
        if((size_t)index>=exports.size())exports.resize(index+1);
        Export &e=exports[index];
        if(e.fd>=0 && (e.mapping!=mapping || e.width!=frame->width || e.height!=frame->height)){close(e.fd);e.fd=-1;}
        if(e.fd<0){
            e.fd=frameport_v4l2_export_frame(frame);if(e.fd<0)return -1;
            e.mapping=mapping;e.width=frame->width;e.height=frame->height;
        }
        return e.fd;
    }
    void freeCodec() {
        closeExports();
#ifdef FRAMEPORT_EXPERIMENTAL_8K
        if(codec && hardware_active && kind.coding==OMX_VIDEO_CodingAV1){
            avcodec_free_context(&codec);
            pthread_mutex_lock(&iris_av1_mutex);iris_av1_closed_ns=clockNs();pthread_mutex_unlock(&iris_av1_mutex);
            ALOGI("Iris %s session closed",kind.mime);return;
        }
#endif
        avcodec_free_context(&codec);
    }
    static int64_t clockNs() {timespec ts;clock_gettime(CLOCK_MONOTONIC,&ts);return ts.tv_sec*1000000000ll+ts.tv_nsec;}
    int64_t stats_start=0, stats_lock=0, stats_convert=0, stats_unlock=0;
    unsigned stats_frames=0,stats_gpu=0,stats_no_input=0,stats_no_output=0;
    int64_t stats_receive=0,stats_send=0,stats_wait=0;
    // Overlapping the GPU copy with feeding the decoder (the buffer handed back before the next
    // picture or leaving onQueueFilled) made 8K worse on the Frame: the copy took 13-17 ms
    // while Iris decoded alongside it instead of about 8 ms on its own, and the Japan 8K test
    // video stuttered throughout (2026-12-08). Kept off; the code stays for later measurement.
    static constexpr bool overlap_copy=false;
    OMX_BUFFERHEADERTYPE *pending_header=nullptr;
    void finishPending(){
        if(!pending_header)return;
        OMX_BUFFERHEADERTYPE *header=pending_header;pending_header=nullptr;
        int64_t start=clockNs();bool ok=gpu.finish();stats_wait+=clockNs()-start;
        if(!ok)header->nFilledLen=0;
        notifyFillBufferDone(header);
        av_frame_unref(frame);held=false;
        if(!ok){gpu_allowed=false;fail(AVERROR(EIO),"GPU video transfer");}
    }
    struct PendingGuard{FramePortVideo *self;~PendingGuard(){self->finishPending();}};
    size_t copy_regions_logged=0;
    bool gpuCopy(AHardwareBuffer *hardware,const AHardwareBuffer_Planes &planes,bool wait) {
        if(planes.planes[1].pixelStride!=2 || planes.planes[2].pixelStride!=2 ||
            planes.planes[1].rowStride!=planes.planes[2].rowStride ||
            (uintptr_t)planes.planes[2].data!=(uintptr_t)planes.planes[1].data+1 ||
            (uintptr_t)planes.planes[1].data<(uintptr_t)planes.planes[0].data)return false;
        const auto *handle=AHardwareBuffer_getNativeHandle(hardware);
        // CrOS gralloc includes duplicate plane fds and a metadata fd. The
        // first fd holds the linear pixels; copy() bounds-checks both planes.
        if(!handle || handle->numFds<1)return false;
        int source=exportedFrame();if(source<0)return false;
        uint64_t src_uv=(uintptr_t)frame->data[1]-(uintptr_t)frame->data[0];
        uint64_t dst_uv=(uintptr_t)planes.planes[1].data-(uintptr_t)planes.planes[0].data;
        std::vector<VkBufferCopy> regions;
        auto append=[&](VkDeviceSize src,VkDeviceSize dst,VkDeviceSize bytes){
            if(!regions.empty() && regions.back().srcOffset+regions.back().size==src &&
                regions.back().dstOffset+regions.back().size==dst)regions.back().size+=bytes;
            else regions.push_back({src,dst,bytes});
        };
        for(int row=0;row<frame->height;row++)
            append((uint64_t)row*frame->linesize[0],(uint64_t)row*planes.planes[0].rowStride,frame->width);
        for(int row=0;row<frame->height/2;row++)
            append(src_uv+(uint64_t)row*frame->linesize[1],dst_uv+(uint64_t)row*planes.planes[1].rowStride,frame->width);
        if(regions.size()!=copy_regions_logged){
            copy_regions_logged=regions.size();
            ALOGI("GPU copy %dx%d: %zu regions (source rows %d/%d, uv at %llu; destination rows %u/%u, uv at %llu)",
                frame->width,frame->height,regions.size(),frame->linesize[0],frame->linesize[1],(unsigned long long)src_uv,
                planes.planes[0].rowStride,planes.planes[1].rowStride,(unsigned long long)dst_uv);
        }
        return gpu.copy(source,handle->data[0],regions.data(),regions.size(),wait);
    }
    void clearHistory() {
        for(size_t i=0;i<history.size();i++){AVPacket *packet=history[i];av_packet_free(&packet);}
        history.clear();history_bytes=0;replay_next=-1;
    }
    void rememberInput(const AVPacket *packet) {
        if(!hardware_active)return;
        if(packet->flags&AV_PKT_FLAG_KEY){
            // Keep the preceding GOP too: the new keyframe can be submitted
            // before older reordered pictures have finished coming out.
            ssize_t previous=-1;
            for(size_t i=0;i<history.size();i++)if(history[i]->flags&AV_PKT_FLAG_KEY)previous=i;
            if(previous>0){
                for(ssize_t i=0;i<previous;i++){
                    AVPacket *old=history[i];history_bytes-=old->size;av_packet_free(&old);
                }
                history.removeItemsAt(0,previous);
            }
        }
        // References to compressed input, not copies of decoded panoramas.
        // Bound memory for unusually long GOPs or malformed streams.
        if(history_bytes+(size_t)packet->size>64*1024*1024 || history.size()>=512)clearHistory();
        if(history.empty() && !(packet->flags&AV_PKT_FLAG_KEY))return;
        AVPacket *copy=av_packet_clone(packet);
        if(!copy)return;
        if(history.add(copy)<0){av_packet_free(&copy);return;}
        history_bytes+=copy->size;
    }
    bool annexB() const {
        // H.264/HEVC parameter sets with start codes can go in-band. VP9's
        // configuration is container metadata, never bitstream data.
        return kind.coding!=OMX_VIDEO_CodingVP9 && config_size>=4 && !config[0] && !config[1] &&
            (config[2]==1 || (!config[2] && config[3]==1));
    }
    // AV1 on Iris: the stream it takes is the Section 5 OBU stream with a temporal
    // delimiter opening each temporal unit and the sequence header in-band. MP4
    // (and so Android's input) drops the delimiters and keeps the sequence header
    // in av1C (marker byte 0x81, 4 header bytes, then configOBUs). Without them
    // Iris flagged its first picture as an error (2026-12-07).
    static constexpr unsigned kAv1FlaggedRunLimit=120;  // ~2 s at 60 fps without a shown picture
    unsigned av1_errors=0,av1_good=0,av1_flagged_run=0;
    bool av1Hardware() const {return hardware_active && kind.coding==OMX_VIDEO_CodingAV1;}
    size_t av1ConfigObus() const {return config_size>4 && config[0]==0x81?config_size-4:0;}
    bool inBandConfig() const {return annexB() || (av1Hardware() && av1ConfigObus());}
    void fail(int result,const char *operation) {
        char message[128];av_strerror(result,message,sizeof(message));
        ALOGE("%s failed: %s",operation,message);
        failed=true;notify(OMX_EventError,OMX_ErrorHardware,0,nullptr);
    }
    static unsigned captureBuffers(const DecoderKind &kind,uint64_t pixels) {
        // FFmpeg's general-purpose capture budget (20) suits ordinary sizes.
        // Reference pictures shrink as pictures grow (HEVC level 6.x DPB
        // limits; H.264 level 6.2 allows fewer), so 20 panorama-sized buffers
        // would hold about 1 GB at 8K. VP9 can keep 8 references at any size.
        // Unknown sizes keep the full budget.
        const uint64_t max_luma=35651584;
        unsigned references=pixels<=max_luma/4?16:pixels<=max_luma/2?12:pixels<=max_luma*3/4?8:6;
        if(kind.coding==OMX_VIDEO_CodingVP9 && references<9)references=9;
#ifdef FRAMEPORT_EXPERIMENTAL_8K
        // AV1 also keeps 8 reference slots at any size. Six left Iris two
        // spare buffers at 7680x4320, and its output fell below 60 fps while
        // a picture was being copied (5760x4320 got eight and kept up).
        if(kind.coding==OMX_VIDEO_CodingAV1 && references<9)references=9;
#endif
        // Room for the picture being decoded, one held for output and queueing.
        return references+4<20?references+4:20;
    }
    int openCodec(const char *name,bool hardware) {
        const AVCodec *implementation=avcodec_find_decoder_by_name(name);
        if(!implementation || !frame || !narrow)return AVERROR(ENOMEM);
        codec=avcodec_alloc_context3(implementation);
        if(!codec)return AVERROR(ENOMEM);
        const auto &input=editPortInfo(kInputPortIndex)->mDef.format.video;
        codec->width=codec->coded_width=input.nFrameWidth;
        codec->height=codec->coded_height=input.nFrameHeight;
        codec->pkt_timebase=AVRational{1,1000000};
        codec->pix_fmt=AV_PIX_FMT_NV12;
        if(config_size) {
            codec->extradata=(uint8_t*)av_mallocz(config_size+AV_INPUT_BUFFER_PADDING_SIZE);
            if(!codec->extradata)return AVERROR(ENOMEM);
            memcpy(codec->extradata,config,config_size);codec->extradata_size=(int)config_size;
        }
        AVDictionary *options=nullptr;
        if(hardware){
            av_dict_set(&options,"num_output_buffers","2",0);
            // Leave room for reference/reordered pictures: a four-buffer
            // budget stalled a valid H.264 stream on Iris.
            av_dict_set_int(&options,"num_capture_buffers",
                captureBuffers(kind,(uint64_t)input.nFrameWidth*input.nFrameHeight),0);
        }else{
#ifdef FRAMEPORT_EXPERIMENTAL_8K
            codec->thread_count=0;  // one per core: 8K in software needs all of them
#else
            codec->thread_count=4;
#endif
            codec->thread_type=FF_THREAD_FRAME|FF_THREAD_SLICE;
        }
        int result=avcodec_open2(codec,implementation,&options);av_dict_free(&options);
        return result;
    }
    bool openDecoder(const uint8_t *first,size_t first_size) {
        if(codec)return true;
        const auto &size=editPortInfo(kInputPortIndex)->mDef.format.video;
        int result=AVERROR(ENODEV);
        // Iris accepts a Main 10 session but returns no pictures: decode
        // anything beyond 8-bit Main in software. Parameter sets come as
        // CODECCONFIG or in-band in the first access unit.
        if(kind.coding==OMX_VIDEO_CodingHEVC && !prefer_software) {
            int profile=config_size?hevc_profile(config,config_size):-1;
            if(profile<0)profile=hevc_profile(first,first_size);
            if(hevc_needs_software(profile)) {
                ALOGW("HEVC profile %d is beyond Iris's 8-bit Main; using software decoding",profile);
                prefer_software=true;
            }
        }
        // Small videos (UI loops, icons) decode in software at almost no cost and
        // never hold an Iris session: Iris takes an 8K video only while no other
        // session is open, and games keep small players open (Batman's 192x192
        // H.264 loops left its 8192x4096 HEVC cutscenes in software: GitHub #437).
        if(!prefer_software && size.nFrameWidth && size.nFrameHeight &&
                (uint64_t)size.nFrameWidth*size.nFrameHeight<=kSmallVideoPixels) {
            ALOGI("%s %ux%u is small; decoding in software to keep Iris free for large videos",kind.mime,
                (unsigned)size.nFrameWidth,(unsigned)size.nFrameHeight);
            prefer_software=true;
        }
#ifdef FRAMEPORT_EXPERIMENTAL_8K
        if(kind.coding==OMX_VIDEO_CodingAV1 && !prefer_software &&
                (uint64_t)size.nFrameWidth*size.nFrameHeight<=kIrisAv1MinPixels) {
            ALOGI("%s %ux%u: decoding in software (Iris takes AV1 only above 4K)",kind.mime,
                (unsigned)size.nFrameWidth,(unsigned)size.nFrameHeight);
            prefer_software=true;
        }
        if(kind.coding==OMX_VIDEO_CodingAV1 && !prefer_software) {
            pthread_mutex_lock(&iris_av1_mutex);int64_t closed=iris_av1_closed_ns;pthread_mutex_unlock(&iris_av1_mutex);
            int64_t wait=closed?closed+kIrisAv1ReopenGapNs-clockNs():0;
            if(wait>0){
                ALOGI("Iris %s: waiting %lld ms after the last session closed",kind.mime,(long long)(wait/1000000));
                usleep((useconds_t)(wait/1000));
            }
        }
#endif
        if(!kind.hardware && !prefer_software) {
            ALOGI("%s %ux%u: decoding in software (this build never opens Iris for it)",kind.mime,
                (unsigned)size.nFrameWidth,(unsigned)size.nFrameHeight);
            prefer_software=true;
        }
        if(kind.hardware && (size.nFrameWidth>kind.max_width || size.nFrameHeight>kind.max_height))
            ALOGW("%s %ux%u is above what Iris decodes (%ux%u); using software decoding",kind.mime,
                (unsigned)size.nFrameWidth,(unsigned)size.nFrameHeight,kind.max_width,kind.max_height);
        else if(!prefer_software)for(int64_t start=clockNs(),attempt=0;;attempt++) {
            result=openCodec(kind.hardware,true);
            if(result>=0 || (result!=AVERROR(ENOMEM) && result!=AVERROR(EBUSY)))break;
            // The driver refuses a session that doesn't fit next to the open
            // ones (8K while any other is open). SteamVR's link holds one for
            // about 12 s around every game start, when the plugin loads too:
            // wait for it then (an 8K panorama in software is a slideshow),
            // otherwise 2 s, before continuing in software.
            int64_t now=clockNs();
            if(now-start>=2000000000ll && now-plugin_loaded_ns>=20000000000ll)break;
            if(!attempt)ALOGW("Iris %s busy (%ux%u); waiting for capacity",kind.mime,(unsigned)size.nFrameWidth,
                    (unsigned)size.nFrameHeight);
            gpu.clearBuffers();freeCodec();usleep(250000);
        }
        hardware_active=result>=0;
        if(result<0){
            // Availability can change after enumeration (another app/Steam
            // opens Iris). Native MediaCodec clients do not all retry a stock
            // component, so retain playback within this selected component.
            if(prefer_software)ALOGI("%s: continuing in software for this session",kind.mime);
            else{
                ALOGW("Iris %s initialization failed (%d); using software decoding",kind.mime,result);
#ifdef FRAMEPORT_EXPERIMENTAL_8K
                if(kind.coding==OMX_VIDEO_CodingAV1)iris_lost_ns=clockNs();  // busy: try again at a later keyframe
#endif
            }
            gpu.clearBuffers();freeCodec();
            result=openCodec(kind.software,false);
            if(result<0){gpu.clearBuffers();freeCodec();fail(result,"software fallback initialization");return false;}
        }else{av1_errors=av1_good=av1_flagged_run=0;ALOGI("Iris hardware %s decoder active: %dx%d",kind.mime,codec->coded_width,codec->coded_height);}
        prepend_config=hardware_active && inBandConfig();
        parser=av_parser_init(codec->codec_id);
        if(parser)parser->flags|=PARSER_FLAG_COMPLETE_FRAMES;
        return true;
    }
    bool recoverHardware(const char *operation) {
        finishPending();
        if(!hardware_active || history.empty() || !(history[0]->flags&AV_PKT_FLAG_KEY)){
            fail(AVERROR_INVALIDDATA,operation);return false;
        }
        ALOGW("Iris %s failed during %s; replaying %zu compressed packets in software, last pts=%lld",kind.mime,operation,history.size(),(long long)last_output_pts);
        av_frame_unref(frame);held=false;av_parser_close(parser);parser=nullptr;gpu.clearBuffers();freeCodec();
        hardware_active=false;prefer_software=true;
#ifdef FRAMEPORT_EXPERIMENTAL_8K
        if(kind.coding==OMX_VIDEO_CodingAV1)iris_lost_ns=clockNs();
#endif
        int result=openCodec(kind.software,false);
        if(result<0){fail(result,"software recovery initialization");return false;}
        // keyframes are found by the parser (ACodec drops the input's sync flag); without one
        // the 8K build never saw a keyframe to return to Iris at
        parser=av_parser_init(codec->codec_id);
        if(parser)parser->flags|=PARSER_FLAG_COMPLETE_FRAMES;
        replay_next=0;replay_eos=eos_submitted;eos_submitted=false;discard_until=last_output_pts;
        return true;
    }
#ifdef FRAMEPORT_EXPERIMENTAL_8K
    // A keyframe after Iris failed mid-video: leave dav1d and open Iris again for the rest of the video.
    bool returnToIris(const AVPacket *packet) const {
        return kind.coding==OMX_VIDEO_CodingAV1 && iris_lost_ns && !hardware_active && replay_next<0 &&
            !eos_submitted && (packet->flags&AV_PKT_FLAG_KEY) && iris_returns<kIrisAv1Returns &&
            clockNs()-iris_lost_ns>=kIrisAv1ReturnAfterNs;
    }
    bool reopenIris(const uint8_t *first,size_t first_size) {
        finishPending();
        iris_returns++;
        ALOGI("Iris %s: keyframe after software recovery; opening Iris again (%d of %d)",kind.mime,iris_returns,
            kIrisAv1Returns);
        av_frame_unref(frame);held=false;av_parser_close(parser);parser=nullptr;gpu.clearBuffers();freeCodec();
        clearHistory();prefer_software=false;hardware_active=false;discard_until=last_output_pts;
        if(!openDecoder(first,first_size))return false;
        iris_lost_ns=hardware_active?0:clockNs();  // still software: try again at a later keyframe
        return true;
    }
#endif
    void consumeInput(BufferInfo *info) {
        OMX_BUFFERHEADERTYPE *header=info->mHeader;
        getPortQueue(kInputPortIndex).erase(getPortQueue(kInputPortIndex).begin());
        header->nOffset=0;header->nFilledLen=0;info->mOwnedByUs=false;
        notifyEmptyBufferDone(header);
    }
    void reportBitstreamColor() {
        // Like Android's stock decoders, pass signalled colour information
        // to ACodec, which uses it for the surface dataspace. Container
        // values still take precedence (getColorAspectPreference).
        if(frame->color_primaries==AVCOL_PRI_UNSPECIFIED && frame->color_trc==AVCOL_TRC_UNSPECIFIED &&
            frame->colorspace==AVCOL_SPC_UNSPECIFIED && frame->color_range==AVCOL_RANGE_UNSPECIFIED)return;
        // FFmpeg's colour enums use the ISO/IEC 23091-2 code points.
        ColorAspects aspects;
        ColorUtils::convertIsoColorAspectsToCodecAspects(frame->color_primaries,frame->color_trc,
            frame->colorspace,frame->color_range==AVCOL_RANGE_JPEG,aspects);
        if(colorAspectsDiffer(aspects,mBitstreamColorAspects)){
            ALOGI("%s bitstream colour: primaries %d, transfer %d, matrix %d, range %d",kind.mime,
                frame->color_primaries,frame->color_trc,frame->colorspace,frame->color_range);
            mBitstreamColorAspects=aspects;handleColorAspectsChange();
        }
    }
    const YuvConstants *rgbaMatrix() {
        ColorAspects aspects;
        {Mutex::Autolock lock(mColorAspectsLock);aspects=mFinalColorAspects;}
        // Unsignalled HD video is conventionally BT.709, as Android assumes.
        bool bt709=aspects.mMatrixCoeffs==ColorAspects::MatrixBT709_5 ||
            (aspects.mMatrixCoeffs==ColorAspects::MatrixUnspecified && (frame->width>=1280 || frame->height>=720));
        if(aspects.mRange==ColorAspects::RangeFull)return bt709?&frameport_full709_rgba:&kYvuJPEGConstants;
        return bt709?&kYvuH709Constants:&kYvuI601Constants;
    }
    struct ToneMapJob {const fp_tonemap *tm;AVFrame *src,*dst;};
    static void toneMapBand(void *context,unsigned band,unsigned bands) {
        auto &job=*static_cast<ToneMapJob*>(context);
        int rows=(job.src->height+1)/2,begin=rows*band/bands,end=rows*(band+1)/bands;
        const uint8_t *src[3]={job.src->data[0],job.src->data[1],job.src->data[2]};
        uint8_t *dst[3]={job.dst->data[0],job.dst->data[1],job.dst->data[2]};
        fp_tonemap_rows(job.tm,job.src->width,job.src->height,begin,end,src,job.src->linesize,dst,job.dst->linesize);
    }
    int hdrTransfer() {
        // the bitstream's transfer, else the container's
        if(frame->color_trc==AVCOL_TRC_SMPTE2084)return FP_TM_PQ;
        if(frame->color_trc==AVCOL_TRC_ARIB_STD_B67)return FP_TM_HLG;
        if(frame->color_trc!=AVCOL_TRC_UNSPECIFIED)return FP_TM_NONE;
        Mutex::Autolock lock(mColorAspectsLock);
        if(mDefaultColorAspects.mTransfer==ColorAspects::TransferST2084)return FP_TM_PQ;
        if(mDefaultColorAspects.mTransfer==ColorAspects::TransferHLG)return FP_TM_HLG;
        return FP_TM_NONE;
    }
    float contentPeak() {
        // MaxCLL, else the mastering display's peak (0: unknown, 1000 cd/m² is assumed)
        if(auto *side=av_frame_get_side_data(frame,AV_FRAME_DATA_CONTENT_LIGHT_LEVEL)){
            auto *light=reinterpret_cast<const AVContentLightMetadata*>(side->data);
            if(light->MaxCLL)return (float)light->MaxCLL;
        }
        if(auto *side=av_frame_get_side_data(frame,AV_FRAME_DATA_MASTERING_DISPLAY_METADATA)){
            auto *display=reinterpret_cast<const AVMasteringDisplayMetadata*>(side->data);
            if(display->has_luminance)return (float)av_q2d(display->max_luminance);
        }
        return 0;
    }
    bool narrowTo8Bit() {
        // Software Main 10 pictures are 10-bit planar; every output here is
        // 8-bit SDR, so HDR is tone mapped to BT.709 and other pictures are rounded.
        av_frame_unref(narrow);
        narrow->format=AV_PIX_FMT_YUV420P;narrow->width=frame->width;narrow->height=frame->height;
        int result=av_frame_get_buffer(narrow,64);
        if(result>=0)result=av_frame_copy_props(narrow,frame);
        if(result<0){fail(result,"10-bit picture conversion");return false;}
        int transfer=hdrTransfer();
        if(transfer!=FP_TM_NONE) {
            bool full=frame->color_range==AVCOL_RANGE_JPEG;
            bool matrix2020=frame->colorspace==AVCOL_SPC_BT2020_NCL || frame->colorspace==AVCOL_SPC_UNSPECIFIED;
            bool primaries2020=frame->color_primaries==AVCOL_PRI_BT2020 || frame->color_primaries==AVCOL_PRI_UNSPECIFIED;
            float peak=transfer==FP_TM_PQ?contentPeak():0;
            if(!tonemap)tonemap=new fp_tonemap;
            if(!tone_mapped || tonemap->transfer!=transfer || tonemap->full_range!=full || tonemap->matrix2020!=matrix2020 ||
                tonemap->primaries2020!=primaries2020 || tonemap->peak!=fp_tonemap_peak(transfer,peak)) {
                fp_tonemap_init(tonemap,transfer,full,matrix2020,primaries2020,peak);
                ALOGI("%s HDR (%s, peak %.0f cd/m²): tone mapping to SDR BT.709",kind.mime,
                    transfer==FP_TM_PQ?"PQ":"HLG",tonemap->peak);
            }
            tone_mapped=true;
            ToneMapJob job={tonemap,frame,narrow};
            color.run(toneMapBand,&job);
            narrow->color_primaries=AVCOL_PRI_BT709;narrow->color_trc=AVCOL_TRC_BT709;
            narrow->colorspace=AVCOL_SPC_BT709;narrow->color_range=AVCOL_RANGE_MPEG;
        } else for(int plane=0;plane<3;plane++) {
            int width=plane?(frame->width+1)/2:frame->width,height=plane?(frame->height+1)/2:frame->height;
            for(int row=0;row<height;row++) {
                const uint16_t *src=(const uint16_t*)(frame->data[plane]+row*frame->linesize[plane]);
                uint8_t *dst=narrow->data[plane]+row*narrow->linesize[plane];
                for(int x=0;x<width;x++){unsigned value=(src[x]+2u)>>2;dst[x]=value>255?255:value;}
            }
        }
        av_frame_unref(frame);av_frame_move_ref(frame,narrow);
        return true;
    }
    bool outputFrame() {
        bool deferred=false;  // GPU copy still running: finishPending() hands the buffer back
        // Hardware errors are recovered in software. Software decoders
        // conceal damage themselves; output their picture as stock decoders do.
        if(frame->decode_error_flags && av1Hardware() && av1_flagged_run<kAv1FlaggedRunLimit) {
            // Iris returns an extra capture buffer flagged V4L2_BUF_FLAG_ERROR for AV1
            // frames that are decoded but not shown (hidden/alt-ref frames): with AOM's
            // conformance vectors every unflagged picture matched dav1d bit for bit and
            // only these extra buffers were flagged (2026-12-07). Drop them; fall back to
            // software only when no good picture comes for a long run.
            av1_errors++;av1_flagged_run++;
            if(av1_errors<=3 || !(av1_errors%600))
                ALOGI("Iris %s: %u flagged (hidden-frame) buffers dropped, %u pictures shown",kind.mime,
                    av1_errors,av1_good);
            av_frame_unref(frame);held=false;return true;
        }
        if(frame->decode_error_flags && hardware_active)return recoverHardware("decoded picture");
        if(av1Hardware()){av1_flagged_run=0;av1_good++;}
        if(frame->format==AV_PIX_FMT_YUV420P10LE && !narrowTo8Bit())return false;
        reportBitstreamColor();
        bool reset=false;
        handlePortSettingsChange(&reset,frame->width,frame->height,
            native_enabled?(OMX_COLOR_FORMATTYPE)AHARDWAREBUFFER_FORMAT_Y8Cb8Cr8_420:
                surface?OMX_COLOR_Format32BitRGBA8888:OMX_COLOR_FormatYUV420Planar);
        rgbaPort();
        if(reset)return false;
        auto &queue=getPortQueue(kOutputPortIndex);
        if(queue.empty())return false;
        BufferInfo *info=*queue.begin();OMX_BUFFERHEADERTYPE *header=info->mHeader;
        size_t stride=outputBufferWidth(),height=outputBufferHeight();
        size_t bytes=native_enabled?sizeof(VideoNativeMetadata):surface?stride*height*4:stride*height*3/2;
        bool planar=frame->format==AV_PIX_FMT_YUV420P || frame->format==AV_PIX_FMT_YUVJ420P;
        if(bytes>header->nAllocLen || (frame->format!=AV_PIX_FMT_NV12 && !planar) ||
           frame->width<1 || frame->height<1 || (frame->width&1) || (frame->height&1) ||
           (size_t)frame->width>stride || (size_t)frame->height>height) {
            fail(AVERROR(EINVAL),"output buffer format");return false;
        }
        // Native surfaces keep YUV planes for GPU colour conversion. Legacy
        // software surfaces use parallel NEON RGBA conversion, bypassing
        // Lepton's slow scalar RGB565 renderer.
        if(surface || native_enabled) {
            int64_t before=clockNs(),locked=before,converted=before;
            const YuvConstants *matrix=native_enabled?nullptr:rgbaMatrix();
            uint8_t *destination=header->pBuffer;
            AHardwareBuffer *hardware=nullptr;VideoNativeMetadata *native=nullptr;
            AHardwareBuffer_Planes planes={};
            bool used_gpu=false;
            if(native_enabled) {
                native=reinterpret_cast<VideoNativeMetadata*>(header->pBuffer);
                if(!metadata || native->eType!=kMetadataBufferTypeANWBuffer || !native->pBuffer) {
                    fail(AVERROR(EINVAL),"native output metadata");return false;
                }
                hardware=ANativeWindowBuffer_getHardwareBuffer(native->pBuffer);
                if(!hardware){fail(AVERROR(EINVAL),"native hardware buffer");return false;}
                AHardwareBuffer_Desc desc={};AHardwareBuffer_describe(hardware,&desc);
                if(desc.format!=AHARDWAREBUFFER_FORMAT_Y8Cb8Cr8_420 || desc.width<(unsigned)frame->width ||
                    desc.height<(unsigned)frame->height) {
                    fail(AVERROR(EINVAL),"native output geometry");return false;
                }
                int result=AHardwareBuffer_lockPlanes(hardware,AHARDWAREBUFFER_USAGE_CPU_WRITE_OFTEN,
                    native->nFenceFd,nullptr,&planes);
                if(native->nFenceFd>=0)close(native->nFenceFd);
                native->nFenceFd=-1;
                // A lock can fail once (seen with 8K AV1 on Iris: "I/O error", YouTube then
                // rebuilt its decoder after a multi-second stall): the buffer's fence was
                // consumed above, so retry without it before failing the session.
                for(int retry=0;result && retry<3;retry++){
                    ALOGW("native output lock failed (%d); retrying",result);
                    usleep(2000);
                    result=AHardwareBuffer_lockPlanes(hardware,AHARDWAREBUFFER_USAGE_CPU_WRITE_OFTEN,-1,nullptr,&planes);
                }
                if(result){fail(AVERROR(EIO),"native output lock");return false;}
                if(planes.planeCount!=3 || planes.planes[0].pixelStride!=1 ||
                    planes.planes[0].rowStride<(unsigned)frame->width ||
                    !planes.planes[0].data || !planes.planes[1].data || !planes.planes[2].data ||
                    !planes.planes[1].pixelStride || !planes.planes[2].pixelStride ||
                    planes.planes[1].rowStride<(frame->width/2-1)*planes.planes[1].pixelStride+1 ||
                    planes.planes[2].rowStride<(frame->width/2-1)*planes.planes[2].pixelStride+1) {
                    AHardwareBuffer_unlock(hardware,&native->nFenceFd);
                    fail(AVERROR(EINVAL),"native YUV planes");return false;
                }
                locked=clockNs();
                if(gpu_allowed && hardware_active && !planar && !(frame->width&3) &&
                    (uint64_t)frame->width*frame->height>=4096*2048 && gpu.available()) {
                    if(AHardwareBuffer_unlock(hardware,&native->nFenceFd)){
                        fail(AVERROR(EIO),"native layout unlock");return false;
                    }
                    if(native->nFenceFd>=0){
                        pollfd fence={native->nFenceFd,POLLIN,0};int waited;
                        do{waited=poll(&fence,1,10000);}while(waited<0 && errno==EINTR);
                        close(native->nFenceFd);native->nFenceFd=-1;
                        if(waited<=0 || !(fence.revents&POLLIN)){fail(AVERROR(EIO),"native layout fence");return false;}
                    }
                    used_gpu=gpuCopy(hardware,planes,!overlap_copy);
                    deferred=used_gpu && overlap_copy;
                    if(!used_gpu){
                        gpu_allowed=false;
                        if(gpu.failedAfterSubmit()){fail(AVERROR(EIO),"GPU video transfer");return false;}
                        if(AHardwareBuffer_lockPlanes(hardware,AHARDWAREBUFFER_USAGE_CPU_WRITE_OFTEN,-1,nullptr,&planes)){
                            fail(AVERROR(EIO),"native CPU fallback lock");return false;
                        }
                        ALOGW("GPU video buffer sharing unavailable; retaining CPU copy");
                    }
                }
            }
            if(!native_enabled)locked=clockNs();
            if(native_enabled && !used_gpu)color.convert(frame,nullptr,0,nullptr,&planes);
            else if(!native_enabled)color.convert(frame,destination,stride,matrix);
            converted=clockNs();
            if(hardware && !used_gpu && AHardwareBuffer_unlock(hardware,&native->nFenceFd)) {
                fail(AVERROR(EIO),"native output unlock");return false;
            }
            int64_t after=clockNs();
            stats_lock+=locked-before;stats_convert+=converted-locked;stats_unlock+=after-converted;
            if(!stats_start)stats_start=before;
            stats_frames++;
            if(used_gpu)stats_gpu++;
            if(after-stats_start>=5000000000ll) {
                ALOGI("output %.1f fps, native=%d, gpu=%u/%u (%u imports), receive %.2f ms, send %.2f ms, copy wait %.2f ms, waits in/out %u/%u, lock %.2f ms, copy/convert %.2f ms, unlock %.2f ms, pts=%lld",
                    stats_frames*1e9/(after-stats_start),native_enabled,stats_gpu,stats_frames,gpu.takeImports(),
                    stats_receive/(1e6*stats_frames),stats_send/(1e6*stats_frames),stats_wait/(1e6*stats_frames),stats_no_input,stats_no_output,
                    stats_lock/(1e6*stats_frames),stats_convert/(1e6*stats_frames),stats_unlock/(1e6*stats_frames),
                    (long long)frame->pts);
                stats_start=after;stats_frames=stats_gpu=0;stats_lock=stats_convert=stats_unlock=0;
                stats_receive=stats_send=stats_wait=0;stats_no_input=stats_no_output=0;
            }
        } else {
            // Byte buffers hold planar YUV; the same worker bands copy the
            // planes (in parallel for panorama sizes).
            uint8_t *y=header->pBuffer,*u=y+stride*height,*v=u+stride*height/4;
            AHardwareBuffer_Planes planes={};planes.planeCount=3;
            planes.planes[0]={y,1,(uint32_t)stride};
            planes.planes[1]={u,1,(uint32_t)(stride/2)};
            planes.planes[2]={v,1,(uint32_t)(stride/2)};
            color.convert(frame,nullptr,0,nullptr,&planes);
        }
        header->nOffset=0;header->nFilledLen=(OMX_U32)bytes;
        header->nTimeStamp=frame->pts==AV_NOPTS_VALUE?frame->best_effort_timestamp:frame->pts;
        last_output_pts=header->nTimeStamp;
        header->nFlags=OMX_BUFFERFLAG_ENDOFFRAME;
        queue.erase(queue.begin());info->mOwnedByUs=false;
        if(deferred){pending_header=header;held=false;return true;}
        notifyFillBufferDone(header);
        av_frame_unref(frame);held=false;return true;
    }
protected:
    void rgbaPort() {
        if(native_enabled) {
            auto &def=editPortInfo(kOutputPortIndex)->mDef;
            def.format.video.eColorFormat=(OMX_COLOR_FORMATTYPE)AHARDWAREBUFFER_FORMAT_Y8Cb8Cr8_420;
            def.nBufferSize=sizeof(VideoNativeMetadata);return;
        }
        if(mOutputFormat!=OMX_COLOR_Format32BitRGBA8888)return;
        auto &def=editPortInfo(kOutputPortIndex)->mDef;
        def.format.video.eColorFormat=OMX_COLOR_Format32BitRGBA8888;
        def.nBufferSize=outputBufferWidth()*outputBufferHeight()*4;
    }
    OMX_ERRORTYPE internalGetParameter(OMX_INDEXTYPE index, OMX_PTR params) override {
        if(index==(OMX_INDEXTYPE)OMX_IndexParamVideoAndroidRequiresSwRenderer) {
            auto *value=static_cast<OMX_PARAM_U32TYPE*>(params);
            if(!value || value->nSize<sizeof(*value) || value->nPortIndex!=kOutputPortIndex)
                return OMX_ErrorBadParameter;
            // Decoding happens on Iris; Android's Surface renderer consumes
            // our ordinary planar buffers rather than vendor ANW metadata.
            surface=!native_enabled;value->nU32=native_enabled?0:1;return OMX_ErrorNone;
        }
        if(index==usage_index) {
            auto *value=static_cast<GetAndroidNativeBufferUsageParams*>(params);
            if(!value || value->nSize<sizeof(*value) || value->nPortIndex!=kOutputPortIndex)return OMX_ErrorBadParameter;
            value->nUsage=AHARDWAREBUFFER_USAGE_CPU_WRITE_OFTEN|AHARDWAREBUFFER_USAGE_GPU_SAMPLED_IMAGE;
            return OMX_ErrorNone;
        }
        if(index==OMX_IndexParamPortDefinition)rgbaPort();
        OMX_ERRORTYPE result=SoftVideoDecoderOMXComponent::internalGetParameter(index,params);
        if(result==OMX_ErrorNone && index==OMX_IndexParamVideoPortFormat) {
            auto *value=static_cast<OMX_VIDEO_PARAM_PORTFORMATTYPE*>(params);
            if(value->nPortIndex==kOutputPortIndex)value->eColorFormat=native_enabled?
                (OMX_COLOR_FORMATTYPE)AHARDWAREBUFFER_FORMAT_Y8Cb8Cr8_420:mOutputFormat;
        }
        return result;
    }
    OMX_ERRORTYPE getExtensionIndex(const char *name,OMX_INDEXTYPE *index) override {
        if(!strcmp(name,"OMX.google.android.index.enableAndroidNativeBuffers"))*index=native_index;
        else if(!strcmp(name,"OMX.google.android.index.storeANWBufferInMetadata"))*index=metadata_index;
        else if(!strcmp(name,"OMX.google.android.index.getAndroidNativeBufferUsage"))*index=usage_index;
        else return SoftVideoDecoderOMXComponent::getExtensionIndex(name,index);
        return OMX_ErrorNone;
    }
    OMX_ERRORTYPE internalSetParameter(OMX_INDEXTYPE index,OMX_PTR params) override {
        if(index==native_index || index==metadata_index) {
            auto *value=static_cast<EnableAndroidNativeBuffersParams*>(params);
            if(!value || value->nSize<sizeof(*value) || value->nPortIndex!=kOutputPortIndex)return OMX_ErrorBadParameter;
            if(index==native_index)native_enabled=value->enable;
            else metadata=value->enable;
            rgbaPort();return OMX_ErrorNone;
        }
        if(index==OMX_IndexParamVideoPortFormat && native_enabled) {
            auto *value=static_cast<OMX_VIDEO_PARAM_PORTFORMATTYPE*>(params);
            if(value && value->nSize>=sizeof(*value) && value->nPortIndex==kOutputPortIndex) {
                auto copy=*value;copy.eColorFormat=OMX_COLOR_FormatYUV420Planar;
                return SoftVideoDecoderOMXComponent::internalSetParameter(index,&copy);
            }
        }
        OMX_ERRORTYPE result=SoftVideoDecoderOMXComponent::internalSetParameter(index,params);
        rgbaPort();return result;
    }
    // a tone mapped picture is BT.709 whatever the container says
    int getColorAspectPreference() override {return tone_mapped?kPreferBitstream:kPreferContainer;}
    void onQueueFilled(OMX_U32) override {
        if(failed || mOutputPortSettingsChange!=NONE || drained)return;
        auto &inputs=getPortQueue(kInputPortIndex);auto &outputs=getPortQueue(kOutputPortIndex);
        PendingGuard pending_guard{this};
        while(true) {
            // while a copy runs, feeding input needs no free output buffer
            if(outputs.empty() && !pending_header){if(codec)stats_no_output++;return;}
            if(held){if(!outputFrame())return;continue;}
            if(codec && !pending_header) {
                int64_t asked=clockNs();
                int result=avcodec_receive_frame(codec,frame);
                stats_receive+=clockNs()-asked;
                if(result==0){
                    int64_t pts=frame->pts==AV_NOPTS_VALUE?frame->best_effort_timestamp:frame->pts;
                    if(discard_until!=AV_NOPTS_VALUE && pts!=AV_NOPTS_VALUE && pts<=discard_until){av_frame_unref(frame);continue;}
                    discard_until=AV_NOPTS_VALUE;held=true;continue;
                }
                if(result==AVERROR_EOF) {
                    BufferInfo *info=*outputs.begin();auto *header=info->mHeader;
                    header->nOffset=0;header->nFilledLen=0;header->nTimeStamp=eos_pts;
                    header->nFlags=OMX_BUFFERFLAG_EOS;outputs.erase(outputs.begin());
                    info->mOwnedByUs=false;notifyFillBufferDone(header);drained=true;return;
                }
                if(result!=AVERROR(EAGAIN)){
                    if(hardware_active && recoverHardware("frame retrieval"))continue;
                    if(!failed)fail(result,"frame retrieval");return;
                }
            }
            if(replay_next>=0){
                if((size_t)replay_next<history.size()){
                    int result=avcodec_send_packet(codec,history[replay_next]);
                    if(result<0){fail(result,"software recovery packet");return;}
                    replay_next++;continue;
                }
                clearHistory();
                if(replay_eos){
                    int result=avcodec_send_packet(codec,nullptr);
                    if(result<0){fail(result,"software recovery drain");return;}
                    replay_eos=false;eos_submitted=true;continue;
                }
            }
            if(inputs.empty()){
                if(pending_header){finishPending();continue;}
                if(codec)stats_no_input++;return;
            }
            BufferInfo *info=*inputs.begin();auto *header=info->mHeader;
            if(header->nOffset>header->nAllocLen || header->nFilledLen>header->nAllocLen-header->nOffset) {
                fail(AVERROR(EINVAL),"input buffer bounds");return;
            }
            if(header->nFlags&OMX_BUFFERFLAG_CODECCONFIG) {
                if(replace_config){av_freep(&config);config_size=0;replace_config=false;}
                if(config_size+header->nFilledLen>1024*1024) {
                    fail(AVERROR(EINVAL),"oversized codec configuration");return;
                }
                if(header->nFilledLen) {
                    void *grown=av_realloc(config,config_size+header->nFilledLen);
                    if(!grown){fail(AVERROR(ENOMEM),"codec configuration storage");return;}
                    config=(uint8_t*)grown;
                    memcpy(config+config_size,header->pBuffer+header->nOffset,header->nFilledLen);
                    config_size+=header->nFilledLen;
                }
                // Streaming apps and restarted encoders can send parameter
                // sets again mid-stream. Stock decoders accept them; submit
                // them in-band before the next access unit.
                if(codec)prepend_config=inBandConfig();
                consumeInput(info);continue;
            }
            if(!openDecoder(header->pBuffer+header->nOffset,header->nFilledLen))return;
            if(header->nFilledLen) {
                AVPacket *packet=av_packet_alloc();
                if(!packet){fail(AVERROR(ENOMEM),"input packet");return;}
                // Android delivers parameter sets in separate CODECCONFIG
                // buffers. V4L2 expects Annex B parameter sets in its input
                // stream; FFmpeg's V4L2 wrapper does not submit extradata.
                const uint8_t *config_bytes=config;size_t prefix=prepend_config?config_size:0,delimiter=0;
                if(av1Hardware()){
                    config_bytes=config+4;prefix=prepend_config?av1ConfigObus():0;
                    const uint8_t first=header->nFilledLen?header->pBuffer[header->nOffset]:0;
                    delimiter=((first>>3)&0xF)==2?0:2;  // OBU_TEMPORAL_DELIMITER present already?
                }
                int result=av_new_packet(packet,(int)(delimiter+prefix+header->nFilledLen));
                if(result>=0) {
                    if(delimiter){packet->data[0]=0x12;packet->data[1]=0x00;}  // temporal delimiter OBU, size 0
                    if(prefix)memcpy(packet->data+delimiter,config_bytes,prefix);
                    prefix+=delimiter;
                    memcpy(packet->data+prefix,header->pBuffer+header->nOffset,header->nFilledLen);
                    packet->pts=packet->dts=header->nTimeStamp;
                    if(header->nFlags&OMX_BUFFERFLAG_SYNCFRAME)packet->flags|=AV_PKT_FLAG_KEY;
                    // ACodec does not preserve MediaCodec's KEY_FRAME flag
                    // on decoder input. Parse complete access units so driver
                    // recovery also works for ordinary Android clients.
                    if(parser){
                        uint8_t *parsed=nullptr;int parsed_size=0;
                        av_parser_parse2(parser,codec,&parsed,&parsed_size,packet->data,packet->size,
                            packet->pts,packet->dts,AV_NOPTS_VALUE);
                        if(parser->key_frame==1)packet->flags|=AV_PKT_FLAG_KEY;
                    }
#ifdef FRAMEPORT_EXPERIMENTAL_8K
                    if(returnToIris(packet)){
                        // the same input is submitted again, formatted for Iris, on the next pass
                        av_packet_free(&packet);
                        if(!reopenIris(header->pBuffer+header->nOffset,header->nFilledLen))return;
                        continue;
                    }
#endif
                    int64_t sent=clockNs();
                    result=avcodec_send_packet(codec,packet);
                    stats_send+=clockNs()-sent;
                    if(result>=0){prepend_config=false;rememberInput(packet);}
                }
                av_packet_free(&packet);
                if(result==AVERROR(EAGAIN)){
                    if(pending_header){finishPending();continue;}
                    return;
                }
                if(result<0){
                    if(hardware_active && recoverHardware("packet submission"))continue;
                    if(!failed)fail(result,"packet submission");return;
                }
                header->nFilledLen=0;
            }
            if(header->nFlags&OMX_BUFFERFLAG_EOS) {
                eos_pts=header->nTimeStamp;
                int result=avcodec_send_packet(codec,nullptr);
                if(result==AVERROR(EAGAIN))return;
                if(result<0){fail(result,"stream drain");return;}
                eos_submitted=true;
            }
            replace_config=true;  // a later configuration replaces this one
            consumeInput(info);
        }
    }
    void onPortFlushCompleted(OMX_U32 port) override {
        finishPending();
        if(port==kInputPortIndex) {
            gpu.clearBuffers();
            // Release the held picture first (its V4L2 buffer returns to the driver).
            av_frame_unref(frame);av_parser_close(parser);parser=nullptr;clearHistory();
            // Software decoders flush in place. A hardware session restarts in
            // place only after a completed drain (replay/loop after EOS):
            // restarting a running Iris session's queues failed its admission
            // check and left buffers unreturned, so other seeks reopen it.
            bool usable=codec && !failed && (!hardware_active || drained);
            eos_submitted=false;replay_eos=false;
            last_output_pts=discard_until=AV_NOPTS_VALUE;
            held=false;drained=false;failed=false;replace_config=true;
            if(usable) {
                // Keeps the buffers and the Iris session (no reallocation).
                avcodec_flush_buffers(codec);
                int64_t restart_error=0;
                if(hardware_active && (av_opt_get_int(codec->priv_data,"frameport_flush_error",0,&restart_error)<0 ||
                    restart_error<0)) {
                    ALOGW("Iris %s replay restart failed (%lld); continuing in software",kind.mime,(long long)restart_error);
                    gpu.clearBuffers();freeCodec();hardware_active=false;prefer_software=true;
                } else {
                    parser=av_parser_init(codec->codec_id);
                    if(parser)parser->flags|=PARSER_FLAG_COMPLETE_FRAMES;
                    prepend_config=inBandConfig();
                }
            } else {
                if(hardware_active && kind.coding==OMX_VIDEO_CodingVP9){
                    // Reopening Iris VP9 sessions after a seek damaged pictures and
                    // faulted the kernel on this Frame: continue in software.
                    prefer_software=true;
                    ALOGW("VP9 seek: continuing in software rather than reopening Iris");
                }
                gpu.clearBuffers();freeCodec();hardware_active=false;
            }
        }
    }
    void onReset() override {
        finishPending();
        gpu_allowed=true;
        av_frame_unref(frame);av_parser_close(parser);parser=nullptr;gpu.clearBuffers();freeCodec();av_freep(&config);config_size=0;clearHistory();
        hardware_active=false;prefer_software=false;eos_submitted=false;replay_eos=false;tone_mapped=false;
        last_output_pts=discard_until=AV_NOPTS_VALUE;iris_lost_ns=0;iris_returns=0;
        held=false;drained=false;failed=false;replace_config=false;
        SoftVideoDecoderOMXComponent::onReset();
        surface=false;native_enabled=false;metadata=false;mOutputFormat=OMX_COLOR_FormatYUV420Planar;
        updatePortDefinitions(true,false);
    }
    ~FramePortVideo() override {delete tonemap;av_frame_free(&frame);av_frame_free(&narrow);av_parser_close(parser);gpu.clearBuffers();freeCodec();av_freep(&config);clearHistory();}
public:
    FramePortVideo(const DecoderKind &type,const OMX_CALLBACKTYPE *callbacks,OMX_PTR appData,OMX_COMPONENTTYPE **component)
        :SoftVideoDecoderOMXComponent(type.name,type.role,type.coding,
            type.profiles,type.profile_count,320,240,callbacks,appData,component),kind(type) {
        initPorts(8,2*1024*1024,4,type.mime,1);
    }
};
class FramePortOMXPlugin final : public OMXPluginBase {
    bool available[kind_count]={};
    static bool probeCapacity(const DecoderKind &kind) {
        // Check each coded format separately, at ordinary video geometry.
        // A rejected 8K session must not hide hardware from a 1080p app.
        int fd=open("/dev/video-dec0",O_RDWR|O_NONBLOCK);
        if(fd<0)return false;
        bool supported=false;
        for(unsigned i=0;;i++){
            v4l2_fmtdesc desc={};desc.index=i;desc.type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
            if(ioctl(fd,VIDIOC_ENUM_FMT,&desc)<0)break;
            if(desc.pixelformat==kind.fourcc)supported=true;
        }
        if(!supported){close(fd);return false;}
        v4l2_format format={};format.type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
        format.fmt.pix_mp.width=1920;format.fmt.pix_mp.height=1080;
        format.fmt.pix_mp.pixelformat=kind.fourcc;format.fmt.pix_mp.num_planes=1;
        bool ok=ioctl(fd,VIDIOC_S_FMT,&format)==0 && format.fmt.pix_mp.pixelformat==kind.fourcc;
        format.type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;format.fmt.pix_mp.pixelformat=V4L2_PIX_FMT_NV12;
        if(ok)ok=ioctl(fd,VIDIOC_S_FMT,&format)==0 && format.fmt.pix_mp.pixelformat==V4L2_PIX_FMT_NV12;
        v4l2_requestbuffers buffers={};buffers.count=2;
        buffers.type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;buffers.memory=V4L2_MEMORY_MMAP;
        if(ok)ok=ioctl(fd,VIDIOC_REQBUFS,&buffers)==0;
        close(fd);return ok;
    }
public:
    FramePortOMXPlugin() {
        timespec now;clock_gettime(CLOCK_MONOTONIC,&now);plugin_loaded_ns=now.tv_sec*1000000000ll+now.tv_nsec;
        for(unsigned i=0;i<kind_count;i++){
            available[i]=!kinds[i].hardware || probeCapacity(kinds[i]);
#ifdef FRAMEPORT_EXPERIMENTAL_8K
            // dav1d always backs AV1: never hide it, and don't open an Iris AV1 probe session at every start.
            if(kinds[i].coding==OMX_VIDEO_CodingAV1)available[i]=true;
#endif
            if(!available[i])ALOGW("Iris %s unavailable; keeping Android's stock decoder",kinds[i].mime);
        }
    }
    OMX_ERRORTYPE makeComponentInstance(const char *name,const OMX_CALLBACKTYPE *callbacks,
        OMX_PTR appData,OMX_COMPONENTTYPE **component) override {
        for(unsigned i=0;i<kind_count;i++)if(available[i] && !strcmp(name,kinds[i].name)){
            auto *decoder=new FramePortVideo(kinds[i],callbacks,appData,component);
            decoder->incStrong(this);return decoder->initCheck();
        }
        return OMX_ErrorInvalidComponentName;
    }
    OMX_ERRORTYPE destroyComponentInstance(OMX_COMPONENTTYPE *component) override {
        auto *decoder=static_cast<SoftOMXComponent*>(component->pComponentPrivate);
        decoder->prepareForDestruction();decoder->decStrong(this);return OMX_ErrorNone;
    }
    OMX_ERRORTYPE enumerateComponents(OMX_STRING name,size_t size,OMX_U32 index) override {
        for(unsigned i=0;i<kind_count;i++)if(available[i]){
            if(index){--index;continue;}
            if(size<=strlen(kinds[i].name))return OMX_ErrorBadParameter;
            strcpy(name,kinds[i].name);return OMX_ErrorNone;
        }
        return OMX_ErrorNoMore;
    }
    OMX_ERRORTYPE getRolesOfComponent(const char *name,Vector<String8> *roles) override {
        for(unsigned i=0;i<kind_count;i++)if(available[i] && !strcmp(name,kinds[i].name)){
            roles->clear();roles->push(String8(kinds[i].role));return OMX_ErrorNone;
        }
        return OMX_ErrorInvalidComponentName;
    }
};
}
android::OMXPluginBase *createOMXPlugin(){return new android::FramePortOMXPlugin;}
// Android loaders support both historical factory ABI spellings.
extern "C" android::OMXPluginBase *createFramePortOMXPlugin() __asm__("createOMXPlugin");
extern "C" android::OMXPluginBase *createFramePortOMXPlugin(){return createOMXPlugin();}
extern "C" void destroyOMXPlugin(android::OMXPluginBase *plugin){delete plugin;}
