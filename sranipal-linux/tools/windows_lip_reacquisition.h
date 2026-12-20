/* Read both public SDKs once for every injected camera sequence. */
static int lip_reacquisition(HMODULE sdk) {
    int (WINAPI *initial)(int, void *) = (void *)GetProcAddress(sdk, "Initial");
    int (WINAPI *release)(int) = (void *)GetProcAddress(sdk, "Release");
    int (WINAPI *get_v1)(SRLipData *) = (void *)GetProcAddress(sdk, "GetLipData");
    int (WINAPI *get_v2)(SRLipDataV2 *) = (void *)GetProcAddress(sdk, "GetLipData_v2");
    unsigned frames;
    if (!initial || !release || !get_v1 || !get_v2 || scanf("%u", &frames) != 1 ||
        !frames || frames > 10000 || initial(1, NULL) || initial(3, NULL)) return 61;
    FILE *out = fopen("lip-getters.bin", "wb");
    if (!out) return 62;
    for (unsigned i = 0; i < frames; ++i) {
        SRLipData v1 = {0};
        SRLipDataV2 v2 = {0};
        if (get_v1(&v1) || get_v2(&v2)) return 63;
        if (fwrite(&v1.frame, 4, 2, out) != 2 || fwrite(v1.weights, 4, 27, out) != 27 ||
            fwrite(&v2.frame, 4, 2, out) != 2 || fwrite(v2.weights, 4, 60, out) != 60) return 64;
    }
    if (fclose(out) || release(3) || release(1)) return 65;
    return 0;
}
