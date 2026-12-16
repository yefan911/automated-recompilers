"""Execute generated GBA code and verify actual PCM and decoded asset bytes."""

import struct
import subprocess
import wave

import pytest

from src.lifter.arm_lifter import lift_rom_to_c
from tests.test_gba_hybrid_runtime import runtime


def test_direct_sound_dma_fifo_stereo_and_wav(run_native, tmp_path):
    source = runtime(tmp_path) + r'''
int main(void) {
    static ArmCpuContext cpu;
    CHECK(gba_audio_open(&cpu, "sound.wav", false));
    mem_write16(&cpu, 0x04000084, 0x80);
    mem_write16(&cpu, 0x04000082, 0x2384); /* A: stereo/full, B: left/half, both timer 0. */
    for (unsigned i = 0; i < 64; i++) mem_write8(&cpu, 0x02000100 + i, (uint8_t)(i + 10));
    mem_write32(&cpu, 0x040000BC, 0x02000101); /* DMA1 aligns its word source. */
    mem_write32(&cpu, 0x040000C0, 0x040000A0);
    mem_write16(&cpu, 0x040000C4, 300); /* FIFO mode must ignore this transfer count. */
    mem_write16(&cpu, 0x040000C6, 0xB600); /* Repeat, word, special; destination forced fixed. */
    for (unsigned i = 0; i < 32; i++) mem_write8(&cpu, 0x040000A4, 0xF0);
    mem_write16(&cpu, 0x04000100, 0xFE00); mem_write16(&cpu, 0x04000102, 0x80);
    cpu.cycles = 512; gba_sync_hardware(&cpu);
    CHECK(cpu.fifo_count[0] == 16 && cpu.fifo_count[1] == 31);
    CHECK(cpu.dma_src[1] == 0x02000110 && cpu.dma_dst[1] == 0x040000A0);
    CHECK(cpu.audio_buffer[0] == -2048 && cpu.audio_buffer[1] == 0);
    cpu.cycles = 1024; gba_sync_hardware(&cpu);
    CHECK(cpu.fifo_sample[0] == 10 && cpu.fifo_count[0] == 31);
    CHECK(cpu.audio_buffer[2] == 512 && cpu.audio_buffer[3] == 2560);
    CHECK(cpu.dma_src[1] == 0x02000120); /* One 16-byte refill at the low watermark. */
    CHECK(mem_read16(&cpu, 0x04000100) == 0xFE00); /* Reloaded counter, not a wrapping free counter. */
    mem_write8(&cpu, 0x04000083, 0xAB); /* Reset both FIFOs; reset strobes read back clear. */
    CHECK(!cpu.fifo_count[0] && !cpu.fifo_count[1] && mem_read8(&cpu, 0x04000083) == 0x23);
    mem_write16(&cpu, 0x04000102, 0);
    cpu.cycles = 1536; gba_sync_hardware(&cpu);
    CHECK(cpu.audio_buffer[4] == 0 && cpu.audio_buffer[5] == 0);
    CHECK(gba_audio_close(&cpu) && cpu.audio_samples == 3);
    return 0;
}
'''
    # run_native executes in the workspace; use an absolute temporary output path.
    source = source.replace('"sound.wav"', '"' + (tmp_path / "sound.wav").as_posix() + '"')
    run_native(source)
    with wave.open(str(tmp_path / "sound.wav"), "rb") as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()) == (2, 2, 32768, 3)
        assert struct.unpack("<6h", wav.readframes(3)) == (-2048, 0, 512, 2560, 0, 0)


def test_timers_cascade_irq_reload_prescale_and_disable(run_native, tmp_path):
    run_native(runtime(tmp_path) + r'''
int main(void) {
    static ArmCpuContext cpu;
    mem_write16(&cpu, 0x04000100, 0xFFFC); mem_write16(&cpu, 0x04000102, 0xC0);
    mem_write16(&cpu, 0x04000104, 0xFFFE); mem_write16(&cpu, 0x04000106, 0xC4);
    cpu.cycles = 12; gba_sync_hardware(&cpu);
    CHECK(mem_read16(&cpu, 0x04000100) == 0xFFFC && mem_read16(&cpu, 0x04000104) == 0xFFFF);
    CHECK((mem_read16(&cpu, 0x04000202) & 0x18) == 0x18);
    mem_write16(&cpu, 0x04000100, 0xFFF0); /* Running reload writes do not overwrite current counter. */
    CHECK(mem_read16(&cpu, 0x04000100) == 0xFFFC);
    cpu.cycles = 16; gba_sync_hardware(&cpu); CHECK(mem_read16(&cpu, 0x04000100) == 0xFFF0);
    mem_write16(&cpu, 0x04000102, 0); cpu.cycles = 1000; gba_sync_hardware(&cpu);
    CHECK(mem_read16(&cpu, 0x04000100) == 0xFFF0);
    mem_write16(&cpu, 0x04000102, 0x81); cpu.cycles = 1063; gba_sync_hardware(&cpu);
    CHECK(mem_read16(&cpu, 0x04000100) == 0xFFF0);
    cpu.cycles = 1064; gba_sync_hardware(&cpu); CHECK(mem_read16(&cpu, 0x04000100) == 0xFFF1);
    return 0;
}
''')


