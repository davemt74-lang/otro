// Actual parser, replay fence and main.c operations over a PTY. Hardware only
// is doubled. This does not simulate cryptographic device authentication.
#define main firmware_selftest
#include "test_firmware.c"
#undef main
int main(void) {
    reset_fixture();char line[S31_LINE_MAX+2];
    while(fgets(line,sizeof line,stdin)) {
        line[strcspn(line,"\r\n")]=0;s31_request_t request;
        if(!s31_parse_request(line,&request))event("BOOT00","ERROR","invalid_request");
        else if(!s31_fence_request(&request,boot_id,&last_command))event(request.id,request.command,"error=stale_boot_or_sequence");
        else {process(request.command,request.id);if(fake_job)run_job();}
        size_t remaining=fake_log_size,offset=0;
        while(remaining){ssize_t n=write(STDOUT_FILENO,fake_log+offset,remaining);if(n<=0)return 1;offset+=(size_t)n;remaining-=(size_t)n;}
        fake_log_size=0;fake_log[0]=0;
    }
    reset_fixture();return 0;
}
