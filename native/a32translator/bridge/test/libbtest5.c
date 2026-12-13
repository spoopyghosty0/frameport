// Guest test library (armv7, C): libgcc's ARM EHABI unwinder (gnustl-era libraries such as Unity 2017's
// libil2cpp.so link their own copy) finds a pc's unwind table through __gnu_Unwind_Find_exidx, not
// dl_unwind_find_exidx (#439). Both must answer with the table of the library that holds the pc.
#define _GNU_SOURCE
#include <dlfcn.h>
#include <link.h>
#include <stdint.h>

_Unwind_Ptr __gnu_Unwind_Find_exidx(_Unwind_Ptr pc, int *pcount);

__attribute__((noinline)) int exidx_here(int x)
{
    return x * 3 + 1;
}

/* bit 0: dl_unwind_find_exidx finds this library's table; bit 1: __gnu_Unwind_Find_exidx gives the same table;
 * bit 2: that table lies inside this library */
int exidx_test(void)
{
    int r = 0, n1 = 0, n2 = 0;
    _Unwind_Ptr pc = (_Unwind_Ptr)(uintptr_t)&exidx_here;
    _Unwind_Ptr t1 = dl_unwind_find_exidx(pc, &n1);
    _Unwind_Ptr t2 = __gnu_Unwind_Find_exidx(pc, &n2);
    if (t1 && n1 > 0) r |= 1;
    if (t2 == t1 && n2 == n1) r |= 2;
    Dl_info a, b;
    if (t2 && dladdr((void *)pc, &a) && dladdr((void *)t2, &b) && a.dli_fbase == b.dli_fbase) r |= 4;
    return r;
}

/* A game's own libvrapi.so wrapper (Smash Hit VR Remastered's patch) exports vrapi_* and looks the real ones up in
 * "libvrapi_real.so", which the game patch leaves out. The harness runs this twice:
 * without a wrapper (no libvrapi.a32.so next to the libraries): libvrapi_real.so doesn't open (as before), 0;
 * with one: bit 0 it opens, bit 1 its vrapi_GetTimeInSeconds is the runtime's (never this library's own: the global
 * lookup returned it, endless recursion), bit 2 a global lookup does find ours (the case that went wrong), bit 3 the
 * loader's vrapi_GetCurrentInputState2 is there (the patch's controller code resolves it) */
double vrapi_GetTimeInSeconds(void) { return 42.0; }

int vrapi_wrapper_test(void)
{
    int r = 0;
    void *real = dlopen("libvrapi_real.so", RTLD_NOW);
    if (real) r |= 1;
    void *f = real ? dlsym(real, "vrapi_GetTimeInSeconds") : NULL;
    if (f && f != (void *)&vrapi_GetTimeInSeconds) r |= 2;
    if (dlsym(RTLD_DEFAULT, "vrapi_GetTimeInSeconds") == (void *)&vrapi_GetTimeInSeconds) r |= 4;
    if (real && dlsym(real, "vrapi_GetCurrentInputState2")) r |= 8;
    return r;
}

/* per-game answers (libfp_a32_props.so next to the libraries): bit 0 ro.product.model is the game's answer, bit 1 a
 * property the file doesn't name stays bionic's, bit 2 the bridge's own switches (fp.a32.*) aren't properties */
#include <string.h>
#include <sys/system_properties.h>
int property_test(void)
{
    char v[PROP_VALUE_MAX] = {0};
    int r = 0;
    if (__system_property_get("ro.product.model", v) == 7 && !strcmp(v, "Quest 3")) r |= 1;
    v[0] = 0;
    __system_property_get("fp.test.not.overridden", v);
    if (!v[0]) r |= 2;
    v[0] = 0;
    __system_property_get("fp.a32.soname_match", v);
    if (!v[0]) r |= 4;
    return r;
}

/* with fp.a32.soname_match=1, a loaded library is found by its DT_SONAME too (built as libbtest5_alias.so), as bionic
 * does: Smash Hit's engines all have SONAME libsmashhit.so. 1 = this library */
int soname_test(void)
{
    void *h = dlopen("libbtest5_alias.so", RTLD_NOW);
    return h && dlsym(h, "soname_test") == (void *)&soname_test;
}
