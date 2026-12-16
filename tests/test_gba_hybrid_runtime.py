"""Execute missed guest code, DMA/IRQ delivery, and real PPU composition."""

import struct
import subprocess

from src.lifter.arm_lifter import lift_rom_to_c


CHECK = r'''
#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "Check failed at line %d: %s\n", __LINE__, #expr); return 1; } } while (0)
'''


def runtime(tmp_path):
    path = tmp_path / "indirect.gba"
    # Only this ROM block is lifted. The target is code installed into IWRAM.
    path.write_bytes(struct.pack("<III", 0xE59F0000, 0xE12FFF10, 0x03000001))
    source = lift_rom_to_c(str(path), max_blocks=1)
    return source.split("#ifdef _WIN32\nstatic volatile bool g_running", 1)[0] + CHECK


def test_indirect_arm_to_thumb_executes_code_copied_into_ram(run_native, tmp_path):
    source = runtime(tmp_path) + r'''
int main(void) {
    static ArmCpuContext cpu;
    cpu.cpsr = 0x1F; cpu.r[1] = 0x02000020;
    mem_write16(&cpu, 0x03000000, 0x2007); /* MOVS r0,#7 */
    mem_write16(&cpu, 0x03000002, 0x3009); /* ADDS r0,#9 */
    mem_write16(&cpu, 0x03000004, 0x6008); /* STR r0,[r1] */
    mem_write16(&cpu, 0x03000006, 0x4770); /* BX lr */
    uint32_t pc = recomp_dispatch(&cpu, 0x08000000);
    CHECK(pc == 0x03000001 && (cpu.cpsr & 0x20));
    for (unsigned i = 0; i < 4; i++) pc = recomp_dispatch(&cpu, pc);
    CHECK(pc == 0 && cpu.r[0] == 16 && mem_read32(&cpu, 0x02000020) == 16);
    CHECK(cpu.fallback_steps == 4 && !cpu.fault && !(cpu.cpsr & 0x20));
    CHECK(mem_read32(&cpu, 0x02040020) == 16); /* WRAM mirror. */
    CHECK(recomp_dispatch(&cpu, 0x04000000) == 0 && cpu.fault); /* IO is not executable. */
    return 0;
}
'''
    run_native(source)


def test_dma_alignment_fill_and_vblank_interrupt_return(run_native, tmp_path):
    source = runtime(tmp_path) + r'''
int main(void) {
    static ArmCpuContext cpu;
    cpu.cpsr = 0x1F;
    mem_write32(&cpu, 0x02000000, 0x12345678);
    mem_write32(&cpu, 0x040000D4, 0x02000001); /* DMA3 word fill, unaligned source. */
    mem_write32(&cpu, 0x040000D8, 0x06000000);
    mem_write16(&cpu, 0x040000DC, 2);
    mem_write16(&cpu, 0x040000DE, 0x8500);
    CHECK(mem_read32(&cpu, 0x06000000) == 0x12345678);
    CHECK(mem_read32(&cpu, 0x06000004) == 0x12345678 && cpu.pixels_written == 4);
    CHECK(!(mem_read16(&cpu, 0x040000DE) & 0x8000));
    mem_write16(&cpu, 0x06010000, 0xABCD);
    CHECK(mem_read16(&cpu, 0x06018000) == 0xABCD); /* VRAM mirror. */
    mem_write32(&cpu, 0x040000D4, 0x02000000);
    mem_write32(&cpu, 0x040000D8, 0x05000000);
    mem_write16(&cpu, 0x040000DC, 1);
    mem_write16(&cpu, 0x040000DE, 0x9000); /* VBlank DMA, initially pending. */
    CHECK(mem_read16(&cpu, 0x05000000) == 0);
    mem_write16(&cpu, 0x03000000, 0x4770); /* IRQ handler returns via BIOS trampoline. */
    mem_write32(&cpu, 0x03007FFC, 0x03000001);
    mem_write16(&cpu, 0x04000004, 8); /* VBlank IRQ enable. */
    mem_write16(&cpu, 0x04000200, 1); mem_write16(&cpu, 0x04000208, 1);
    cpu.r[0] = 0xABCD; cpu.r[12] = 0x1234; cpu.r[14] = 0x5678;
    cpu.halted = true; cpu.cycles = 159 * 1232; cpu.last_line = 159;
    uint32_t pc = gba_advance(&cpu, 0x08000000);
    CHECK(pc == 0x03000000 && cpu.in_irq && !cpu.halted);
    CHECK(mem_read16(&cpu, 0x05000000) == 0x5678 && (mem_read16(&cpu, 0x04000202) & 1));
    CHECK(mem_read16(&cpu, 0x04000006) == 160 && (mem_read16(&cpu, 0x04000004) & 1));
    pc = gba_advance(&cpu, pc); CHECK(pc == 0xFFFFFFF0u);
    pc = gba_advance(&cpu, pc);
    CHECK(pc == 0x08000000 && !cpu.in_irq && cpu.cpsr == 0x1F);
    CHECK(cpu.r[0] == 0xABCD && cpu.r[12] == 0x1234 && cpu.r[14] == 0x5678);
    mem_write16(&cpu, 0x04000202, 1); CHECK(mem_read16(&cpu, 0x04000202) == 0);
    return 0;
}
'''
    run_native(source)


