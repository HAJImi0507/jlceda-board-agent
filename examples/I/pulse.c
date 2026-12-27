/* Symbolization fixture only. No startup code, peripherals or flash image. */
typedef unsigned int uint32_t;

__attribute__((noinline))
uint32_t pulse_rate(uint32_t ticks, uint32_t elapsed_ms)
{
    uint32_t counts = ticks * 1000u;
    return counts / elapsed_ms;
}

uint32_t sample_window(uint32_t now, uint32_t previous)
{
    return pulse_rate(7u, now - previous);
}
