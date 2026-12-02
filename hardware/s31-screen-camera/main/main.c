// SPDX-License-Identifier: MIT
// VP3 S31 bench: local opt-in camera stills + RAM-only short audio tests.
// NO wireless services, no media export, and no claimed Cloud enrollment.
#include "s31_core.h"
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <math.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>
#include <linux/videodev2.h>
#include "esp_video_init.h"
#include "esp_video_device.h"
#include "bsp/esp-bsp.h"
#include "esp_err.h"
#include "esp_log.h"
#include "esp_random.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "lvgl.h"

#define RATE 16000
#define AUDIO_SECONDS 3
#define CHUNK 640
#define AUDIO_SIZE (RATE*2*AUDIO_SECONDS)
#define VIDEO_WAIT_MS 2500
static volatile bool cancel_requested=false;
static volatile bool busy=false;
static bool display_ready=false,touch_ready=false,camera_ready=false,audio_ready=false;
static bool touch_armed=false;
static char touch_req[S31_REQUEST_MAX+1]={0};
static char op_req[S31_REQUEST_MAX+1]={0};
static uint32_t seq=0,boot_id=0;
static uint8_t *clip=NULL;
static size_t clip_len=0;
static esp_codec_dev_handle_t speaker=NULL,microphone=NULL;
static lv_obj_t *status_label=NULL,*canvas=NULL;
static uint8_t *frame=NULL;

