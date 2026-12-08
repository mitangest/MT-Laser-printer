idf_component_register(
    SRCS
        "main.c"
        "protocol_crc.c"
        "stm32_uart.c"
        "stm32_ota.c"
        "ble_bridge.c"
        "status_led.c"
    INCLUDE_DIRS "."
    REQUIRES bt nvs_flash esp_driver_uart esp_driver_gpio esp_partition esp_timer spi_flash
)
