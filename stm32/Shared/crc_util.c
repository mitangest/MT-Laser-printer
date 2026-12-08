/**
  ******************************************************************************
  * @file    crc_util.c
  * @brief   Bootloader 与 App 共享 CRC16-CCITT(FALSE) 与 IEEE CRC32 实现
  ******************************************************************************
  */

#include "crc_util.h"

uint16_t Crc16_CcittUpdate(uint16_t crc, const uint8_t *data, size_t len)
{
    if (data == NULL)
    {
        return crc;
    }

    for (size_t i = 0U; i < len; i++)
    {
        crc ^= (uint16_t)((uint16_t)data[i] << 8);
        for (uint8_t bit = 0U; bit < 8U; bit++)
        {
            if ((crc & 0x8000U) != 0U)
            {
                crc = (uint16_t)((crc << 1) ^ 0x1021U);
            }
            else
            {
                crc = (uint16_t)(crc << 1);
            }
        }
    }
    return crc;
}

uint16_t Crc16_Ccitt(const uint8_t *data, size_t len)
{
    return Crc16_CcittUpdate(0xFFFFU, data, len);
}

/* 16 项半字节查表（64 字节 Flash），兼顾 Bootloader 极小体积与高速校验 */
static const uint32_t s_crc32_nibble_tbl[16] = {
    0x00000000UL, 0x1DB71064UL, 0x3B6E20C8UL, 0x26D930ACUL,
    0x76DC4190UL, 0x6B6B51F4UL, 0x4DB26158UL, 0x5005713CUL,
    0xEDB88320UL, 0xF00F9344UL, 0xD6D6A3E8UL, 0xCB61B38CUL,
    0x9B64C2B0UL, 0x86D3D2D4UL, 0xA00AE278UL, 0xBDBDF21CUL
};

uint32_t Crc32_Init(void)
{
    return 0xFFFFFFFFUL;
}

uint32_t Crc32_Update(uint32_t crc, const uint8_t *data, size_t len)
{
    if (data == NULL)
    {
        return crc;
    }

    for (size_t i = 0U; i < len; i++)
    {
        crc ^= (uint32_t)data[i];
        crc = (crc >> 4) ^ s_crc32_nibble_tbl[crc & 0x0FUL];
        crc = (crc >> 4) ^ s_crc32_nibble_tbl[crc & 0x0FUL];
    }
    return crc;
}

uint32_t Crc32_Final(uint32_t crc)
{
    return crc ^ 0xFFFFFFFFUL;
}

uint32_t Crc32_Calc(const uint8_t *data, size_t len)
{
    return Crc32_Final(Crc32_Update(Crc32_Init(), data, len));
}
