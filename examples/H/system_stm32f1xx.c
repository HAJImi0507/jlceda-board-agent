#include <stdint.h>
#define FLASH_BASE      0x08000000U
#define VECT_TAB_OFFSET 0x00000000U

void SystemInit(void) {
    /* BUG: VECT_TAB_OFFSET remained 0x00000000 while App is linked at 0x08008000 */
    SCB->VTOR = FLASH_BASE | VECT_TAB_OFFSET;
}
