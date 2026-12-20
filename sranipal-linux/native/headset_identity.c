#define _GNU_SOURCE
#include "headset_identity.h"
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/ioctl.h>
#include <linux/hidraw.h>
#include <linux/input.h>
#ifdef SR_HAVE_HIDAPI
#include <dlfcn.h>
#include <hidapi.h>
#include <wchar.h>
#endif

static int classify_fd(int fd, int check_sysfs) {
    struct hidraw_devinfo device = {0};
    if(ioctl(fd, HIDIOCGRAWINFO, &device) < 0) return -1;
    if(device.bustype != BUS_USB || device.vendor != 0x0bb4 || device.product != 0x0309) return 0;
    if(check_sysfs) {
        int match = headset_sysfs_fd_matches(fd);
        if(match != 1) return match;
    }
    /* SDK RVA 0x4080 requests report 4 from the HTC control interface. */
    unsigned char report[64] = {4, 0x87, 0x29};
    if(ioctl(fd, HIDIOCGFEATURE(sizeof report), report) != (int)sizeof report) return -1;
    return report[0] == 4 && report[0x16] == 1;
}

static int probe_headset(const char *node, int check_sysfs) {
    const char prefix[] = "/dev/hidraw";
    if(strncmp(node, prefix, sizeof prefix - 1) != 0) return 0;
    const char *number = node + sizeof prefix - 1;
    if(!*number || number[strspn(number, "0123456789")] != '\0') return 0;

    int fd = open(node, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
    if(fd < 0) return -1;
    int matches = classify_fd(fd, check_sysfs);
    close(fd);
    return matches;
}
#ifdef SR_HAVE_HIDAPI
/* Separate an unavailable enumeration from a selected but unreadable device. */
enum { TRY_SYSFS = -2 };
static int discover_headset(void) {
    /* Steam's container may lack hidapi while a host producer is streaming.
     * Keep direct HID discovery optional and retain frame-based identity. */
    void *library = dlopen("libhidapi-hidraw.so.0", RTLD_NOW | RTLD_LOCAL);
    if(!library) return TRY_SYSFS;
    const struct hid_api_version *(*version)(void) = dlsym(library, "hid_version");
    struct hid_device_info *(*enumerate)(unsigned short, unsigned short) = dlsym(library, "hid_enumerate");
    void (*free_enumeration)(struct hid_device_info *) = dlsym(library, "hid_free_enumeration");
    const struct hid_api_version *api = version ? version() : NULL;
    if(!api || (api->major == 0 && api->minor < 13) || !enumerate || !free_enumeration) {
        dlclose(library);
        return TRY_SYSFS;
    }
    struct hid_device_info *list = enumerate(0x0bb4, 0x0309);
    const char *path = NULL;
    int result = TRY_SYSFS;
    for(const struct hid_device_info *info = list; info; info = info->next) {
        if(info->bus_type != HID_API_BUS_USB || info->usage_page != 0xff00 ||
           info->usage != 1 || !info->path || !info->product_string ||
           wcscmp(info->product_string, L"VIVE Pro") != 0) continue;
        if(path && strcmp(path, info->path) != 0) {
            result = 0;
            break;
        }
        path = info->path;
    }
    if(result == TRY_SYSFS && path) result = probe_headset(path, 1);
    free_enumeration(list);
    dlclose(library);
    return result;
}
#endif

int headset_identity(void) {
    const char *node = getenv("SRANIPAL_LINUX_HID_NODE");
    if(node && !strcmp(node, "frame")) return -1;
    if(node && strcmp(node, "auto")) return probe_headset(node, 0) == 1;
#ifdef SR_HAVE_HIDAPI
    {
        int result = discover_headset();
        if(result != TRY_SYSFS) return node ? result == 1 : result;
    }
#endif
    char candidate[64];
    int selected = headset_sysfs_select(candidate);
    if(selected == 1) selected = probe_headset(candidate, 1);
    return node ? selected == 1 : selected;
}
