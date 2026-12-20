/* Direct SDK discovery on Linux systems without hidapi. */
#define _GNU_SOURCE
#include "headset_identity.h"
#include <dirent.h>
#include <errno.h>
#include <limits.h>
#include <linux/hidraw.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <unistd.h>

#ifndef SR_SYSFS_ROOT
#define SR_SYSFS_ROOT "/sys"
#endif

static int read_attribute(const char *directory, const char *name, void *out, size_t capacity) {
    char path[PATH_MAX];
    int length = snprintf(path, sizeof path, "%s/%s", directory, name);
    if(length < 0 || (size_t)length >= sizeof path) {
        errno = ENAMETOOLONG;
        return -1;
    }
    FILE *file = fopen(path, "rb");
    if(!file) return -1;
    size_t count = fread(out, 1, capacity, file);
    int ok = !ferror(file) && fgetc(file) == EOF && !ferror(file);
    fclose(file);
    if(ok) return (int)count;
    errno = EIO;
    return -1;
}

static int attribute_equals(const char *directory, const char *name, const char *value) {
    char data[64];
    int n = read_attribute(directory, name, data, sizeof data);
    if(n < 0) return -1;
    if(n > 0 && data[n-1] == '\n') --n;
    return (size_t)n == strlen(value) && !memcmp(data, value, n);
}

/* Match the first local Usage of a top-level Application Collection. The
 * complete descriptor must parse, including any later collections. */
static int status_collection(const unsigned char *data, size_t size) {
    uint32_t pages[32], page = UINT32_MAX;
    size_t count = 0, depth = 0, offset = 0;
    int usage = -1, ambiguous = 0, found = 0;
    while(offset < size) {
        unsigned int prefix = data[offset++];
        if(prefix == 0xfe) {
            if(size - offset < 2 || data[offset] > size - offset - 2) return 0;
            offset += 2 + data[offset];
            continue;
        }
        unsigned int bytes = prefix & 3;
        if(bytes == 3) bytes = 4;
        if(bytes > size - offset) return 0;
        uint32_t value = 0;
        for(unsigned int i = 0; i < bytes; ++i)
            value |= (uint32_t)data[offset++] << (8*i);
        unsigned int type = (prefix >> 2) & 3, tag = prefix >> 4;
        if(type == 1) {
            if(tag == 0) page = value;
            if(tag == 10) {
                if(count == sizeof pages / sizeof *pages) return 0;
                pages[count++] = page;
            }
            if(tag == 11) {
                if(!count) return 0;
                page = pages[--count];
            }
        } else if(type == 2) {
            if(tag == 0 && usage < 0) {
                uint32_t usage_page = bytes == 4 ? value >> 16 : page;
                usage = usage_page == 0xff00 && (value & 0xffff) == 1;
            }
            if(tag == 1 || tag == 2 || tag == 10) ambiguous = 1;
        } else if(type == 0) {
            if(tag == 10) {
                if(!depth && value == 1 && usage == 1 && !ambiguous) found = 1;
                ++depth;
            } else if(tag == 12) {
                if(!depth) return 0;
                --depth;
            }
            usage = -1;
            ambiguous = 0;
        }
    }
    return found && !count && !depth;
}

static int matches_device(const char *link) {
    char path[PATH_MAX];
    if(!realpath(link, path)) return -1;
    /* Nested USB hubs can have their own idVendor and product attributes. */
    char *slash;
    while((slash = strrchr(path, '/')) && slash != path) {
        *slash = '\0';
        char vendor[16];
        int length = read_attribute(path, "idVendor", vendor, sizeof vendor);
        if(length < 0) {
            if(errno == ENOENT) continue;
            return -1;
        }
        if(length && vendor[length-1] == '\n') --length;
        if(length != 4 || memcmp(vendor, "0bb4", 4)) return 0;
        int match = attribute_equals(path, "idProduct", "0309");
        if(match == 1) match = attribute_equals(path, "product", "VIVE Pro");
        if(match != 1) return match;
        unsigned char report[HID_MAX_DESCRIPTOR_SIZE];
        int n = read_attribute(link, "report_descriptor", report, sizeof report);
        return n < 0 ? -1 : status_collection(report, n);
    }
    return 0;
}

int headset_sysfs_fd_matches(int fd) {
    struct stat st;
    if(fstat(fd, &st)) return -1;
    if(!S_ISCHR(st.st_mode)) return 0;
    char path[PATH_MAX];
    snprintf(path, sizeof path, SR_SYSFS_ROOT "/dev/char/%u:%u/device",
             major(st.st_rdev), minor(st.st_rdev));
    return matches_device(path);
}

int headset_sysfs_select(char node[64]) {
    DIR *entries = opendir(SR_SYSFS_ROOT "/class/hidraw");
    if(!entries) return -1;
    int result = -1;
    struct dirent *entry;
    while(1) {
        errno = 0;
        entry = readdir(entries);
        if(!entry) {
            if(errno) result = -1;
            break;
        }
        const char *name = entry->d_name;
        if(strncmp(name, "hidraw", 6) || !name[6] || name[6+strspn(name+6, "0123456789")])
            continue;
        char device[PATH_MAX];
        snprintf(device, sizeof device, SR_SYSFS_ROOT "/class/hidraw/%s/device", name);
        if(matches_device(device) != 1) continue;
        if(result == 1 || snprintf(node, 64, "/dev/%s", name) >= 64) {
            result = 0;
            break;
        }
        result = 1;
    }
    closedir(entries);
    return result;
}
