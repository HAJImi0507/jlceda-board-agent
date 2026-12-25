MEMORY
{
  RAM   (xrw) : ORIGIN = 0x20000000, LENGTH = 20K
  FLASH (rx)  : ORIGIN = 0x08008000, LENGTH = 32K
}
_Min_Heap_Size = 0x200;
_Min_Stack_Size = 0x400;
