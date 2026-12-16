"""GBA background and object composition shared by snapshots and Win32."""

GBA_RENDER = r'''
static uint32_t screen_buffer[240 * 160];
static uint16_t gba_top[240 * 160], gba_under[240 * 160];
static uint8_t gba_layer[240 * 160], gba_under_layer[240 * 160];
static unsigned gba_v16(ArmCpuContext* ctx, unsigned off) {
    off &= 0xFFFF; return ctx->vram[off] | ((unsigned)ctx->vram[(off + 1) & 0xFFFF] << 8);
}
static unsigned gba_palette(ArmCpuContext* ctx, unsigned index) {
    index = (index & 511) * 2; return ctx->pram[index] | ((unsigned)ctx->pram[index + 1] << 8);
}
static unsigned gba_window_mask(ArmCpuContext* ctx, int x, int y) {
    if (!(ctx->dispcnt & 0xE000)) return 63;
    for (unsigned win = 0; win < 2; win++) if (ctx->dispcnt & (0x2000u << win)) {
        unsigned h = gba_io16(ctx, 0x40 + win * 2), v = gba_io16(ctx, 0x44 + win * 2);
        int left = h >> 8, right = h & 255, top = v >> 8, bottom = v & 255;
        bool inside_x = left <= right ? x >= left && x < right : x >= left || x < right;
        bool inside_y = top <= bottom ? y >= top && y < bottom : y >= top || y < bottom;
        if (inside_x && inside_y) return ctx->io[0x48 + win] & 63;
    }
    return ctx->io[0x4A] & 63;
}
static void gba_compose(ArmCpuContext* ctx, unsigned idx, unsigned color, unsigned layer) {
    if (!(gba_window_mask(ctx, idx % 240, idx / 240) & (1u << (layer & 7)))) return;
    gba_under[idx] = gba_top[idx]; gba_under_layer[idx] = gba_layer[idx];
    gba_top[idx] = (uint16_t)color; gba_layer[idx] = (uint8_t)layer;
}
static void gba_draw_background(ArmCpuContext* ctx, unsigned bg, unsigned mode) {
    bool affine = (mode == 1 && bg == 2) || mode == 2;
    unsigned control = gba_io16(ctx, 8 + bg * 2);
    unsigned chars = ((control >> 2) & 3) * 0x4000, map = ((control >> 8) & 31) * 0x800;
    unsigned size = control >> 14, width = affine ? 128u << size : (size & 1) ? 512 : 256;
    unsigned height = affine ? width : (size & 2) ? 512 : 256;
    unsigned affine_base = 0x20 + (bg - 2) * 16;
    int pa = affine ? (int16_t)gba_io16(ctx, affine_base) : 0;
    int pb = affine ? (int16_t)gba_io16(ctx, affine_base + 2) : 0;
    int pc = affine ? (int16_t)gba_io16(ctx, affine_base + 4) : 0;
    int pd = affine ? (int16_t)gba_io16(ctx, affine_base + 6) : 0;
    int ref_x = affine ? (int32_t)(gba_io32(ctx, affine_base + 8) << 4) >> 4 : 0;
    int ref_y = affine ? (int32_t)(gba_io32(ctx, affine_base + 12) << 4) >> 4 : 0;
    for (int y = 0; y < 160; y++) for (int x = 0; x < 240; x++) {
        int sx, sy; unsigned index;
        if (affine) {
            sx = (ref_x + pa * x + pb * y) >> 8; sy = (ref_y + pc * x + pd * y) >> 8;
            if (!(control & 0x2000) && (sx < 0 || sy < 0 || sx >= (int)width || sy >= (int)height)) continue;
            sx &= width - 1; sy &= height - 1;
            unsigned tile = ctx->vram[(map + (sy / 8) * (width / 8) + sx / 8) & 0xFFFF];
            index = ctx->vram[(chars + tile * 64 + (sy & 7) * 8 + (sx & 7)) & 0xFFFF];
        } else {
            sx = (x + ctx->bg_hofs[bg]) & (width - 1); sy = (y + ctx->bg_vofs[bg]) & (height - 1);
            unsigned block = (unsigned)(sx / 256) + (unsigned)(sy / 256) * (width / 256);
            unsigned entry = gba_v16(ctx, map + block * 0x800 + ((sy / 8 & 31) * 32 + (sx / 8 & 31)) * 2);
            unsigned tx = sx & 7, ty = sy & 7;
            if (entry & 0x400) tx = 7 - tx;
            if (entry & 0x800) ty = 7 - ty;
            unsigned tile = entry & 1023;
            if (control & 0x80) index = ctx->vram[(chars + tile * 64 + ty * 8 + tx) & 0xFFFF];
            else {
                unsigned packed = ctx->vram[(chars + tile * 32 + ty * 4 + tx / 2) & 0xFFFF];
                index = (packed >> ((tx & 1) * 4)) & 15;
                if (index) index += (entry >> 12) * 16;
            }
        }
        if (index) gba_compose(ctx, y * 240 + x, gba_palette(ctx, index), bg);
    }
}
static void gba_draw_objects(ArmCpuContext* ctx, unsigned priority) {
    static const unsigned widths[3][4] = {{8,16,32,64},{16,32,32,64},{8,8,16,32}};
    static const unsigned heights[3][4] = {{8,16,32,64},{8,8,16,32},{16,32,32,64}};
    for (int obj = 127; obj >= 0; obj--) {
        unsigned off = obj * 8;
        unsigned a0 = ctx->oam[off] | ((unsigned)ctx->oam[off + 1] << 8);
        unsigned a1 = ctx->oam[off + 2] | ((unsigned)ctx->oam[off + 3] << 8);
        unsigned a2 = ctx->oam[off + 4] | ((unsigned)ctx->oam[off + 5] << 8);
        bool affine = (a0 & 0x100) != 0, bpp8 = (a0 & 0x2000) != 0;
        if ((a0 & 0x300) == 0x200 || (a0 >> 14) == 3 || ((a0 >> 10) & 3) >= 2 || ((a2 >> 10) & 3) != priority) continue;
        unsigned shape = a0 >> 14, size = a1 >> 14;
        unsigned width = widths[shape][size], height = heights[shape][size];
        unsigned box_width = width, box_height = height;
        if (affine && (a0 & 0x200)) { box_width *= 2; box_height *= 2; }
        int ox = a1 & 511, oy = a0 & 255;
        if (ox >= 240) ox -= 512;
        if (oy >= 160) oy -= 256;
        unsigned matrix = ((a1 >> 9) & 31) * 32;
        int pa = affine ? (int16_t)(ctx->oam[matrix + 6] | ((unsigned)ctx->oam[matrix + 7] << 8)) : 256;
        int pb = affine ? (int16_t)(ctx->oam[matrix + 14] | ((unsigned)ctx->oam[matrix + 15] << 8)) : 0;
        int pc = affine ? (int16_t)(ctx->oam[matrix + 22] | ((unsigned)ctx->oam[matrix + 23] << 8)) : 0;
        int pd = affine ? (int16_t)(ctx->oam[matrix + 30] | ((unsigned)ctx->oam[matrix + 31] << 8)) : 256;
        unsigned base_tile = a2 & 1023; if (bpp8) base_tile &= ~1u;
        if ((ctx->dispcnt & 7) >= 3 && base_tile < 512) continue;
        for (unsigned dy = 0; dy < box_height; dy++) for (unsigned dx = 0; dx < box_width; dx++) {
            int x = ox + dx, y = oy + dy, tx = dx, ty = dy;
            if (x < 0 || x >= 240 || y < 0 || y >= 160) continue;
            if (affine) {
                int cx = (int)dx - (int)box_width / 2, cy = (int)dy - (int)box_height / 2;
                tx = ((pa * cx + pb * cy) >> 8) + width / 2;
                ty = ((pc * cx + pd * cy) >> 8) + height / 2;
                if (tx < 0 || ty < 0 || tx >= (int)width || ty >= (int)height) continue;
            } else { if (a1 & 0x1000) tx = width - 1 - tx; if (a1 & 0x2000) ty = height - 1 - ty; }
            unsigned stride = (ctx->dispcnt & 0x40) ? width / 8 * (bpp8 ? 2 : 1) : 32;
            unsigned tile = base_tile + ty / 8 * stride + tx / 8 * (bpp8 ? 2 : 1);
            unsigned addr = 0x10000 + (tile & 1023) * 32 + (ty & 7) * (bpp8 ? 8 : 4) + ((tx & 7) >> (bpp8 ? 0 : 1));
            unsigned index = ctx->vram[addr & 0x17FFF];
            if (!bpp8) index = (index >> ((tx & 1) * 4)) & 15;
            if (index) {
                if (!bpp8) index += (a2 >> 12) * 16;
                gba_compose(ctx, y * 240 + x, gba_palette(ctx, 256 + index), (a0 & 0x400) ? 12 : 4);
            }
        }
    }
}
void update_screen_from_vram(ArmCpuContext* ctx) {
    unsigned mode = ctx->dispcnt & 7;
    for (unsigned i = 0; i < 240 * 160; i++) {
        gba_top[i] = (uint16_t)gba_palette(ctx, 0); gba_layer[i] = 5;
        gba_under[i] = gba_top[i]; gba_under_layer[i] = 5;
    }
    if (!(ctx->dispcnt & 0x80)) {
        for (int priority = 3; priority >= 0; priority--) {
            if (mode >= 3 && mode <= 5 && (gba_io16(ctx, 12) & 3) == (unsigned)priority) {
                unsigned page = (mode == 4 || mode == 5) && (ctx->dispcnt & 16) ? 0xA000 : 0;
                for (unsigned y = 0; y < 160; y++) for (unsigned x = 0; x < 240; x++) {
                    unsigned color;
                    if (mode == 5 && (x >= 160 || y >= 128)) continue;
                    if (mode == 4) color = gba_palette(ctx, ctx->vram[page + y * 240 + x]);
                    else { unsigned addr = page + (y * (mode == 5 ? 160 : 240) + x) * 2;
                        color = ctx->vram[addr] | ((unsigned)ctx->vram[addr + 1] << 8); }
                    gba_compose(ctx, y * 240 + x, color, 2);
                }
            }
            for (int bg = 3; bg >= 0; bg--) {
                if (!(ctx->dispcnt & (0x100u << bg)) || (gba_io16(ctx, 8 + bg * 2) & 3) != (unsigned)priority) continue;
                if (mode == 0 || (mode == 1 && bg < 3) || (mode == 2 && bg >= 2)) gba_draw_background(ctx, bg, mode);
            }
            if (ctx->dispcnt & 0x1000) gba_draw_objects(ctx, priority);
        }
    }
    unsigned blend = gba_io16(ctx, 0x50), alpha = gba_io16(ctx, 0x52), amount = gba_io16(ctx, 0x54) & 31;
    unsigned eva = alpha & 31, evb = (alpha >> 8) & 31;
    if (eva > 16) eva = 16;
    if (evb > 16) evb = 16;
    if (amount > 16) amount = 16;
    for (unsigned i = 0; i < 240 * 160; i++) {
        unsigned color = (ctx->dispcnt & 0x80) ? 0x7FFF : gba_top[i];
        unsigned layer = gba_layer[i] & 7, second = gba_under_layer[i] & 7;
        unsigned effect = (blend >> 6) & 3;
        bool allowed = (gba_window_mask(ctx, i % 240, i / 240) & 32) != 0;
        bool semi = (gba_layer[i] & 8) != 0;
        for (unsigned channel = 0; channel < 3; channel++) {
            unsigned shift = channel * 5, value = (color >> shift) & 31;
            if (!(ctx->dispcnt & 0x80) && allowed) {
                if ((semi || ((blend & (1u << layer)) && effect == 1)) && (blend & (0x100u << second))) {
                    value = (value * eva + ((gba_under[i] >> shift) & 31) * evb) / 16;
                    if (value > 31) value = 31;
                } else if (blend & (1u << layer)) {
                    if (effect == 2) value += (31 - value) * amount / 16;
                    else if (effect == 3) value -= value * amount / 16;
                }
            }
            color = (color & ~(31u << shift)) | (value << shift);
        }
        screen_buffer[i] = ((color & 31) << 19) | (((color >> 5) & 31) << 11) | (((color >> 10) & 31) << 3);
    }
}
'''
