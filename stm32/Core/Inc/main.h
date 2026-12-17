/* USER CODE BEGIN Header */
/**
  ******************************************************************************
  * @file           : main.h
  * @brief          : Header for main.c file.
  *                   This file contains the common defines of the application.
  ******************************************************************************
  * @attention
  *
  * Copyright (c) 2026 STMicroelectronics.
  * All rights reserved.
  *
  * This software is licensed under terms that can be found in the LICENSE file
  * in the root directory of this software component.
  * If no LICENSE file comes with this software, it is provided AS-IS.
  *
  ******************************************************************************
  */
/* USER CODE END Header */

/* Define to prevent recursive inclusion -------------------------------------*/
#ifndef __MAIN_H
#define __MAIN_H

#ifdef __cplusplus
extern "C" {
#endif

/* Includes ------------------------------------------------------------------*/
#include "stm32f4xx_hal.h"

/* Private includes ----------------------------------------------------------*/
/* USER CODE BEGIN Includes */

/* USER CODE END Includes */

/* Exported types ------------------------------------------------------------*/
/* USER CODE BEGIN ET */

/* USER CODE END ET */

/* Exported constants --------------------------------------------------------*/
/* USER CODE BEGIN EC */

/* USER CODE END EC */

/* Exported macro ------------------------------------------------------------*/
/* USER CODE BEGIN EM */

/* USER CODE END EM */

/* Exported functions prototypes ---------------------------------------------*/
void Error_Handler(void);

/* USER CODE BEGIN EFP */

/* USER CODE END EFP */

/* Private defines -----------------------------------------------------------*/
#define LASER_PWM_Pin GPIO_PIN_3
#define LASER_PWM_GPIO_Port GPIOA
#define Y_LIMIT_Pin GPIO_PIN_0
#define Y_LIMIT_GPIO_Port GPIOB
#define X_LIMIT_Pin GPIO_PIN_1
#define X_LIMIT_GPIO_Port GPIOB
#define LED_G_Pin GPIO_PIN_10
#define LED_G_GPIO_Port GPIOB
#define BUZZER_PWM_Pin GPIO_PIN_11
#define BUZZER_PWM_GPIO_Port GPIOB
#define M1_UART_TX_Pin GPIO_PIN_6
#define M1_UART_TX_GPIO_Port GPIOC
#define M1_UART_RX_Pin GPIO_PIN_7
#define M1_UART_RX_GPIO_Port GPIOC
#define FAN_Pin GPIO_PIN_15
#define FAN_GPIO_Port GPIOA
#define M2_UART_TX_Pin GPIO_PIN_10
#define M2_UART_TX_GPIO_Port GPIOC
#define M2_UART_RX_Pin GPIO_PIN_11
#define M2_UART_RX_GPIO_Port GPIOC
#define M3_TX_Pin GPIO_PIN_12
#define M3_TX_GPIO_Port GPIOC
#define M3_RX_Pin GPIO_PIN_2
#define M3_RX_GPIO_Port GPIOD

/* USER CODE BEGIN Private defines */
/* M2: USART3 (PC10=TX, PC11=RX, AF7); M3: UART5 (PC12=TX, PD2=RX, AF8); M1: USART6 (PC6=TX, PC7=RX, AF8) */
/* USER CODE END Private defines */

#ifdef __cplusplus
}
#endif

#endif /* __MAIN_H */
