"""Verify real N64 memory/DMA/framebuffer output and MIPS runtime semantics."""

import struct
import subprocess

from src.core.create_test_rom import create_n64_display_test_rom
from src.lifter import mips_lifter
from src.lifter.mips_lifter import lift_mips_rom_to_c


CHECK = r'''
#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "Check failed at line %d: %s\n", __LINE__, #expr); return 1; } } while (0)
'''


def n64_source(tmp_path, words=None):
    path = tmp_path / "display.z64"
    create_n64_display_test_rom(str(path))
    if words:
        data = bytearray(path.read_bytes())
        data[0x1000:0x1000 + len(words) * 4] = struct.pack(f">{len(words)}I", *words)
        path.write_bytes(data)
    return lift_mips_rom_to_c(str(path), max_blocks=8).split("/* Main Entry & Win32 Presentation HAL */", 1)[0] + CHECK


def test_n64_homebrew_emits_real_rgba5551_and_rgba8888_pixels(build_native, tmp_path):
    path = tmp_path / "display.z64"
    create_n64_display_test_rom(str(path))
    exe = build_native(lift_mips_rom_to_c(str(path)), host_window=True)
    ppm = tmp_path / "display.ppm"
    result = subprocess.run([str(exe), "--headless", "--frames", "2", "--framebuffer", str(ppm)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    image = ppm.read_bytes()
    assert image.startswith(b"P6\n320 240\n255\n")
    assert image.split(b"\n", 3)[3][:9] == bytes((255, 0, 0, 0, 255, 0, 0, 0, 255))


def test_n64_boot_sp_fetch_unaligned_doublewords_and_trap(run_native, tmp_path):
    run_native(n64_source(tmp_path) + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    CHECK(mips_read32(&cpu,0xA470000C)==0x14);
    mips_write32(&cpu,0xA4000040,0x24042003); /* addiu a0,zero,0x2003 */
    CHECK(recomp_mips_dispatch(&cpu,0xA4000040)==0xA4000044 && cpu.r[4]==0x2003);
    mips_write32(&cpu,0xA4001FFC,0x24050005);
    CHECK(recomp_mips_dispatch(&cpu,0xA4001FFC)==0xA4002000 && cpu.r[5]==5);
    memset(cpu.rdram+0x2000,0x99,16); cpu.r[5]=0x0123456789ABCDEFull;
    CHECK(mips_data_instruction(&cpu,0,0xB0850000)); /* SDL */
    CHECK(mips_data_instruction(&cpu,0,0xB4850007)); /* SDR */
    CHECK(cpu.rdram[0x2002]==0x99 && cpu.rdram[0x200B]==0x99);
    CHECK(mips_read64(&cpu,0x2003)==cpu.r[5]);
    CHECK(mips_data_instruction(&cpu,0,0x68860000)); /* LDL */
    CHECK(mips_data_instruction(&cpu,0,0x6C860007)); /* LDR */
    CHECK(cpu.r[6]==cpu.r[5]);
    CHECK(mips_data_instruction(&cpu,0x80001230,0x00A001F4) && !cpu.exception_pc);
    CHECK(mips_data_instruction(&cpu,0x80001234,0x00A601F4) && cpu.exception_pc==0x80000180);
    CHECK(cpu.cop0[14]==0x80001234 && (cpu.cop0[13]&0x7C)==(13<<2) && !cpu.fault);
    return 0;
}
''')


def test_n64_vi_origin_format_and_no_fabricated_fallback(run_native, tmp_path):
    run_native(n64_source(tmp_path) + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    update_screen_from_rdram(&cpu);
    for (unsigned i = 0; i < 320 * 240; i++) CHECK(s_screen_buffer[i] == 0);
    uint32_t pc = recomp_mips_dispatch(&cpu, 0x80000400);
    CHECK(pc != 0 && !cpu.fault); update_screen_from_rdram(&cpu);
    CHECK(s_screen_buffer[0] == 0xFF0000 && s_screen_buffer[1] == 0x00FF00 && s_screen_buffer[2] == 0x0000FF);
    mips_write32(&cpu, 0xA4400000, 3); mips_write32(&cpu, 0xA4400004, 0x00200000);
    mips_write32(&cpu, 0x80200000, 0x123456FF); update_screen_from_rdram(&cpu);
    CHECK(s_screen_buffer[0] == 0x123456);
    mips_write32(&cpu, 0xA4400004, 0xFFFFFF); update_screen_from_rdram(&cpu); CHECK(s_screen_buffer[0] == 0);
    return 0;
}
''')


def test_n64_boot_flags_follow_detected_cic_and_region(run_native, tmp_path, monkeypatch):
    path = tmp_path / "pal-6106.z64"
    create_n64_display_test_rom(str(path))
    data = bytearray(path.read_bytes())
    data[0x3E] = ord("P")
    path.write_bytes(data)
    original_inspect = mips_lifter.inspect_file
    monkeypatch.setattr(mips_lifter, "inspect_file", lambda filename: {
        **original_inspect(filename), "cic": 6106, "country_code": "P"
    })
    source = lift_mips_rom_to_c(str(path), max_blocks=1).split("/* Main Entry & Win32 Presentation HAL */", 1)[0] + CHECK
    run_native(source + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    CHECK(cpu.rdram[0x303] == 0); /* PAL */
    CHECK(cpu.rdram[0x310] == 0 && cpu.rdram[0x311] == 0);
    CHECK(cpu.rdram[0x312] == 0x17 && cpu.rdram[0x313] == 0xD8); /* CIC 6104 */
    CHECK(cpu.rdram[0x318] == 0 && cpu.rdram[0x319] == 0x80);
    return 0;
}
''')


def test_n64_64bit_registers_word_sign_extension_and_doubleword_memory(run_native, tmp_path):
    run_native(n64_source(tmp_path) + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    CHECK(sizeof(cpu.r[0]) == 8);
    CHECK(mips_data_instruction(&cpu, 0, 0x3C048000)); /* LUI a0,8000 */
    CHECK(cpu.r[4] == 0xFFFFFFFF80000000ull);
    CHECK(mips_data_instruction(&cpu, 0, 0x24850001)); /* ADDIU a1,a0,1 */
    CHECK(cpu.r[5] == 0xFFFFFFFF80000001ull);
    CHECK(mips_data_instruction(&cpu, 0, 0x6486FFFF)); /* DADDIU a2,a0,-1 */
    CHECK(cpu.r[6] == 0xFFFFFFFF7FFFFFFFull);
    cpu.r[4] = 0x80001000; cpu.r[5] = 0x1122334455667788ull;
    CHECK(mips_data_instruction(&cpu, 0, 0xFC850000)); /* SD a1,0(a0) */
    CHECK(mips_read32(&cpu, 0x80001000) == 0x11223344 && mips_read32(&cpu, 0x80001004) == 0x55667788);
    CHECK(mips_data_instruction(&cpu, 0, 0xDC860000)); /* LD a2,0(a0) */
    CHECK(cpu.r[6] == cpu.r[5]);
    cpu.r[4] = 0xFFFFFFFFFFFFFFFEull;
    CHECK(mips_data_instruction(&cpu, 0, 0x2C89FFFF)); CHECK(cpu.r[9] == 1); /* SLTIU a0,-1 */
    cpu.r[4] = 0x80002000; mips_write8(&cpu, cpu.r[4], 0x80);
    CHECK(mips_data_instruction(&cpu, 0, 0x80850000)); CHECK(cpu.r[5] == 0xFFFFFFFFFFFFFF80ull);
    CHECK(mips_data_instruction(&cpu, 0, 0x90850000)); CHECK(cpu.r[5] == 128);
    cpu.r[14] = 0xFFFFFFFFFFFFFFFFull; cpu.r[15] = 2;
    CHECK(mips_data_instruction(&cpu, 0, 0x01CF001C)); /* DMULT t6,t7 */
    CHECK(cpu.hi == 0xFFFFFFFFFFFFFFFFull && cpu.lo == 0xFFFFFFFFFFFFFFFEull);
    CHECK(mips_data_instruction(&cpu, 0, 0x01CF001D)); /* DMULTU t6,t7 */
    CHECK(cpu.hi == 1 && cpu.lo == 0xFFFFFFFFFFFFFFFEull);
    cpu.r[14] = 0xFFFFFFFFFFFFFFFFull; cpu.r[15] = 0xFFFFFFFFFFFFFFFFull;
    CHECK(mips_data_instruction(&cpu, 0, 0x01CF001D));
    CHECK(cpu.hi == 0xFFFFFFFFFFFFFFFEull && cpu.lo == 1);
    cpu.r[14] = 7; cpu.r[15] = 3;
    CHECK(mips_data_instruction(&cpu, 0, 0x01CF001E)); /* DDIV t6,t7 */
    CHECK(cpu.lo == 2 && cpu.hi == 1);
    CHECK(mips_data_instruction(&cpu, 0, 0x01CF001F)); /* DDIVU t6,t7 */
    CHECK(cpu.lo == 2 && cpu.hi == 1);
    cpu.r[14] = 0xFFFFFFFFFFFFFFFFull; cpu.r[15] = 0;
    CHECK(mips_data_instruction(&cpu, 0, 0x01CF001E));
    CHECK(cpu.lo == 1 && cpu.hi == 0xFFFFFFFFFFFFFFFFull);
    return 0;
}
''')


