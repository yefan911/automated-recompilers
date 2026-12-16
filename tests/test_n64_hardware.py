"""Execute N64 DMA/device state transitions without relying on a commercial ROM."""

from src.lifter.n64_runtime import N64_BUS, N64_TYPES


HARNESS = r'''
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
typedef struct {unsigned unused;} N64Graphics;
''' + N64_TYPES + r'''
typedef struct {
    N64Hardware n64;
    uint32_t cop0[32], controller_state;
    unsigned rsp_calls, rdp_calls;
    bool fault;
    uint8_t rdram[0x800000], loaded_ram[0x40000];
} MipsCpuContext;
static const uint8_t n64_cartridge[16] = {0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15};
static inline void mips_mark_loaded(MipsCpuContext* ctx, uint32_t off, size_t count) {
    for (size_t i = off / 4; i < (off + count + 3) / 4; i++) ctx->loaded_ram[i >> 3] |= (uint8_t)(1u << (i & 7));
}
''' + N64_BUS + r'''
static void n64_run_rsp(MipsCpuContext* ctx) {ctx->rsp_calls++; ctx->n64.sp[4] |= 3;}
static void n64_run_rdp(MipsCpuContext* ctx) {ctx->rdp_calls++; ctx->n64.dp[2] = ctx->n64.dp[1];}
#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "Check failed at line %d: %s\n", __LINE__, #expr); return 1; } } while (0)
static MipsCpuContext cpu;
'''


def test_sp_dma_alignment_strides_bank_wrap_and_loaded_ram(run_native):
    run_native(HARNESS + r'''
int main(void) {
    n64_init_hardware(&cpu);
    for (unsigned i = 0; i < 64; i++) cpu.rdram[0x1000 + i] = (uint8_t)i;
    n64_io_write32(&cpu, 0x04040000, 0x1FF9);
    n64_io_write32(&cpu, 0x04040004, 0x1003);
    n64_io_write32(&cpu, 0x04040008, 0x0080100F); /* 2 rows of 16 bytes, 8-byte skip. */
    CHECK(!cpu.fault && cpu.n64.dma_bytes == 32);
    for (unsigned i = 0; i < 16; i++) CHECK(cpu.n64.imem[(0xFF8 + i) & 4095] == i);
    for (unsigned i = 0; i < 16; i++) CHECK(cpu.n64.imem[8 + i] == 24 + i);
    CHECK(cpu.n64.dmem[0] == 0 && cpu.n64.sp[0] == 0x1018);
    CHECK(cpu.n64.sp[2] == 0x00800FF8 && cpu.n64.sp[3] == 0x00800FF8);
    n64_io_write32(&cpu, 0x04040000, 0x1FF8);
    n64_io_write32(&cpu, 0x04040004, 0x2000);
    n64_io_write32(&cpu, 0x0404000C, 15);
    CHECK(!cpu.fault && memcmp(cpu.rdram + 0x2000, cpu.rdram + 0x1000, 16) == 0);
    CHECK(cpu.loaded_ram[(0x2000 / 4) >> 3] != 0);
    n64_io_write32(&cpu, 0x04040000, 0x1FF8);
    n64_io_write32(&cpu, 0x04040004, 0x802000);
    n64_io_write32(&cpu, 0x04040008, 15);
    CHECK(!cpu.fault && cpu.n64.sp[1] == 0x802010);
    for (unsigned i = 0; i < 16; i++) CHECK(cpu.n64.imem[(0xFF8 + i) & 4095] == 0);
    CHECK(cpu.n64.imem[8] == 24);
    n64_io_write32(&cpu, 0x0404000C, 15);
    CHECK(cpu.fault); cpu.fault = false;
    n64_io_write32(&cpu, 0x04040004, 0x7FFFF8);
    n64_io_write32(&cpu, 0x04040008, 15);
    CHECK(cpu.fault);
    return 0;
}
''')


