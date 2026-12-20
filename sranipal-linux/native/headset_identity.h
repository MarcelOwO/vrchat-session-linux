#ifndef SR_HEADSET_IDENTITY_H
#define SR_HEADSET_IDENTITY_H

/* Returns 1 or 0 for a device decision, -1 to consult the frame producer. */
__attribute__((visibility("hidden"))) int headset_identity(void);
/* 1 selects a unique device, 0 rejects ambiguity, -1 means unavailable. */
__attribute__((visibility("hidden"))) int headset_sysfs_select(char node[64]);
__attribute__((visibility("hidden"))) int headset_sysfs_fd_matches(int fd);

#endif
