/* Offline Winelib test oracle for the public OpenCV 3.1 C API. */
#include <stdint.h>
#include <stdio.h>
#include <windows.h>

/* OpenCV CvMat layout on x64, initialized exclusively by cvInitMatHeader. */
typedef struct {
    int type, step;
    int *refcount;
    int hdr_refcount;
    void *data;
    int rows, cols;
} Mat;

static Mat *(WINAPI *header)(Mat *, int, int, int, void *, int);
static void (WINAPI *smooth)(const Mat *, Mat *, int, int, int, double, double);
static void (WINAPI *merge)(const Mat *, const Mat *, const Mat *, const Mat *, Mat *);
static void (WINAPI *resize_image)(const Mat *, Mat *, int);
static void (WINAPI *convert)(const Mat *, Mat *, double, double);
static void (WINAPI *split)(const Mat *, Mat *, Mat *, Mat *, Mat *);

static unsigned char input[320000], filtered[320000], merged[320000], resized[20000];
static float converted[20000], output[20000];

static void process(int n) {
    Mat src, clean, left, right, stereo, reduced, floats, out_left, out_right;
    header(&src, n, n*2, 0, input, n*2);
    header(&clean, n, n*2, 0, filtered, n*2);
    smooth(&src, &clean, 3, 5, 5, 0., 0.);  /* CV_MEDIAN */
    header(&left, n, n, 0, filtered, n*2);
    header(&right, n, n, 0, filtered+n, n*2);
    header(&stereo, n, n, 8, merged, n*2); /* CV_8UC2 */
    merge(&left, &right, NULL, NULL, &stereo);
    header(&reduced, 100, 100, 8, resized, 200);
    resize_image(&stereo, &reduced, 2); /* CV_INTER_CUBIC */
    header(&floats, 100, 100, 13, converted, 800); /* CV_32FC2 */
    convert(&reduced, &floats, 1./255., 0.);
    header(&out_left, 100, 100, 5, output, 400);
    header(&out_right, 100, 100, 5, output+10000, 400);
    split(&floats, &out_left, &out_right, NULL, NULL);
}

int main(void) {
    HMODULE dll = LoadLibraryA(".\\opencv_world310.dll");
    if(!dll) return 1;
    header = (void *)GetProcAddress(dll, "cvInitMatHeader");
    smooth = (void *)GetProcAddress(dll, "cvSmooth");
    merge = (void *)GetProcAddress(dll, "cvMerge");
    resize_image = (void *)GetProcAddress(dll, "cvResize");
    convert = (void *)GetProcAddress(dll, "cvConvertScale");
    split = (void *)GetProcAddress(dll, "cvSplit");
    if(!header || !smooth || !merge || !resize_image || !convert || !split) return 2;
    FILE *in = fopen("inputs.bin", "rb");
    FILE *out = fopen("tensors.bin", "wb");
    if(!in || !out) return 3;
    uint32_t n;
    size_t bytes;
    while((bytes = fread(&n, 1, sizeof n, in)) != 0) {
        if(bytes != sizeof n || (n != 100 && n != 400)) return 4;
        if(fread(input, 1, 2*n*n, in) != 2*n*n) return 5;
        process(n);
        if(fwrite(output, 1, sizeof output, out) != sizeof output) return 6;
    }
    return ferror(in) || fclose(out) != 0;
}
