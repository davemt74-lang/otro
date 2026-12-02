// SPDX-License-Identifier: MIT
// VP3 S31 bench: local opt-in camera stills + RAM-only short audio tests.
// NO wireless services, no media export, and no claimed Cloud enrollment.
#include "s31_core.h"
#ifdef VP3_S31_HOST_TEST
#include "fake_platform.h"
#else
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <math.h>
#include <stdbool.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>
#include <linux/videodev2.h>
#include "esp_video_init.h"
#include "esp_video_device.h"
#include "audio_codec_data_if.h"
#include "driver/gpio.h"
#include "bsp/esp-bsp.h"
#include "esp_err.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/semphr.h"
#include "lvgl.h"

#endif

#define RATE 16000
#define AUDIO_SECONDS 3
#define CHUNK 640
#define AUDIO_SIZE (RATE*2*AUDIO_SECONDS)
#define VIDEO_WAIT_MS 2500
static atomic_bool cancel_requested=false;
static atomic_bool busy=false;
static atomic_bool fault=false;
static SemaphoreHandle_t event_lock,state_lock;
static portMUX_TYPE touch_lock=portMUX_INITIALIZER_UNLOCKED;
static bool display_ready=false,touch_ready=false,camera_ready=false,audio_ready=false;
static bool touch_armed=false;
static char touch_req[S31_REQUEST_MAX+1]={0};
static char op_req[S31_REQUEST_MAX+1]={0};
static uint32_t seq=0,last_command=0;
static char boot_id[S31_BOOT_LEN+1];
static char cancel_req[S31_REQUEST_MAX+1]={0};
static char cancel_cmd[32]={0};
static uint8_t *clip=NULL;
static atomic_size_t clip_len=0;
static esp_codec_dev_handle_t speaker=NULL,microphone=NULL;
static lv_obj_t *status_label=NULL,*canvas=NULL;
static uint8_t *frame=NULL;
static size_t frame_size=0;