def test_n64_branch_likely_annuls_delay_slot_even_when_target_equals_fallthrough(run_native, tmp_path):
    run_native(n64_source(tmp_path, [0x50200001, 0x24020009, 0x00000008, 0]) + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu); cpu.r[1] = 1;
    CHECK(recomp_mips_dispatch(&cpu, 0x80000400) == 0x80000408 && cpu.r[2] == 0);
    cpu.r[1] = 0; CHECK(recomp_mips_dispatch(&cpu, 0x80000400) == 0x80000408 && cpu.r[2] == 9);
    cpu.r[2] = 0; cpu.r[1] = 1;
    CHECK(mips_cpu_step(&cpu, 0x80000400) == 0x80000408 && cpu.r[2] == 0);
    cpu.r[1] = 0; CHECK(mips_cpu_step(&cpu, 0x80000400) == 0x80000408 && cpu.r[2] == 9);
    return 0;
}
''')


def test_n64_self_modified_and_indirect_ram_code_uses_fallback(run_native, tmp_path):
    run_native(n64_source(tmp_path, [0x24020001, 0x00000008, 0]) + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    CHECK(recomp_mips_dispatch(&cpu, 0x80000400) == 0 && cpu.r[2] == 1 && cpu.fallback_steps == 0);
    mips_write32(&cpu, 0x80000400, 0x24020007); /* Replace AOT instruction with ADDIU v0,0,7. */
    CHECK(recomp_mips_dispatch(&cpu, 0x80000400) == 0x80000404 && cpu.r[2] == 7 && cpu.fallback_steps == 1);
    CHECK(recomp_mips_dispatch(&cpu, 0x80000404) == 0 && !cpu.fault);
    mips_write32(&cpu, 0x80003000, 0x2403002A); mips_write32(&cpu, 0x80003004, 0x00000008); mips_write32(&cpu, 0x80003008, 0);
    CHECK(recomp_mips_dispatch(&cpu, 0xA0003000) == 0xA0003004 && cpu.r[3] == 42);
    CHECK(recomp_mips_dispatch(&cpu, 0xA0003004) == 0 && !cpu.fault);
    CHECK(recomp_mips_dispatch(&cpu, 0xA4400000) == 0 && cpu.fault);
    return 0;
}
''')


