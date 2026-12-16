"""Keep console validation tied to real output, not successful process exit alone."""

import struct
import subprocess

import pytest

from scripts.validate_consoles import inspect_framebuffer
from scripts import validate_consoles
from src.core.create_test_rom import create_n64_display_test_rom, create_ps1_test_rom, create_snes_display_test_rom
from src.core.rom_detector import inspect_file


@pytest.mark.parametrize("generate,extension,console", [
    (create_n64_display_test_rom, "z64", "Nintendo 64"),
    (create_ps1_test_rom, "exe", "PlayStation 1"),
    (create_snes_display_test_rom, "sfc", "Super Nintendo"),
])
def test_display_roms_have_detectable_headers_and_code(generate, extension, console, tmp_path):
    path = tmp_path / f"display.{extension}"
    generate(str(path))
    info = inspect_file(str(path))
    assert console in info["console"]
    assert info["entry_point"]
    if extension == "exe":
        data = path.read_bytes()
        assert data[:8] == b"PS-X EXE"
        assert struct.unpack_from("<I", data, 0x1C)[0] == len(data) - 2048


def test_framebuffer_verification_checks_real_pixels_and_payload(tmp_path):
    path = tmp_path / "frame.ppm"
    path.write_bytes(b"P6\n2 1\n255\n\xff\x00\x00\x00\xff\x00")
    result = inspect_framebuffer(path, (2, 1), {(0, 0): (255, 0, 0), (1, 0): (0, 255, 0)})
    assert result["verified_pixels"] == 2
    with pytest.raises(ValueError, match="Pixel"):
        inspect_framebuffer(path, (2, 1), {(1, 0): (0, 0, 255)})
    with pytest.raises(ValueError, match="dimensions"):
        inspect_framebuffer(path, (1, 1), {})
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ValueError, match="truncated"):
        inspect_framebuffer(path, (2, 1), {})


@pytest.mark.parametrize("code,stage", [(1, "execute"), (0, "verify")])
def test_validator_cannot_reuse_old_frame_after_failed_or_empty_execution(tmp_path, monkeypatch, code, stage):
    (tmp_path / "frame.ppm").write_bytes(b"old framebuffer")
    monkeypatch.setattr(validate_consoles.recompile, "main", lambda args: 0)
    monkeypatch.setattr(validate_consoles.subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess(args[0], code, "guest output", "unsupported feature" if code else ""))
    result = validate_consoles.validate_console("gba", tmp_path)
    assert result["status"] == "failed"
    assert result["stage"] == stage
    assert (tmp_path / "frame.ppm").read_bytes() == b"old framebuffer"
    assert (tmp_path / "runtime.log").read_text().startswith("guest output")
