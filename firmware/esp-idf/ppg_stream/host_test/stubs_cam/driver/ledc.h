// Host-test stand-in for driver/ledc.h (camera XCLK timer types, the IR LED's PWM)
#pragma once
#include <stdint.h>
#include "esp_err.h"
typedef enum { LEDC_TIMER_0, LEDC_TIMER_1 } ledc_timer_t;
typedef enum { LEDC_CHANNEL_0, LEDC_CHANNEL_1 } ledc_channel_t;
typedef enum { LEDC_LOW_SPEED_MODE } ledc_mode_t;
typedef enum { LEDC_TIMER_8_BIT = 8 } ledc_timer_bit_t;
typedef enum { LEDC_USE_APB_CLK } ledc_clk_cfg_t;
typedef struct {
    ledc_mode_t speed_mode;
    ledc_timer_bit_t duty_resolution;
    ledc_timer_t timer_num;
    uint32_t freq_hz;
    ledc_clk_cfg_t clk_cfg;
} ledc_timer_config_t;
typedef struct {
    int gpio_num;
    ledc_mode_t speed_mode;
    ledc_channel_t channel;
    ledc_timer_t timer_sel;
    uint32_t duty;
    int hpoint;
} ledc_channel_config_t;
// sim.c records the IR duty here so the tests can see the LED follow START / STOP
extern int g_ir_gpio, g_ir_duty;
static inline esp_err_t ledc_timer_config(const ledc_timer_config_t *t) { (void)t; return ESP_OK; }
static inline esp_err_t ledc_channel_config(const ledc_channel_config_t *c) { g_ir_gpio = c->gpio_num; return ESP_OK; }
static inline esp_err_t ledc_set_duty(ledc_mode_t m, ledc_channel_t ch, uint32_t d) { (void)m; (void)ch; g_ir_duty = (int)d; return ESP_OK; }
static inline esp_err_t ledc_update_duty(ledc_mode_t m, ledc_channel_t ch) { (void)m; (void)ch; return ESP_OK; }
