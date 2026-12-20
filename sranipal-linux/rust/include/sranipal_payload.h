#ifndef SRANIPAL_PAYLOAD_H
#define SRANIPAL_PAYLOAD_H
#include <stdint.h>
#include <stddef.h>
#ifdef __cplusplus
extern "C" {
#endif
/* ABI 1 additive symbol. kind: 1 wearable, 2 foveated, 3 image.
 * action 1: source typed payload -> canonical fields.
 * action 2: canonical fields -> native record (208, 56, or 0x5a8+blob bytes).
 * action 3: native record + optional initial callback bytes -> callback.
 * action 4: six LE u64 (eye,width,height,stride,offset,bpp) + image -> 10000 pixels.
 * action 5: canonical image fields -> LE u32 eye/u32 sequence/u64 time + pixels.
 * Canonical: LE u32 count, repeated LE u32 id/u32 size/value bytes. Numeric
 * widths follow the field schema. Lists: LE u32 metadata/count then 36-byte
 * regions (u32,f32,f32,6*u32) or 16-byte LEDs (3*u32,f32). Blob: raw bytes.
 * Failure leaves output and written untouched. Status 0 success, 1 argument
 * or capacity, 3 panic, 10..39 payload errors below. No retained pointers/device I/O.
 * Input/output may overlap. Written must be aligned and disjoint from output.
 * Caller owns valid buffers; no concurrent mutation during the call. */
enum srl_payload_error {
    SRL_PAYLOAD_UNKNOWNFIELD = 10, /* Unknown field */
    SRL_PAYLOAD_TRUNCATED = 11, /* Truncated typed payload */
    SRL_PAYLOAD_TYPE = 12, /* Unexpected type or length */
    SRL_PAYLOAD_DESCRIPTOR = 13, /* Unexpected descriptor */
    SRL_PAYLOAD_SKIPDESCRIPTOR = 14, /* Invalid skipped descriptor length */
    SRL_PAYLOAD_NESTING = 15, /* Typed nesting exceeds bound */
    SRL_PAYLOAD_IMAGELIST = 16, /* Invalid image list descriptor */
    SRL_PAYLOAD_IMAGEBLOB = 17, /* Invalid image blob */
    SRL_PAYLOAD_PAYLOADBOUND = 18, /* Payload exceeds decoder bound */
    SRL_PAYLOAD_FIELDLIST = 19, /* Invalid field list */
    SRL_PAYLOAD_TRAILINGPAYLOAD = 20, /* Trailing payload bytes */
    SRL_PAYLOAD_FIELDCOUNT = 21, /* Too many fields */
    SRL_PAYLOAD_FIELDSIZE = 22, /* Field too large */
    SRL_PAYLOAD_CANONICALLIST = 23, /* Invalid canonical list size */
    SRL_PAYLOAD_CANONICALFIELD = 24, /* Invalid canonical field size */
    SRL_PAYLOAD_TRAILINGFIELDS = 25, /* Trailing canonical fields */
    SRL_PAYLOAD_FIELDTYPE = 26, /* Field value does not match source type */
    SRL_PAYLOAD_UNKNOWNWEARABLE = 27, /* Unknown wearable field */
    SRL_PAYLOAD_ENUMTYPE = 28, /* Expected enum integer */
    SRL_PAYLOAD_REGIONCOUNT = 29, /* Too many image regions */
    SRL_PAYLOAD_LEDCOUNT = 30, /* Too many image LEDs */
    SRL_PAYLOAD_BLOBSIZE = 31, /* Blob exceeds source length */
    SRL_PAYLOAD_IMAGEFIELD = 32, /* Invalid image field */
    SRL_PAYLOAD_IMAGEGEOMETRY = 33, /* Unsupported limited image region */
    SRL_PAYLOAD_REGIONOVERFLOW = 34, /* Region overflow */
    SRL_PAYLOAD_REGIONBOUNDS = 35, /* Region outside image */
    SRL_PAYLOAD_IMAGEPROFILE = 36, /* Incomplete limited image */
    SRL_PAYLOAD_MISSINGREGION = 37, /* No limited image region */
    SRL_PAYLOAD_CALLBACKSIZE = 38, /* Invalid callback record size */
    SRL_PAYLOAD_TRANSFORM = 39, /* Invalid transform */
};
int32_t srl_payload_transform(uint32_t action, uint32_t kind,
    const uint8_t *input, size_t input_len, uint8_t *output, size_t capacity,
    size_t *written);
#ifdef __cplusplus
}
#endif
#endif
