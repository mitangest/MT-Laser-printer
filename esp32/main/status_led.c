#include "status_led.h"

#include "app_config.h"
#include "driver/gpio.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "status_led";

static volatile status_led_mode_t s_led_mode = STATUS_LED_SLOW_BLINK;
static bool s_initialized = false;

static void led_write(bool on)
{
#if APP_STATUS_LED_GPIO >= 0
    int level = on ? APP_STATUS_LED_ACTIVE_LEVEL : !APP_STATUS_LED_ACTIVE_LEVEL;
    gpio_set_level((gpio_num_t)APP_STATUS_LED_GPIO, level);
#else
    (void)on;
#endif
}

static void status_led_task(void *arg)
{
    (void)arg;
    bool state = false;

    while (1) {
        status_led_mode_t mode = s_led_mode;
        if (mode == STATUS_LED_SOLID_ON) {
            state = true;
            led_write(true);
            vTaskDelay(pdMS_TO_TICKS(100));
        } else if (mode == STATUS_LED_FAST_BLINK) {
            state = !state;
            led_write(state);
            vTaskDelay(pdMS_TO_TICKS(APP_LED_FAST_BLINK_MS));
        } else {
            state = !state;
            led_write(state);
            vTaskDelay(pdMS_TO_TICKS(APP_LED_SLOW_BLINK_MS));
        }
    }
}

esp_err_t status_led_init(void)
{
    if (s_initialized) {
        return ESP_OK;
    }

#if APP_STATUS_LED_GPIO >= 0
    const gpio_config_t io_conf = {
        .pin_bit_mask = (1ULL << APP_STATUS_LED_GPIO),
        .mode = GPIO_MODE_OUTPUT,
        .pull_up_en = GPIO_PULLUP_DISABLE,
        .pull_down_en = GPIO_PULLDOWN_DISABLE,
        .intr_type = GPIO_INTR_DISABLE,
    };
    esp_err_t err = gpio_config(&io_conf);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "初始化状态 LED GPIO%d 失败: %s", (int)APP_STATUS_LED_GPIO, esp_err_to_name(err));
        return err;
    }
    led_write(false);

    if (xTaskCreate(status_led_task, "status_led", 2048, NULL, 2, NULL) != pdPASS) {
        return ESP_ERR_NO_MEM;
    }
    ESP_LOGI(TAG, "状态 LED 初始化完成: GPIO%d (有效电平=%d)",
             (int)APP_STATUS_LED_GPIO, (int)APP_STATUS_LED_ACTIVE_LEVEL);
#else
    ESP_LOGI(TAG, "状态 LED 已通过宏 APP_STATUS_LED_GPIO=-1 禁用");
#endif

    s_initialized = true;
    return ESP_OK;
}

void status_led_set_mode(status_led_mode_t mode)
{
    s_led_mode = mode;
}
