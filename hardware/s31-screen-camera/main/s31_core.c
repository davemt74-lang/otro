// SPDX-License-Identifier: MIT
#include "s31_core.h"
#include <stdio.h>
#include <string.h>
static bool atom(const char *s, size_t max, bool underscore) {
    if (!s || !*s) return false;
    size_t i=0;
    while (s[i] && i<=max) {
        char c=s[i++];
        if (!((c>='A'&&c<='Z')||(c>='0'&&c<='9')||c=='-'||(underscore&&c=='_'))) return false;
    }
    return i>0 && i<=max;
}
static const char *commands[]={"HELLO","STATUS","SCREEN_TEST","TOUCH_TEST","CAMERA_SHOT","CAMERA_OFF",
                                "AUDIO_RECORD","AUDIO_PLAY","AUDIO_TONE","AUDIO_CLEAR","CANCEL","HELP"};
bool s31_command_known(const char *cmd) {
    if (!cmd) return false;
    for (size_t i=0;i<sizeof commands/sizeof commands[0];i++) if (!strcmp(cmd,commands[i])) return true;
    return false;
}
bool s31_parse_request(const char *input, char req[S31_REQUEST_MAX+1],char cmd[32]) {
    if (!input||!req||!cmd) return false;
    size_t n=strnlen(input,S31_LINE_MAX+1);
    if (n<9||n>S31_LINE_MAX||strncmp(input,"REQ|",4)) return false;
    const char *split=strchr(input+4,'|');
    if (!split||strchr(split+1,'|')) return false;
    size_t rid=(size_t)(split-input-4),cn=strlen(split+1);
    if (rid<6||rid>S31_REQUEST_MAX||cn<2||cn>31) return false;
    memcpy(req,input+4,rid); req[rid]=0;
    memcpy(cmd,split+1,cn+1);
    return atom(req,S31_REQUEST_MAX,true) && atom(cmd,31,true) && s31_command_known(cmd);
}
int s31_format_event(char *dst,size_t cap,const char *req,const char *ev,uint32_t seq,const char *result) {
    if (!dst||cap<32||!atom(req,S31_REQUEST_MAX,true)||!atom(ev,31,true)||!result) return -1;
    size_t n=strnlen(result,180);
    if (!n||n>=180) return -1;
    for (size_t i=0;i<n;i++){
        char c=result[i];
        if (!( (c>='a'&&c<='z') || (c>='A'&&c<='Z') || (c>='0'&&c<='9') || c=='_' || c=='=' || c==';' || c==',' || c=='.' || c=='-' )) return -1;
    }
    int w=snprintf(dst,cap,"VP3|%s|%s|%s|%lu|%s",S31_PROTOCOL,req,ev,(unsigned long)seq,result);
    return w>0&&(size_t)w<cap?w:-1;
}
