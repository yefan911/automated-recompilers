"""Execute 65816 fallback, real PPU transfers, and native framebuffer output."""

import struct
import subprocess
import wave

from src.core.create_test_rom import create_snes_test_rom
from src.lifter.snes_lifter import lift_snes_rom_to_c
from tests.test_snes_semantics import runtime_prefix


def display_rom(path):
    create_snes_test_rom(str(path))
    rom = bytearray(path.read_bytes())
    code = bytearray([0x78])

    def write(reg, val):
        code.extend((0xA9, val, 0x8D, reg & 255, reg >> 8))

    for reg, val in ((0x2100, 0x80), (0x2105, 0), (0x2107, 4), (0x210B, 0),
                     (0x212C, 1), (0x2115, 0x80), (0x2116, 0), (0x2117, 0)):
        write(reg, val)
    for _ in range(8):
        write(0x2118, 0xAA)
        write(0x2119, 0)
    write(0x2121, 0)
    for value in (0, 0x7C, 0x1F, 0):
        write(0x2122, value)
    write(0x2100, 15)
    loop = 0x8000 + len(code)
    code.extend((0x4C, loop & 255, loop >> 8))
    rom[:len(code)] = code
    path.write_bytes(rom)


def test_native_snes_homebrew_planar_framebuffer_and_frame_options(build_native, tmp_path):
    path = tmp_path / "display.sfc"
    display_rom(path)
    exe = build_native(lift_snes_rom_to_c(str(path)), host_window=True)
    image = tmp_path / "frame.ppm"
    sound = tmp_path / "silent.wav"
    result = subprocess.run([str(exe), "--headless", "--frames", "2", "--framebuffer", str(image),
                             "--mute", "--audio", str(sound)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    with wave.open(str(sound)) as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (2, 2, 32000)
        assert 1064 <= audio.getnframes() <= 1066
        assert audio.readframes(audio.getnframes()) == bytes(audio.getnframes() * 4)
    header = b"P6\n256 224\n255\n"
    output = image.read_bytes()
    assert output.startswith(header)
    assert output[len(header):] == bytes((255, 0, 0, 0, 0, 255)) * (128 * 224)
    for args in (("--frames", "0"), ("--frames", "-1"), ("--frames", "x"), ("--frames", "36001"), ("--framebuffer",)):
        result = subprocess.run([str(exe), *args], capture_output=True, text=True, timeout=15)
        assert result.returncode == 2
    result = subprocess.run([str(exe), "--headless", "--framebuffer", str(tmp_path / "missing" / "frame.ppm")], capture_output=True, text=True, timeout=15)
    assert result.returncode == 1


def test_plp_restored_width_changes_immediate_length_and_store(run_native, tmp_path):
    source = runtime_prefix(tmp_path, bytes.fromhex("28 A93412 8D0002 DB"))
    source += r'''
int main(void) {
    static SnesCpuContext cpu; snes_init_context(&cpu); cpu.e=false; cpu.p=0x30;
    snes_push8(&cpu,0); uint32_t pc=0x8000;
    for(unsigned i=0;i<20 && pc;i++) pc=recomp_snes_dispatch(&cpu,pc);
    CHECK(!pc && !cpu.fault && cpu.stopped && cpu.a==0x1234);
    CHECK(snes_read16(&cpu,0x200)==0x1234 && cpu.fallback_steps>0 && cpu.sp==0x1FF);
    return 0;
}
'''
    run_native(source)


def test_runtime_width_at_join_and_ram_code(run_native, tmp_path):
    source = runtime_prefix(tmp_path, bytes.fromhex("A2EFBE DB"))
    source += r'''
int main(void) {
    static SnesCpuContext cpu; snes_init_context(&cpu); cpu.e=false; cpu.p=0;
    uint32_t pc=recomp_snes_dispatch(&cpu,0x8000);
    CHECK(pc==0x8003 && cpu.x==0xBEEF);
    cpu.p=0x30; cpu.stopped=false;
    const uint8_t code[]={0xA9,0x77,0x8D,0x10,0,0xDB};
    for(unsigned i=0;i<sizeof(code);i++)snes_write8(&cpu,0x7E2000+i,code[i]);
    pc=0x7E2000;
    for(unsigned i=0;i<10 && pc;i++)pc=recomp_snes_dispatch(&cpu,pc);
    CHECK(!pc && cpu.stopped && !cpu.fault && snes_read8(&cpu,0x10)==0x77);
    return 0;
}
'''
    run_native(source)


def test_dma_a_bus_bank_wrap_mode1_vram_and_address_remap(run_native, tmp_path):
    source = runtime_prefix(tmp_path)
    source += r'''
int main(void) {
    static SnesCpuContext cpu; snes_init_context(&cpu);
    for(unsigned i=0;i<32;i++)snes_write8(&cpu,0x7E0000|((0xFFF0+i)&65535),(uint8_t)(i+1));
    snes_write8(&cpu,0x2115,0x80); snes_write8(&cpu,0x2116,0); snes_write8(&cpu,0x2117,0);
    snes_write8(&cpu,0x4300,1); snes_write8(&cpu,0x4301,0x18);
    snes_write8(&cpu,0x4302,0xF0); snes_write8(&cpu,0x4303,0xFF); snes_write8(&cpu,0x4304,0x7E);
    snes_write8(&cpu,0x4305,32); snes_write8(&cpu,0x4306,0); snes_write8(&cpu,0x420B,1);
    for(unsigned i=0;i<32;i++)CHECK(cpu.vram[i]==i+1);
    CHECK(cpu.vram_addr==16 && snes_read16(&cpu,0x4302)==0x10 && snes_read16(&cpu,0x4305)==0);
    CHECK(!cpu.dma_active && cpu.cycles==256);
    snes_write8(&cpu,0x2115,0x84); snes_write8(&cpu,0x2116,1); snes_write8(&cpu,0x2117,0);
    snes_write8(&cpu,0x2118,0xAA); snes_write8(&cpu,0x2119,0xBB);
    CHECK(cpu.vram[16]==0xAA && cpu.vram[17]==0xBB && cpu.vram_addr==2);
    return 0;
}
'''
    run_native(source)


def test_block_move_preserves_rom_assets_in_wram(run_native, tmp_path):
    source = runtime_prefix(tmp_path, extras=((0x20, bytes((0x7F, 0x81, 0x42))),))
    source += r'''
int main(void) {
    static SnesCpuContext cpu; snes_init_context(&cpu); cpu.e=false; cpu.p=0;
    cpu.a=2; cpu.x=0x8020; cpu.y=0x4000;
    snes_write8(&cpu,0x7E2000,0x54); snes_write8(&cpu,0x7E2001,0x7E); snes_write8(&cpu,0x7E2002,0);
    uint32_t pc=0x7E2000;
    for(unsigned i=0;i<3;i++)pc=snes_cpu_step(&cpu,pc);
    CHECK(pc==0x7E2003 && cpu.db==0x7E && cpu.a==65535 && cpu.x==0x8023 && cpu.y==0x4003);
    CHECK(snes_read8(&cpu,0x7E4000)==0x7F && snes_read8(&cpu,0x7E4001)==0x81 && snes_read8(&cpu,0x7E4002)==0x42);
    return 0;
}
'''
    run_native(source)


def test_vblank_nmi_stack_and_rti_restore(run_native, tmp_path):
    source = runtime_prefix(tmp_path, extras=((0x100, b"\x40"), (0x7FFA, struct.pack("<H", 0x8100))))
    source += r'''
int main(void) {
    static SnesCpuContext cpu; snes_init_context(&cpu);
    snes_write8(&cpu,0x4200,0x80);cpu.cycles=225*1364;cpu.last_line=224;
    uint32_t pc=snes_advance(&cpu,0x8000);
    CHECK(pc==0x8000 && cpu.sp==0x1FF && cpu.p==0x34 && !cpu.fault);
    CHECK(snes_read8(&cpu,0x4210)==0x82 && snes_read8(&cpu,0x4210)==2);
    return 0;
}
'''
    run_native(source)


def test_planar_4bpp_sprite_priority_and_forced_blank(run_native, tmp_path):
    source = runtime_prefix(tmp_path)
    source += r'''
int main(void) {
    static SnesCpuContext cpu;snes_init_context(&cpu);
    cpu.io[0x2100]=15;cpu.io[0x2105]=1;cpu.io[0x212C]=1;cpu.io[0x2107]=4;
    cpu.cgram[2]=31;cpu.cgram[4]=0;cpu.cgram[5]=0x7C;
    cpu.vram[0]=0x80;cpu.vram[1]=0x40; /* First pixels: indices1 red,2 blue. */
    update_snes_screen(&cpu);CHECK(snes_screen_buffer[0]==0xFF0000 && snes_screen_buffer[1]==0x0000FF);
    cpu.io[0x212C]|=16;cpu.io[0x2101]=1; /* OBJ chars at VRAM $4000. */
    for(unsigned obj=0;obj<128;obj++)cpu.oam[obj*4+1]=240;
    cpu.oam[1]=0;cpu.oam[3]=0x30;cpu.vram[0x4000]=0x80;cpu.cgram[258]=0;cpu.cgram[259]=0x7C;
    update_snes_screen(&cpu);CHECK(snes_screen_buffer[0]==0x0000FF);
    cpu.io[0x2100]=0x80;update_snes_screen(&cpu);CHECK(snes_screen_buffer[0]==0);
    return 0;
}
'''
    run_native(source)


def test_long_word_load_store_crosses_bank_and_serial_joypad_order(run_native, tmp_path):
    source = runtime_prefix(tmp_path, bytes.fromhex("AF FFFF7E 8F FFFF7E DB"))
    source += r'''
int main(void) {
    static SnesCpuContext cpu;snes_init_context(&cpu);cpu.e=false;cpu.p=0;
    snes_write8(&cpu,0x7EFFFF,0x34);snes_write8(&cpu,0x7F0000,0x12);snes_write8(&cpu,0x7E0000,0xAA);
    uint32_t pc=recomp_snes_dispatch(&cpu,0x8000);CHECK(cpu.a==0x1234 && pc==0x8004);
    cpu.a=0xBEEF;pc=recomp_snes_dispatch(&cpu,pc);
    CHECK(snes_read8(&cpu,0x7EFFFF)==0xEF && snes_read8(&cpu,0x7F0000)==0xBE && snes_read8(&cpu,0x7E0000)==0xAA);
    cpu.joypad1[0]=0x80;cpu.joypad1[1]=0x81; /* B, right, A. */
    CHECK(snes_read16(&cpu,0x4218)==0x8180);
    snes_write8(&cpu,0x4016,1);CHECK(snes_read8(&cpu,0x4016)==1 && snes_read8(&cpu,0x4016)==1);
    snes_write8(&cpu,0x4016,0);
    for(unsigned i=0;i<16;i++)CHECK(snes_read8(&cpu,0x4016)==((0x8180>>(15-i))&1));
    CHECK(snes_read8(&cpu,0x4016)==1);
    return 0;
}
'''
    run_native(source)


def test_cartridge_declared_sram_size_and_bank_mirrors(run_native, tmp_path):
    source = runtime_prefix(tmp_path, extras=((0x7FD8, b"\x03"),))
    source += r'''
int main(void) {
    static SnesCpuContext cpu;snes_init_context(&cpu);
    CHECK(SNES_SRAM_SIZE==8192);
    snes_write8(&cpu,0x700123,0x45);
    CHECK(snes_read8(&cpu,0x702123)==0x45 && snes_read8(&cpu,0x710123)==0x45 && snes_read8(&cpu,0xF02123)==0x45);
    snes_write8(&cpu,0x712123,0xAB);CHECK(snes_read8(&cpu,0x700123)==0xAB);
    return 0;
}
'''
    run_native(source)


def test_pal_region_status_and_frame_timing_match_cartridge(run_native, tmp_path):
    source = runtime_prefix(tmp_path, extras=((0x7FD9, b"\x02"),))
    source += r'''
int main(void) {
    static SnesCpuContext cpu;snes_init_context(&cpu);
    CHECK(SNES_PAL==1 && SNES_SCANLINES==312 && SNES_FRAME_CYCLES==425568);
    CHECK(snes_read8(&cpu,0x213F)==0x13 && snes_read8(&cpu,0x213E)==1);
    CHECK(snes_read8(&cpu,0x80213F)==0x13);
    cpu.cycles=280*1364;CHECK(snes_read8(&cpu,0x4212)&0x80);
    cpu.cycles=312*1364;CHECK(!(snes_read8(&cpu,0x4212)&0x80));
    return 0;
}
'''
    run_native(source)


def test_fallback_index_comparisons_select_register_and_width(run_native, tmp_path):
    run_native(runtime_prefix(tmp_path) + r'''
int main(void) {
    static SnesCpuContext cpu; snes_init_context(&cpu);
    cpu.e = false; cpu.x = 0x3456; cpu.y = 0x7856; cpu.p = 0;
    snes_write16(&cpu, 0x20, cpu.x);
    cpu.ram[1] = 0x20;
    for (unsigned i = 0; i < 4; i++) {
        cpu.ram[0] = (uint8_t)(0xC4 | ((i & 1) << 3) | ((i & 2) << 4));
        CHECK(snes_cpu_step(&cpu, 0x7E0000) == 0x7E0002 + (i & 1));
        CHECK((cpu.p & 3) == (i < 2 ? 1 : 3));
    }
    cpu.p = 0x30; cpu.x = 0x56; cpu.y = 0x78;
    CHECK(snes_cpu_step(&cpu, 0x7E0000) == 0x7E0003 && (cpu.p & 3) == 3);
    return 0;
}
''')


def test_spc_uploaded_program_waits_for_cpu_and_echoes_payload(run_native, tmp_path):
    run_native(runtime_prefix(tmp_path) + r'''
int main(void) {
    static SnesCpuContext cpu; snes_init_context(&cpu);
    /* Clear input, send YA, wait for matching reply, echo port 1 to port 0. */
    const uint8_t program[] = {0x8F,0x30,0xF1, 0xE8,0x34, 0x8D,0x12, 0xDA,0xF6,
        0x5A,0xF6, 0xD0,0xFC, 0xE4,0xF5, 0xC4,0xF4, 0xFF};
    snes_write16(&cpu,0x2142,0x320); snes_write16(&cpu,0x2140,0x01CC);
    CHECK(snes_read8(&cpu,0x2140)==0xCC);
    for (unsigned i=0; i<sizeof(program); i++) {
        snes_write16(&cpu,0x2140,(program[i]<<8)|i); CHECK(snes_read8(&cpu,0x2140)==i);
    }
    snes_write16(&cpu,0x2140,sizeof(program)+1);
    CHECK(snes_read8(&cpu,0x2140)==sizeof(program)+1 && !cpu.spc_steps);
    cpu.cycles += 5000;
    CHECK(snes_read16(&cpu,0x2142)==0x1234 && !cpu.spc_halted && !cpu.fault);
    CHECK(cpu.spc_to_apu[2]==0 && cpu.spc_to_apu[3]==0);
    snes_write8(&cpu,0x2141,0xAF); snes_write16(&cpu,0x2142,0x1234);
    cpu.cycles += 5000;
    CHECK(snes_read8(&cpu,0x2140)==0xAF && cpu.spc_halted && !cpu.fault);
    CHECK(cpu.spc_uploaded==sizeof(program));
    return 0;
}
''')


def test_spc_bit_addressing_timer_and_unknown_instruction(run_native, tmp_path):
    result = run_native(runtime_prefix(tmp_path) + r'''
int main(void) {
    static SnesCpuContext cpu; snes_init_context(&cpu);
    /* SETC; MOV1 $1234.6,C; NOT1 $1234.0; MOV1 C,$1234.0; STOP */
    const uint8_t program[] = {0x80,0xCA,0x34,0xD2,0xEA,0x34,0x12,0xAA,0x34,0x12,0xFF};
    memcpy(cpu.spc_ram+0x300,program,sizeof(program)); cpu.spc_pc=0x300;
    cpu.spc_ram[0x1234]=3; cpu.cycles=10000;
    spc_write(&cpu,0xFC,1); spc_write(&cpu,0xF1,4);
    snes_spc_run(&cpu);
    CHECK(cpu.spc_ram[0x1234]==0x42 && !(cpu.spc_psw&1) && cpu.spc_halted && !cpu.fault);
    CHECK(spc_read(&cpu,0xFF)==0); /* stopped before first timer edge */
    cpu.spc_halted=false; cpu.spc_ram[cpu.spc_pc+3]=0xFF; snes_spc_run(&cpu);
    CHECK(spc_read(&cpu,0xFF)==1 && spc_read(&cpu,0xFF)==0);
    cpu.spc_halted=false; cpu.spc_ram[cpu.spc_pc]=0x0F; snes_spc_run(&cpu);
    CHECK(cpu.fault); return 0;
}
''')
    assert 'Unsupported SPC700 instruction 0F' in result.stderr


def test_snes_brr_wrap_stereo_loop_release_and_endx(run_native, tmp_path):
    run_native(runtime_prefix(tmp_path) + r'''
int main(void) {
    static SnesCpuContext cpu; snes_init_context(&cpu);
    uint8_t* d = cpu.spc_dsp; SnesAudio* s = &cpu.sound;
    d[0x5D]=0xFF; d[4]=64; /* directory wraps to zero */
    cpu.spc_ram[0]=0xFC; cpu.spc_ram[1]=0xFF; cpu.spc_ram[3]=1;
    cpu.spc_ram[0xFFFC]=0xC3; cpu.spc_ram[0xFFFD]=0x18;
    cpu.spc_ram[0x100]=0xB1; cpu.spc_ram[0x101]=0x21;
    d[0]=127; d[1]=0xC0; d[3]=16; d[7]=127; d[12]=d[28]=127;
    spc_write(&cpu,0xF2,0x4C); spc_write(&cpu,0xF3,1);
    snes_dsp_sample(&cpu);
    CHECK(s->voice[0].pcm[0]==4096 && s->voice[0].pcm[1]==-32768);
    CHECK(s->audio_buffer[0]>0 && s->audio_buffer[1]<0 && d[8]==127 && d[9]);
    for (int i=1; i<=16; i++) snes_dsp_sample(&cpu);
    CHECK(d[0x7C]==1 && s->voice[0].addr==0x109 && s->voice[0].pcm[0]==4096);
    snes_dsp_write(&cpu,0x7C,0xFF); CHECK(!d[0x7C]);
    for (int i=0; i<16; i++) snes_dsp_sample(&cpu);
    CHECK(d[0x7C]==1 && !s->voice[0].stage && !d[8] && !d[9]);
    d[3]=0; d[5]=0x8F; d[6]=0xE0; d[0x6C]=64;
    snes_dsp_write(&cpu,0x4C,1); snes_dsp_sample(&cpu);
    CHECK(!d[0x7C] && d[8]==64 && !s->audio_buffer[66] && !s->audio_buffer[67]);
    d[0x5C]=1; for(int i=0;i<128;i++) snes_dsp_sample(&cpu);
    CHECK(!s->voice[0].stage && !d[8]); return 0;
}
''')


def test_apu_port_directions_and_ipl_sound_asset_upload(run_native, tmp_path):
    source = runtime_prefix(tmp_path)
    source += r'''
int main(void) {
    static SnesCpuContext cpu;snes_init_context(&cpu);
    snes_write16(&cpu,0x2140,0);snes_write16(&cpu,0x2142,0);
    CHECK(snes_read16(&cpu,0x2140)==0xBBAA); /* CPU output clear cannot clear APU bootstrap input. */
    snes_write16(&cpu,0x2142,0x0200);snes_write8(&cpu,0x2141,1);snes_write8(&cpu,0x2140,0xCC);
    CHECK(snes_read8(&cpu,0x2140)==0xCC && cpu.spc_transfer);
    snes_write16(&cpu,0x2140,0x7F00);CHECK(snes_read8(&cpu,0x2140)==0);
    snes_write16(&cpu,0x2140,0x8101);CHECK(snes_read8(&cpu,0x2140)==1);
    CHECK(cpu.spc_ram[0x200]==0x7F && cpu.spc_ram[0x201]==0x81 && cpu.spc_uploaded==2);
    snes_write8(&cpu,0x2141,0);snes_write16(&cpu,0x2142,0x0200);snes_write8(&cpu,0x2140,3);
    CHECK(snes_read8(&cpu,0x2140)==3 && cpu.spc_loaded && !cpu.spc_transfer);
    return 0;
}
'''
    run_native(source)
