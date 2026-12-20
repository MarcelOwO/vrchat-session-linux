/* Held-frame test client for the public Windows SDK and ViveSR camera modules. */
static CRITICAL_SECTION stereo_lock;
static SREyeDataV2 stereo_callback_frame;
static void WINAPI receive_stereo_eye(SREyeDataV2 *frame) {
    if(frame) {
        EnterCriticalSection(&stereo_lock);
        stereo_callback_frame = *frame;
        LeaveCriticalSection(&stereo_lock);
    }
}

static int write_snapshot(const void *data, size_t bytes) {
    FILE *out = fopen("stereo-read.bin","wb");
    if(!out) return 0;
    size_t n = fwrite(data,1,bytes,out);
    return fclose(out)==0 && n==bytes;
}

static int stereo_public(HMODULE sdk) {
    int (WINAPI *initial)(int,void *) = (void *)GetProcAddress(sdk,"Initial");
    int (WINAPI *release)(int) = (void *)GetProcAddress(sdk,"Release");
    int (WINAPI *v1)(SREyeData *) = (void *)GetProcAddress(sdk,"GetEyeData");
    int (WINAPI *v2)(SREyeDataV2 *) = (void *)GetProcAddress(sdk,"GetEyeData_v2");
    int (WINAPI *preview)(SREyeData *,void **,float **) = (void *)GetProcAddress(sdk,"GetEyeDataAndImage");
    int (WINAPI *register_v2)(void *) = (void *)GetProcAddress(sdk,"RegisterEyeDataCallback_v2");
    int (WINAPI *unregister_v2)(void *) = (void *)GetProcAddress(sdk,"UnregisterEyeDataCallback_v2");
    if(!initial || !release || !v1 || !v2 || !preview || !register_v2 || !unregister_v2) return 101;
    InitializeCriticalSection(&stereo_lock);
    puts("\"ready\"");
    char cmd[24];
    int init1 = -1, init2 = -1, registration = -1;
    while(scanf("%23s",cmd)==1) {
        if(!strcmp(cmd,"initialize")) {
            init1 = initial(0,NULL);
            if(enable_eye_tracking_in_test_profile()) return 102;
            init2 = initial(2,NULL);
            if(!init2) registration = register_v2(receive_stereo_eye);
            printf("[%d,%d,%d]\n",init1,init2,registration);
        } else if(!strcmp(cmd,"read")) {
            struct {
                SREyeData v1;
                SREyeDataV2 v2;
                SREyeData with_image;
                SREyeDataV2 callback;
                float values[6];
                unsigned char pixels[20000];
            } sample = {0};
            void *pixels = sample.pixels;
            float *values = sample.values;
            int a = v1(&sample.v1);
            int b = v2(&sample.v2);
            int c = preview(&sample.with_image,&pixels,&values);
            EnterCriticalSection(&stereo_lock);
            sample.callback = stereo_callback_frame;
            LeaveCriticalSection(&stereo_lock);
            if(!write_snapshot(&sample,sizeof sample)) return 103;
            printf("[%d,%d,%d]\n",a,b,c);
        } else if(!strcmp(cmd,"release")) {
            int callback = registration ? registration : unregister_v2(receive_stereo_eye);
            int a = init1 ? init1 : release(0);
            int b = init2 ? init2 : release(2);
            printf("[%d,%d,%d]\n",a,b,callback);
            DeleteCriticalSection(&stereo_lock);
            return 0;
        } else return 104;
    }
    return 105;
}