def test_sp_status_command_bits_semaphore_and_task_callback(run_native):
    run_native(HARNESS + r'''
int main(void) {
    n64_init_hardware(&cpu);
    CHECK(n64_io_read32(&cpu, 0x04040010) == 1);
    CHECK(n64_io_read32(&cpu, 0x0404001C) == 0);
    CHECK(n64_io_read32(&cpu, 0x0404001C) == 1);
    n64_io_write32(&cpu, 0x0404001C, 99);
    CHECK(n64_io_read32(&cpu, 0x0404001C) == 0);
    n64_io_write32(&cpu, 0x04040010, 3); /* Conflicting set/clear commands preserve HALT. */
    CHECK(cpu.n64.sp[4] == 1 && cpu.rsp_calls == 0);
    n64_io_write32(&cpu, 0x04040010, 0x440); /* Set single-step and SIGNAL0. */
    CHECK(cpu.n64.sp[4] == (1 | 32 | 128));
    n64_io_write32(&cpu, 0x04040010, 0x220); /* Clear those flags. */
    CHECK(cpu.n64.sp[4] == 1);
    n64_io_write32(&cpu, 0x0430000C, 2); /* Enable SP interrupt. */
    n64_io_write32(&cpu, 0x04040010, 0x10);
    CHECK(cpu.n64.mi[2] == 1 && (cpu.cop0[13] & 0x400));
    n64_io_write32(&cpu, 0x04040010, 8);
    CHECK(!(cpu.cop0[13] & 0x400));
    n64_io_write32(&cpu, 0x04040010, 1);
    CHECK(cpu.rsp_calls == 1 && (cpu.n64.sp[4] & 3) == 3);
    n64_io_write32(&cpu, 0x04080000, 0x123);
    CHECK(n64_io_read32(&cpu, 0x04080000) == 0x120);
    return 0;
}
''')


def test_si_controller_query_buttons_stick_dma_and_interrupt_ack(run_native):
    run_native(HARNESS + r'''
int main(void) {
    n64_init_hardware(&cpu);
    uint8_t* request = cpu.rdram + 0x3000;
    for (unsigned port = 0; port < 4; port++) {
        request[port * 6] = 1; request[port * 6 + 1] = 3;
    }
    request[24] = 0xFE; request[63] = 1;
    n64_io_write32(&cpu, 0x0430000C, 8); /* SI mask enable. */
    n64_io_write32(&cpu, 0x04800000, 0x3000);
    n64_io_write32(&cpu, 0x04800010, 0x1FC007C0); /* RDRAM -> PIF. */
    CHECK(!cpu.fault && (cpu.cop0[13] & 0x400));
    CHECK(cpu.n64.pif[3] == 5 && cpu.n64.pif[4] == 0 && cpu.n64.pif[5] == 0);
    CHECK((cpu.n64.pif[7] & 0x80) && (cpu.n64.pif[13] & 0x80) && (cpu.n64.pif[19] & 0x80));
    n64_io_write32(&cpu, 0x04800018, 0);
    CHECK(!(cpu.cop0[13] & 0x400) && !cpu.n64.si[6]);
    n64_io_write32(&cpu, 0x04800000, 0x3100);
    n64_io_write32(&cpu, 0x04800004, 0x1FC007C0); /* PIF -> RDRAM. */
    CHECK(cpu.rdram[0x3103] == 5 && cpu.loaded_ram[(0x3100 / 4) >> 3]);
    memset(request, 0, 64); request[0] = 1; request[1] = 4; request[2] = 1; request[7] = 0xFE; request[63] = 1;
    cpu.controller_state = 32 | 16 | 8 | 1; cpu.n64.stick_x = 80; cpu.n64.stick_y = -40;
    n64_io_write32(&cpu, 0x04800000, 0x3000); n64_io_write32(&cpu, 0x04800010, 0x1FC007C0);
    CHECK(cpu.n64.pif[3] == 0x99 && cpu.n64.pif[4] == 0);
    CHECK(cpu.n64.pif[5] == 80 && cpu.n64.pif[6] == 216);
    n64_io_write32(&cpu, 0x04800010, 0x1FC00000); CHECK(cpu.fault);
    return 0;
}
''')


