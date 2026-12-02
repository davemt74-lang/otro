// SPDX-License-Identifier: MIT
#include "s31_core.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#define BOOT "0123456789ABCDEF0123456789ABCDEF"
int main(void){
  s31_request_t request;uint32_t last=0;char out[380];
  assert(s31_parse_request("REQ|ABC123|HELLO",&request));
  assert(s31_fence_request(&request,BOOT,&last)&&last==0);
  const char *bad[]={"REQ|ABC123|CAMERA_SHOT","REQ|ABC123|STATUS", "REQ|AAA|HELLO", "REQ|ABC123|HELLO|EXTRA",
    "REQ|ABC123|HELLO\nERROR", "REQ|ABC123|HELLO;DROP", "REQ|ABC123|CAMERA_HACK",
    "REQ|ABC123|AUDIO_RECORD|" BOOT "|0", "REQ|ABC123|AUDIO_RECORD|" BOOT "|-1",
    "REQ|ABC123|AUDIO_RECORD|" BOOT "|2147483648", "REQ|ABC123|AUDIO_RECORD|" BOOT "|01",
    "REQ|ABC123|STATUS|" BOOT "|1", "REQ|ABC123|AUDIO_RECORD|1234|1", "REQ|ABC123|AUDIO_RECORD|" BOOT "|1|EXTRA"};
  for(size_t i=0;i<sizeof bad/sizeof bad[0];i++)assert(!s31_parse_request(bad[i],&request));
  assert(s31_parse_request("REQ|ABC123|AUDIO_RECORD|" BOOT "|1",&request));
  assert(!s31_fence_request(&request,"FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF",&last)&&last==0);
  assert(s31_fence_request(&request,BOOT,&last)&&last==1);
  assert(!s31_fence_request(&request,BOOT,&last)&&last==1);
  assert(s31_parse_request("REQ|ABC123|AUDIO_RECORD|" BOOT "|3",&request));
  assert(!s31_fence_request(&request,BOOT,&last)&&last==1);
  assert(s31_parse_request("REQ|ABC123|STATUS|" BOOT "|0",&request));
  assert(s31_fence_request(&request,BOOT,&last)&&last==1);
  assert(s31_format_event(out,sizeof out,BOOT,"ABC123","AUDIO_RECORD",12,"recorded_bytes=96000")>0);
  assert(!strcmp(out,"VP3|vp3.s31-bench.v3|" BOOT "|ABC123|AUDIO_RECORD|12|recorded_bytes=96000"));
  assert(s31_format_event(out,sizeof out,BOOT,"BAD|ID","HELLO",4,"ready")<0);
  assert(s31_format_event(out,sizeof out,BOOT,"ABC123","HELLO",4,"<script>")<0);
  uint8_t src[80*84*2],dst[80*80*2+2];memset(src,0x80,sizeof src);memset(dst,0x55,sizeof dst);
  assert(!s31_preview_rgb565(src,sizeof src,0,80,80,168,S31_UYVY,dst,sizeof dst,80,80));
  assert(!s31_preview_rgb565(src,sizeof src,sizeof src,81,80,168,S31_UYVY,dst,sizeof dst,80,80));
  assert(!s31_preview_rgb565(src,sizeof src,sizeof src,80,80,159,S31_RGB565,dst,sizeof dst,80,80));
  assert(!s31_preview_rgb565(src,sizeof src,sizeof src+1,80,80,168,S31_RGB565,dst,sizeof dst,80,80));
  assert(!s31_preview_rgb565(src,sizeof src,sizeof src,2049,80,168,S31_RGB565,dst,sizeof dst,80,80));
  assert(!s31_preview_rgb565(src,sizeof src,sizeof src,80,80,168,S31_RGB565,dst,10,80,80));
  assert(s31_preview_rgb565(src,sizeof src,sizeof src,80,80,168,S31_UYVY,dst,sizeof dst,80,80));
  assert(dst[sizeof dst-1]==0x55&&dst[sizeof dst-2]==0x55);
  src[168]=0x12;src[169]=0x34;
  assert(s31_preview_rgb565(src,sizeof src,sizeof src,80,80,168,S31_RGB565,dst,sizeof dst,80,80));
  assert(dst[160]==0x12&&dst[161]==0x34);
  assert(s31_preview_rgb565(src,sizeof src,sizeof src,80,80,168,S31_RGB565_SWAPPED,dst,sizeof dst,80,80));
  assert(dst[160]==0x34&&dst[161]==0x12);
  puts("S31 boot/replay fences and camera pixel bounds: PASS");
  return 0;
}
