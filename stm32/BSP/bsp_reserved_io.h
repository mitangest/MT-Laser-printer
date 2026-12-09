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

/* Call once after MX_GPIO_Init() and MX_TIM2_Init(). Starts both PWM channels
 * at zero duty. No USB command or motion task changes these outputs yet. */
HAL_StatusTypeDef BspReservedIO_Init(void);

/* Raw electrical levels only: PB1=X, PB0=Y, GPIO_NOPULL.
 * No trigger polarity, debounce, homing or hard-limit interlock is implied. */
GPIO_PinState BspReservedIO_ReadXLimitLevel(void);
GPIO_PinState BspReservedIO_ReadYLimitLevel(void);

/* Active-high 10kHz PWM: PA3=TIM2_CH4, PA15=TIM2_CH1.
 * Main-loop calls only. Reject >1000 or calls before successful Init;
 * invalid requests leave the previous duty unchanged.
 * Both outputs share TIM2 PSC/ARR; do not change the frequency per channel. */
HAL_StatusTypeDef BspReservedIO_SetLaserDuty(uint16_t permille);
HAL_StatusTypeDef BspReservedIO_SetFanDuty(uint16_t permille);

/* Sets both compare values to zero. Preload applies on the next TIM2 update
 * (at most one 100us period); this is not an independent hardware interlock. */
void BspReservedIO_AllOff(void);

#ifdef __cplusplus
}
#endif
#endif
