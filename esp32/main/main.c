#include <inttypes.h>
#include <stdio.h>
#include <string.h>

#include "app_config.h"
#include "ble_bridge.h"
#include "esp_chip_info.h"
#include "esp_flash.h"
#include "esp_log.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "nvs_flash.h"
#include "protocol_crc.h"
#include "sdkconfig.h"
#include "status_led.h"
#include "stm32_ota.h"
#include "stm32_uart.h"

static const char *TAG = "app_main";

static int64_t s_last_tel_log_ms = 0;

/** 根据当前 BLE 连接态、OTA 活跃态与 STM32 救砖态刷新板载 LED 指示模式 */
static void refresh_status_led(void)
{
    if (stm32_ota_is_active() || stm32_uart_is_rescue_mode()) {
        status_led_set_mode(STATUS_LED_FAST_BLINK);
    } else if (ble_bridge_is_connected()) {
        status_led_set_mode(STATUS_LED_SOLID_ON);
    } else {
        status_led_set_mode(STATUS_LED_SLOW_BLINK);
    }
}

/** UART2 收到完整已校验文本帧：路由至 BLE 上行调度器并节流打印调试日志 */
static void on_stm32_text_frame(stm32_msg_type_t type,
                                const char *raw_frame,
                                size_t raw_len,
                                const stm32_text_msg_t *parsed,
                                void *user_ctx)
{
    (void)user_ctx;
    ble_bridge_enqueue_stm32_text(type, raw_frame, raw_len);

    if (type == STM32_MSG_TEL && parsed != NULL) {
        int64_t now = esp_timer_get_time() / 1000LL;
        if (now - s_last_tel_log_ms >= 5000LL) {
            s_last_tel_log_ms = now;
            const stm32_telemetry_t *t = &parsed->data.tel;
            ESP_LOGI(TAG, "[TEL] X=%.1f Y=%.1f SPD=%.1f RPM=%u EN=%u ORG=%u STATE=%s ZT=%.1f ZS=%s",
                     (double)t->x, (double)t->y, (double)t->spd, (unsigned)t->rpm,
                     (unsigned)t->en, (unsigned)t->org, t->state, (double)t->zt, t->zs);
        }
    } else if (type == STM32_MSG_EVT && parsed != NULL &&
               strcmp(parsed->data.evt.event_code, "BOOT") == 0) {
        refresh_status_led();
    }
}

/** UART2 后台捕获到 STM32 Bootloader OTA_EVT_READY (AA 55 01 80) */
static void on_stm32_bl_ready(const ota_info_payload_t *bl_info, bool rescue_needed, void *user_ctx)
{
    (void)user_ctx;
    refresh_status_led();
    stm32_ota_on_bl_ready(bl_info, rescue_needed);
}

/** OTA 模块上行状态文本通知回调 -> 推送 BLE OTA_CTRL Notify */
static void on_ota_notify_ble(const char *text, void *user_ctx)
{
    (void)user_ctx;
    ESP_LOGI(TAG, "[OTA_CTRL->BLE] %s", text);
    ble_bridge_notify_ota_ctrl(text);
}

/** OTA 活跃态变化回调 -> 联动状态 LED 快闪 */
static void on_ota_activity_changed(bool active, void *user_ctx)
{
    (void)active;
    (void)user_ctx;
    refresh_status_led();
}

/** BLE 连接态变化回调 -> 联动状态 LED */
static void on_ble_conn_changed(bool connected, void *user_ctx)
{
    (void)connected;
    (void)user_ctx;
    refresh_status_led();
}

static void print_chip_banner(void)
{
    esp_chip_info_t info;
    uint32_t flash_size = 0;
    esp_chip_info(&info);
    if (esp_flash_get_size(NULL, &flash_size) == ESP_OK) {
        ESP_LOGI(TAG, "芯片: %s rev%u.%u (%d 核, %" PRIu32 "MB Flash, 空闲堆 %" PRIu32 " B)",
                 CONFIG_IDF_TARGET, (unsigned)(info.revision / 100), (unsigned)(info.revision % 100),
                 info.cores, flash_size / (1024U * 1024U), esp_get_free_heap_size());
    }
}

