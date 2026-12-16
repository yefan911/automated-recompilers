"""Planar SNES tile/sprite and Mode 7 rendering for native frames and snapshots."""

SNES_RENDER = r'''
static uint32_t snes_screen_buffer[256 * 224];
static inline unsigned snes_color(SnesCpuContext* ctx, unsigned index) {
    unsigned a = (index & 255) * 2; return ctx->cgram[a] | ((unsigned)ctx->cgram[a + 1] << 8);
}
static inline unsigned snes_v16(SnesCpuContext* ctx, unsigned addr) {
    return ctx->vram[addr & 65535] | ((unsigned)ctx->vram[(addr + 1) & 65535] << 8);
}
static inline unsigned snes_tile_pixel(SnesCpuContext* ctx, unsigned address, unsigned bpp, unsigned x, unsigned y) {
    unsigned pixel = 0, bit = 7 - x;
    for (unsigned plane = 0; plane < bpp; plane++) {
        unsigned off = address + (plane / 2) * 16 + y * 2 + (plane & 1);
        pixel |= ((ctx->vram[off & 65535] >> bit) & 1) << plane;
    }
    return pixel;
}
static inline void update_snes_screen(SnesCpuContext* ctx) {
    static const unsigned bits[8][4] = {{2,2,2,2},{4,4,2,0},{4,4,0,0},{8,4,0,0},{8,2,0,0},{4,2,0,0},{4,0,0,0},{8,0,0,0}};
    unsigned mode = ctx->io[0x2105] & 7, enable = ctx->io[0x212C], brightness = ctx->io[0x2100] & 15;
    for (unsigned y = 0; y < 224; y++) for (unsigned x = 0; x < 256; x++) {
        unsigned color = snes_color(ctx, 0), rank = 0;
        if (!(ctx->io[0x2100] & 0x80)) {
            for (int bg = 3; bg >= 0; bg--) {
                unsigned bpp = bits[mode][bg]; if (!bpp || !(enable & (1u << bg))) continue;
                if (mode == 7) {
                    int cx = ctx->m7x & 0x1FFF, cy = ctx->m7y & 0x1FFF;
                    if (cx & 0x1000) cx -= 0x2000; if (cy & 0x1000) cy -= 0x2000;
                    int dx = (int)x - cx + ctx->bg_x[0], dy = (int)y - cy + ctx->bg_y[0];
                    int mx = ((ctx->m7a * dx + ctx->m7b * dy) >> 8) + cx;
                    int my = ((ctx->m7c * dx + ctx->m7d * dy) >> 8) + cy;
                    bool outside = mx < 0 || my < 0 || mx >= 1024 || my >= 1024;
                    unsigned repeat = ctx->io[0x211A] >> 6;
                    if (outside && repeat == 2) continue;
                    unsigned sx = (unsigned)mx & 1023, sy = (unsigned)my & 1023;
                    unsigned tile = outside && repeat == 3 ? 0 : ctx->vram[((sy / 8 * 128 + sx / 8) * 2) & 65535];
                    unsigned index = ctx->vram[(tile * 128 + (sy & 7) * 16 + (sx & 7) * 2 + 1) & 65535];
                    if (index) { color = snes_color(ctx, index); rank = 4; }
                    continue;
                }
                unsigned control = ctx->io[0x2107 + bg], width = (control & 1) ? 512 : 256, height = (control & 2) ? 512 : 256;
                unsigned sx = (x + ctx->bg_x[bg]) & (width - 1), sy = (y + ctx->bg_y[bg]) & (height - 1);
                bool large = (ctx->io[0x2105] & (0x10u << bg)) != 0;
                unsigned unit = large ? 16 : 8;
                if (large) { width *= 2; height *= 2; sx = (x + ctx->bg_x[bg]) & (width - 1); sy = (y + ctx->bg_y[bg]) & (height - 1); }
                unsigned tx = sx / unit, ty = sy / unit, block = tx / 32 + (ty / 32) * (width / unit / 32);
                unsigned entry = snes_v16(ctx, (control & 0xFC) * 512 + block * 2048 + ((ty & 31) * 32 + (tx & 31)) * 2);
                unsigned px = sx & (unit - 1), py = sy & (unit - 1);
                if (entry & 0x4000) px = unit - 1 - px; if (entry & 0x8000) py = unit - 1 - py;
                unsigned tile = entry & 1023;
                if (large) tile = (tile + px / 8 + (py / 8) * 16) & 1023;
                unsigned chars = ((ctx->io[0x210B + bg / 2] >> ((bg & 1) * 4)) & 15) * 8192;
                unsigned index = snes_tile_pixel(ctx, chars + tile * bpp * 8, bpp, px & 7, py & 7);
                if (!index) continue;
                unsigned priority = (entry & 0x2000) ? 8 : 2;
                if (mode == 1 && bg == 2 && (ctx->io[0x2105] & 8) && (entry & 0x2000)) priority = 15;
                priority += (3 - bg);
                if (priority < rank) continue;
                unsigned palette = (entry >> 10) & 7;
                if (bpp < 8) index += palette * (1u << bpp) + (mode == 0 ? bg * 32 : 0);
                color = snes_color(ctx, index); rank = priority;
            }
            if (enable & 16) {
                static const unsigned small_sizes[8][2] = {{8,8},{8,8},{8,8},{16,16},{16,16},{32,32},{16,32},{16,32}};
                static const unsigned large_sizes[8][2] = {{16,16},{32,32},{64,64},{32,32},{64,64},{64,64},{32,64},{32,32}};
                unsigned objsel = ctx->io[0x2101], sizes = objsel >> 5;
                for (int obj = 127; obj >= 0; obj--) {
                    unsigned a = obj * 4, high = (ctx->oam[512 + obj / 4] >> ((obj & 3) * 2)) & 3;
                    int ox = ctx->oam[a] | ((high & 1) << 8); if (ox >= 256) ox -= 512;
                    int oy = ctx->oam[a + 1]; if (oy >= 224) oy -= 256;
                    unsigned w = (high & 2) ? large_sizes[sizes][0] : small_sizes[sizes][0], h = (high & 2) ? large_sizes[sizes][1] : small_sizes[sizes][1];
                    int px = (int)x - ox, py = (int)y - oy;
                    if (px < 0 || py < 0 || px >= (int)w || py >= (int)h) continue;
                    unsigned attr = ctx->oam[a + 3], priority = ((attr >> 4) & 3) * 4 + 1;
                    if (priority < rank) continue;
                    if (attr & 64) px = w - 1 - px; if (attr & 128) py = h - 1 - py;
                    unsigned tile = ctx->oam[a + 2] + px / 8 + py / 8 * 16;
                    unsigned chars = (objsel & 7) * 16384 + ((attr & 1) ? (((objsel >> 3) & 3) + 1) * 8192 : 0);
                    unsigned index = snes_tile_pixel(ctx, chars + (tile & 255) * 32, 4, px & 7, py & 7);
                    if (index) { color = snes_color(ctx, 128 + ((attr >> 1) & 7) * 16 + index); rank = priority; }
                }
            }
        } else color = 0;
        unsigned r = (color & 31) * 255 / 31 * brightness / 15;
        unsigned g = ((color >> 5) & 31) * 255 / 31 * brightness / 15;
        unsigned b = ((color >> 10) & 31) * 255 / 31 * brightness / 15;
        snes_screen_buffer[y * 256 + x] = (r << 16) | (g << 8) | b;
    }
}
static inline int snes_dump_framebuffer(SnesCpuContext* ctx, const char* path) {
    update_snes_screen(ctx); FILE* f = fopen(path, "wb"); if (!f) { perror("SNES framebuffer output"); return 1; }
    bool ok = fprintf(f, "P6\n256 224\n255\n") > 0;
    for (unsigned i = 0; ok && i < 256 * 224; i++) {
        uint32_t pixel = snes_screen_buffer[i]; uint8_t rgb[3] = {(uint8_t)(pixel >> 16),(uint8_t)(pixel >> 8),(uint8_t)pixel};
        ok = fwrite(rgb, 1, 3, f) == 3;
    }
    if (fclose(f)) ok = false; return ok ? 0 : 1;
}
'''
