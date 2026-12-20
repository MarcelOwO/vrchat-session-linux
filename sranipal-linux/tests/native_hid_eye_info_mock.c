/* Exercise the release ABI with a simulated hidraw descriptor. */
#define _GNU_SOURCE
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/hidraw.h>
#include <linux/input.h>
#include <stdarg.h>
#include <stdint.h>
#include <string.h>
#include <sys/ioctl.h>
#include "sranipal_hid.h"

static const char node[] = "/dev/hidraw999999999999999999999999";
static int mock_fd = -1, requests, reply_length, reply_errno;
static uint8_t expected[64];

/* The executable exports these two symbols to the linked Rust library. */
int open(const char *path, int flags, ...) {
    assert(strcmp(path, node) == 0);
    assert((flags & O_ACCMODE) == O_RDONLY);
    mock_fd = openat(AT_FDCWD, "/dev/null", O_RDONLY | O_CLOEXEC);
    return mock_fd;
}

int ioctl(int fd, unsigned long command, ...) {
    assert(fd == mock_fd);
    va_list args;
    va_start(args, command);
    void *data = va_arg(args, void *);
    va_end(args);
    if (command == HIDIOCGRAWINFO) {
        struct hidraw_devinfo info = {.bustype = BUS_USB, .vendor = 0x0bb4, .product = 0x0309};
        memcpy(data, &info, sizeof(info));
        return 0;
    }
    assert(command == HIDIOCGFEATURE(64));
    const uint8_t seed[64] = {4, 0x87, 0x29};
    assert(memcmp(data, seed, sizeof(seed)) == 0);
    ++requests;
    memcpy(data, expected, sizeof(expected));
    if (reply_errno) {
        errno = reply_errno;
        return -1;
    }
    return reply_length;
}

int main(void) {
    srl_usb_io_response response = {0};
    assert(srl_hid_open((const uint8_t *)node, strlen(node), 0, &response) == 0);
    uint64_t handle = response.value;
    uint8_t data[65], sentinel[65];
    memset(sentinel, 0xa5, sizeof(sentinel));
    memcpy(data, sentinel, sizeof(data));
    for (size_t i = 0; i < sizeof(expected); ++i) expected[i] = (uint8_t)(127 - i);
    expected[0] = 4;

    assert(srl_hid_call(handle, 8, 0, NULL, 0, data, 63, &response) == 1);
    assert(srl_hid_call(handle, 8, 0, data, 1, data, 64, &response) == 1);
    assert(requests == 0 && response.value == handle);
    assert(memcmp(data, sentinel, sizeof(data)) == 0);

    reply_length = 64;
    assert(srl_hid_call(handle, 8, 0, NULL, 0, data, sizeof(data), &response) == 0);
    assert(requests == 1 && response.written == 64 && data[64] == sentinel[64]);
    assert(memcmp(data, expected, sizeof(expected)) == 0);

    memcpy(data, sentinel, sizeof(data));
    const int lengths[] = {0, 63, 65, -1, -1};
    const int errors[] = {0, 0, 0, ENODEV, EACCES};
    const int statuses[] = {12, 12, 12, 17, 12};
    for (size_t i = 0; i < sizeof(lengths) / sizeof(lengths[0]); ++i) {
        reply_length = lengths[i];
        reply_errno = errors[i];
        int before = requests;
        assert(srl_hid_call(handle, 8, 0, NULL, 0, data, sizeof(data), &response) == statuses[i]);
        assert(requests == before + 1);
        assert(response.error_number == (reply_errno ? reply_errno : EIO));
        assert(response.written == 0 && response.flags == 0 && response.value == 0);
        assert(memcmp(data, sentinel, sizeof(data)) == 0);
    }
    assert(srl_hid_close(handle, &response) == 0);
    assert(srl_hid_call(handle, 8, 0, NULL, 0, data, sizeof(data), &response) == 5);
    return 0;
}
