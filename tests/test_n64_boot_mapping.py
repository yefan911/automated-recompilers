"""Recognized IPL3 variants bias header PCs before loading and entering RAM."""

import struct

import pytest

from src.core import rom_detector
from src.core.block_analyzer import BlockDataAnalyzer
from src.core.data_block_reader import N64Reader


@pytest.mark.parametrize("signature,cic,bias", [(0x0B050EE0, 6103, 0x100000), (0xACC8580A, 6106, 0x200000)])
@pytest.mark.parametrize("unit,extension", [(1, "z64"), (2, "v64"), (4, "n64")])
def test_known_cic_boot_bias_is_shared_by_detector_reader_and_analyzer(signature, cic, bias, unit, extension, monkeypatch, tmp_path):
    raw_entry = 0x80000400 + bias
    rom = bytearray(0x3000)
    rom[:4] = b"\x80\x37\x12\x40"
    struct.pack_into(">I", rom, 8, raw_entry)
    rom[0x40:0x1000] = bytes(range(256)) * 15 + bytes(range(192))
    code = bytes.fromhex("3C0804002402002A")
    rom[0x1000:0x1008] = code
    expected_boot = bytes(rom[0x40:0x1000])

    def crc32(payload):
        # Stub identification, while verifying that the full IPL3 bytes were normalized.
        assert payload == expected_boot
        return signature

    monkeypatch.setattr(rom_detector.zlib, "crc32", crc32)
    stored = bytes(rom) if unit == 1 else b"".join(bytes(rom[i:i + unit])[::-1] for i in range(0, len(rom), unit))
    path = tmp_path / f"boot.{extension}"
    path.write_bytes(stored)
    info = rom_detector.inspect_file(str(path))
    assert int(info["entry_point"], 16) == raw_entry
    assert int(info["boot_entry_point"], 16) == 0x80000400
    assert info["cic"] == cic
    with N64Reader(str(path)) as reader:
        assert reader.vram_to_offset(0x80000400) == 0x1000
        assert reader.read_bytes(0x80000400, 8) == code
    analyzer = BlockDataAnalyzer(str(path))
    try:
        assert analyzer.entry_vram == 0x80000400
        assert analyzer.entry_rom_offset == 0x1000
    finally:
        analyzer.close()


def test_unknown_or_missing_ipl3_keeps_header_boot_address():
    rom = bytearray(0x1000)
    rom[:4] = b"\x80\x37\x12\x40"
    struct.pack_into(">I", rom, 8, 0x80200400)
    for data in (rom, rom[:0x40]):
        info = rom_detector.detect_n64(data)
        assert info["cic"] is None
        assert info["entry_point"] == info["boot_entry_point"] == "0x80200400"
