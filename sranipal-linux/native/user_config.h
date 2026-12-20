#ifndef SR_USER_CONFIG_H
#define SR_USER_CONFIG_H

#include <stdint.h>
#include <stddef.h>

/* Absent keys have the same zero defaults as the shipped installer profile. */
__attribute__((visibility("hidden"))) void read_eye_user_config(const char *path, int *accepted, int *enabled);
__attribute__((visibility("hidden"))) int default_eye_user_config_path(char *path, size_t capacity);
__attribute__((visibility("hidden"))) int read_runtime_eye_enabled(const char *path);

__attribute__((visibility("hidden"))) int read_runtime_ports(const char *path, uint16_t *master, uint16_t *alive);

#endif