static void event(const char *req,const char *name,const char *result) {
    char line[340];
    int n=s31_format_event(line,sizeof line,req,name,__atomic_add_fetch(&seq,1,__ATOMIC_RELAXED),result);
    if (n>0) {printf("%s\n",line);fflush(stdout);}
}
static void status_screen(const char *s) {
    if (!display_ready || !status_label) return;
    if (bsp_display_lock(200)) {lv_label_set_text(status_label,s);bsp_display_unlock();}
}
static void touch_cb(lv_event_t *ev) {
    if (lv_event_get_code(ev)!=LV_EVENT_PRESSED || !touch_armed) return;
    touch_armed=false;
    event(touch_req,"TOUCH","observed");
}
static void screen_init(void) {
    lv_display_t *disp=bsp_display_start();
    if (!disp) {event("BOOT00","DISPLAY","error");return;}
    if (bsp_display_lock(1000)) {
        lv_obj_t *root=lv_screen_active();
        lv_obj_set_style_bg_color(root,lv_color_hex(0x15263B),0);
        lv_obj_t *label=lv_label_create(root);
        lv_label_set_text(label,"VP3 SCREEN + CAMERA / S31 BENCH");
        lv_obj_set_style_text_color(label,lv_color_white(),0);
        lv_obj_align(label,LV_ALIGN_TOP_MID,0,24);
        status_label=lv_label_create(root);
        lv_label_set_text(status_label,"USB only | No media uploaded");
        lv_obj_set_style_text_color(status_label,lv_color_hex(0x89D8B0),0);
        lv_obj_align(status_label,LV_ALIGN_BOTTOM_MID,0,-20);
        lv_obj_add_event_cb(root,touch_cb,LV_EVENT_PRESSED,NULL);
        bsp_display_unlock();
        display_ready=true;
    }
    bsp_display_backlight_on();
    touch_ready=bsp_display_get_input_dev()!=NULL;
    event("BOOT00","DISPLAY",display_ready?"initialized":"error");
    event("BOOT00","TOUCH",touch_ready?"initialized":"error");
}
static void audio_init(void) {
    if (bsp_audio_init(NULL)!=ESP_OK) {event("BOOT00","AUDIO","error");return;}
    speaker=bsp_audio_codec_speaker_init();
    microphone=bsp_audio_codec_microphone_init();
    audio_ready=(speaker!=NULL&&microphone!=NULL);
    if (audio_ready) {
        esp_codec_dev_set_out_vol(speaker,35);
        esp_codec_dev_set_in_gain(microphone,35.0f);
    }
    event("BOOT00","AUDIO",audio_ready?"initialized":"error");
}
static void camera_init(void) {
    camera_ready=(bsp_camera_start(NULL)==ESP_OK);
    event("BOOT00","CAMERA",camera_ready?"initialized":"error");
}
static void release_frame(void) {
    if (display_ready) {
        if (!bsp_display_lock(1000)) return; // Keep framebuffer alive when LVGL cannot be locked.
        if (canvas) {lv_obj_delete(canvas);canvas=NULL;}
        bsp_display_unlock();
    }
    free(frame);frame=NULL;
}
static void camera_shot(const char *req) {
    if (!camera_ready||!display_ready) {event(req,"CAMERA_SHOT","error=not_ready");return;}
    int fd=open(BSP_CAMERA_DEVICE,O_RDONLY|O_NONBLOCK);
    if (fd<0){event(req,"CAMERA_SHOT","error=open_failed");return;}
    struct v4l2_format fmt={.type=V4L2_BUF_TYPE_VIDEO_CAPTURE};
    struct v4l2_requestbuffers rb={.count=2,.type=V4L2_BUF_TYPE_VIDEO_CAPTURE,.memory=V4L2_MEMORY_MMAP};
    void *buf[2]={NULL,NULL};size_t sizes[2]={0,0};
    bool streaming=false,success=false;
    if (ioctl(fd,VIDIOC_G_FMT,&fmt)!=0||ioctl(fd,VIDIOC_REQBUFS,&rb)!=0||rb.count<2)goto cleanup;
    if (fmt.fmt.pix.pixelformat!=V4L2_PIX_FMT_RGB565 && fmt.fmt.pix.pixelformat!=V4L2_PIX_FMT_RGB565X && fmt.fmt.pix.pixelformat!=V4L2_PIX_FMT_UYVY) {
        goto cleanup;
    }
    for (unsigned i=0;i<2;i++){
        struct v4l2_buffer b={.type=V4L2_BUF_TYPE_VIDEO_CAPTURE,.memory=V4L2_MEMORY_MMAP,.index=i};
        if (ioctl(fd,VIDIOC_QUERYBUF,&b)!=0)goto cleanup;
        sizes[i]=b.length;buf[i]=mmap(NULL,b.length,PROT_READ|PROT_WRITE,MAP_SHARED,fd,b.m.offset);
        if (buf[i]==MAP_FAILED){buf[i]=NULL;goto cleanup;}
        if (ioctl(fd,VIDIOC_QBUF,&b)!=0)goto cleanup;
    }
    int type=V4L2_BUF_TYPE_VIDEO_CAPTURE;
    if (ioctl(fd,VIDIOC_STREAMON,&type)!=0)goto cleanup;
    streaming=true;
    int64_t until=esp_timer_get_time()+(int64_t)VIDEO_WAIT_MS*1000;
    while (!cancel_requested && esp_timer_get_time()<until) {
        struct v4l2_buffer b={.type=V4L2_BUF_TYPE_VIDEO_CAPTURE,.memory=V4L2_MEMORY_MMAP};
        if (ioctl(fd,VIDIOC_DQBUF,&b)!=0) {vTaskDelay(pdMS_TO_TICKS(25));continue;}
        uint32_t w=fmt.fmt.pix.width,h=fmt.fmt.pix.height;
        if (b.index<2&&w>=80&&h>=80&&w<=2048&&h<=1536 && sizes[b.index]>=(size_t)w*h*2) {
            // Preview one frame at original size when small, or downsample to
            // 320x240. Local PSRAM buffer is never sent over USB or network.
            const uint32_t ow=w<320?w:320,oh=h<240?h:240;
            uint8_t *next=heap_caps_malloc((size_t)ow*oh*2,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
            if (next) {
                for (uint32_t y=0;y<oh;y++) for (uint32_t x=0;x<ow;x++) {
                    size_t si=((size_t)(y*h/oh)*w+(x*w/ow))*2,di=((size_t)y*ow+x)*2;
                    if (fmt.fmt.pix.pixelformat==V4L2_PIX_FMT_UYVY) {
                        // UYVY422 sensor variants: convert one sample to RGB565.
                        size_t pair=(si/4)*4;
                        const uint8_t *pixels=(const uint8_t*)buf[b.index];
                        int u=(int)pixels[pair]-128,v=(int)pixels[pair+2]-128;
                        int yv=pixels[pair+1+((si/2)%2)*2];
                        int r=yv+((1436*v)>>10),g=yv-((352*u+731*v)>>10),bl=yv+((1815*u)>>10);
                        if(r<0)r=0;
                        if(r>255)r=255;
                        if(g<0)g=0;
                        if(g>255)g=255;
                        if(bl<0)bl=0;
                        if(bl>255)bl=255;
                        uint16_t rgb=((uint16_t)(r>>3)<<11)|((uint16_t)(g>>2)<<5)|(uint16_t)(bl>>3);
                        next[di]=(uint8_t)(rgb&255);next[di+1]=(uint8_t)(rgb>>8);
                    } else {
                        next[di]=((uint8_t*)buf[b.index])[si];next[di+1]=((uint8_t*)buf[b.index])[si+1];
                    }
                }
                release_frame();
                frame=next;
                if (bsp_display_lock(500)) {
                    canvas=lv_canvas_create(lv_screen_active());
                    lv_canvas_set_buffer(canvas,frame,ow,oh,
                        fmt.fmt.pix.pixelformat==V4L2_PIX_FMT_RGB565X?LV_COLOR_FORMAT_RGB565_SWAPPED:LV_COLOR_FORMAT_RGB565);
                    lv_obj_center(canvas);
                    bsp_display_unlock();
                    success=true;
                }
            }
        }
        ioctl(fd,VIDIOC_QBUF,&b);
        break;
    }
cleanup:
    if (streaming){int type=V4L2_BUF_TYPE_VIDEO_CAPTURE;ioctl(fd,VIDIOC_STREAMOFF,&type);}
    for(int i=0;i<2;i++)if(buf[i])munmap(buf[i],sizes[i]);
    close(fd);
    if (cancel_requested) {release_frame();event(req,"CAMERA_SHOT","cancelled");}
    else if(success) {event(req,"CAMERA_SHOT","frame_preview_shown");}
    else {event(req,"CAMERA_SHOT","error=frame_unavailable");}
}
static void audio_task(void *context) {
    char *cmd=(char*)context;
    char request[S31_REQUEST_MAX+1];snprintf(request,sizeof request,"%s",op_req);
    const esp_codec_dev_sample_info_t format={.sample_rate=RATE,.channel=1,.bits_per_sample=16,
                                             .mclk_multiple=I2S_MCLK_MULTIPLE_384};
    esp_err_t ret=ESP_FAIL;
    if (!strcmp(cmd,"AUDIO_RECORD")) {
        clip_len=0;
        if (!clip) clip=heap_caps_malloc(AUDIO_SIZE,MALLOC_CAP_SPIRAM|MALLOC_CAP_8BIT);
        if (clip && esp_codec_dev_open(microphone,(esp_codec_dev_sample_info_t*)&format)==ESP_OK) {
            ret=ESP_OK;
            while(!cancel_requested&&clip_len+CHUNK<=AUDIO_SIZE){
                if(esp_codec_dev_read(microphone,clip+clip_len,CHUNK)!=ESP_OK){ret=ESP_FAIL;break;}
                clip_len+=CHUNK;
            }
            esp_codec_dev_close(microphone);
        }
        if(cancel_requested||ret!=ESP_OK){clip_len=0;}
    } else if (!strcmp(cmd,"AUDIO_PLAY") || !strcmp(cmd,"AUDIO_TONE")) {
        if (!strcmp(cmd,"AUDIO_TONE")||clip_len>0) {
            if(esp_codec_dev_open(speaker,(esp_codec_dev_sample_info_t*)&format)==ESP_OK){
                ret=ESP_OK;
                if(!strcmp(cmd,"AUDIO_TONE")){
                    int16_t tones[CHUNK/2];
                    for(int chunk=0;chunk<30&&!cancel_requested;chunk++){
                        for(size_t i=0;i<CHUNK/2;i++){
                            size_t t=(size_t)chunk*(CHUNK/2)+i;
                            tones[i]=(t%(RATE/440)<(RATE/880))?2600:-2600;
                        }
                        if(esp_codec_dev_write(speaker,tones,sizeof tones)!=ESP_OK){ret=ESP_FAIL;break;}
                    }
                } else {
                    for(size_t at=0;at<clip_len&&!cancel_requested;at+=CHUNK){
                        size_t n=clip_len-at<CHUNK?clip_len-at:CHUNK;
                        if(esp_codec_dev_write(speaker,clip+at,n)!=ESP_OK){ret=ESP_FAIL;break;}
                    }
                }
                esp_codec_dev_close(speaker);
            }
        }
    }
    char detail[96];
    if (cancel_requested) {clip_len=0;snprintf(detail,sizeof detail,"cancelled");}
    else if (ret==ESP_OK) {
        if (!strcmp(cmd,"AUDIO_RECORD")) snprintf(detail,sizeof detail,"recorded_bytes=%lu",(unsigned long)clip_len);
        else snprintf(detail,sizeof detail,"complete");
    } else snprintf(detail,sizeof detail,"error=codec_io");
    event(request,cmd,detail);
    busy=false;
    free(cmd);
    vTaskDelete(NULL);
}
static void process(const char *cmd,const char *req) {
    if(!strcmp(cmd,"HELLO")){
        char value[160];snprintf(value,sizeof value,"board=%s;firmware=%s;boot=%08" PRIX32,S31_BOARD,S31_VERSION,boot_id);
        // Board identity reports are untrusted data, not a credential.
        event(req,"HELLO",value);
    } else if(!strcmp(cmd,"STATUS")){
        char value[140];snprintf(value,sizeof value,"display=%d;touch=%d;audio=%d;camera=%d;busy=%d;clip=%lu",
                display_ready,touch_ready,audio_ready,camera_ready,busy,(unsigned long)clip_len);
        event(req,"STATUS",value);
    } else if(!strcmp(cmd,"CANCEL")){
        cancel_requested=true;touch_armed=false;
        if (!busy) release_frame();
        event(req,"CANCEL","requested_not_quiescent");
    } else if(!strcmp(cmd,"CAMERA_OFF")){
        cancel_requested=true;if (!busy) release_frame();event(req,"CAMERA_OFF",busy?"requested_not_quiescent":"done_no_preview");
    } else if(busy){event(req,cmd,"error=busy");}
    else if(!strcmp(cmd,"SCREEN_TEST")){
        status_screen("VP3 display test: visible text");
        event(req,cmd,display_ready?"shown_operator_must_confirm":"error=display_unavailable");
    } else if(!strcmp(cmd,"TOUCH_TEST")){
        touch_armed=touch_ready;
        snprintf(touch_req,sizeof touch_req,"%s",req);
        status_screen("Touch anywhere to confirm");
        event(req,cmd,touch_ready?"awaiting_touch":"error=touch_unavailable");
    } else if(!strcmp(cmd,"CAMERA_SHOT")){
        cancel_requested=false;busy=true;
        // A task avoids blocking serial CANCEL commands while waiting for a frame.
        snprintf(op_req,sizeof op_req,"%s",req);
        char *name=strdup(cmd);
        if(!name){busy=false;event(req,cmd,"error=no_memory");return;}
        extern void camera_task(void *);
        if(xTaskCreate(camera_task,"camera_still",8192,name,5,NULL)!=pdPASS){busy=false;free(name);event(req,cmd,"error=no_task");}
        else event(req,cmd,"started_local_only");
    } else if(!strcmp(cmd,"AUDIO_RECORD")||!strcmp(cmd,"AUDIO_PLAY")||!strcmp(cmd,"AUDIO_TONE")){
        if(!audio_ready){event(req,cmd,"error=audio_unavailable");return;}
        if(!strcmp(cmd,"AUDIO_PLAY")&&clip_len==0){event(req,cmd,"error=no_clip");return;}
        cancel_requested=false;busy=true;
        snprintf(op_req,sizeof op_req,"%s",req);
        char *name=strdup(cmd);
        if(!name){busy=false;event(req,cmd,"error=no_memory");return;}
        if(xTaskCreate(audio_task,"audio_bench",8192,name,5,NULL)!=pdPASS){busy=false;free(name);event(req,cmd,"error=no_task");}
        else event(req,cmd,"started_local_only");
    } else if(!strcmp(cmd,"AUDIO_CLEAR")){
        clip_len=0;event(req,cmd,"cleared");
    } else if(!strcmp(cmd,"HELP")){
        event(req,cmd,"HELLO,STATUS,SCREEN_TEST,TOUCH_TEST,CAMERA_SHOT,CAMERA_OFF,AUDIO_RECORD,AUDIO_PLAY,AUDIO_TONE,AUDIO_CLEAR,CANCEL");
    }
}
void camera_task(void *arg) {
    char req[S31_REQUEST_MAX+1];snprintf(req,sizeof req,"%s",op_req);
    camera_shot(req);
    busy=false;free(arg);vTaskDelete(NULL);
}
void app_main(void) {
    setvbuf(stdout,NULL,_IONBF,0);
    boot_id=esp_random();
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
            else if(len){line[len]=0;char id[S31_REQUEST_MAX+1],command[32];
                if(s31_parse_request(line,id,command))process(command,id);
                else event("BOOT00","ERROR","invalid_request");
            }
            len=0;overflow=false;
        } else if(ch>=32&&ch<=126){
            if(len<S31_LINE_MAX&&!overflow)line[len++]=(char)ch;
            else overflow=true;
        } else overflow=true;
    }
}
