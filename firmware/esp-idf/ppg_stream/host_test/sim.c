// Host simulation: runs the real firmware sources against a simulated MAX30102 and
// a fake clock, printing exactly what the ESP32 would send over USB.
//   ./sim <seconds> > out.txt
#include <setjmp.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "../main/app_main.c"
#include "driver/uart.h"
#include "driver/usb_serial_jtag.h"

int g_ir_gpio = -1, g_ir_duty;      // IR LED PWM as set by camera.c (stubs_cam/driver/ledc.h)
static int64_t g_now_us = 1000000;  // "boot" at 1 s
static int64_t g_end_us;
static bool g_usb_host = true;  // a USB host (PC) on the cable
static jmp_buf g_jmp;

int64_t esp_timer_get_time(void) { return g_now_us; }
uint32_t esp_get_free_heap_size(void) { return 300000; }
esp_reset_reason_t esp_reset_reason(void) { return ESP_RST_POWERON; }

#if defined(TEST_USB_BIN) || defined(TEST_HYBRID)
#include "esp_camera.h"
// fake OV2640: 30 frames/s, pixel (x, y) of native frame k = (k + x + 3y) & 0xFF; the firmware's
// 15 fps cap sends every other one. The host "stops reading" for a few USB writes mid-frame
// (writes 100-103: the frame envelope is cut short, the next envelopes must still decode).
#define CAM_W 240
#define CAM_H 240
static uint8_t g_px[CAM_W * CAM_H];
static camera_fb_t g_fb;
static uint32_t g_native;
static int64_t g_next_frame_us = 1050000;
static int g_in_cam;
static int s_dummy_ret(sensor_t *s, int v) { (void)s; (void)v; return 0; }
#ifdef TEST_CAM_MISS
// window calls of "CAM MODE=CIF WIN=.. CLK=.." (check_cam.py reads these lines)
static int s_framesize(sensor_t *s, framesize_t f) { (void)s; fprintf(stderr, "cam: set_framesize %d\n", (int)f); return 0; }
static int s_set_reg(sensor_t *s, int reg, int mask, int v)
{ (void)s; fprintf(stderr, "cam: set_reg 0x%x 0x%x 0x%x\n", reg, mask, v); return 0; }
static int s_res_raw(sensor_t *s, int sx, int sy, int ex, int ey, int ox, int oy, int tx, int ty, int outx, int outy,
                     _Bool scale, _Bool binning)
{
    (void)s; (void)sy; (void)ex; (void)ey; (void)scale; (void)binning;
    fprintf(stderr, "cam: set_res_raw mode=%d off=%d,%d win=%dx%d out=%dx%d\n", sx, ox, oy, tx, ty, outx, outy);
    return 0;
}
static sensor_t g_sensor = {s_dummy_ret, s_dummy_ret, s_dummy_ret, s_dummy_ret, s_dummy_ret, s_dummy_ret, s_dummy_ret,
                             s_framesize, s_set_reg, s_res_raw};
static int g_cam_skipped;  // sensor frames the fake driver "replaced" (never handed out)
#else
static sensor_t g_sensor = {s_dummy_ret, s_dummy_ret, s_dummy_ret, s_dummy_ret, s_dummy_ret, s_dummy_ret, s_dummy_ret,
                             NULL, NULL, NULL};  // window calls: not used with PPG_CAM_WINDOW 0
#endif
esp_err_t esp_camera_init(const camera_config_t *c) { (void)c; return ESP_OK; }
sensor_t *esp_camera_sensor_get(void) { return &g_sensor; }
camera_fb_t *esp_camera_fb_get(void)
{
    for (int y = 0; y < CAM_H; y++)
        for (int x = 0; x < CAM_W; x++) g_px[y * CAM_W + x] = (uint8_t)(g_native + x + 3 * y);
    g_native++;
    g_fb = (camera_fb_t){.buf = g_px, .len = sizeof g_px, .width = CAM_W, .height = CAM_H,
                         .timestamp = {.tv_sec = g_now_us / 1000000, .tv_usec = g_now_us % 1000000}};
    return &g_fb;
}
void esp_camera_fb_return(camera_fb_t *fb) { (void)fb; }
#endif
#ifdef TEST_USB_BIN
static int g_writes;
static int host_reading(void) { g_writes++; return g_writes < 100 || g_writes > 103; }
#endif

