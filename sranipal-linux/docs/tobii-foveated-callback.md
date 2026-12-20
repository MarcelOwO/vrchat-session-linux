# Foveated service callback conversion

Static instruction tracing of service version 1.16.36.0 (SHA-256
`5e58c5a212367786cf71e1df796972e6c181ac8b9fa60068dab91bbff39368e1`)
connects foveated dispatch slot `0x138` to callback `0x61e260`. The callback
creates a 52-byte record: it copies the first eight input bytes, preserves
enum values 0 through 2 (and otherwise leaves that destination unchanged),
zeros bytes 12 through 35, then copies input bytes 36 through 51 to those
same output offsets. The previous 56-byte native converter produces only
recognized enum values. The record is not an SRanipal gaze frame; field
meanings and the downstream consumer remain unverified.

`tobii_foveated_callback.foveated_callback_record` translates the numerical
stores. The isolated instructions at `0x61e296..0x61e30e` matched all 52
bytes across 1,000 randomized inputs and initial stack canaries, including
unknown enum values. The zero default for unspecified initial bytes is a
Linux-side choice. See `tools/verify_foveated_callback.py` and
`evidence/tobii-foveated-callback-conformance.json`. Neither the surrounding
lock/callback dispatch, Windows service, nor headset was executed.


With `--include-foveated`, the Linux service requests 0x509 alongside the
primary eye streams. A matching subscription rejection with no payload
records the raw status in `foveated_subscription_error` and lets startup
continue. `subscribed_streams` lists the acknowledged stream IDs during
tracking. Shutdown unsubscribes those streams in reverse order. The Linux
recovery behavior has been exercised with a simulated rejection and native
SDK readout. Firmware support and Windows recovery behavior remain unverified.