def test_tile_flips_sprite_priority_affine_and_forced_blank(run_native, tmp_path):
    source = runtime(tmp_path) + r'''
int main(void) {
    static ArmCpuContext cpu;
    mem_write16(&cpu, 0x05000002, 0x001F); /* BG red. */
    mem_write16(&cpu, 0x05000004, 0x7C00); /* BG blue. */
    mem_write16(&cpu, 0x04000000, 0x0100);
    mem_write16(&cpu, 0x04000008, 0x0100); /* Map at VRAM $800. */
    mem_write16(&cpu, 0x06000000, 0x0021); /* First two tile pixels: red, blue. */
    mem_write16(&cpu, 0x06000800, 0x0400); /* Horizontal flip. */
    update_screen_from_vram(&cpu);
    CHECK(screen_buffer[6] == 0x0000F8 && screen_buffer[7] == 0xF80000);
    mem_write16(&cpu, 0x04000008, 0x8100); /* Tall 256x512 tilemap. */
    mem_write16(&cpu, 0x04000012, 256);
    mem_write16(&cpu, 0x06001000, 1); mem_write16(&cpu, 0x06000020, 0x1111);
    update_screen_from_vram(&cpu); CHECK(screen_buffer[0] == 0xF80000);
    mem_write16(&cpu, 0x04000000, 0x1100);
    mem_write16(&cpu, 0x05000204, 0x7C00); /* OBJ palette blue. */
    for (unsigned i = 0; i < 128; i++) mem_write16(&cpu, 0x07000000 + i * 8, 0x0200);
    mem_write16(&cpu, 0x07000000, 0); /* Enable object zero at x=y=0. */
    mem_write16(&cpu, 0x06010000, 0x2222);
    update_screen_from_vram(&cpu); CHECK(screen_buffer[0] == 0x0000F8);
    mem_write16(&cpu, 0x07000004, 0x0400); /* OBJ behind priority-zero BG. */
    update_screen_from_vram(&cpu); CHECK(screen_buffer[0] == 0xF80000);
    memset(cpu.vram, 0, sizeof(cpu.vram));
    mem_write16(&cpu, 0x04000000, 0x0402); /* Mode 2, affine BG2 only. */
    mem_write16(&cpu, 0x0400000C, 0x0200);
    mem_write16(&cpu, 0x04000020, 0x0100); mem_write16(&cpu, 0x04000026, 0x0100);
    mem_write16(&cpu, 0x06000000, 0x0101);
    update_screen_from_vram(&cpu); CHECK(screen_buffer[0] == 0xF80000);
    mem_write16(&cpu, 0x04000000, 0x0080);
    update_screen_from_vram(&cpu); CHECK(screen_buffer[0] == 0xF8F8F8);
    return 0;
}
'''
    run_native(source)


def test_bounded_native_frames_and_invalid_counts(build_native, tmp_path):
    from src.core.create_test_rom import create_gba_test_rom

    path = tmp_path / "frame.gba"
    create_gba_test_rom(str(path))
    exe = build_native(lift_rom_to_c(str(path)), host_window=True)
    result = subprocess.run([str(exe), "--headless", "--frames", "2"], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "2400 pixels written" in result.stdout
    for count in ("0", "-1", "x", "36001"):
        invalid = subprocess.run([str(exe), "--frames", count], capture_output=True, text=True, timeout=15)
        assert invalid.returncode == 2
        assert "Invalid frame count" in invalid.stderr
