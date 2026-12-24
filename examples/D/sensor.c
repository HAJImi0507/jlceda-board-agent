#include "stm32f1xx_hal.h"

#define EEPROM_ADDR_7BIT 0x50

extern I2C_HandleTypeDef hi2c1;

void MX_I2C1_Init(void) {
  __HAL_RCC_I2C1_CLK_ENABLE();
  hi2c1.Init.ClockSpeed = 100000;
  hi2c1.Init.AddressingMode = I2C_ADDRESSINGMODE_7BIT;
  HAL_I2C_Init(&hi2c1);
}

HAL_StatusTypeDef Sensor_Probe(uint8_t *reg) {
  /* Bug: STM32 HAL expects 8-bit shifted DevAddress (EEPROM_ADDR_7BIT << 1),
   * passing raw 0x50 puts 7-bit address 0x28 on the wire! */
  return HAL_I2C_Master_Transmit(&hi2c1, EEPROM_ADDR_7BIT, reg, 1, 100);
}
