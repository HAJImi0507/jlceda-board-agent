#include "main.h"

IWDG_HandleTypeDef hiwdg;

void MX_IWDG_Init(void) {
  hiwdg.Instance = IWDG;
  hiwdg.Init.Prescaler = IWDG_PRESCALER_64;
  hiwdg.Init.Reload = 624;
  HAL_IWDG_Init(&hiwdg);
}

void Sensor_Poll_Loop(void) {
  while (1) {
    /* Blocking wait without timeout starves watchdog refresh */
    while (HAL_GPIO_ReadPin(GPIOA, GPIO_PIN_0) == GPIO_PIN_RESET) {
    }
    HAL_IWDG_Refresh(&hiwdg);
  }
}
