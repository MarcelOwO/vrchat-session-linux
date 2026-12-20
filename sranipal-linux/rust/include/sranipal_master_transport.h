#ifndef SRANIPAL_MASTER_TRANSPORT_H
#define SRANIPAL_MASTER_TRANSPORT_H
#include <stddef.h>
#include <stdint.h>
#ifdef __cplusplus
extern "C" {
#endif

/* ABI 1 for accepted SRanipal Linux SDK REQ/REP connections. */
typedef struct {
    const uint8_t *data;
    size_t len;
} SrlMasterPacket;

/* Return codes. Other OS errors return negative errno when available. */
enum {
    SRL_MASTER_OK = 0,
    SRL_MASTER_INVALID = 1,
    SRL_MASTER_EOF = 2,
    SRL_MASTER_INTERNAL = 3,
    SRL_MASTER_EXHAUSTED = 4,
    SRL_MASTER_UNKNOWN_HANDLE = 5,
    SRL_MASTER_BAD_WIRE = 6,
    SRL_MASTER_TIMEOUT = 7,
    SRL_MASTER_IO = 8,
    SRL_MASTER_TRUNCATED = 9,
    SRL_MASTER_WOULD_BLOCK = 10
};

uint32_t srl_master_transport_abi_version(void);

/* Open and serve use a duplicate of a caller-owned connected stream FD.
 * timeout_ns: -1 for no timeout, 0 for nonblocking, otherwise positive
 * nanoseconds. The original descriptor's flags are preserved. shutdown()
 * on the original interrupts the connection. */
int32_t srl_master_peer_open(int32_t fd, int64_t timeout_ns, uint64_t *handle);

/* Pull one request without a second socket read. On success, packet points at
 * Rust-owned immutable payload bytes (excluding the wire request ID).
 * Consume this range before another operation on this handle. Serialize all
 * operations per handle, including close. Return 2 for orderly EOF at the
 * frame boundary. On EOF or failure the caller's output remains untouched. */
int32_t srl_master_peer_next(uint64_t handle, SrlMasterPacket *packet);

/* Reply once per request. Supply a separate buffer, immutable until return.
 * A zero-length reply accepts NULL. The transport echoes the request ID. */
int32_t srl_master_peer_reply(uint64_t handle, const uint8_t *data, size_t len);

/* Idempotent. Call after stream operations return and all borrowed payloads
 * have been consumed. Closes only the duplicate owned by the session. */
int32_t srl_master_peer_close(uint64_t handle);

/* Serve the SDK alive handshake and all probes until clean EOF or I/O error.
 * The entire exchange takes place on this call's thread. */
int32_t srl_master_serve_alive(int32_t fd, int64_t timeout_ns);

/* Independent loopback listener API. Unsuccessful calls leave all output
 * parameters untouched. Paired output parameters must be aligned, writable
 * and disjoint. An OS bind failure such as EADDRINUSE returns -errno. */
uint32_t srl_master_listener_abi_version(void);
int32_t srl_master_listener_bind(uint16_t port, int32_t backlog,
                                 uint64_t *handle, uint16_t *bound_port);
/* Blocks until a connection arrives or the listener stops (status 2).
 * On success the caller owns fd. The listener keeps a cancellation descriptor
 * until release or stop, so stop can also interrupt blocked connection I/O. */
int32_t srl_master_listener_accept(uint64_t handle, uint64_t *token, int32_t *fd);
/* Release only after the handler finishes. Release is idempotent for a valid
 * listener and never closes the accepted fd owned by the caller. */
int32_t srl_master_listener_release(uint64_t handle, uint64_t token);
/* stop is safe concurrently with accept and may be repeated on a valid
 * handle. close retires the handle and stops in-flight accepts/peers. */
int32_t srl_master_listener_stop(uint64_t handle);
int32_t srl_master_listener_close(uint64_t handle);

/* Publish SRPORT01 and the two bound ports under a user-owned directory
 * protected from other writers. dir is a byte-counted Linux filesystem path
 * without a terminating NUL; family is 1 for eye.ports or 2 for lip.ports.
 * master and alive must be distinct and nonzero. The result is a handle to
 * the locked file's inode; on failure the caller's handle is untouched. */
uint32_t srl_master_announcement_abi_version(void);
int32_t srl_master_announcement_open(const uint8_t *dir, size_t len,
                                     uint32_t family, uint16_t master,
                                     uint16_t alive, uint64_t *handle);
/* Closing (or process exit) releases only this owner's lock. The SDK ignores
 * an unlocked record. A replacement host's record and lock stay intact. */
int32_t srl_master_announcement_close(uint64_t handle);

#ifdef __cplusplus
}
#endif
#endif