def test_psg_square_wave_noise_and_master_disable(run_native, tmp_path):
    run_native(runtime(tmp_path) + r'''
int main(void) {
    static ArmCpuContext cpu;
    CHECK(gba_audio_open(&cpu, "PSG_PATH", false));
    mem_write16(&cpu, 0x04000084, 0x80);
    mem_write16(&cpu, 0x04000080, 0xFF77); mem_write16(&cpu, 0x04000082, 2);
    mem_write16(&cpu, 0x04000068, 0xF080); mem_write16(&cpu, 0x0400006C, 0x87C0);
    CHECK(mem_read8(&cpu, 0x04000084) == 0x82);
    cpu.cycles = 8192; gba_sync_hardware(&cpu);
    CHECK(cpu.audio_nonzero == cpu.audio_samples && cpu.audio_nonzero > 0);
    bool positive = false, negative = false;
    for (unsigned i = 0; i < cpu.audio_used; i++) { positive |= cpu.audio_buffer[i * 2] > 0; negative |= cpu.audio_buffer[i * 2] < 0; }
    CHECK(positive && negative);
    mem_write16(&cpu, 0x04000084, 0); CHECK(mem_read8(&cpu, 0x04000084) == 0);
    uint64_t nonzero = cpu.audio_nonzero;
    cpu.cycles += 512; gba_sync_hardware(&cpu); CHECK(cpu.audio_nonzero == nonzero);
    mem_write16(&cpu, 0x04000084, 0x80);
    mem_write16(&cpu, 0x04000080, 0xCC77); mem_write16(&cpu, 0x04000082, 2);
    mem_write16(&cpu, 0x04000070, 0x80); /* Bank zero plays; bank one writable when active. */
    for (unsigned i = 0; i < 16; i++) mem_write8(&cpu, 0x04000090 + i, i & 1 ? 0xF0 : 0x0F);
    mem_write16(&cpu, 0x04000072, 0x2000); mem_write16(&cpu, 0x04000074, 0x87C0);
    mem_write16(&cpu, 0x04000078, 0xF000); mem_write16(&cpu, 0x0400007C, 0x8001);
    CHECK((mem_read8(&cpu, 0x04000084) & 12) == 12);
    cpu.cycles += 8192; gba_sync_hardware(&cpu); CHECK(cpu.audio_nonzero > nonzero);
    CHECK(gba_audio_close(&cpu)); return 0;
}
'''.replace("PSG_PATH", (tmp_path / "psg.wav").as_posix()))


@pytest.mark.parametrize("swi,packed,expected", [
    (0x11, bytes.fromhex("10090000 10 41 42 43 3002"), b"ABCABCABC"),
    (0x12, bytes.fromhex("10090000 10 41 42 43 3002"), b"ABCABCABC"),
    (0x14, bytes.fromhex("30070000 8241 014243"), b"AAAAABC"),
    (0x15, bytes.fromhex("30070000 8241 014243"), b"AAAAABC"),
    (0x13, bytes.fromhex("28040000 01C04142 0000000050"), b"ABAB"),
    (0x13, bytes.fromhex("24020000 01C00A0B 0000000050"), bytes.fromhex("BABA")),
    (0x16, bytes.fromhex("80040000 0102FF03"), bytes((1, 3, 2, 5))),
    (0x17, bytes.fromhex("80040000 0102FF03"), bytes((1, 3, 2, 5))),
    (0x18, bytes.fromhex("81060000 FFFF02000200"), bytes.fromhex("FFFF01000300")),
])
def test_bios_asset_decoders_preserve_expected_bytes(run_native, tmp_path, swi, packed, expected):
    init = ",".join(str(b) for b in packed)
    want = ",".join(str(b) for b in expected)
    dest = 0x06000000 if swi in (0x12, 0x15, 0x17) else 0x02000100
    run_native(runtime(tmp_path) + f'''
int main(void) {{
    static ArmCpuContext cpu;
    const uint8_t packed[] = {{{init}}}, expected[] = {{{want}}};
    for (unsigned i = 0; i < sizeof(packed); i++) mem_write8(&cpu, 0x02000000 + i, packed[i]);
    cpu.r[0] = 0x02000000; cpu.r[1] = 0x{dest:08X};
    gba_bios_swi(&cpu, {swi}); CHECK(!cpu.fault);
    for (unsigned i = 0; i < sizeof(expected); i++) CHECK(mem_read8(&cpu, cpu.r[1] + i) == expected[i]);
    return 0;
}}
''')


