#!/usr/bin/env python3
"""Build one synthetic game per console and verify its actual native framebuffer."""

import argparse
from contextlib import redirect_stdout
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import recompile
from src.core import create_test_rom


# Each program draws known pixels through the console's real guest memory/register path.
DEMOS = {
    "gba": ("create_gba_test_rom", ".gba", (240, 160), {(0, 0): (248, 0, 0)}),
    "n64": ("create_n64_display_test_rom", ".z64", (320, 240), {
        (0, 0): (255, 0, 0), (1, 0): (0, 255, 0), (2, 0): (0, 0, 255),
    }),
    "ps1": ("create_ps1_test_rom", ".exe", (320, 240), {
        (0, 0): (255, 0, 0), (319, 0): (0, 255, 0), (0, 239): (0, 0, 255),
    }),
    "snes": ("create_snes_display_test_rom", ".sfc", (256, 224), {
        (0, 0): (255, 0, 0), (1, 0): (0, 0, 255), (255, 223): (0, 0, 255),
    }),
}


def inspect_framebuffer(path, dimensions, expected_pixels):
    """Validate the generated P6 format and compare known guest-rendered pixels."""
    with Path(path).open("rb") as stream:
        if stream.readline().strip() != b"P6":
            raise ValueError("Native output is not a P6 framebuffer")
        size = tuple(int(value) for value in stream.readline().split())
        if size != dimensions or stream.readline().strip() != b"255":
            raise ValueError(f"Unexpected native framebuffer dimensions or color depth: {size}")
        pixels = stream.read(dimensions[0] * dimensions[1] * 3 + 1)
    if len(pixels) != dimensions[0] * dimensions[1] * 3:
        raise ValueError("Native framebuffer has a truncated or oversized pixel payload")
    for (x, y), expected in expected_pixels.items():
        index = (y * dimensions[0] + x) * 3
        actual = tuple(pixels[index:index + 3])
        if actual != expected:
            raise ValueError(f"Pixel ({x}, {y}) is {actual}; expected {expected}")
    return {"width": dimensions[0], "height": dimensions[1], "verified_pixels": len(expected_pixels),
            "sha256": hashlib.sha256(pixels).hexdigest()}


def validate_console(console, output, frames=2, max_blocks=500, timeout=60):
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    generator, extension, dimensions, pixels = DEMOS[console]
    # A PS-X EXE input and its native output both end in .exe; keep them apart.
    rom = output / "roms" / f"hello_{console}{extension}"
    log = io.StringIO()
    record = {"console": console, "status": "failed", "stage": "generate", "rom": str(rom)}
    try:
        with redirect_stdout(log):
            getattr(create_test_rom, generator)(str(rom))
        record["rom_sha256"] = hashlib.sha256(rom.read_bytes()).hexdigest()
        record["stage"] = "compile"
        with redirect_stdout(log):
            code = recompile.main([str(rom), "--max-blocks", str(max_blocks), "--output-dir", str(output)])
        if code:
            raise RuntimeError(f"Recompilation returned {code}; see build.log")
        exe = output / f"hello_{console}.exe"
        record["executable"] = str(exe)
        record["stage"] = "execute"
        # A fresh capture directory prevents old screenshots from satisfying a new run.
        with tempfile.TemporaryDirectory(prefix="capture-", dir=output) as directory:
            capture = Path(directory) / "frame.ppm"
            command = [str(exe), "--headless", "--frames", str(frames), "--framebuffer", str(capture)]
            result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
            (output / "runtime.log").write_text(result.stdout + result.stderr, encoding="utf-8")
            record["returncode"] = result.returncode
            if result.returncode:
                raise RuntimeError(f"Native guest returned {result.returncode}; see runtime.log")
            record["stage"] = "verify"
            record["framebuffer"] = inspect_framebuffer(capture, dimensions, pixels)
            (output / "frame.ppm").write_bytes(capture.read_bytes())
        record.update(status="passed", stage="verified")
    except (AttributeError, OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
        record["error"] = str(error)
    (output / "build.log").write_text(log.getvalue(), encoding="utf-8")
    (output / "result.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--console", choices=[*DEMOS, "all"], default="all")
    parser.add_argument("--output-dir", type=Path, default=PROJECT_ROOT / "build" / "console-validation" / "homebrew")
    parser.add_argument("--frames", type=int, default=2)
    parser.add_argument("--max-blocks", type=int, default=500)
    parser.add_argument("--timeout", type=int, default=60)
    args = parser.parse_args(argv)
    if not 1 <= args.frames <= 36000 or args.max_blocks < 1 or args.timeout < 1:
        parser.error("Frames must be 1..36000; block budget and timeout must be positive")
    consoles = list(DEMOS) if args.console == "all" else [args.console]
    records = []
    for console in consoles:
        print(f"[{console}] Building and verifying native homebrew...", flush=True)
        result = validate_console(console, args.output_dir / console, args.frames, args.max_blocks, args.timeout)
        records.append(result)
        print(f"[{console}] {result['status']}: {result.get('error', 'expected framebuffer pixels verified')}", flush=True)
    report = {"created_utc": datetime.now(timezone.utc).isoformat(), "python": sys.version.split()[0],
              "scope": "Synthetic test programs; this does not establish commercial game compatibility", "results": records}
    args.output_dir.mkdir(parents=True, exist_ok=True)
    path = args.output_dir / "results.json"
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Validation report: {path.resolve()}")
    return int(any(record["status"] != "passed" for record in records))


if __name__ == "__main__":
    raise SystemExit(main())
