#include "stm32f1xx_hal.h"

extern UART_HandleTypeDef huart2;
#define RS485_DE_GPIO_Port GPIOA
#define RS485_DE_Pin GPIO_PIN_1

void RS485_SendFrame(uint8_t *buf, uint16_t len) {
    HAL_GPIO_WritePin(RS485_DE_GPIO_Port, RS485_DE_Pin, GPIO_PIN_SET);
    HAL_UART_Transmit_DMA(&huart2, buf, len);
    /* BUG: drops DE immediately before DMA + UART shift register TC completes */
    HAL_GPIO_WritePin(RS485_DE_GPIO_Port, RS485_DE_Pin, GPIO_PIN_RESET);
}