static void advance(TickType_t ms)
{
    g_now_us += (int64_t)ms * 1000;
#ifdef TEST_USB_BIN
    extern void link_usb_bin_test_tick(void);
    extern void camera_test_tick(void);
    static int64_t last_tx;
    if (g_now_us - last_tx >= 10000) {
        last_tx = g_now_us;
        link_usb_bin_test_tick();
    }
    if (!g_in_cam && g_now_us >= g_next_frame_us) {  // camera_step may vTaskDelay -> back in here
        g_in_cam = 1;
        g_next_frame_us += 33333;
        camera_test_tick();
        g_in_cam = 0;
    }
#endif
#ifdef TEST_HYBRID
    // Hybrid link: Wi-Fi from boot; a PC is plugged in at 2.5 s and its gateway speaks (PING every
    // second) from 3.0 s: the board hands over to USB. Unplugged at 6.0 s: back to Wi-Fi.
    extern void link_hybrid_test_tick(void);
    extern void camera_test_tick(void);
    extern void usbgw_test_feed(const uint8_t *buf, int n);
    extern void fake_mqtt_pump(void);
    static int64_t last_tick, last_ping;
#ifdef TEST_NODECFG
    // node-builder config: a USB-only node (link.wifi=0) whose gateway is there from 1.2 s to the end
    g_usb_host = g_now_us >= 1200000;
    if (g_usb_host && g_now_us - last_ping >= 1000000) {
#else
    g_usb_host = g_now_us >= 2500000 && g_now_us < 6000000;
    if (g_usb_host && g_now_us >= 3000000 && g_now_us - last_ping >= 1000000) {
#endif
        last_ping = g_now_us;
        usbgw_test_feed((const uint8_t *)"PING\n", 5);
    }
#ifdef TEST_OUTAGE
    // broker unreachable 6.5-8.5 s (back on Wi-Fi): a small ring fills, camera frames must give way
    extern void fake_mqtt_connected(bool up);
    if (g_now_us >= 6500000) fake_mqtt_connected(g_now_us >= 8500000);
#endif
    fake_mqtt_pump();
    if (g_now_us - last_tick >= 10000) {
        last_tick = g_now_us;
        link_hybrid_test_tick();
    }
#ifdef TEST_CAM_MISS
    // 4.0 s: the server switches the camera to a CIF window (over the USB gateway)
    static int cam_cmd_sent;
    if (!cam_cmd_sent && g_now_us >= 4000000) {
        cam_cmd_sent = 1;
        handle_command("CAM WIN=280 MODE=CIF CLK=1 EXP=200");
    }
#endif
    if (!g_in_cam && g_now_us >= g_next_frame_us) {
        g_in_cam = 1;
        g_next_frame_us += 33333;
#ifdef TEST_CAM_MISS
        // every 23rd sensor frame never reaches the camera task (the driver replaced it): its
        // capture time is skipped. Not near the 4.0 s command (the period is re-learnt there).
        static int k;
        if (++k % 23 == 0 && (g_now_us < 3800000 || g_now_us > 4600000)) {
            g_next_frame_us += 33333;
            g_cam_skipped++;
            fprintf(stderr, "cam: skipped frame at %lld us\n", (long long)g_now_us);
        }
#endif
        camera_test_tick();
        g_in_cam = 0;
    }
#endif
#ifdef TEST_MQTT
    // stands in for the sender task; the broker is unreachable from 1.3 s to 2.9 s
    extern void link_mqtt_test_tick(void);
    extern void fake_mqtt_connected(bool up);
    extern void fake_mqtt_pump(void);
    static int64_t last_tick;
    fake_mqtt_connected(g_now_us < 2300000 || g_now_us >= 3900000);
    fake_mqtt_pump();
    if (g_now_us - last_tick >= CONFIG_PPG_MQTT_BATCH_MS * 1000) {
        last_tick = g_now_us;
        link_mqtt_test_tick();
    }
#endif
#ifdef TEST_AUX
    {
        extern void xs_test_tick(void);  // stands in for the aux task (it polls every 10 ms)
        static int64_t last_aux;
        static int in_aux;
        if (!in_aux && g_now_us - last_aux >= 10000) {
            in_aux = 1;
            last_aux = g_now_us;
            xs_test_tick();
            in_aux = 0;
        }
    }
#endif
    if (g_now_us >= g_end_us) longjmp(g_jmp, 1);
}
void vTaskDelay(TickType_t t) { advance(t ? t : 1); }
BaseType_t xTaskCreatePinnedToCore(TaskFunction_t f, const char *n, uint32_t s, void *a, int p, void *h, int c)
{ (void)f; (void)n; (void)s; (void)a; (void)p; (void)h; (void)c; return 1; }
static int dummy;
SemaphoreHandle_t xSemaphoreCreateMutex(void) { return &dummy; }
SemaphoreHandle_t xSemaphoreCreateBinary(void) { return &dummy; }
BaseType_t xSemaphoreTake(SemaphoreHandle_t s, TickType_t t)
{ if (s != (SemaphoreHandle_t)&dummy || t == portMAX_DELAY) return 1; advance(t); return 0; }
BaseType_t xSemaphoreGive(SemaphoreHandle_t s) { (void)s; return 1; }
BaseType_t xSemaphoreGiveFromISR(SemaphoreHandle_t s, BaseType_t *w) { (void)s; *w = 0; return 1; }
esp_err_t gpio_config(const gpio_config_t *c) { (void)c; return 0; }
esp_err_t gpio_set_level(gpio_num_t n, uint32_t l) { (void)n; (void)l; return 0; }
int gpio_get_level(gpio_num_t n) { (void)n; return 1; }
esp_err_t gpio_install_isr_service(int f) { (void)f; return 0; }
esp_err_t gpio_isr_handler_add(gpio_num_t n, gpio_isr_t f, void *a) { (void)n; (void)f; (void)a; return 0; }

// ---- link
esp_err_t usb_serial_jtag_driver_install(usb_serial_jtag_driver_config_t *c) { (void)c; return 0; }
int usb_serial_jtag_read_bytes(void *b, uint32_t n, uint32_t t) { (void)b; (void)n; (void)t; return 0; }
int usb_serial_jtag_write_bytes(const void *src, size_t n, uint32_t t)
{
    (void)t;
#ifdef TEST_USB_BIN
    if (!host_reading()) return 0;  // all or nothing, like the real driver
#endif
    fwrite(src, 1, n, stdout);
    return (int)n;
}
bool usb_serial_jtag_is_connected(void) { return g_usb_host; }
esp_err_t uart_driver_install(uart_port_t n, int rx, int tx, int q, void *qq, int f) { (void)n; (void)rx; (void)tx; (void)q; (void)qq; (void)f; return 0; }
esp_err_t uart_param_config(uart_port_t n, const uart_config_t *c) { (void)n; (void)c; return 0; }
esp_err_t uart_set_pin(uart_port_t n, int tx, int rx, int a, int b) { (void)n; (void)tx; (void)rx; (void)a; (void)b; return 0; }
int uart_write_bytes(uart_port_t n, const void *src, size_t size) { (void)n; fwrite(src, 1, size, stdout); return (int)size; }
int uart_read_bytes(uart_port_t n, void *b, uint32_t l, uint32_t t) { (void)n; (void)b; (void)l; (void)t; return 0; }

// ---- simulated MAX30102
static uint8_t R[256];
static uint32_t F_red[32], F_ir[32];
static int f_wr, f_rd, f_cnt, f_ovf;
static int64_t next_due_us = -1;
static uint32_t idx;  // ground-truth sample index
static int present = 1;
struct i2c_bus_t { int x; };
struct i2c_dev_t { int x; };
static struct i2c_bus_t bus_obj;
static struct i2c_dev_t dev_obj;

static void sim_update(void)
{
    static const int rates[] = {50, 100, 200, 400, 800, 1000, 1600, 3200};
    int mode = R[0x09] & 7;
    if (mode != 2 && mode != 3) { next_due_us = -1; return; }
    int sr = rates[(R[0x0A] >> 2) & 7];
    int avg = 1 << ((R[0x08] >> 5) > 5 ? 5 : (R[0x08] >> 5));
    int64_t period = 1000000LL * avg / sr;
    if (next_due_us < 0) next_due_us = g_now_us + period;
    while (next_due_us <= g_now_us) {
        if (f_cnt == 32) { f_rd = (f_rd + 1) & 31; f_cnt--; if (f_ovf < 31) f_ovf++; }
        F_red[f_wr] = idx & 0x3FFFF;
        F_ir[f_wr] = (idx * 3 + 1) & 0x3FFFF;
        idx++;
        f_wr = (f_wr + 1) & 31;
        f_cnt++;
        next_due_us += period;
    }
}

esp_err_t i2c_new_master_bus(const i2c_master_bus_config_t *c, i2c_master_bus_handle_t *r) { (void)c; *r = &bus_obj; return 0; }
esp_err_t i2c_master_bus_add_device(i2c_master_bus_handle_t b, const i2c_device_config_t *c, i2c_master_dev_handle_t *r)
{ (void)b; if (c->device_address != 0x57) return ESP_FAIL; *r = &dev_obj; return 0; }
esp_err_t i2c_master_bus_rm_device(i2c_master_dev_handle_t d) { (void)d; return 0; }

esp_err_t i2c_master_transmit(i2c_master_dev_handle_t d, const uint8_t *w, size_t n, int t)
{
    (void)d; (void)t;
    if (!present) return ESP_FAIL;
    sim_update();
    if (n < 2) return 0;
    uint8_t reg = w[0], v = w[1];
    if (reg == 0x09 && (v & 0x40)) { memset(R, 0, sizeof R); f_wr = f_rd = f_cnt = f_ovf = 0; next_due_us = -1; return 0; }
    if (reg == 0x04) { f_wr = v & 31; f_cnt = (f_wr - f_rd) & 31; return 0; }
    if (reg == 0x05) { f_ovf = v & 31; return 0; }
    if (reg == 0x06) { f_rd = v & 31; f_cnt = (f_wr - f_rd) & 31; return 0; }
    R[reg] = v;
    if (reg == 0x09) next_due_us = -1;
    return 0;
}

esp_err_t i2c_master_transmit_receive(i2c_master_dev_handle_t d, const uint8_t *w, size_t wn, uint8_t *r, size_t rn, int t)
{
    (void)d; (void)t; (void)wn;
    if (!present) return ESP_FAIL;
    sim_update();
    uint8_t reg = w[0];
    if (reg == 0x07) {
        int nleds = (R[0x09] & 7) == 3 ? 2 : 1;
        size_t bps = 3u * (size_t)nleds;
        for (size_t i = 0; i + bps <= rn; i += bps) {
            uint32_t red = f_cnt ? F_red[f_rd] : 0, ir = f_cnt ? F_ir[f_rd] : 0;
            if (f_cnt) { f_rd = (f_rd + 1) & 31; f_cnt--; }
            r[i] = (uint8_t)(red >> 16); r[i + 1] = (uint8_t)(red >> 8); r[i + 2] = (uint8_t)red;
            if (nleds == 2) { r[i + 3] = (uint8_t)(ir >> 16); r[i + 4] = (uint8_t)(ir >> 8); r[i + 5] = (uint8_t)ir; }
        }
        f_ovf = 0;  // reading data clears the overflow counter in this model
        return 0;
    }
    for (size_t i = 0; i < rn; i++, reg++) {
        switch (reg) {
        case 0x04: r[i] = (uint8_t)f_wr; break;
        case 0x05: r[i] = (uint8_t)f_ovf; break;
        case 0x06: r[i] = (uint8_t)f_rd; break;
        case 0x1F: r[i] = 31; break;
        case 0x20: r[i] = 4; break;   // 31.25 C
        case 0x21: r[i] = 0; break;   // conversion done
        case 0xFF: r[i] = 0x15; break;
        default: r[i] = R[reg];
        }
    }
    return 0;
}

int main(int argc, char **argv)
{
    double secs = argc > 1 ? atof(argv[1]) : 3.0;
    if (argc > 2) present = atoi(argv[2]);
    g_end_us = g_now_us + 100000;
#ifdef TEST_NODECFG
    // the nbe_cfg partition: a blob made by sglab.hardware (run.sh), path in $NODECFG_BLOB
    {
        static uint8_t blob[0x4000 + 1];
        FILE *f = fopen(getenv("NODECFG_BLOB"), "rb");
        if (!f) return 2;
        size_t n = fread(blob, 1, sizeof blob - 1, f);
        fclose(f);
        nodecfg_test_set_blob(blob, n);
    }
#endif
    app_main();                       // boot: link, sensor init, BOOT event, header
    handle_command("INFO");
    handle_command("START");
    g_end_us = g_now_us + (int64_t)(secs * 1e6);
    if (!setjmp(g_jmp)) sensor_task(NULL);
    handle_command("STOP");
    g_end_us = g_now_us + 20000;
    if (!setjmp(g_jmp)) sensor_task(NULL);
    link_flush();
#ifdef TEST_USB_BIN
    extern void link_usb_bin_test_tick(void);
    link_usb_bin_test_tick();
    fprintf(stderr, "usb bin: %lu frames not sent, %lu bytes dropped\n", (unsigned long)link_frames_dropped(),
            (unsigned long)link_dropped_bytes());
#endif
#ifdef TEST_HYBRID
    {
        // after STOP (on Wi-Fi again): keep sending until everything is acknowledged
        extern void link_hybrid_test_tick(void);
        extern void fake_mqtt_pump(void);
        for (int i = 0; i < 4000; i++) {
            g_now_us += 10000;
            fake_mqtt_pump();
            link_hybrid_test_tick();
        }
        extern int g_batches, g_stops, g_starts, g_net_pauses, g_net_resumes;
        fprintf(stderr, "hybrid: %d mqtt frames, broker stops %d starts %d, radio off %d on %d, %lu camera frames "
                        "not taken, %lu bytes lost\n",
                g_batches, g_stops, g_starts, g_net_pauses, g_net_resumes, (unsigned long)link_frames_dropped(),
                (unsigned long)link_dropped_bytes());
#ifdef TEST_OUTAGE
        bool cam_ok = link_frames_dropped() > 0;  // the outage must have cost frames (and only frames)
#else
        bool cam_ok = link_frames_dropped() == 0;
#endif
#ifdef TEST_NODECFG
        // USB only (or Wi-Fi in a damaged config's menuconfig fallback): what the blob says
        fprintf(stderr, "nodecfg: from_blob %d, wifi %d, IR LED gpio %d duty %d\n", nodecfg()->from_blob,
                nodecfg()->wifi, g_ir_gpio, g_ir_duty);
        if (nodecfg()->from_blob && !nodecfg()->wifi && (g_starts || g_net_pauses || g_net_resumes)) return 1;
        if (link_dropped_bytes() || !cam_ok) return 1;
#else
        if (g_stops != 1 || g_starts != 2 || g_net_pauses != 1 || g_net_resumes != 1 || link_dropped_bytes() ||
            !cam_ok)
            return 1;
#endif
    }
#endif
#ifdef TEST_MQTT
    // after STOP: keep sending / acknowledging until everything is delivered (ACK timeout = 10 s)
    extern void link_mqtt_test_tick(void);
    extern void fake_mqtt_pump(void);
    for (int i = 0; i < 400; i++) {
        g_now_us += CONFIG_PPG_MQTT_BATCH_MS * 1000;
        fake_mqtt_pump();
        link_mqtt_test_tick();
    }
    extern int g_batches, g_max_batch, g_offline_publishes, g_dropped_frames, g_resends_asked;
    fprintf(stderr, "mqtt frames: %d (largest %d bytes, %d tried offline, %d dropped, %d RESENDs, %lu bytes lost)\n",
            g_batches, g_max_batch, g_offline_publishes, g_dropped_frames, g_resends_asked,
            (unsigned long)link_dropped_bytes());
    if (g_batches < 20 || g_dropped_frames != 1 || !g_resends_asked || link_dropped_bytes()) return 1;
#endif
    fprintf(stderr, "simulated samples generated: %u\n", idx);
    return 0;
}
