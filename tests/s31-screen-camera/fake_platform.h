// Host doubles for the REAL main.c operation/cleanup code. No device I/O.
#pragma once
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <math.h>
#include <stdarg.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <linux/videodev2.h>
#include <unistd.h>
typedef int esp_err_t;
#define ESP_OK 0
#define ESP_FAIL -1
#define MALLOC_CAP_SPIRAM 1
#define MALLOC_CAP_8BIT 2
#define I2S_MCLK_MULTIPLE_384 384
#define BSP_CAMERA_DEVICE "/dev/video0"
#define BSP_POWER_AMP_IO 7
#define ESP_CODEC_DEV_TYPE_IN 1
#define ESP_CODEC_DEV_TYPE_OUT 2
#define pdTRUE 1
#define pdPASS 1
#define pdMS_TO_TICKS(ms) (ms)
#define portMAX_DELAY 0xffffffff
#define portMUX_INITIALIZER_UNLOCKED 0
#define portENTER_CRITICAL(lock) ((void)(lock))
#define portEXIT_CRITICAL(lock) ((void)(lock))
typedef int portMUX_TYPE;
typedef void *SemaphoreHandle_t;
typedef void *esp_codec_dev_handle_t;
typedef struct {int sample_rate,channel,bits_per_sample,mclk_multiple;} esp_codec_dev_sample_info_t;
typedef struct audio_codec_data_if_t audio_codec_data_if_t;
struct audio_codec_data_if_t {int (*enable)(const audio_codec_data_if_t*,int,bool);};
static bool fake_lock=true,fake_close_fail=false,fake_streamoff_fail=false,fake_task_fail=false,fake_canvas_fail=false;
static bool fake_read_fail=false,fake_cancel_on_read=false;
static int fake_label_fail_at=0,fake_label_calls=0;
static bool fake_screen_missing=false;
static unsigned fake_reads=0,fake_writes=0,fake_captures=0,fake_deletes=0,fake_unmaps=0,fake_mutes=0;
static unsigned fake_codec_opens=0;
static size_t fake_bytes_used=80*80*2;
static uint32_t fake_stride=160;
static int64_t fake_time=0;
static char fake_log[24000];static size_t fake_log_size=0;
static void (*fake_job)(void*);static void *fake_job_arg;
static void *fake_maps[2];
static int fake_printf(const char *format,...) {
    va_list ap;va_start(ap,format);
    int n=vsnprintf(fake_log+fake_log_size,sizeof fake_log-fake_log_size,format,ap);
    va_end(ap);if(n>0)fake_log_size+=(size_t)n;assert(fake_log_size<sizeof fake_log);return n;
}
#define printf fake_printf
static SemaphoreHandle_t xSemaphoreCreateMutex(void){return (void*)1;}
static int xSemaphoreTake(SemaphoreHandle_t s,uint32_t timeout){(void)s;(void)timeout;return 1;}
static void xSemaphoreGive(SemaphoreHandle_t s){(void)s;}
static void vTaskDelay(unsigned ms){fake_time+=(int64_t)ms*1000;}
static void vTaskDelete(void *p){(void)p;}
static int xTaskCreate(void (*job)(void*),const char *name,unsigned stack,void *arg,int priority,void *handle) {
    (void)name;(void)stack;(void)priority;(void)handle;
    if(fake_task_fail)return 0;
    fake_job=job;fake_job_arg=arg;return 1;
}
static int64_t esp_timer_get_time(void){return fake_time;}
static void esp_fill_random(void *p,size_t n){memset(p,0x33,n);}
static void *heap_caps_malloc(size_t n,int caps){(void)caps;return malloc(n);}
static int gpio_set_level(int pin,int level){(void)pin;(void)level;fake_mutes++;return ESP_OK;}
static int fake_enable(const audio_codec_data_if_t *d,int type,bool enable){(void)d;(void)type;(void)enable;return ESP_OK;}
static const audio_codec_data_if_t *bsp_audio_get_codec_itf(void){static const audio_codec_data_if_t data={.enable=fake_enable};return &data;}
static int bsp_audio_init(void *p){(void)p;return ESP_OK;}
static void *bsp_audio_codec_speaker_init(void){return (void*)1;}
static void *bsp_audio_codec_microphone_init(void){return (void*)2;}
static int esp_codec_dev_set_out_vol(void *p,int vol){(void)p;(void)vol;return ESP_OK;}
static int esp_codec_dev_set_in_gain(void *p,float gain){(void)p;(void)gain;return ESP_OK;}
static int esp_codec_dev_open(void *p,esp_codec_dev_sample_info_t *f){(void)p;(void)f;fake_codec_opens++;return ESP_OK;}
static void fake_read_hook(void);
static int esp_codec_dev_read(void *p,void *data,size_t n){
    (void)p;fake_reads++;memset(data,0x77,n);fake_time+=20000;
    if(fake_cancel_on_read){fake_cancel_on_read=false;fake_read_hook();}
    return fake_read_fail?ESP_FAIL:ESP_OK;
}
static int esp_codec_dev_write(void *p,const void *data,size_t n){(void)p;(void)data;(void)n;fake_writes++;fake_time+=20000;return ESP_OK;}
static int esp_codec_dev_close(void *p){(void)p;return fake_close_fail?ESP_FAIL:ESP_OK;}
typedef struct {int dummy;} lv_obj_t;
typedef lv_obj_t lv_display_t;
typedef int lv_event_t;
#define LV_EVENT_PRESSED 1
#define LV_ALIGN_TOP_MID 1
#define LV_ALIGN_BOTTOM_MID 2
#define LV_COLOR_FORMAT_RGB565 1
static lv_obj_t fake_label;
static int lv_event_get_code(lv_event_t *event){return *event;}
static lv_display_t *bsp_display_start(void){return &fake_label;}
static bool bsp_display_lock(unsigned timeout){(void)timeout;return fake_lock;}
static void bsp_display_unlock(void){}
static lv_obj_t *lv_screen_active(void){return fake_screen_missing?NULL:&fake_label;}
static int lv_color_hex(int n){return n;}
static int lv_color_white(void){return 0;}
static void lv_obj_set_style_bg_color(lv_obj_t *p,int c,int state){(void)p;(void)c;(void)state;}
static void lv_obj_set_style_text_color(lv_obj_t *p,int c,int state){(void)p;(void)c;(void)state;}
static lv_obj_t *lv_label_create(lv_obj_t *p){assert(p);fake_label_calls++;return fake_label_calls==fake_label_fail_at?NULL:&fake_label;}
static void lv_label_set_text(lv_obj_t *p,const char *text){assert(p);(void)text;}
static void lv_obj_align(lv_obj_t *p,int align,int x,int y){(void)p;(void)align;(void)x;(void)y;}
static void lv_obj_add_event_cb(lv_obj_t *p,void(*f)(lv_event_t*),int type,void *arg){(void)p;(void)f;(void)type;(void)arg;}
static void bsp_display_backlight_on(void){}
static void *bsp_display_get_input_dev(void){return &fake_label;}
static lv_obj_t *lv_canvas_create(lv_obj_t *p){(void)p;return fake_canvas_fail?NULL:calloc(1,sizeof(lv_obj_t));}
static void lv_canvas_set_buffer(lv_obj_t *p,void *b,unsigned w,unsigned h,int format){(void)p;(void)b;(void)w;(void)h;(void)format;}
static void lv_obj_center(lv_obj_t *p){(void)p;}
static void lv_obj_delete(lv_obj_t *p){fake_deletes++;if(p!=&fake_label)free(p);}
static int bsp_camera_start(void *p){(void)p;return ESP_OK;}
static int bsp_i2c_init(void){return ESP_OK;}
static int fake_open(const char *p,int flags){(void)p;(void)flags;return 42;}
static int fake_close(int fd){(void)fd;for(int i=0;i<2;i++){free(fake_maps[i]);fake_maps[i]=NULL;}return 0;}
static int fake_ioctl(int fd,unsigned long request,void *arg){
    (void)fd;
    if(request==VIDIOC_G_FMT){struct v4l2_format *f=arg;f->fmt.pix.width=80;f->fmt.pix.height=80;f->fmt.pix.pixelformat=V4L2_PIX_FMT_RGB565;f->fmt.pix.bytesperline=fake_stride;}
    else if(request==VIDIOC_REQBUFS){((struct v4l2_requestbuffers*)arg)->count=2;}
    else if(request==VIDIOC_QUERYBUF){struct v4l2_buffer *b=arg;b->length=80*168;b->m.offset=b->index;}
    else if(request==VIDIOC_STREAMON){fake_captures++;}
    else if(request==VIDIOC_STREAMOFF && fake_streamoff_fail)return -1;
    else if(request==VIDIOC_DQBUF){struct v4l2_buffer *b=arg;b->index=0;b->bytesused=fake_bytes_used;}
    return 0;
}
static void *fake_mmap(void *at,size_t n,int prot,int flags,int fd,off_t offset){
    (void)at;(void)prot;(void)flags;(void)fd;assert(offset<2);
    fake_maps[offset]=malloc(n);memset(fake_maps[offset],0x44,n);return fake_maps[offset];
}
static int fake_munmap(void *at,size_t n){(void)n;for(int i=0;i<2;i++)if(fake_maps[i]==at){free(at);fake_maps[i]=NULL;fake_unmaps++;return 0;}assert(false);return -1;}
#define open fake_open
#define close fake_close
#define ioctl fake_ioctl
#define mmap fake_mmap
#define munmap fake_munmap