def test_n64_pi_dma_preserves_cartridge_data_beyond_eight_mebibytes(run_native, tmp_path):
    path = tmp_path / "large.z64"
    create_n64_display_test_rom(str(path))
    tail_offset = 0x800040
    payload = bytes.fromhex("112233445566778899AABBCC")
    with path.open("r+b") as stream:
        stream.seek(tail_offset); stream.write(payload)
    source = lift_mips_rom_to_c(str(path), max_blocks=1).split("/* Main Entry & Win32 Presentation HAL */", 1)[0] + CHECK
    run_native(source + f'''
int main(void) {{
    static MipsCpuContext cpu; mips_init_context(&cpu);
    CHECK(sizeof(n64_cartridge) == {tail_offset + len(payload)});
    uint32_t raw;
    CHECK(mips_fetch(&cpu, 0x801003FC, &raw)); /* Last word copied by IPL3's 1 MiB load. */
    CHECK(!mips_fetch(&cpu, 0x80100400, &raw) && cpu.fault);
    cpu.fault = false;
    CHECK(mips_read32(&cpu, 0x10800040) == 0x11223344);
    mips_write32(&cpu, 0xA4600000, 0x300000); mips_write32(&cpu, 0xA4600004, 0x10800040);
    mips_write32(&cpu, 0xA460000C, 11);
    CHECK(mips_read32(&cpu, 0x80300000) == 0x11223344 && mips_read32(&cpu, 0x80300008) == 0x99AABBCC);
    CHECK(mips_fetch(&cpu, 0x80300000, &raw) && raw == 0x11223344); /* DMA also installs executable bytes. */
    CHECK(cpu.n64.dma_bytes == 12 && (mips_read32(&cpu, 0xA4300008) & 16));
    mips_write32(&cpu, 0xA4600010, 2); CHECK(!(mips_read32(&cpu, 0xA4300008) & 16));
    mips_write32(&cpu, 0xA4600000, 0x7FFFFF); mips_write32(&cpu, 0xA4600004, 0x10800040); mips_write32(&cpu, 0xA460000C, 11);
    CHECK(!cpu.fault && cpu.n64.dma_bytes == 24 && cpu.rdram[0x7FFFFF] == 0x11 && cpu.rdram[0] == 0x22); return 0;
}}
''')


