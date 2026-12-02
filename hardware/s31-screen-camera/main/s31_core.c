// SPDX-License-Identifier: MIT
#include "s31_core.h"
#include <limits.h>
#include <stdio.h>
#include <string.h>
static bool atom(const char *s,size_t max) {
    if (!s || !*s) return false;
    size_t i=0;
    while (s[i] && i<=max) {
        char c=s[i++];
        if (!((c>='A'&&c<='Z')||(c>='0'&&c<='9')||c=='-'||c=='_')) return false;
    }
    return i>0 && i<=max;
}
static bool boot_valid(const char *s) {
    if (!s || strnlen(s,S31_BOOT_LEN+1)!=S31_BOOT_LEN) return false;
    for (size_t i=0;i<S31_BOOT_LEN;i++) if (!((s[i]>='0'&&s[i]<='9')||(s[i]>='A'&&s[i]<='F'))) return false;
    return true;
}
static const char *commands[]={"HELLO","STATUS","SCREEN_TEST","TOUCH_TEST","CAMERA_SHOT","CAMERA_OFF",
                                "AUDIO_RECORD","AUDIO_PLAY","AUDIO_TONE","AUDIO_CLEAR","CANCEL","HELP"};
bool s31_command_known(const char *cmd) {
    if (!cmd) return false;
    for (size_t i=0;i<sizeof commands/sizeof commands[0];i++) if (!strcmp(cmd,commands[i])) return true;
    return false;
}
bool s31_command_mutates(const char *cmd) {
    return s31_command_known(cmd) && strcmp(cmd,"HELLO") && strcmp(cmd,"STATUS") && strcmp(cmd,"HELP");
}
bool s31_parse_request(const char *input,s31_request_t *r) {
    if (!r) return false;
    memset(r,0,sizeof *r);
    if (!input) return false;
    size_t n=strnlen(input,S31_LINE_MAX+1);
    if (n<9||n>S31_LINE_MAX||strncmp(input,"REQ|",4)) return false;
    char copy[S31_LINE_MAX+1];memcpy(copy,input,n+1);
    char *fields[5]={0};size_t count=0;
    fields[count++]=copy;
    for (size_t i=0;i<n;i++) if (copy[i]=='|') {
        if (count==5) return false;
        copy[i]=0;fields[count++]=copy+i+1;
    }
    if (count<3 || !atom(fields[1],S31_REQUEST_MAX)||strlen(fields[1])<6 ||
        !atom(fields[2],31)||!s31_command_known(fields[2])) return false;
    strcpy(r->id,fields[1]);strcpy(r->command,fields[2]);
    if (!strcmp(r->command,"HELLO")) return count==3;
    if (count!=5 || !boot_valid(fields[3]) || !*fields[4]) return false;
    uint32_t number=0;
    for (const char *p=fields[4];*p;p++) {
        if (*p<'0'||*p>'9'||number>((uint32_t)INT32_MAX-(uint32_t)(*p-'0'))/10) return false;
        number=number*10+(uint32_t)(*p-'0');
    }
    if (fields[4][0]=='0' && fields[4][1]) return false;
    if (s31_command_mutates(r->command) ? number==0 : number!=0) return false;
    strcpy(r->boot,fields[3]);r->sequence=number;
    return true;
}
bool s31_fence_request(const s31_request_t *r,const char *boot,uint32_t *last) {
    if (!r||!last||!boot_valid(boot)) return false;
    if (!strcmp(r->command,"HELLO")) return true;
    if (strcmp(r->boot,boot)) return false;
    if (s31_command_mutates(r->command)) {
        if (*last>=INT32_MAX || r->sequence!=*last+1) return false;
        *last=r->sequence; // Consume even when busy/not-ready subsequently rejects it.
    }
    return true;
}
int s31_format_event(char *dst,size_t cap,const char *boot,const char *req,const char *ev,uint32_t seq,const char *result) {
    if (!dst||cap<32||!boot_valid(boot)||!atom(req,S31_REQUEST_MAX)||!atom(ev,31)||!result) return -1;
    size_t n=strnlen(result,180);
    if (!n||n>=180) return -1;
    for (size_t i=0;i<n;i++) {
        char c=result[i];
        if (!((c>='a'&&c<='z')||(c>='A'&&c<='Z')||(c>='0'&&c<='9')||c=='_'||c=='='||c==';'||c==','||c=='.'||c=='-')) return -1;
    }
    int w=snprintf(dst,cap,"VP3|%s|%s|%s|%s|%lu|%s",S31_PROTOCOL,boot,req,ev,(unsigned long)seq,result);
    return w>0&&(size_t)w<cap?w:-1;
}
static int clamp(int n) {return n<0?0:n>255?255:n;}
bool s31_preview_rgb565(const uint8_t *src,size_t mapped,size_t used,uint32_t w,uint32_t h,
                       uint32_t stride,s31_pixel_format_t format,uint8_t *dst,size_t cap,uint32_t ow,uint32_t oh) {
    if (!src||!dst||w<80||h<80||w>2048||h>1536||!ow||!oh||ow>320||oh>240||ow>w||oh>h||
        stride<w*2||stride>16384||used>mapped||used<(size_t)(h-1)*stride+w*2||cap<(size_t)ow*oh*2||
        format<S31_RGB565||format>S31_UYVY||(format==S31_UYVY && (w%2))) return false;
    for (uint32_t y=0;y<oh;y++) for (uint32_t x=0;x<ow;x++) {
        uint32_t sx=x*w/ow,sy=y*h/oh;
        size_t si=(size_t)sy*stride+sx*2,di=((size_t)y*ow+x)*2;
        if (format==S31_UYVY) {
            size_t pair=(size_t)sy*stride+(sx&~1U)*2;
            int u=(int)src[pair]-128,v=(int)src[pair+2]-128,yv=src[pair+1+(sx%2)*2];
            int red=clamp(yv+(1436*v)/1024),green=clamp(yv-(352*u+731*v)/1024),blue=clamp(yv+(1815*u)/1024);
            uint16_t rgb=((uint16_t)(red>>3)<<11)|((uint16_t)(green>>2)<<5)|(uint16_t)(blue>>3);
            dst[di]=(uint8_t)rgb;dst[di+1]=(uint8_t)(rgb>>8);
        } else {
            dst[di]=src[si+(format==S31_RGB565_SWAPPED)];
            dst[di+1]=src[si+(format!=S31_RGB565_SWAPPED)];
        }
    }
    return true;
}
