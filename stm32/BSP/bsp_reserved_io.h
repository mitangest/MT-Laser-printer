/**
 * Reserved board interfaces for the next integration stage.
 * Wiring and integration checklist: docs/reserved_io_handover.md.
 */
#ifndef BSP_RESERVED_IO_H
#define BSP_RESERVED_IO_H

#include "main.h"

#ifdef __cplusplus
extern "C" {
#endif

#define BSP_RESERVED_PWM_HZ       10000U
#define BSP_RESERVED_DUTY_MAX     1000U /* permille: 0=0%, 500=50%, 1000=100% */

/* Call once after MX_GPIO_Init() and MX_TIM5_Init(). Starts laser PWM at zero
 * duty and drives the fan control pin low (off). No USB command or motion task
 * changes these outputs yet. */
HAL_StatusTypeDef BspReservedIO_Init(void);

/* X/Y 限位输入：PB1=X（左限位），PB0=Y（上限位），常开型接 GND，内部上拉（低电平触发）。 */
GPIO_PinState BspReservedIO_ReadXLimitLevel(void);
GPIO_PinState BspReservedIO_ReadYLimitLevel(void);
uint8_t BspReservedIO_IsXLimitTriggered(void);
uint8_t BspReservedIO_IsYLimitTriggered(void);

/* Active-high 10kHz laser PWM: PA3=TIM5_CH4.
 * Rejects >1000 or calls before successful Init; invalid requests leave the
 * previous duty unchanged. */
HAL_StatusTypeDef BspReservedIO_SetLaserDuty(uint16_t permille);
uint16_t BspReservedIO_GetLaserDuty(void);

/* Active-high GPIO fan switch: PA15=FAN (HIGH=on, LOW=off).
 * Rejects calls before successful Init. */
HAL_StatusTypeDef BspReservedIO_SetFanEnable(uint8_t enable);
uint8_t BspReservedIO_GetFanEnable(void);

/* Immediately sets laser PWM compare value to zero and drives FAN pin low.
 * Preload applies on the next TIM5 update (at most one 100us period); this is
 * not an independent hardware interlock. */
void BspReservedIO_AllOff(void);

#ifdef __cplusplus
}
#endif
#endif