def test_n64_pi_dma_open_bus_after_rom_and_bus_overflow(run_native, tmp_path):
    path = tmp_path / "pi-open-bus.z64"
    create_n64_display_test_rom(str(path))
    source = lift_mips_rom_to_c(str(path), max_blocks=1).split("/* Main Entry & Win32 Presentation HAL */", 1)[0] + CHECK
    run_native(source + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    mips_write32(&cpu, 0xA4600000, 0x3000);
    mips_write32(&cpu, 0xA4600004, 0x13400008);
    mips_write32(&cpu, 0xA460000C, 15);
    CHECK(!cpu.fault);
    CHECK(cpu.rdram[0x3000] == 0 && cpu.rdram[0x3001] == 8 && cpu.rdram[0x3002] == 0 && cpu.rdram[0x3003] == 8);
    CHECK(cpu.n64.dma_bytes == 16);
    mips_write32(&cpu, 0xA4600000, 0x007FFE00);
    mips_write32(&cpu, 0xA4600004, 0x10000000);
    mips_write32(&cpu, 0xA460000C, 0x3FF);
    CHECK(!cpu.fault && cpu.n64.dma_bytes == 1040);
    CHECK(cpu.loaded_ram[((0x007FFE00 / 4) >> 3)] && cpu.loaded_ram[0]);
    mips_write32(&cpu, 0xA4600004, 0x14000000);
    mips_write32(&cpu, 0xA460000C, 15);
    CHECK(cpu.fault);
    return 0;
}
''')


def test_n64_unsupported_instruction_fails_generated_executable(build_native, tmp_path):
    path = tmp_path / "unsupported.z64"
    create_n64_display_test_rom(str(path))
    data = bytearray(path.read_bytes())
    struct.pack_into(">I", data, 0x1000, 0x46400000)  # Unsupported COP1 format.
    path.write_bytes(data)
    exe = build_native(lift_mips_rom_to_c(str(path), max_blocks=1), host_window=True)
    result = subprocess.run([str(exe), "--headless"], capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
    assert "Unsupported N64 COP1 instruction 46400000 at 80000400" in result.stderr


def test_n64_vi_counter_progress_and_sparse_si_dma_failure(run_native, tmp_path):
    run_native(n64_source(tmp_path) + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    uint32_t pc = 0x80000400;
    for (unsigned i = 0; i < 64; i++) pc = recomp_mips_dispatch(&cpu, pc);
    CHECK(!cpu.fault && mips_read32(&cpu, 0xA4400010) != 0 && cpu.cop0[9] > 0);
    mips_write32(&cpu, 0xA4800010, 0x1FC00800); /* SI_PIF_ADDR_WR64B outside the PIF window. */
    CHECK(cpu.fault && mips_read32(&cpu, 0xA4800010) == 0x1FC00800);
    cpu.n64.mi[2] |= 2; cpu.n64.si[6] = 0x1000;
    mips_write32(&cpu, 0xA4800018, 0); CHECK(!(cpu.n64.mi[2] & 2) && !cpu.n64.si[6]);
    return 0;
}
''')


def test_n64_runtime_rejects_invalid_frames_and_output_path(build_native, tmp_path):
    path = tmp_path / "display.z64"
    create_n64_display_test_rom(str(path))
    exe = build_native(lift_mips_rom_to_c(str(path), max_blocks=4), host_window=True)
    for value in ("0", "-1", "36001", "abc"):
        result = subprocess.run([str(exe), "--headless", "--frames", value], capture_output=True, text=True, timeout=15)
        assert result.returncode == 2
    result = subprocess.run([str(exe), "--headless", "--framebuffer", str(tmp_path / "missing" / "out.ppm")], capture_output=True, text=True, timeout=15)
    assert result.returncode == 1