void app_main(void)
{
    ESP_LOGI(TAG, "=== MT-Laser-printer ESP32 BLE 中继网关 v%s 启动 ===", APP_ESP32_FW_VERSION);
    print_chip_banner();

    /* 1. 初始化 NVS（NimBLE 射频校准与存储依赖） */
    esp_err_t ret = nvs_flash_init();
    if (ret == ESP_ERR_NVS_NO_FREE_PAGES || ret == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        ESP_ERROR_CHECK(nvs_flash_erase());
        ret = nvs_flash_init();
    }
    ESP_ERROR_CHECK(ret);

    /* 2. 启动期校验标准测试向量（第 6 节全部文本 XOR、OTA CRC16/CRC32 与二进制示例帧） */
    bool self_ok = protocol_crc_self_test();
    ESP_LOGI(TAG, "协议与校验标准向量自检: %s", self_ok ? "PASS" : "FAIL");
    if (!self_ok) {
        ESP_LOGE(TAG, "严重错误：协议标准测试向量自检失败！");
    }

    /* 3. 启动状态 LED（默认慢闪等待 BLE 连接） */
    ESP_ERROR_CHECK(status_led_init());
    status_led_set_mode(STATUS_LED_SLOW_BLINK);

    /* 4. 初始化 UART2 与 STM32 通信（默认 RX=GPIO26, TX=GPIO27, 115200 8N1） */
    const stm32_uart_config_t uart_cfg = {
        .uart_num = STM32_UART_PORT,
        .tx_gpio = STM32_UART_TX_GPIO,
        .rx_gpio = STM32_UART_RX_GPIO,
        .baudrate = STM32_UART_DEFAULT_BAUDRATE,
        .on_text_frame = on_stm32_text_frame,
        .on_bl_ready = on_stm32_bl_ready,
        .user_ctx = NULL,
    };
    ESP_ERROR_CHECK(stm32_uart_init(&uart_cfg));

    /* 5. 初始化 STM32 OTA 暂存分区与本地串口烧录引擎 */
    const stm32_ota_config_t ota_cfg = {
        .on_notify = on_ota_notify_ble,
        .on_activity = on_ota_activity_changed,
        .user_ctx = NULL,
    };
    ESP_ERROR_CHECK(stm32_ota_init(&ota_cfg));

    /* 6. 启动 NimBLE Peripheral 网关（广播名 CoreXY_ESP32_B，NUS + STM32 OTA 服务） */
    const ble_bridge_config_t ble_cfg = {
        .on_conn_change = on_ble_conn_changed,
        .user_ctx = NULL,
    };
    ESP_ERROR_CHECK(ble_bridge_init(&ble_cfg));

    /* 7. 上电主动探测 STM32 在线状态：发送 $CMD,1,PING*6B 与 $CMD,3,INFO*77 */
    vTaskDelay(pdMS_TO_TICKS(300));
    if (stm32_uart_get_mode() == STM32_MODE_TEXT) {
        stm32_cmd_reply_t rep;
        if (stm32_uart_send_cmd_sync(1U, "PING", 1000U, &rep) == ESP_OK) {
            ESP_LOGI(TAG, "STM32 启动探活成功 ($CMD,1,PING*6B): %s", rep.extra);
            if (stm32_uart_send_cmd_sync(3U, "INFO", 1000U, &rep) == ESP_OK) {
                ESP_LOGI(TAG, "STM32 设备信息 ($CMD,3,INFO*77): %s", rep.extra);
            }
        } else {
            ESP_LOGW(TAG, "上电探活 STM32 暂未应答（可能尚未上电、未共地或处于 Bootloader 态）");
        }
    }

    /* 8. 主循环：定期刷新状态指示灯与网关健康摘要日志 */
    while (1) {
        refresh_status_led();
        ESP_LOGI(TAG, "[网关状态] BLE=%s (MTU=%u) | STM32=%s | OTA=%s | 空闲堆=%" PRIu32 " B",
                 ble_bridge_is_connected() ? "已连接" : "广播中",
                 (unsigned)ble_bridge_get_mtu(),
                 stm32_uart_get_status_str(12000U),
                 stm32_ota_state_to_str(stm32_ota_get_state()),
                 esp_get_free_heap_size());
        vTaskDelay(pdMS_TO_TICKS(10000));
    }
}
