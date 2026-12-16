"""SNES cartridge bus, PPU transfer registers, DMA, and display timing."""

SNES_BUS = r'''
static inline uint8_t snes_read8(SnesCpuContext* ctx, uint32_t addr24);
static inline void snes_write8(SnesCpuContext* ctx, uint32_t addr24, uint8_t value);
static unsigned snes_vram_word(SnesCpuContext* ctx) {
    unsigned a = ctx->vram_addr;
    switch ((ctx->vmain >> 2) & 3) {
        case 1: a = (a & 0xFF00) | ((a & 31) << 3) | ((a >> 5) & 7); break;
        case 2: a = (a & 0xFE00) | ((a & 63) << 3) | ((a >> 6) & 7); break;
        case 3: a = (a & 0xFC00) | ((a & 127) << 3) | ((a >> 7) & 7); break;
        default: break;
    }
    return (a & 0x7FFF) * 2;
}
static void snes_vram_increment(SnesCpuContext* ctx, bool high) {
    if (high == ((ctx->vmain & 0x80) != 0)) {
        unsigned step = (ctx->vmain & 3) == 0 ? 1 : (ctx->vmain & 3) == 1 ? 32 : 128;
        ctx->vram_addr = (uint16_t)(ctx->vram_addr + step);
    }
}
static unsigned snes_io16(SnesCpuContext* ctx, unsigned off) {
    return ctx->io[off] | ((unsigned)ctx->io[off + 1] << 8);
}
static void snes_dma(SnesCpuContext* ctx, unsigned mask) {
    if (ctx->dma_active) return;
    ctx->dma_active = true;
    static const unsigned lengths[8] = {1,2,2,4,4,4,2,4};
    static const unsigned sequence[8][4] = {{0,0,0,0},{0,1,0,1},{0,0,0,0},{0,0,1,1},{0,1,2,3},{0,1,0,1},{0,0,0,0},{0,0,1,1}};
    for (unsigned ch = 0; ch < 8; ch++) if (mask & (1u << ch)) {
        unsigned base = 0x4300 + ch * 16, control = ctx->io[base], mode = control & 7;
        unsigned bank = ctx->io[base + 4], address = snes_io16(ctx, base + 2);
        unsigned count = snes_io16(ctx, base + 5); if (!count) count = 65536;
        int step = (control & 8) ? 0 : (control & 16) ? -1 : 1;
        for (unsigned i = 0; i < count; i++) {
            uint32_t a = (bank << 16) | address;
            uint32_t b = 0x2100 | ((ctx->io[base + 1] + sequence[mode][i % lengths[mode]]) & 255);
            if (control & 0x80) snes_write8(ctx, a, snes_read8(ctx, b));
            else snes_write8(ctx, b, snes_read8(ctx, a));
            address = (address + step) & 65535;
        }
        ctx->io[base + 2] = (uint8_t)address; ctx->io[base + 3] = (uint8_t)(address >> 8);
        ctx->io[base + 5] = ctx->io[base + 6] = 0;
        ctx->cycles += (uint64_t)count * 8;
    }
    ctx->dma_active = false;
}
static inline uint8_t snes_read8(SnesCpuContext* ctx, uint32_t addr24) {
    unsigned bank = (addr24 >> 16) & 255, off = addr24 & 65535;
    if (bank == 0x7E || bank == 0x7F) return ctx->ram[((bank - 0x7E) << 16) | off];
    bool io_bank = (bank & 0x7F) < 0x40;
    if (io_bank && off < 0x2000) return ctx->ram[off];
    if (io_bank && off >= 0x2140 && off <= 0x2143) { snes_apu_sync(ctx); return ctx->spc700_ports[off - 0x2140]; }
    if (io_bank && (off == 0x4218 || off == 0x4219)) return ctx->joypad1[off - 0x4218];
    if (io_bank && off == 0x4016) {
        if (ctx->joy_strobe) ctx->joy_latch = ctx->joypad1[0] | ((uint16_t)ctx->joypad1[1] << 8);
        unsigned result = ctx->joy_bit < 16 ? (ctx->joy_latch >> (15 - ctx->joy_bit)) & 1 : 1;
        if (!ctx->joy_strobe && ctx->joy_bit < 16) ctx->joy_bit++;
        return (uint8_t)result;
    }
    if (io_bank && off == 0x4210) { uint8_t result = ctx->io[off] | 2; ctx->io[off] &= 0x7F; return result; }
    if (io_bank && off == 0x4212) return (uint8_t)((ctx->cycles / 1364 % SNES_SCANLINES >= 225 ? 0x80 : 0) | (ctx->cycles % 1364 >= 1096 ? 0x40 : 0));
    if (io_bank && off == 0x213E) return 1; /* PPU1 version. */
    if (io_bank && off == 0x213F) return (uint8_t)(3 | (SNES_PAL ? 16 : 0)); /* PPU2 version and video region. */
    if (io_bank && off == 0x2138) { unsigned index = ctx->oam_addr++ & 1023; if (index >= 512) index = 512 + (index & 31); return ctx->oam[index]; }
    if (io_bank && (off == 0x2139 || off == 0x213A)) {
        uint8_t result = ctx->vram[snes_vram_word(ctx) + (off - 0x2139)]; snes_vram_increment(ctx, off == 0x213A); return result;
    }
    if (io_bank && off == 0x213B) return ctx->cgram[(ctx->cgram_addr++) & 511];
    if (io_bank && off == 0x2180) { uint8_t result = ctx->ram[ctx->wram_addr & 0x1FFFF]; ctx->wram_addr = (ctx->wram_addr + 1) & 0x1FFFF; return result; }
    if (io_bank && off >= 0x2100 && off < 0x6000) return ctx->io[off];
    if (SNES_SRAM_SIZE && SNES_LOROM && (bank & 0x7F) >= 0x70 && (bank & 0x7F) <= 0x7D && off < 0x8000)
        return ctx->sram[(((bank & 15) << 15) | off) & (SNES_SRAM_SIZE - 1)];
    if (SNES_SRAM_SIZE && !SNES_LOROM && io_bank && off >= 0x6000 && off < 0x8000)
        return ctx->sram[(((bank & 31) << 13) | (off & 8191)) & (SNES_SRAM_SIZE - 1)];
    if (SNES_LOROM) {
        if (off < 0x8000 && !((bank & 0x7F) >= 0x40 && (bank & 0x7F) <= 0x6F)) return 0;
        unsigned rom_offset = ((bank & 0x7F) << 15) | (off & 0x7FFF);
        return rom_offset < sizeof(snes_rom) ? snes_rom[rom_offset] : 0;
    }
    if ((bank & 0x7F) < 0x40 && off < 0x8000) return 0;
    unsigned rom_offset = ((bank & 0x3F) << 16) | off;
    if (SNES_EXHIROM && bank < 0x80) rom_offset += 0x400000;
    return rom_offset < sizeof(snes_rom) ? snes_rom[rom_offset] : 0;
}
static inline void snes_write8(SnesCpuContext* ctx, uint32_t addr24, uint8_t val) {
    unsigned bank = (addr24 >> 16) & 255, off = addr24 & 65535;
    if (bank == 0x7E || bank == 0x7F) { ctx->ram[((bank - 0x7E) << 16) | off] = val; return; }
    bool io_bank = (bank & 0x7F) < 0x40;
    if (io_bank && off < 0x2000) { ctx->ram[off] = val; return; }
    if (SNES_SRAM_SIZE && SNES_LOROM && (bank & 0x7F) >= 0x70 && (bank & 0x7F) <= 0x7D && off < 0x8000) { ctx->sram[(((bank & 15) << 15) | off) & (SNES_SRAM_SIZE - 1)] = val; return; }
    if (SNES_SRAM_SIZE && !SNES_LOROM && io_bank && off >= 0x6000 && off < 0x8000) { ctx->sram[(((bank & 31) << 13) | (off & 8191)) & (SNES_SRAM_SIZE - 1)] = val; return; }
    if (!io_bank || off < 0x2100 || off >= 0x6000) return;
    ctx->io[off] = val;
    if (off == 0x4016) { ctx->joy_strobe = (val & 1) != 0; ctx->joy_bit = 0; ctx->joy_latch = ctx->joypad1[0] | ((uint16_t)ctx->joypad1[1] << 8); return; }
    if (off >= 0x2140 && off <= 0x2143) {
        if (ctx->spc_loaded) snes_spc_run(ctx);
        ctx->spc_to_apu[off - 0x2140] = val;
        if (off == 0x2140 && !ctx->spc_loaded) ctx->spc_pending = true;
        return;
    }
    if (off == 0x420B) { snes_dma(ctx, val); ctx->io[off] = 0; return; }
    if (off == 0x2180) { ctx->ram[ctx->wram_addr & 0x1FFFF] = val; ctx->wram_addr = (ctx->wram_addr + 1) & 0x1FFFF; }
    if (off >= 0x2181 && off <= 0x2183) {
        unsigned shift = (off - 0x2181) * 8, mask = off == 0x2183 ? 1 : 255;
        ctx->wram_addr = (ctx->wram_addr & ~(mask << shift)) | ((val & mask) << shift);
    }
    if (off == 0x2102 || off == 0x2103) ctx->oam_addr = (uint16_t)((snes_io16(ctx, 0x2102) & 511) * 2);
    if (off == 0x2104) { unsigned index = ctx->oam_addr++ & 1023; if (index >= 512) index = 512 + (index & 31); ctx->oam[index] = val; }
    if (off == 0x2115) ctx->vmain = val;
    if (off == 0x2116) ctx->vram_addr = (uint16_t)((ctx->vram_addr & 0xFF00) | val);
    if (off == 0x2117) ctx->vram_addr = (uint16_t)((ctx->vram_addr & 255) | ((unsigned)val << 8));
    if (off == 0x2118 || off == 0x2119) { ctx->vram[snes_vram_word(ctx) + off - 0x2118] = val; snes_vram_increment(ctx, off == 0x2119); ctx->pixels_written++; }
    if (off >= 0x210D && off <= 0x2114) {
        unsigned bg = (off - 0x210D) / 2; unsigned value = ((unsigned)val << 8) | ctx->scroll_latch;
        if ((off - 0x210D) & 1) ctx->bg_y[bg] = (uint16_t)(value & 1023); else ctx->bg_x[bg] = (uint16_t)(value & 1023);
        ctx->scroll_latch = val;
    }
    if (off >= 0x211B && off <= 0x2120) {
        int16_t value = (int16_t)(((unsigned)val << 8) | ctx->m7_prev_byte); ctx->m7_prev_byte = val;
        if (off == 0x211B) ctx->m7a = value; if (off == 0x211C) ctx->m7b = value;
        if (off == 0x211D) ctx->m7c = value; if (off == 0x211E) ctx->m7d = value;
        if (off == 0x211F) ctx->m7x = value; if (off == 0x2120) ctx->m7y = value;
    }
    if (off == 0x2121) ctx->cgram_addr = (uint16_t)(val * 2);
    if (off == 0x2122) { if (ctx->cgram_addr & 1) val &= 127; ctx->cgram[(ctx->cgram_addr++) & 511] = val; }
    if (off == 0x4203) {
        unsigned value = ctx->io[0x4202] * val; ctx->io[0x4216] = (uint8_t)value; ctx->io[0x4217] = (uint8_t)(value >> 8);
    }
    if (off == 0x4206) {
        unsigned value = snes_io16(ctx, 0x4204), quotient = val ? value / val : 65535, remainder = val ? value % val : value;
        ctx->io[0x4214] = (uint8_t)quotient; ctx->io[0x4215] = (uint8_t)(quotient >> 8);
        ctx->io[0x4216] = (uint8_t)remainder; ctx->io[0x4217] = (uint8_t)(remainder >> 8);
    }
}
static inline uint16_t snes_read16(SnesCpuContext* ctx, uint32_t addr) {
    uint16_t lo = snes_read8(ctx, addr); return (uint16_t)(lo | ((uint16_t)snes_read8(ctx, (addr & 0xFF0000) | ((addr + 1) & 65535)) << 8));
}
static inline void snes_write16(SnesCpuContext* ctx, uint32_t addr, uint16_t val) {
    snes_write8(ctx, addr, (uint8_t)val); snes_write8(ctx, (addr & 0xFF0000) | ((addr + 1) & 65535), (uint8_t)(val >> 8));
}
'''
