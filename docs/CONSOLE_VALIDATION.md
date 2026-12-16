# Native console validation

Each implemented console has one small synthetic program for end-to-end validation. The program runs through ROM detection, translation, native compilation, guest execution, and framebuffer capture. Focused CPU, memory, graphics, and hardware tests remain alongside these programs.

Run all four programs from the repository root:

```powershell
py scripts/validate_consoles.py
```

For one target:

```powershell
py scripts/validate_consoles.py --console ps1
```

The default output is `build/console-validation/homebrew/`. Each console's folder contains its generated test ROM under `roms/`, C source, native executable, build log, runtime log, framebuffer, and `result.json`. Inputs and native binaries use separate folders because a PS-X EXE input also ends in `.exe`. The combined `results.json` records input hashes and the actual verified outcome. A failed build, unsupported guest instruction, missing framebuffer, wrong dimensions, or incorrect expected pixels fails validation.

## Test programs

| Console | Test input | Expected native output |
| --- | --- | --- |
| GBA | ARM Mode 3 homebrew | 240×160 framebuffer, red first pixel from guest VRAM |
| N64 | MIPS VI display homebrew | 320×240 framebuffer, red/green/blue pixels read from guest RDRAM |
| PS1 | BIOS-independent PS-X EXE | 320×240 red/green/blue regions drawn by guest GP0 GPU commands |
| SNES | 65816 LoROM tile homebrew | 256×224 alternating red/blue columns decoded from planar BG1 tiles and CGRAM |

Generators live in [create_test_rom.py](../src/core/create_test_rom.py). They use synthetic data and do not require commercial ROM downloads or console firmware. The PS1 program intentionally avoids BIOS calls and disc streaming so its expected behavior can be tested independently of those missing runtime features.

## Recompile another game

Use a separate output folder to keep experimental builds away from existing game executables:

```powershell
py recompile.py path/to/game.rom --output-dir build/console-validation/my-game
```

Capture a bounded native frame from the resulting executable:

```powershell
.\build\console-validation\my-game\game.exe --headless --frames 120 --framebuffer build\console-validation\my-game\frame.ppm
```

The filename follows the input filename. GBA also supports `--audio file.wav` and Windows audio playback. The other targets' audio support is described in [console compatibility](COMPATIBILITY.md).

An executable successfully building does not establish complete game compatibility. The framebuffer programs verify the features they exercise. Larger games can require more instruction coverage, dynamic code loading, accurate timing, interrupts, graphics processors, audio processors, BIOS services, media streaming, and saves. Report the furthest verified result and the first concrete unsupported feature, with the ROM hash and logs.
