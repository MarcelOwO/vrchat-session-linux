#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/hidraw.h>
#include <linux/input.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include "sranipal_linux.h"
#include "headset_identity.h"

static struct hidraw_devinfo identity = {BUS_USB, 0x0bb4, 0x0309};
static unsigned char model_byte = 1, report_id = 4;
static int length = 64, opens, closes, features;

int __real_fstat(int fd, struct stat *st);
int __wrap_fstat(int fd, struct stat *st) {
    if(fd != 77) return __real_fstat(fd, st);
    memset(st, 0, sizeof *st);
    st->st_mode = S_IFCHR;
    st->st_rdev = makedev(240, 7);
    return 0;
}

int __real_open(const char *path, int flags, ...);
int __wrap_open(const char *path, int flags, ...) {
    if(strncmp(path, "/dev/hidraw", 11)) {
        assert(!(flags & O_CREAT));
        return __real_open(path, flags);
    }
    assert(strcmp(path, "/dev/hidraw7") == 0);
    assert((flags & O_ACCMODE) == O_RDONLY);
    ++opens;
    if(getenv("SR_TEST_DENY_HID")) {
        errno = EACCES;
        return -1;
    }
    return 77;
}

int __real_close(int fd);
int __wrap_close(int fd) {
    if(fd != 77) return __real_close(fd);
    ++closes;
    return 0;
}

int __wrap_ioctl(int fd, unsigned long request, ...) {
    assert(fd == 77);
    va_list args;
    va_start(args, request);
    if(request == HIDIOCGRAWINFO) {
        *va_arg(args, struct hidraw_devinfo *) = identity;
        va_end(args);
        return 0;
    }
    assert(request == HIDIOCGFEATURE(64));
    unsigned char *report = va_arg(args, unsigned char *);
    va_end(args);
    const unsigned char expected[64] = {4, 0x87, 0x29};
    assert(memcmp(report, expected, 64) == 0);
    ++features;
    report[0] = report_id;
    report[0x16] = model_byte;
    return length;
}

#ifdef SR_HAVE_HIDAPI
#include <dlfcn.h>
#include <hidapi.h>

static struct hid_device_info candidates[3];
static int enumerations, frees;
static int loader_mode, library_opens, library_closes;
static struct hid_api_version api_version = {0, 13, 0};

static const struct hid_api_version *test_version(void) {
    return &api_version;
}

void *__wrap_dlopen(const char *name, int flags) {
    assert(strcmp(name, "libhidapi-hidraw.so.0") == 0);
    assert(flags == (RTLD_NOW | RTLD_LOCAL));
    if(loader_mode == 1) return NULL;
    ++library_opens;
    return &loader_mode;
}

void *__wrap_dlsym(void *library, const char *name) {
    assert(library == &loader_mode);
    if(!strcmp(name, "hid_version")) return test_version;
    if(!strcmp(name, "hid_enumerate")) return hid_enumerate;
    assert(!strcmp(name, "hid_free_enumeration"));
    return loader_mode == 2 ? NULL : hid_free_enumeration;
}

int __wrap_dlclose(void *library) {
    assert(library == &loader_mode);
    ++library_closes;
    return 0;
}

struct hid_device_info *hid_enumerate(unsigned short vendor, unsigned short product) {
    assert(vendor == 0x0bb4 && product == 0x0309);
    ++enumerations;
    return candidates;
}
void hid_free_enumeration(struct hid_device_info *list) {
    assert(list == candidates);
    ++frees;
}

static void test_discovery(void) {
    candidates[0] = (struct hid_device_info){.path="/dev/hidraw6", .bus_type=HID_API_BUS_USB,
        .usage_page=1, .usage=1, .next=&candidates[1]};
    candidates[1] = (struct hid_device_info){.path="/dev/hidraw7", .bus_type=HID_API_BUS_USB,
        .product_string=L"VIVE Pro", .usage_page=0xff00, .usage=1, .next=&candidates[2]};
    candidates[2] = candidates[1];
    candidates[2].next = NULL;
    unsetenv("SRANIPAL_LINUX_HID_NODE");
    assert(IsViveProEye());
    candidates[2].path = "/dev/hidraw8";
    int before = opens;
    assert(!IsViveProEye() && opens == before);
    wchar_t *other_products[] = {NULL, L"", L"Vive Pro", L"VIVE", L"VIVE Pro Eye", L"VIVE Pro#1"};
    for(size_t i = 0; i < sizeof other_products / sizeof *other_products; ++i) {
        candidates[2].product_string = other_products[i];
        ++before;
        assert(IsViveProEye() && opens == before);
    }
    candidates[1].product_string = L"VIVE Pro ";
    setenv("SRANIPAL_LINUX_HID_NODE", "auto", 1);
    assert(!IsViveProEye() && opens == before);
    candidates[1].product_string = L"VIVE Pro";
    candidates[2].product_string = L"VIVE Pro";
    candidates[1].bus_type = HID_API_BUS_BLUETOOTH;
    candidates[2].usage = 2;
    setenv("SRANIPAL_LINUX_HID_NODE", "auto", 1);
    assert(!IsViveProEye() && opens == before);
    assert(enumerations == 10 && frees == enumerations);
    unsetenv("SRANIPAL_LINUX_HID_NODE");
    loader_mode = 1;
    assert(headset_identity() == -1);
    loader_mode = 2;
    assert(headset_identity() == -1);
    loader_mode = 0;
    api_version.minor = 12;
    assert(headset_identity() == -1);
    assert(enumerations == 10 && library_opens == library_closes);
    api_version.minor = 13;
}
#endif

int main(int argc, char **argv) {
    if(argc == 4) {
#ifdef SR_HAVE_HIDAPI
        if(getenv("SR_TEST_HIDAPI_SEVEN")) {
            candidates[0] = (struct hid_device_info){.path="/dev/hidraw7", .bus_type=HID_API_BUS_USB,
                .product_string=L"VIVE Pro", .usage_page=0xff00, .usage=1};
        }
#endif
        unsetenv("SRANIPAL_LINUX_HID_NODE");
        int expected = atoi(argv[1]);
        assert(headset_identity() == expected);
        assert(opens == atoi(argv[2]) && features == atoi(argv[3]));
        assert(closes == (getenv("SR_TEST_DENY_HID") ? 0 : opens));
        if(getenv("SR_TEST_PUBLISHED")) assert(IsViveProEye());
        setenv("SRANIPAL_LINUX_HID_NODE", "auto", 1);
        assert(IsViveProEye() == (expected == 1));
        return 0;
    }
#ifdef SR_HAVE_HIDAPI
    test_discovery();
#endif
    setenv("SRANIPAL_LINUX_HID_NODE", "/dev/hidraw7", 1);
    for(int value = 0; value < 256; ++value) {
        model_byte = value;
        assert(IsViveProEye() == (value == 1));
    }
    model_byte = 1;
    length = 22;
    assert(!IsViveProEye());
    length = -1;
    assert(!IsViveProEye());
    length = 64;
    report_id = 3;
    assert(!IsViveProEye());
    int before = features;
    identity.product = 0x0321;
    assert(!IsViveProEye() && features == before);
    assert(opens == closes);
    setenv("SRANIPAL_LINUX_HID_NODE", "/dev/hidraw7/other", 1);
    before = opens;
    assert(!IsViveProEye() && opens == before);
    return 0;
}
