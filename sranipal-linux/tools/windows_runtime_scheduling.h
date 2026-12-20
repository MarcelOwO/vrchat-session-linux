/* Public ViveSR module calls driven independently between two camera inputs. */
enum { schedule_max_bytes = 20000 + 8 + 200 };
static const size_t schedule_sizes[][4] = {{20000,4,4,200},{24,20000,4,4},{120,20000,4,4}};
static const size_t schedule_bytes[] = {20208,20032,20128};
struct schedule_subscription {
    unsigned char bytes[schedule_max_bytes];
    unsigned int count;
    int sequence;
};
static CRITICAL_SECTION schedule_lock;
static struct schedule_subscription schedule_subscriptions[3];

static void record_scheduled_callback(int index,const unsigned char *payload) {
    size_t size = schedule_bytes[index];
    if(!payload) return;
    EnterCriticalSection(&schedule_lock);
    struct schedule_subscription *sub = &schedule_subscriptions[index];
    memcpy(sub->bytes,payload,size);
    memcpy(&sub->sequence,payload+(index ? size-8 : 20000),4);
    sub->count++;
    LeaveCriticalSection(&schedule_lock);
}

static void WINAPI schedule_camera(const unsigned char *data) { record_scheduled_callback(0,data); }
static void WINAPI schedule_v1(const unsigned char *data) { record_scheduled_callback(1,data); }
static void WINAPI schedule_v2(const unsigned char *data) { record_scheduled_callback(2,data); }

static int scheduled_modules(void) {
    HMODULE client = GetModuleHandleA("ViveSR_Client.dll");
    int (WINAPI *create)(int,int *) = (void *)GetProcAddress(client,"ViveSR_CreateModule");
    int (WINAPI *initialize)(int) = (void *)GetProcAddress(client,"ViveSR_InitialModule");
    int (WINAPI *start)(int) = (void *)GetProcAddress(client,"ViveSR_StartModule");
    int (WINAPI *stop)(int) = (void *)GetProcAddress(client,"ViveSR_StopModule");
    int (WINAPI *release)(int) = (void *)GetProcAddress(client,"ViveSR_ReleaseModule");
    int (WINAPI *destroy)(int) = (void *)GetProcAddress(client,"ViveSR_DestroyModule");
    int (WINAPI *end)(void) = (void *)GetProcAddress(client,"ViveSR_DestroyContext");
    int (WINAPI *link)(int,int,int) = (void *)GetProcAddress(client,"ViveSR_LinkModule");
    int (WINAPI *read)(int,DataDescriptor *,int) = (void *)GetProcAddress(client,"ViveSR_GetMultiData");
    int (WINAPI *watch)(int,int,void *) = (void *)GetProcAddress(client,"ViveSR_RegisterCallback");
    int (WINAPI *unwatch)(int,int,void *) = (void *)GetProcAddress(client,"ViveSR_UnregisterCallback");
    int (WINAPI *set_double)(int,int,double) = (void *)GetProcAddress(client,"ViveSR_SetParameterDouble");
    int (WINAPI *get_double)(int,int,double *) = (void *)GetProcAddress(client,"ViveSR_GetParameterDouble");
    if(!set_double || !get_double || !create || !initialize || !start || !stop || !release || !destroy || !end ||
       !link || !read || !watch || !unwatch) return 119;
    InitializeCriticalSection(&schedule_lock);
    puts("\"ready\"");
    int ids[3] = {-1,-1,-1}, kind;
    char op[16];
    while(scanf("%15s%d",op,&kind)==2) {
        if(!strcmp(op,"end")) {
            printf("%d\n",end());
            return 0;
        }
        int index = kind==11 ? 0 : kind==12 ? 1 : kind==14 ? 2 : -1;
        if(index<0) return 120;
        int *id = &ids[index], status;
        if(!strcmp(op,"create")) status = create(kind,id);
        else if(!strcmp(op,"init")) status = initialize(*id);
        else if(!strcmp(op,"start")) status = start(*id);
        else if(!strcmp(op,"stop")) status = stop(*id);
        else if(!strcmp(op,"release")) status = release(*id);
        else if(!strcmp(op,"destroy")) status = destroy(*id);
        else if(!strcmp(op,"link") || !strcmp(op,"unlink")) status = link(ids[0],*id,!strcmp(op,"link") ? 1 : -1);
        else if(!strcmp(op,"sensitivity") || !strcmp(op,"factor")) {
            double value, echo;
            if(kind!=11 || scanf("%lf",&value)!=1) return 121;
            status = !strcmp(op,"sensitivity") ? set_double(*id,2,value) : 0;
            if(!status) status = get_double(*id,2,&echo);
            if(!status && echo!=value) return 127;
        }
        else if(!strcmp(op,"watch") || !strcmp(op,"unwatch")) {
            void *cb = index==0 ? schedule_camera : index==1 ? schedule_v1 : schedule_v2;
            if(!strcmp(op,"watch")) {
                EnterCriticalSection(&schedule_lock);
                memset(&schedule_subscriptions[index],0,sizeof schedule_subscriptions[0]);
                LeaveCriticalSection(&schedule_lock);
                status = watch(*id,0,cb);
            } else status = unwatch(*id,0,cb);
        } else if(!strcmp(op,"poll") || !strcmp(op,"metadata")) {
            unsigned char output[schedule_max_bytes] = {0};
            const size_t *sizes = schedule_sizes[index];
            DataDescriptor fields[4] = {0};
            size_t pos = 0;
            int first = !strcmp(op,"metadata") ? 1 : 0;
            if(first && kind!=11) return 128;
            for(int i=first;i<4;i++) {
                fields[i].field = i;
                fields[i].buffer = output+pos;
                fields[i].length = sizes[i];
                pos += sizes[i];
            }
            status = read(*id,fields+first,4-first);
            if(!status && !write_snapshot(output,pos)) return 122;
        } else if(!strcmp(op,"callback")) {
            int wanted;
            if(scanf("%d",&wanted)!=1) return 123;
            struct schedule_subscription *sub = &schedule_subscriptions[index];
            unsigned int count;
            int sequence;
            ULONGLONG until = GetTickCount64()+200;
            do {
                EnterCriticalSection(&schedule_lock);
                count = sub->count;
                sequence = sub->sequence;
                if(count && (wanted<0 || sequence==wanted)) {
                    if(!write_snapshot(sub->bytes,schedule_bytes[index])) return 124;
                    LeaveCriticalSection(&schedule_lock);
                    break;
                }
                LeaveCriticalSection(&schedule_lock);
                if(wanted<0) break;
                Sleep(1);
            } while(GetTickCount64()<until);
            printf("[%u,%d]\n",count,sequence);
            continue;
        } else return 125;
        printf("%d\n",status);
    }
    return 126;
}
