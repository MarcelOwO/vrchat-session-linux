#ifndef SRANIPAL_CONTROL_H
#define SRANIPAL_CONTROL_H
#include <stdint.h>
#include <stddef.h>
#ifdef __cplusplus
extern "C" {
#endif
/* ABI 1 additive symbol. No device access or pointers retained.
 * action 1: kind=opcode, canonical LE arguments -> typed command payload.
 *   Integers/floats are u32/f32; subscribe is stream/count/fields; coordinates
 *   precede eye enum; lens is six f32; apply is raw blob; empty commands take none.
 * action 2: kind=opcode, successful typed body -> LE values/field lists.
 *   Unit option 1=revision, 2=platform. Arrays have u32 count; texts u32 length.
 *   Tracker rows: id/text; catalogue: id/value/extra/text/text (extra platform
 *   type for 1200, second value for 1210). Calibration blob is raw bytes.
 * action 3: kind 1 IPD f32 -> six f32; kind 2 HTC three f32 -> three f32.
 * action 4: kind 1 PPU, 2 camera/platform, 3 camera/revision challenge -> auth body.
 * action 5: u32 initial-size + initial 40/48 bytes + canonical tracker fields
 *   -> source tracker state; action 6: ASCII tracker integer -> LE u32.
 * action 7: kind=1670, option=requested Hz, typed advertisement -> two LE
 *   u32 words: pair count and first selected mode (0 when unavailable).
 * Failure leaves output and written untouched. 0=success,1=arguments/capacity,
 * 3=panic,10=truncated,11=type,12=trailing,13=bounds,14=unsupported,
 * 15=descriptor,16=coordinate,17=frequency,18=selection,19=text,
 * 20=ASCII,21=boolean,22=challenge,23=record.
 * Input/output may overlap. Written must be aligned and disjoint from output.
 * Caller owns valid buffers and excludes concurrent mutation. */
int32_t srl_control_transform(uint32_t action,uint32_t kind,uint32_t option,
    const uint8_t *input,size_t input_len,uint8_t *output,size_t capacity,size_t *written);
/* Per-tracker advanced frequency files. Path uses Linux pathname bytes.
 * Load writes Hz only on success. Save atomically replaces the four-byte file.
 * 0=success, 1=missing on load, 2=bad length, 3=nonregular file,
 * 4=invalid argument, 5=panic, negative=negated Linux errno. */
int32_t srl_frequency_load(const char *path, uint32_t *hz);
int32_t srl_frequency_save(const char *path, uint32_t hz);
#ifdef __cplusplus
}
#endif
#endif
