// SPDX-License-Identifier: MIT
#include "s31_core.h"
#include <assert.h>
#include <string.h>
int main(void){
  char id[21],cmd[32],out[330];
  assert(s31_parse_request("REQ|ABC123_00001|CAMERA_SHOT",id,cmd));
  assert(!strcmp(id,"ABC123_00001")&&!strcmp(cmd,"CAMERA_SHOT"));
  assert(!s31_parse_request("REQ|ABC123|CAMERA_HACK",id,cmd));
  assert(!s31_parse_request("REQ|AAA|HELLO",id,cmd));
  assert(!s31_parse_request("REQ|ABC123|HELLO|EXTRA",id,cmd));
  assert(!s31_parse_request("REQ|ABC123|HELLO\nERROR",id,cmd));
  assert(!s31_parse_request("REQ|ABC123|HELLO;DROP",id,cmd));
  assert(s31_format_event(out,sizeof(out),"ABC123","AUDIO_RECORD",12,"recorded_bytes=1600")>0);
  assert(!strcmp(out,"VP3|vp3.s31-bench.v2|ABC123|AUDIO_RECORD|12|recorded_bytes=1600"));
  assert(s31_format_event(out,sizeof(out),"BAD|ID","HELLO",4,"ready")<0);
  assert(s31_format_event(out,sizeof(out),"ABC123","HELLO",4,"<script>")<0);
  return 0;
}