static int stereo_modules(void) {
    HMODULE client = GetModuleHandleA("ViveSR_Client.dll");
    int (WINAPI *create)(int,int *) = (void *)GetProcAddress(client,"ViveSR_CreateModule");
    int (WINAPI *initialize)(int) = (void *)GetProcAddress(client,"ViveSR_InitialModule");
    int (WINAPI *start)(int) = (void *)GetProcAddress(client,"ViveSR_StartModule");
    int (WINAPI *link_modules)(int,int,int) = (void *)GetProcAddress(client,"ViveSR_LinkModule");
    int (WINAPI *read_fields)(int,DataDescriptor *,int) = (void *)GetProcAddress(client,"ViveSR_GetMultiData");
    int (WINAPI *read_sizes)(int,DataDescriptor *,int) = (void *)GetProcAddress(client,"ViveSR_GetMultiDataSize");
    int (WINAPI *stop)(int) = (void *)GetProcAddress(client,"ViveSR_StopModule");
    int (WINAPI *release)(int) = (void *)GetProcAddress(client,"ViveSR_ReleaseModule");
    int (WINAPI *destroy)(int) = (void *)GetProcAddress(client,"ViveSR_DestroyModule");
    int (WINAPI *destroy_context)(void) = (void *)GetProcAddress(client,"ViveSR_DestroyContext");
    int (WINAPI *set_bool)(int,int,unsigned char) = (void *)GetProcAddress(client,"ViveSR_SetParameterBool");
    if(!create || !initialize || !start || !link_modules || !read_fields || !read_sizes || !stop || !release ||
       !destroy || !destroy_context || !set_bool) return 106;
    const int kinds[] = {11,12,14};
    const size_t sizes[][4] = {{20000,4,4,200},{24,20000,4,4},{120,20000,4,4}};
    int ids[3];
    puts("\"ready\"");
    char cmd[24];
    while(scanf("%23s",cmd)==1) {
        if(!strcmp(cmd,"endcontext")) {
            printf("%d\n",destroy_context());
            return 0;
        } else if(!strcmp(cmd,"initialize")) {
            for(int i=0;i<3;i++) {
                if(create(kinds[i],&ids[i]) || initialize(ids[i]) || start(ids[i])) return 107;
                if(i && link_modules(ids[0],ids[i],1)) return 108;
            }
            puts("0");
        } else if(!strcmp(cmd,"bypass")) {
            int kind, enabled;
            if(scanf("%d%d",&kind,&enabled)!=2 || (kind!=12 && kind!=14) ||
               (enabled!=0 && enabled!=1)) return 114;
            printf("%d\n",set_bool(ids[kind==12 ? 1 : 2],0,(unsigned char)enabled));
        } else if(!strcmp(cmd,"pause") || !strcmp(cmd,"reinitialize") || !strcmp(cmd,"replace")) {
            int kind, status;
            if(scanf("%d",&kind)!=1 || (kind!=12 && kind!=14)) return 115;
            int index = kind==12 ? 1 : 2;
            status = stop(ids[index]);
            if(!status && strcmp(cmd,"pause")) {
                status = release(ids[index]);
                if(!status && !strcmp(cmd,"replace")) {
                    status = destroy(ids[index]);
                    if(!status) status = create(kind,&ids[index]);
                }
                if(!status) status = initialize(ids[index]);
            }
            if(!status) status = start(ids[index]);
            if(!status && !strcmp(cmd,"replace")) status = link_modules(ids[0],ids[index],1);
            printf("%d\n",status);
        } else if(!strcmp(cmd,"read")) {
            unsigned char out[20208+20032+20128] = {0};
            size_t pos = 0;
            int rc[3];
            for(int i=0;i<3;i++) {
                DataDescriptor fields[4] = {0};
                for(int j=0;j<4;j++) {
                    fields[j].field = j;
                    fields[j].buffer = out+pos;
                    pos += sizes[i][j];
                }
                if(read_sizes(ids[i],fields,4)) return 117;
                for(int j=0;j<4;j++) if(fields[j].length != sizes[i][j]) return 118;
                rc[i] = read_fields(ids[i],fields,4);
                if(!rc[i] && i!=1) {
                    /* Held replay. Repeat the recorder's guarded read and
                       require the same fields and both matching bookends. */
                    const int seq = i==0 ? 1 : 2, stamp = seq+1;
                    int edges[4] = {0};
                    DataDescriptor guarded[] = {fields[seq],fields[stamp],fields[0],
                                                fields[i==0 ? 3 : 1],fields[seq],fields[stamp]};
                    guarded[0].buffer=&edges[0]; guarded[1].buffer=&edges[1];
                    guarded[4].buffer=&edges[2]; guarded[5].buffer=&edges[3];
                    if(read_fields(ids[i],guarded,6) || edges[0]!=edges[2] || edges[1]!=edges[3] ||
                       memcmp(&edges[0],fields[seq].buffer,4) || memcmp(&edges[1],fields[stamp].buffer,4)) return 119;
                }
            }
            if(pos!=sizeof out || !write_snapshot(out,pos)) return 109;
            printf("[%d,%d,%d]\n",rc[0],rc[1],rc[2]);
        } else if(!strcmp(cmd,"release")) {
            for(int i=2;i>=0;i--) if(stop(ids[i]) || release(ids[i])) return 110;
            puts("0");
            return 0;
        } else return 111;
    }
    return 112;
}
