/* Caller-owned records and preview buffers from the real SDK, captured after each call. */
static int lip_preview_lifetime(HMODULE sdk) {
    int (WINAPI *initial)(int, void *) = (void *)GetProcAddress(sdk, "Initial");
    int (WINAPI *release)(int) = (void *)GetProcAddress(sdk, "Release");
    int (WINAPI *get1)(SRLipData *) = (void *)GetProcAddress(sdk, "GetLipData");
    int (WINAPI *get2)(SRLipDataV2 *) = (void *)GetProcAddress(sdk, "GetLipData_v2");
    if (!initial || !release || !get1 || !get2) return 70;
    FILE *capture = fopen("lip-preview.bin", "wb");
    if (!capture) return 71;
    char state[16];
    int sequence = 0, request_image;
    static unsigned char pixels[320002];
    while (scanf("%15s %d", state, &request_image) == 2) {
        if (!strcmp(state, "init") && (initial(1,NULL) || initial(3,NULL))) return 72;
        if (!strcmp(state, "release") && (release(3) || release(1))) return 73;
        ++sequence;
        for (int version = 1; version <= 2; ++version) {
            unsigned char fill = (unsigned char)(0x80 + 2 * sequence + version);
            union { SRLipData v1; SRLipDataV2 v2; } data;
            size_t size = version == 1 ? sizeof(data.v1) : sizeof(data.v2);
            memset(&data, fill, sizeof(data));
            memset(pixels, fill, sizeof(pixels));
            void *image = request_image ? pixels + 1 : NULL;
            int rc;
            if (version == 1) {
                data.v1.image = image;
                rc = get1(&data.v1);
                if (data.v1.image != image) return 74;
                data.v1.image = NULL; /* Remove the process-specific pointer for comparison. */
            } else {
                data.v2.image = image;
                rc = get2(&data.v2);
                if (data.v2.image != image) return 74;
                data.v2.image = NULL;
            }
            if (fwrite(&rc, sizeof(rc), 1, capture) != 1 ||
                fwrite(&data, 1, size, capture) != size ||
                fwrite(pixels, 1, sizeof(pixels), capture) != sizeof(pixels)) return 75;
        }
        if (fflush(capture)) return 75;
    }
    if (fclose(capture) || release(3) || release(1)) return 76;
    return 0;
}
