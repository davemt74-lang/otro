#define VP3_S31_HOST_TEST 1
#include "../../hardware/s31-screen-camera/main/main.c"
static void reset_fixture(void) {
    fake_lock=true;assert(release_frame());
    free(clip);clip=NULL;clip_len=0;
    fake_close_fail=false;fake_streamoff_fail=false;fake_canvas_fail=false;fake_task_fail=false;
    fake_cancel_on_read=false;fake_read_fail=false;
    fake_label_fail_at=fake_label_calls=0;fake_screen_missing=false;
    fake_reads=fake_writes=fake_captures=fake_deletes=fake_unmaps=fake_codec_opens=0;
    fake_time=0;fake_bytes_used=80*80*2;fake_stride=160;
    fake_log[0]=0;fake_log_size=0;fake_job=NULL;fake_job_arg=NULL;
    busy=false;cancel_requested=false;fault=false;seq=last_command=0;
    cancel_req[0]=cancel_cmd[0]=0;touch_armed=false;
    strcpy(boot_id,"0123456789ABCDEF0123456789ABCDEF");
    event_lock=xSemaphoreCreateMutex();state_lock=xSemaphoreCreateMutex();
    display_ready=touch_ready=audio_ready=camera_ready=true;status_label=&fake_label;
    speaker=(void*)1;microphone=(void*)2;
}
static void run_job(void) {assert(fake_job);void(*job)(void*)=fake_job;void *arg=fake_job_arg;fake_job=NULL;job(arg);}
static void fake_read_hook(void) {process("CANCEL","CANCEL01");}
int main(void) {
    // Real initialization must not dereference an allocation failure in LVGL.
    for(int failure=1;failure<=2;failure++) {
        reset_fixture();display_ready=touch_ready=false;status_label=NULL;
        fake_label_fail_at=failure;screen_init();
        assert(!display_ready&&!touch_ready&&status_label==NULL);
        assert(strstr(fake_log,"DISPLAY|1|error")&&!strstr(fake_log,"initialized"));
    }
    reset_fixture();display_ready=touch_ready=false;status_label=NULL;
    fake_screen_missing=true;screen_init();assert(!display_ready&&!touch_ready&&fake_label_calls==0);
    reset_fixture();display_ready=touch_ready=false;status_label=NULL;
    screen_init();assert(display_ready&&touch_ready&&status_label);
    const char *cancel_before_start[]={"AUDIO_RECORD","AUDIO_TONE","CAMERA_SHOT"};
    for(size_t i=0;i<sizeof(cancel_before_start)/sizeof(cancel_before_start[0]);i++) {
        reset_fixture();process(cancel_before_start[i],"START001");assert(busy);
        process("CANCEL","CANCEL01");run_job();
        assert(!busy&&!fault&&!fake_codec_opens&&!fake_captures&&!fake_reads&&!fake_writes);
        assert(strstr(fake_log,"cancelled")&&strstr(fake_log,"quiescent"));
    }
    reset_fixture();process("HELLO","HELLO001");process("STATUS","STATUS01");
    assert(fake_reads==0&&fake_writes==0&&fake_captures==0);
    assert(strstr(fake_log,"board=espressif.s31-korvo-1.1_1;firmware=0.3.1;last=0"));
    reset_fixture();process("AUDIO_RECORD","RECORD01");assert(busy);run_job();
    assert(!busy&&!fault&&clip_len==96000&&fake_reads==150);
    assert(strstr(fake_log,"recorded_bytes=96000"));
    process("CANCEL","CANCEL01");assert(clip_len==0&&strstr(fake_log,"quiescent"));
    for(size_t i=0;i<AUDIO_SIZE;i++)assert(clip[i]==0);
    reset_fixture();fake_close_fail=true;process("AUDIO_RECORD","RECORD01");run_job();
    assert(fault&&clip_len==0&&strstr(fake_log,"error=shutdown_unverified"));
    assert(!strstr(fake_log,"recorded_bytes="));
    reset_fixture();fake_cancel_on_read=true;process("AUDIO_RECORD","RECORD01");run_job();
    assert(!busy&&clip_len==0&&fake_reads==1);
    assert(strstr(fake_log,"requested_not_quiescent")&&strstr(fake_log,"cancelled")&&strstr(fake_log,"quiescent"));
    assert(!strstr(fake_log,"recorded_bytes="));
    reset_fixture();fake_bytes_used=1;process("CAMERA_SHOT","CAMERA01");run_job();
    assert(!frame&&!canvas&&!strstr(fake_log,"frame_preview_shown")&&fake_unmaps==2);
    reset_fixture();process("CAMERA_SHOT","CAMERA01");run_job();assert(frame&&canvas);
    uint8_t *old=frame;lv_obj_t *old_canvas=canvas;
    fake_lock=false;process("CAMERA_SHOT","CAMERA02");run_job();
    assert(fault&&frame==old&&canvas==old_canvas&&fake_captures==1);
    assert(strstr(fake_log,"error=preview_cleanup"));
    process("CAMERA_OFF","OFF00001");assert(strstr(fake_log,"error=shutdown_unverified"));
    reset_fixture();fake_streamoff_fail=true;process("CAMERA_SHOT","CAMERA01");run_job();
    assert(fault&&!frame&&!canvas&&fake_unmaps==0&&strstr(fake_log,"error=camera_cleanup"));
    assert(!strstr(fake_log,"frame_preview_shown"));
    reset_fixture();fake_canvas_fail=true;process("CAMERA_SHOT","CAMERA01");run_job();
    assert(!frame&&!canvas&&!strstr(fake_log,"frame_preview_shown"));
    reset_fixture();fake_task_fail=true;process("AUDIO_RECORD","RECORD01");assert(!busy&&!fake_reads);
    assert(strstr(fake_log,"started_local_only")&&strstr(fake_log,"error=no_task"));
    reset_fixture();process("TOUCH_TEST","TOUCH001");assert(touch_armed);
    process("CANCEL","CANCEL01");assert(!touch_armed&&strstr(fake_log,"TOUCH001|TOUCH_TEST")&&strstr(fake_log,"cancelled"));
    reset_fixture();puts("S31 actual firmware lifecycle and failure cleanup: PASS");
    return 0;
}
