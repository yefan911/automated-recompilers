"""Execute guest RDP/S2DEX commands and check the resulting guest pixels."""

from src.core.create_test_rom import create_n64_display_test_rom
from src.lifter.mips_lifter import lift_mips_rom_to_c


def graphics_source(tmp_path):
    path = tmp_path / "graphics.z64"
    create_n64_display_test_rom(str(path))
    return lift_mips_rom_to_c(str(path), max_blocks=4).split("/* Main Entry & Win32 Presentation HAL */", 1)[0] + r'''
#define CHECK(e) do { if (!(e)) { fprintf(stderr, "Check failed %d: %s\n", __LINE__, #e); return 1; } } while (0)
static void command(MipsCpuContext* cpu, unsigned address, uint32_t hi, uint32_t lo) {
    mips_write32(cpu, address, hi); mips_write32(cpu, address + 4, lo);
}
static void task_word(MipsCpuContext* cpu, unsigned index, uint32_t value) {
    unsigned offset = 0xFC0 + index * 4;
    for (unsigned i = 0; i < 4; i++) cpu->n64.dmem[offset + i] = (uint8_t)(value >> (24 - i * 8));
}
'''


def test_rdp_guest_fill_scissor_fullsync_and_real_framebuffer(run_native, tmp_path):
    run_native(graphics_source(tmp_path) + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    command(&cpu, 0x1000, 0xFF100003, 0x200000); /* RGBA16, 4 pixel stride */
    command(&cpu, 0x1008, 0xEF300000, 0); /* Fill cycle */
    command(&cpu, 0x1010, 0xED004004, 0x0000C00C); /* scissor [1,3)x[1,3) */
    command(&cpu, 0x1018, 0xF7000000, 0xF80107C1);
    command(&cpu, 0x1020, 0xF600C00C, 0);
    command(&cpu, 0x1028, 0xE9000000, 0);
    mips_write32(&cpu, 0xA4100000, 0x1000); mips_write32(&cpu, 0xA4100004, 0x1030);
    CHECK(!cpu.fault && cpu.n64.dp[2] == 0x1030 && (cpu.n64.mi[2] & 32));
    CHECK(mips_read16(&cpu, 0x80200000) == 0);
    CHECK(mips_read16(&cpu, 0x8020000A) == 0x07C1);
    CHECK(mips_read16(&cpu, 0x8020000C) == 0xF801);
    CHECK(mips_read16(&cpu, 0x8020001E) == 0 && cpu.n64.gfx.pixels == 4);
    return 0;
}
''')


def test_s2dex_background_texture_palette_segments_and_task_completion(run_native, tmp_path):
    run_native(graphics_source(tmp_path) + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    memcpy(cpu.rdram + 0x4000, "RSP Gfx ucode S2DEX 1.06", 24);
    command(&cpu, 0x1000, 0xFF100003, 0x200000);
    command(&cpu, 0x1008, 0xEF200000, 0); /* copy mode */
    command(&cpu, 0x1010, 0xBC000406, 0x5000); /* segment 1 */
    command(&cpu, 0x1018, 0x02000000, 0x01000000); /* background at segment1:0 */
    command(&cpu, 0x1020, 0xE9000000, 0); command(&cpu, 0x1028, 0xB8000000, 0);
    mips_write16(&cpu, 0x5002, 8); mips_write16(&cpu, 0x5006, 16); /* 2 source pixels,4 destination */
    mips_write16(&cpu, 0x500A, 4); mips_write16(&cpu, 0x500E, 4);
    mips_write32(&cpu, 0x5010, 0x6000); mips_write8(&cpu, 0x5016, 2); mips_write8(&cpu, 0x5017, 1); /* CI8 */
    mips_write8(&cpu, 0x6000, 3); mips_write8(&cpu, 0x6001, 4);
    cpu.n64.gfx.tlut[3] = 0xF801; cpu.n64.gfx.tlut[4] = 0x003F;
    task_word(&cpu, 0, 1); task_word(&cpu, 6, 0x4000); task_word(&cpu, 7, 24);
    task_word(&cpu, 12, 0x1000); task_word(&cpu, 13, 48);
    cpu.n64.sp[4] = 0x40; n64_run_rsp(&cpu);
    CHECK(!cpu.fault && cpu.n64.gfx.tasks == 1 && cpu.n64.gfx.pixels == 4);
    CHECK((cpu.n64.sp[4] & 0x203) == 0x203 && (cpu.n64.mi[2] & 33) == 33);
    CHECK(mips_read16(&cpu, 0x80200000) == 0xF801 && mips_read16(&cpu, 0x80200002) == 0x003F);
    CHECK(mips_read16(&cpu, 0x80200004) == 0xF801 && mips_read16(&cpu, 0x80200006) == 0x003F);
    return 0;
}
''')


def test_s2dex_sprite_tmem_load_flip_and_alpha_compare(run_native, tmp_path):
    run_native(graphics_source(tmp_path) + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    cpu.n64.gfx.color_width = 4; cpu.n64.gfx.color_size = 2; cpu.n64.gfx.color_address = 0x200000;
    cpu.n64.gfx.scissor_x1 = cpu.n64.gfx.scissor_y1 = 4; cpu.n64.gfx.mode_hi = 2 << 20; cpu.n64.gfx.mode_lo = 1;
    /* uObjTxtrBlock transfers one 64-bit word of authentic texture bytes. */
    mips_write32(&cpu, 0x5000, 0x1033); mips_write32(&cpu, 0x5004, 0x6000);
    mips_write32(&cpu, 0x5010, 1); mips_write32(&cpu, 0x5014, 0xFFFFFFFF);
    mips_write16(&cpu, 0x6000, 0xF801); mips_write16(&cpu, 0x6002, 0x07C1);
    mips_write16(&cpu, 0x6004, 0x003E); /* blue texel has zero alpha */
    n64_s2dex_load(&cpu, 0x5000);
    mips_write16(&cpu, 0x5102, 1024); mips_write16(&cpu, 0x5104, 96);
    mips_write16(&cpu, 0x510A, 1024); mips_write16(&cpu, 0x510C, 32);
    mips_write16(&cpu, 0x5110, 1); mips_write8(&cpu, 0x5115, 2); mips_write8(&cpu, 0x5117, 1);
    n64_s2dex_object(&cpu, 0x5100, 0);
    CHECK(!cpu.fault && cpu.n64.gfx.pixels == 2);
    CHECK(mips_read16(&cpu, 0x80200000) == 0 && mips_read16(&cpu, 0x80200002) == 0x07C1);
    CHECK(mips_read16(&cpu, 0x80200004) == 0xF801);
    return 0;
}
''')


def test_unsupported_and_cyclic_display_lists_fail_explicitly(run_native, tmp_path):
    run_native(graphics_source(tmp_path) + r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    command(&cpu, 0x1000, 0x77000000, 0); n64_gfx_list(&cpu, 0x1000, true); CHECK(cpu.fault);
    cpu.fault = false; command(&cpu, 0x1000, 0x06010000, 0x1000);
    n64_gfx_list(&cpu, 0x1000, true); CHECK(cpu.fault); return 0;
}
''')