def test_eeprom_packets_round_trip_last_block_and_malformed_packet(run_native):
    run_native(HARNESS + r'''
int main(void) {
    n64_init_hardware(&cpu);
    CHECK(cpu.n64.eeprom[0] == 255 && cpu.n64.eeprom[2047] == 255);
    uint8_t* pif = cpu.n64.pif;
    pif[4] = 10; pif[5] = 1; pif[6] = 5; pif[7] = 255;
    for (unsigned i = 0; i < 8; i++) pif[8 + i] = (uint8_t)(0xA0 + i);
    pif[17] = 0xFE; pif[63] = 1; n64_pif_process(&cpu);
    CHECK(pif[16] == 0 && cpu.n64.eeprom[2047] == 0xA7);
    memset(pif, 0, 64); pif[4] = 2; pif[5] = 8; pif[6] = 4; pif[7] = 255; pif[16] = 0xFE; pif[63] = 1;
    n64_pif_process(&cpu);
    for (unsigned i = 0; i < 8; i++) CHECK(pif[8 + i] == 0xA0 + i);
    memset(pif, 0, 64); pif[0] = 62; pif[1] = 63; pif[63] = 1;
    n64_pif_process(&cpu); CHECK(pif[1] & 0x40); CHECK(!cpu.fault);
    n64_io_write32(&cpu, 0x1FC007FC, 8); CHECK(cpu.n64.pif[63] == 0);
    n64_io_write32(&cpu, 0x1FC007C0, 0x12345678); CHECK(n64_io_read32(&cpu, 0x1FC007C0) == 0x12345678);
    return 0;
}
''')


def test_vi_scanline_interrupt_mask_and_dp_ack(run_native):
    run_native(HARNESS + r'''
int main(void) {
    n64_init_hardware(&cpu);
    cpu.cop0[13] = 0x100; /* Unrelated software IRQ must survive. */
    n64_io_write32(&cpu, 0x0440000C, 2); n64_io_write32(&cpu, 0x04400018, 525);
    for (unsigned i = 0; i < 63; i++) n64_hardware_tick(&cpu);
    CHECK(cpu.n64.vi[4] == 1 && !(cpu.n64.mi[2] & 8));
    n64_hardware_tick(&cpu); CHECK(cpu.n64.vi[4] == 2 && (cpu.n64.mi[2] & 8));
    CHECK(cpu.cop0[13] == 0x100);
    n64_io_write32(&cpu, 0x0430000C, 0x80); CHECK(cpu.cop0[13] == 0x500);
    n64_io_write32(&cpu, 0x04400010, 0); CHECK(cpu.cop0[13] == 0x100);
    cpu.n64.mi[2] |= 32; n64_io_write32(&cpu, 0x04300000, 0x800); CHECK(!(cpu.n64.mi[2] & 32));
    n64_io_write32(&cpu, 0x0410000C, 8); /* Freeze before submitting work. */
    n64_io_write32(&cpu, 0x04100000, 0x100); n64_io_write32(&cpu, 0x04100004, 0x200);
    CHECK(cpu.rdp_calls == 0);
    n64_io_write32(&cpu, 0x0410000C, 4); CHECK(cpu.rdp_calls == 1 && cpu.n64.dp[2] == 0x200);
    return 0;
}
''')


def test_ai_fifo_drains_sample_bytes_and_interrupts_without_host_audio(run_native):
    run_native(HARNESS + r'''
int main(void) {
    n64_init_hardware(&cpu);
    n64_io_write32(&cpu, 0x04500000, 0x1000); n64_io_write32(&cpu, 0x04500010, 1519);
    n64_io_write32(&cpu, 0x04500004, 8); n64_io_write32(&cpu, 0x04500004, 8); n64_io_write32(&cpu, 0x04500004, 8);
    CHECK(cpu.n64.ai_count == 2 && n64_io_read32(&cpu, 0x0450000C) == 0xC0000000u);
    for (unsigned i = 0; i < 1000; i++) n64_hardware_tick(&cpu);
    CHECK(cpu.n64.ai_count == 2 && cpu.n64.ai_consumed_bytes == 0);
    n64_io_write32(&cpu, 0x04500008, 1);
    for (unsigned i = 0; i < 256; i++) n64_hardware_tick(&cpu);
    CHECK(!cpu.fault && !cpu.n64.ai_count && cpu.n64.ai_consumed_bytes == 16);
    CHECK(n64_io_read32(&cpu, 0x04500004) == 0 && n64_io_read32(&cpu, 0x0450000C) == 0);
    CHECK(cpu.n64.mi[2] & 4); n64_io_write32(&cpu, 0x0450000C, 0); CHECK(!(cpu.n64.mi[2] & 4));
    n64_io_write32(&cpu, 0x04500000, 0x7FFFF8); n64_io_write32(&cpu, 0x04500004, 16); CHECK(cpu.fault);
    return 0;
}
''')
