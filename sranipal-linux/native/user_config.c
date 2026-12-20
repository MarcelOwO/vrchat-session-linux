#define _POSIX_C_SOURCE 200809L
#include "user_config.h"
#include <ctype.h>
#include <fcntl.h>
#include <pwd.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/stat.h>
#include <unistd.h>

static char *trim(char *text) {
    text += strspn(text, " \t\r");
    size_t length = strlen(text);
    while(length && strchr(" \t\r", text[length-1])) text[--length] = 0;
    return text;
}

/* GetPrivateProfileIntW uses a 30-character buffer and converts the leading
 * integer to a DWORD. The eye SDK then compares the result to exactly 1. */
static uint32_t profile_integer(char *value) {
    size_t len = strlen(value);
    if(len >= 2 && (*value == '\'' || *value == '"') && value[len-1] == *value) {
        value[len-1] = 0;
        ++value;
    }
    if(strlen(value) > 29) value[29] = 0;
    while(isspace((unsigned char)*value)) ++value;
    int negative = *value == '-';
    if(negative || *value == '+') ++value;
    unsigned base = 10;
    if(value[0] == '0') {
        switch(value[1]) {
        case 'x': base = 16; break;
        case 'o': base = 8; break;
        case 'b': base = 2; break;
        }
        if(base != 10) value += 2;
    }
    uint32_t number = 0;
    for(; *value; ++value) {
        const char *digits = "0123456789abcdef";
        const char *digit = strchr(digits, tolower((unsigned char)*value));
        if(!digit || (unsigned)(digit - digits) >= base) break;
        number = number * base + (unsigned)(digit - digits);
    }
    return negative ? 0u - number : number;
}

static int read_pair(const char *path, const char *section, const char *keys[2], uint32_t values[2], int ports) {
    int found[2] = {0, 0};
    int complete = 0;
    values[0] = values[1] = 0;
    int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
    if(fd < 0) return 0;
    struct stat info;
    if(fstat(fd,&info) || !S_ISREG(info.st_mode) || info.st_size <= 0 || info.st_size > 1024*1024) {
        close(fd);
        return 0;
    }
    FILE *file = fdopen(fd,"rb");
    if(!file) { close(fd); return 0; }
    size_t length = (size_t)info.st_size;
    char *buffer = malloc(length+1);
    if(buffer && fread(buffer,1,length,file)==length && fgetc(file)==EOF && !ferror(file)) {
        char *text = buffer;
        int big_endian = length>=2 && !memcmp(text,"\xfe\xff",2);
        if(big_endian || (length>=2 && !memcmp(text,"\xff\xfe",2))) {
            if(length%2) goto done;
            size_t count = 0;
            for(size_t i=2;i<length;i+=2) {
                unsigned value = (unsigned char)text[i] | ((unsigned)(unsigned char)text[i+1]<<8);
                if(big_endian) value = (value >> 8) | ((value & 255) << 8);
                if(!value) goto done;
                buffer[count++] = value < 128 ? (char)value : '?';
            }
            length = count;
        } else {
            if(memchr(text,0,length)) goto done;
            if(length>=3 && !memcmp(text,"\xef\xbb\xbf",3)) text += 3;
        }
        buffer[length] = 0;
        int selected = 0, sections = 0;
        char *context = NULL;
        const char *lines = ports ? "\n" : "\r\n";
        for(char *line=strtok_r(text,lines,&context); line; line=strtok_r(NULL,lines,&context)) {
            line = trim(line);
            if(*line=='[') {
                if(ports) {
                    selected = !strcasecmp(line,section);
                } else {
                    char *end = strrchr(line, ']');
                    if(!end) continue;
                    if(selected) break; /* Windows searches the first matching section. */
                    *end = 0;
                    selected = !strcasecmp(trim(line+1),section);
                }
                if(selected && ports && ++sections > 1) goto done;
                continue;
            }
            if(!selected) continue;
            char *equal = strchr(line,'=');
            if(!equal) continue;
            *equal++ = 0;
            char *key = trim(line), *value = trim(equal);
            for(int i=0;i<2;i++) {
                if(strcasecmp(key,keys[i])) continue;
                if(ports) {
                    long number = strtol(value,NULL,10);
                    if(found[i] || !*value || strspn(value,"0123456789") != strlen(value) ||
                       number < 1 || number > 65535) goto done;
                    values[i] = (uint32_t)number;
                } else if(!found[i]) {
                    values[i] = profile_integer(value);
                }
                found[i] = 1;
            }
        }
        complete = found[0] && found[1];
    }
done:
    free(buffer);
    fclose(file);
    return complete;
}

int default_eye_user_config_path(char *path, size_t capacity) {
    const char *root = getenv("XDG_CONFIG_HOME");
    const char *suffix = "/sranipal-linux/SRanipalConfig.ini";
    char buffer[16384];
    struct passwd account, *found;
    if(!root || root[0] != '/') {
        root = getenv("HOME");
        if(!root || root[0] != '/') {
            if(getpwuid_r(getuid(), &account, buffer, sizeof buffer, &found) || !found) return 0;
            root = found->pw_dir;
        }
        suffix = "/.config/sranipal-linux/SRanipalConfig.ini";
    }
    int n = snprintf(path, capacity, "%s%s", root, suffix);
    return n > 0 && (size_t)n < capacity;
}

static void read_eye_flags(const char *path, uint32_t values[2]) {
    const char *keys[] = {"AcceptEULA", "EnableEyeTracking"};
    read_pair(path, "UserConfig", keys, values, 0);
}

void read_eye_user_config(const char *path, int *accepted, int *enabled) {
    uint32_t values[2];
    read_eye_flags(path, values);
    *accepted = values[0] == 1;
    *enabled = values[1] == 1;
}

int read_runtime_eye_enabled(const char *path) {
    uint32_t values[2];
    read_eye_flags(path, values);
    /* The desktop executable maps a missing key and the sentinel 2 to zero. */
    return values[1] != 0 && values[1] != 2;
}

int read_runtime_ports(const char *path, uint16_t *master, uint16_t *alive) {
    const char *keys[] = {"PortMaster", "PortAlive"};
    uint32_t values[2];
    if(read_pair(path, "[RuntimeConfig]", keys, values, 1) != 1 || values[0] == values[1]) return 0;
    *master = (uint16_t)values[0];
    *alive = (uint16_t)values[1];
    return 1;
}