def test_asset_decode_rejects_bad_backreference_without_partial_writes(run_native, tmp_path):
    run_native(runtime(tmp_path) + r'''
int main(void) {
    static ArmCpuContext cpu;
    mem_write32(&cpu, 0x02000000, 0x00000410);
    mem_write32(&cpu, 0x02000004, 0x00000080); /* Backreference before any output. */
    mem_write32(&cpu, 0x06000000, 0xAABBCCDD);
    cpu.r[0] = 0x02000000; cpu.r[1] = 0x06000000; gba_bios_swi(&cpu, 0x12);
    CHECK(cpu.fault && mem_read32(&cpu, 0x06000000) == 0xAABBCCDD);
    return 0;
}
''')


def test_cpu_fast_set_rounds_to_eight_aligned_words(run_native, tmp_path):
    run_native(runtime(tmp_path) + r'''
int main(void) {
    static ArmCpuContext cpu;
    for (unsigned i = 0; i < 8; i++) mem_write32(&cpu, 0x02000000 + i*4, 0x12340000 + i);
    cpu.r[0] = 0x02000001; cpu.r[1] = 0x06000001; cpu.r[2] = 1; gba_bios_swi(&cpu, 0x0C);
    for (unsigned i = 0; i < 8; i++) CHECK(mem_read32(&cpu, 0x06000000 + i*4) == 0x12340000 + i);
    cpu.r[0] = 0x02000003; cpu.r[1] = 0x06000040; cpu.r[2] = 0x01000001; gba_bios_swi(&cpu, 0x0C);
    for (unsigned i = 0; i < 8; i++) CHECK(mem_read32(&cpu, 0x06000040 + i*4) == 0x12340000);
    return 0;
}
''')


def test_rom_export_preserves_all_bytes_and_waitstate_mirrors(run_native, tmp_path):
    # Export bytes after the reachable code too, including high-bit data and an odd final byte.
    data = struct.pack("<I", 0xEAFFFFFE) + bytes(range(256)) * 19 + b"\xff\x81\x03"
    path = tmp_path / "assets.gba"
    path.write_bytes(data)
    source = lift_rom_to_c(str(path), max_blocks=1).split("#ifdef _WIN32\nstatic volatile bool g_running", 1)[0]
    source += '#define CHECK(e) do { if (!(e)) return 1; } while (0)\n'
    source += f"int main(void) {{ static ArmCpuContext cpu; CHECK(sizeof(gba_rom) == {len(data)});\n"
    source += "const uint8_t expected[] = {" + ",".join(str(b) for b in data) + "};\n"
    source += "for (unsigned i = 0; i < sizeof(expected); i++) CHECK(mem_read8(&cpu, 0x08000000u + i) == expected[i]);\n"
    source += "CHECK(mem_read32(&cpu, 0x0A000004) == 0x03020100); CHECK(mem_read32(&cpu, 0x0C000004) == 0x03020100); return 0; }"
    run_native(source)


def test_generated_executable_audio_option_and_invalid_output(build_native, tmp_path):
    rom = tmp_path / "silence.gba"
    rom.write_bytes(struct.pack("<I", 0xEAFFFFFE))
    exe = build_native(lift_rom_to_c(str(rom), max_blocks=1), host_window=True)
    path = tmp_path / "silence.wav"
    result = subprocess.run([str(exe), "--headless", "--frames", "2", "--audio", str(path), "--mute"], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    with wave.open(str(path), "rb") as wav:
        assert wav.getnframes() == (2 * 280896) // 512
        assert not any(wav.readframes(wav.getnframes()))
    for args in (("--audio",), ("--audio", str(tmp_path / "missing" / "sound.wav"))):
        result = subprocess.run([str(exe), *args], capture_output=True, text=True, timeout=15)
        assert result.returncode != 0