static void event(const char *req,const char *name,const char *result) {
    char line[380];
    if (!event_lock || xSemaphoreTake(event_lock,pdMS_TO_TICKS(1000))!=pdTRUE) {fault=true;return;}
    int n=s31_format_event(line,sizeof line,boot_id,req,name,++seq,result);
    if (n>0) {printf("%s\n",line);fflush(stdout);} else fault=true;
    xSemaphoreGive(event_lock);
}
static void clear_clip(void) {
    if (clip) memset(clip,0,AUDIO_SIZE);
    clip_len=0;
}
static void cancel_touch(void) {
    char request[S31_REQUEST_MAX+1]={0};
    portENTER_CRITICAL(&touch_lock);
    if (touch_armed) {touch_armed=false;strcpy(request,touch_req);}
    portEXIT_CRITICAL(&touch_lock);
    if (request[0]) event(request,"TOUCH_TEST","cancelled");
}
static bool status_screen(const char *s) {
    if (!display_ready || !status_label || !bsp_display_lock(200)) return false;
    lv_label_set_text(status_label,s);bsp_display_unlock();return true;
}
static void touch_cb(lv_event_t *ev) {
    if (lv_event_get_code(ev)!=LV_EVENT_PRESSED) return;
    char request[S31_REQUEST_MAX+1]={0};
    portENTER_CRITICAL(&touch_lock);
    if (touch_armed) {touch_armed=false;strcpy(request,touch_req);}
    portEXIT_CRITICAL(&touch_lock);
    if (request[0]) event(request,"TOUCH","observed");
}
static void screen_init(void) {
    lv_display_t *disp=bsp_display_start();
    if (!disp) {event("BOOT00","DISPLAY","error");return;}
    if (bsp_display_lock(1000)) {
        lv_obj_t *root=lv_screen_active();
        lv_obj_t *label=root?lv_label_create(root):NULL;
        if (label) {
            status_label=lv_label_create(root);
            if (status_label) {
                lv_obj_set_style_bg_color(root,lv_color_hex(0x15263B),0);
                lv_label_set_text(label,"VP3 SCREEN + CAMERA / S31 BENCH");
                lv_obj_set_style_text_color(label,lv_color_white(),0);
                lv_obj_align(label,LV_ALIGN_TOP_MID,0,24);
                lv_label_set_text(status_label,"USB only | No media uploaded");
                lv_obj_set_style_text_color(status_label,lv_color_hex(0x89D8B0),0);
                lv_obj_align(status_label,LV_ALIGN_BOTTOM_MID,0,-20);
                lv_obj_add_event_cb(root,touch_cb,LV_EVENT_PRESSED,NULL);
                display_ready=true;
            } else lv_obj_delete(label);
        }
        bsp_display_unlock();
    }
    if (display_ready) bsp_display_backlight_on();
    touch_ready=display_ready&&bsp_display_get_input_dev()!=NULL;
    event("BOOT00","DISPLAY",display_ready?"initialized":"error");
    event("BOOT00","TOUCH",touch_ready?"initialized":"error");
}
static bool audio_quiesce(void) {
    const audio_codec_data_if_t *data=bsp_audio_get_codec_itf();
    int amp=gpio_set_level(BSP_POWER_AMP_IO,0);
    if(!data||!data->enable)return false;
    int input=data->enable(data,ESP_CODEC_DEV_TYPE_IN,false);
    int output=data->enable(data,ESP_CODEC_DEV_TYPE_OUT,false);
    return amp==ESP_OK&&input==ESP_OK&&output==ESP_OK;
}
static void audio_init(void) {
    if (bsp_audio_init(NULL)!=ESP_OK) {event("BOOT00","AUDIO","error");return;}
    speaker=bsp_audio_codec_speaker_init();
    microphone=bsp_audio_codec_microphone_init();
    audio_ready=(speaker!=NULL&&microphone!=NULL);
    if (audio_ready) {
        audio_ready=esp_codec_dev_set_out_vol(speaker,35)==ESP_OK &&
                    esp_codec_dev_set_in_gain(microphone,35.0f)==ESP_OK;
    }
    if(!audio_quiesce()){audio_ready=false;fault=true;}
    event("BOOT00","AUDIO",audio_ready?"initialized":"error");
}
static void camera_init(void) {
    camera_ready=(bsp_camera_start(NULL)==ESP_OK);
    event("BOOT00","CAMERA",camera_ready?"initialized":"error");
}
static bool release_frame(void) {
    if (display_ready && !bsp_display_lock(500)) return false;
    if (canvas) {lv_obj_delete(canvas);canvas=NULL;}
    if (frame) {memset(frame,0,frame_size);free(frame);frame=NULL;frame_size=0;}
    if (display_ready) bsp_display_unlock();
    return true;
}
static bool show_frame(uint8_t *next,size_t size,uint32_t w,uint32_t h) {
    if (!bsp_display_lock(500)) return false;
    // Replace under ONE LVGL lock. Never abandon an old live canvas/buffer
    // when an earlier cleanup attempt failed to acquire this lock.
    if (canvas) {lv_obj_delete(canvas);canvas=NULL;}
    if (frame) {memset(frame,0,frame_size);free(frame);}
    frame=next;frame_size=size;
    canvas=lv_canvas_create(lv_screen_active());
    if (canvas) {lv_canvas_set_buffer(canvas,frame,w,h,LV_COLOR_FORMAT_RGB565);lv_obj_center(canvas);}
    bsp_display_unlock();
    return canvas!=NULL;
}
static void camera_shot(const char *req) {
    if (cancel_requested) {event(req,"CAMERA_SHOT","cancelled");return;}
    if (!camera_ready||!display_ready) {event(req,"CAMERA_SHOT","error=not_ready");return;}
    if (!release_frame()) {fault=true;event(req,"CAMERA_SHOT","error=preview_cleanup");return;}
    int fd=open(BSP_CAMERA_DEVICE,O_RDONLY|O_NONBLOCK);
    if (fd<0){event(req,"CAMERA_SHOT","error=open_failed");return;}
    struct v4l2_format fmt={.type=V4L2_BUF_TYPE_VIDEO_CAPTURE};
    struct v4l2_requestbuffers rb={.count=2,.type=V4L2_BUF_TYPE_VIDEO_CAPTURE,.memory=V4L2_MEMORY_MMAP};
    void *buf[2]={NULL,NULL};size_t sizes[2]={0,0};
    bool streaming=false,success=false,cleanup_ok=true;
    if (ioctl(fd,VIDIOC_G_FMT,&fmt)!=0||ioctl(fd,VIDIOC_REQBUFS,&rb)!=0||rb.count<2)goto cleanup;
    s31_pixel_format_t format;
    switch(fmt.fmt.pix.pixelformat) {
        case V4L2_PIX_FMT_RGB565:format=S31_RGB565;break;
        case V4L2_PIX_FMT_RGB565X:format=S31_RGB565_SWAPPED;break;
        case V4L2_PIX_FMT_UYVY:format=S31_UYVY;break;
        default:goto cleanup;
    }
    for (unsigned i=0;i<2;i++){
        struct v4l2_buffer b={.type=V4L2_BUF_TYPE_VIDEO_CAPTURE,.memory=V4L2_MEMORY_MMAP,.index=i};
        if (ioctl(fd,VIDIOC_QUERYBUF,&b)!=0||!b.length||b.length>16*1024*1024)goto cleanup;
        sizes[i]=b.length;buf[i]=mmap(NULL,b.length,PROT_READ|PROT_WRITE,MAP_SHARED,fd,b.m.offset);
        if (buf[i]==MAP_FAILED){buf[i]=NULL;goto cleanup;}
        if (ioctl(fd,VIDIOC_QBUF,&b)!=0)goto cleanup;
    }
    int type=V4L2_BUF_TYPE_VIDEO_CAPTURE;
    if (cancel_requested) goto cleanup;
    if (ioctl(fd,VIDIOC_STREAMON,&type)!=0)goto cleanup;
    streaming=true;
    int64_t until=esp_timer_get_time()+(int64_t)VIDEO_WAIT_MS*1000;
    while (!cancel_requested && esp_timer_get_time()<until) {
        struct v4l2_buffer b={.type=V4L2_BUF_TYPE_VIDEO_CAPTURE,.memory=V4L2_MEMORY_MMAP};
        if (ioctl(fd,VIDIOC_DQBUF,&b)!=0) {
            if(errno!=EAGAIN&&errno!=EINTR)break;
            vTaskDelay(pdMS_TO_TICKS(25));continue;
        }
        uint32_t w=fmt.fmt.pix.width,h=fmt.fmt.pix.height;
        const uint32_t ow=w<320?w:320,oh=h<240?h:240;
        size_t size=(size_t)ow*oh*2;
        uint8_t *next=(w>=80&&h>=80&&w<=2048&&h<=1536)?heap_caps_malloc(size,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT):NULL;
        if (next) {
            bool valid=b.index<2 && s31_preview_rgb565(buf[b.index],sizes[b.index],b.bytesused,w,h,
                         fmt.fmt.pix.bytesperline,format,next,size,ow,oh);
            if(valid&&!cancel_requested) {
                if(show_frame(next,size,ow,oh)) {success=true;next=NULL;}
                else if (frame==next) next=NULL; // LVGL now owns it even if object creation failed.
            }
            if(next){memset(next,0,size);free(next);}
        }
        if(ioctl(fd,VIDIOC_QBUF,&b)!=0)cleanup_ok=false;
        break;
    }
cleanup:
    if (streaming){int type=V4L2_BUF_TYPE_VIDEO_CAPTURE;if(ioctl(fd,VIDIOC_STREAMOFF,&type)!=0)cleanup_ok=false;}
    // Unmap only after the driver confirms STREAMOFF. Failed shutdown is
    // quarantined until reset; never free a mapping still owned by DMA.
    if(cleanup_ok)for(int i=0;i<2;i++)if(buf[i]&&munmap(buf[i],sizes[i])!=0)cleanup_ok=false;
    if(close(fd)!=0)cleanup_ok=false;
    if(cancel_requested||!success||!cleanup_ok)if(!release_frame())cleanup_ok=false;
    if(!cleanup_ok){fault=true;event(req,"CAMERA_SHOT","error=camera_cleanup");}
    else if(cancel_requested)event(req,"CAMERA_SHOT","cancelled");
    else if(success)event(req,"CAMERA_SHOT","frame_preview_shown");
    else event(req,"CAMERA_SHOT","error=frame_unavailable");
}
static void finish_task(void) {
    xSemaphoreTake(state_lock,portMAX_DELAY);
    if(cancel_req[0]) {
        bool clean=release_frame();
        if(!clean)fault=true;
        event(cancel_req,cancel_cmd,fault?"error=shutdown_unverified":!strcmp(cancel_cmd,"CAMERA_OFF")?"done_no_preview":"quiescent");
        cancel_req[0]=0;cancel_cmd[0]=0;
    }
    busy=false;
    xSemaphoreGive(state_lock);
}
static void audio_task(void *context) {
    char *cmd=(char*)context;
    char request[S31_REQUEST_MAX+1];snprintf(request,sizeof request,"%s",op_req);
    const esp_codec_dev_sample_info_t format={.sample_rate=RATE,.channel=1,.bits_per_sample=16,
                                             .mclk_multiple=I2S_MCLK_MULTIPLE_384};
    esp_err_t ret=ESP_FAIL;
    int64_t deadline=esp_timer_get_time()+4000000;
    if (!strcmp(cmd,"AUDIO_RECORD")) {
        clear_clip();
        if (!clip&&!cancel_requested) clip=heap_caps_malloc(AUDIO_SIZE,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
        if (!cancel_requested && clip && esp_codec_dev_open(microphone,(esp_codec_dev_sample_info_t*)&format)==ESP_OK) {
            ret=ESP_OK;
            while(!cancel_requested&&clip_len+CHUNK<=AUDIO_SIZE&&esp_timer_get_time()<deadline){
                if(esp_codec_dev_read(microphone,clip+clip_len,CHUNK)!=ESP_OK){ret=ESP_FAIL;break;}
                clip_len+=CHUNK;
            }
            if(esp_codec_dev_close(microphone)!=ESP_OK){ret=ESP_FAIL;fault=true;}
            if(!cancel_requested&&clip_len!=AUDIO_SIZE)ret=ESP_FAIL;
        }
        if(cancel_requested||ret!=ESP_OK)clear_clip();
    } else if (!strcmp(cmd,"AUDIO_PLAY") || !strcmp(cmd,"AUDIO_TONE")) {
        if (!cancel_requested && (!strcmp(cmd,"AUDIO_TONE")||clip_len>0)) {
            if(esp_codec_dev_open(speaker,(esp_codec_dev_sample_info_t*)&format)==ESP_OK){
                ret=ESP_OK;
                if(!strcmp(cmd,"AUDIO_TONE")){
                    int16_t tones[CHUNK/2];
                    for(int chunk=0;chunk<30&&!cancel_requested&&esp_timer_get_time()<deadline;chunk++){
                        for(size_t i=0;i<CHUNK/2;i++){
                            size_t t=(size_t)chunk*(CHUNK/2)+i;
                            tones[i]=(t%(RATE/440)<(RATE/880))?2600:-2600;
                        }
                        if(esp_codec_dev_write(speaker,tones,sizeof tones)!=ESP_OK){ret=ESP_FAIL;break;}
                    }
                } else {
                    for(size_t at=0;at<clip_len&&!cancel_requested&&esp_timer_get_time()<deadline;at+=CHUNK){
                        size_t n=clip_len-at<CHUNK?clip_len-at:CHUNK;
                        if(esp_codec_dev_write(speaker,clip+at,n)!=ESP_OK){ret=ESP_FAIL;break;}
                    }
                }
                if(esp_timer_get_time()>=deadline)ret=ESP_FAIL;
                if(esp_codec_dev_close(speaker)!=ESP_OK){ret=ESP_FAIL;fault=true;}
            }
        }
    }
    if(!audio_quiesce()){ret=ESP_FAIL;fault=true;}
    char detail[96];
    if (ret!=ESP_OK && !cancel_requested)clear_clip();
    if (fault) {clear_clip();snprintf(detail,sizeof detail,"error=shutdown_unverified");}
    else if (cancel_requested) {clear_clip();snprintf(detail,sizeof detail,"cancelled");}
    else if (ret==ESP_OK) {
        if (!strcmp(cmd,"AUDIO_RECORD")) snprintf(detail,sizeof detail,"recorded_bytes=%lu",(unsigned long)clip_len);
        else snprintf(detail,sizeof detail,"complete");
    } else snprintf(detail,sizeof detail,"error=codec_io");
    event(request,cmd,detail);
    finish_task();
    free(cmd);
    vTaskDelete(NULL);
}
static void process(const char *cmd,const char *req) {
    if(!strcmp(cmd,"HELLO")){
        char value[160];snprintf(value,sizeof value,"board=%s;firmware=%s;last=%" PRIu32,S31_BOARD,S31_VERSION,last_command);
        // Board identity reports are untrusted data, not a credential.
        event(req,"HELLO",value);
    } else if(!strcmp(cmd,"STATUS")){
        char value[140];snprintf(value,sizeof value,"display=%d;touch=%d;audio=%d;camera=%d;busy=%d;clip=%lu;last=%" PRIu32 ";fault=%d",
                display_ready,touch_ready,audio_ready,camera_ready,(int)busy,(unsigned long)clip_len,last_command,(int)fault);
        event(req,"STATUS",value);
    } else if(!strcmp(cmd,"CANCEL")||!strcmp(cmd,"CAMERA_OFF")){
        cancel_touch();
        if(busy){
            if(cancel_req[0]){event(req,cmd,"error=cancel_pending");return;}
            strcpy(cancel_req,req);strcpy(cancel_cmd,cmd);cancel_requested=true;
            event(req,cmd,"requested_not_quiescent");
        } else {
            bool clean=release_frame();
            if(!strcmp(cmd,"CANCEL"))clear_clip();
            if(!clean)fault=true;
            event(req,cmd,fault?"error=shutdown_unverified":!strcmp(cmd,"CANCEL")?"quiescent":"done_no_preview");
        }
    } else if(busy){event(req,cmd,"error=busy");}
    else if(fault && strcmp(cmd,"HELP")){event(req,cmd,"error=reset_required");}
    else if(!strcmp(cmd,"SCREEN_TEST")){
        bool shown=status_screen("VP3 display test: visible text");
        event(req,cmd,shown?"shown_operator_must_confirm":"error=display_unavailable");
    } else if(!strcmp(cmd,"TOUCH_TEST")){
        cancel_touch();
        portENTER_CRITICAL(&touch_lock);
        snprintf(touch_req,sizeof touch_req,"%s",req);touch_armed=touch_ready;
        portEXIT_CRITICAL(&touch_lock);
        status_screen("Touch anywhere to confirm");
        event(req,cmd,touch_ready?"awaiting_touch":"error=touch_unavailable");
    } else if(!strcmp(cmd,"CAMERA_SHOT")){
        cancel_requested=false;busy=true;
        // A task avoids blocking serial CANCEL commands while waiting for a frame.
        snprintf(op_req,sizeof op_req,"%s",req);
        char *name=strdup(cmd);
        if(!name){busy=false;event(req,cmd,"error=no_memory");return;}
        extern void camera_task(void *);
        event(req,cmd,"started_local_only");
        if(xTaskCreate(camera_task,"camera_still",8192,name,5,NULL)!=pdPASS){busy=false;free(name);event(req,cmd,"error=no_task");}

    } else if(!strcmp(cmd,"AUDIO_RECORD")||!strcmp(cmd,"AUDIO_PLAY")||!strcmp(cmd,"AUDIO_TONE")){
        if(!audio_ready){event(req,cmd,"error=audio_unavailable");return;}
        if(!strcmp(cmd,"AUDIO_PLAY")&&clip_len==0){event(req,cmd,"error=no_clip");return;}
        cancel_requested=false;busy=true;
        snprintf(op_req,sizeof op_req,"%s",req);
        char *name=strdup(cmd);
        if(!name){busy=false;event(req,cmd,"error=no_memory");return;}
        event(req,cmd,"started_local_only");
        if(xTaskCreate(audio_task,"audio_bench",8192,name,5,NULL)!=pdPASS){busy=false;free(name);event(req,cmd,"error=no_task");}

    } else if(!strcmp(cmd,"AUDIO_CLEAR")){
        clear_clip();event(req,cmd,"cleared");
    } else if(!strcmp(cmd,"HELP")){
        event(req,cmd,"HELLO,STATUS,SCREEN_TEST,TOUCH_TEST,CAMERA_SHOT,CAMERA_OFF,AUDIO_RECORD,AUDIO_PLAY,AUDIO_TONE,AUDIO_CLEAR,CANCEL,HELP");
    }
}
void camera_task(void *arg) {
    char req[S31_REQUEST_MAX+1];snprintf(req,sizeof req,"%s",op_req);
    camera_shot(req);
    finish_task();free(arg);vTaskDelete(NULL);
}
void app_main(void) {
    setvbuf(stdout,NULL,_IONBF,0);
    uint8_t random[16];esp_fill_random(random,sizeof random);
    for(size_t i=0;i<sizeof random;i++)snprintf(boot_id+i*2,3,"%02X",random[i]);
    event_lock=xSemaphoreCreateMutex();state_lock=xSemaphoreCreateMutex();
    if(!event_lock||!state_lock)return;
    event("BOOT00","BOOT","starting");
    if(bsp_i2c_init()!=ESP_OK)event("BOOT00","I2C","error");
    screen_init();audio_init();camera_init();
    event("BOOT00","BOOT","ready_local_only");
    char line[S31_LINE_MAX+1];size_t len=0;bool overflow=false;
    while(true){
        int ch=getchar();
        if(ch<0){vTaskDelay(pdMS_TO_TICKS(10));continue;}
        if(ch=='\r'||ch=='\n'){
            if(overflow)event("BOOT00","ERROR","line_too_long");
            else if(len){line[len]=0;s31_request_t request;
                if(!s31_parse_request(line,&request))event("BOOT00","ERROR","invalid_request");
                else if(!s31_fence_request(&request,boot_id,&last_command))event(request.id,request.command,"error=stale_boot_or_sequence");
                else {
                    xSemaphoreTake(state_lock,portMAX_DELAY);
                    process(request.command,request.id);
                    xSemaphoreGive(state_lock);
                }
            }
            len=0;overflow=false;
        } else if(ch>=32&&ch<=126){
            if(len<S31_LINE_MAX&&!overflow)line[len++]=(char)ch;
            else overflow=true;
        } else overflow=true;
    }
}
