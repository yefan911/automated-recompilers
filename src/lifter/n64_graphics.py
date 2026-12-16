"""Software RDP and S2DEX display-list execution for the native N64 runtime.

The command layouts and fixed-point formats follow Nintendo's public SDK
manual, chapter 25.5 (S2DEX), and the RDP command descriptions on n64brew.dev.
This is an independent, deliberately bounded implementation, not a cycle-level
RSP emulator. Pixels are decoded from guest textures and written to guest RAM.
"""

N64_GRAPHICS_TYPES = r'''
typedef struct {
    unsigned fmt, size, line, tmem, palette;
    unsigned cms, cmt, masks, maskt, shifts, shiftt;
    unsigned sl, tl, sh, th;
} N64Tile;
typedef struct {
    uint32_t segments[16], object_status[4];
    uint8_t tmem[4096]; uint16_t tlut[256]; N64Tile tile[8];
    uint32_t color_address, texture_address, depth_address;
    unsigned color_width, color_size, color_format, texture_width, texture_size, texture_format;
    unsigned scissor_x0, scissor_y0, scissor_x1, scissor_y1;
    uint32_t fill_color, primitive_color, environment_color, blend_color;
    uint32_t combine_hi, combine_lo, mode_hi, mode_lo;
    float object_a, object_b, object_c, object_d, object_x, object_y, object_sx, object_sy;
    uint64_t tasks, commands, pixels, audio_tasks;
} N64Graphics;
'''

N64_GRAPHICS = r'''
static uint32_t n64_gfx_address(MipsCpuContext* ctx, uint32_t address) {
    unsigned segment = address >> 24;
    if (segment < 16) return (ctx->n64.gfx.segments[segment] + (address & 0xFFFFFF)) & 0x1FFFFFFF;
    return address & 0x1FFFFFFF;
}
static uint8_t n64_gfx_byte(MipsCpuContext* ctx, uint32_t address) {
    return address < sizeof(ctx->rdram) ? ctx->rdram[address] : 0;
}
static uint16_t n64_gfx_half(MipsCpuContext* ctx, uint32_t address) {
    return (uint16_t)(((unsigned)n64_gfx_byte(ctx, address) << 8) | n64_gfx_byte(ctx, address + 1));
}
static uint32_t n64_gfx_word(MipsCpuContext* ctx, uint32_t address) {
    return ((uint32_t)n64_gfx_half(ctx, address) << 16) | n64_gfx_half(ctx, address + 2);
}
static uint32_t n64_rgba16(unsigned value) {
    return ((value >> 11) * 255 / 31 << 24) | (((value >> 6) & 31) * 255 / 31 << 16) |
           (((value >> 1) & 31) * 255 / 31 << 8) | ((value & 1) ? 255 : 0);
}
static int n64_gfx_floor(float value) {int i = (int)value; return i - (value < (float)i);}
static int n64_gfx_ceil(float value) {int i = (int)value; return i + (value > (float)i);}
static unsigned n64_gfx_clamp(int value) {return value < 0 ? 0u : value > 255 ? 255u : (unsigned)value;}
static uint32_t n64_gfx_texel(MipsCpuContext* ctx, const uint8_t* data, unsigned bytes,
                             unsigned bit_address, unsigned fmt, unsigned size, unsigned palette) {
    N64Graphics* g = &ctx->n64.gfx;
    unsigned address = bit_address >> 3, value = address < bytes ? data[address] : 0;
    if (size == 0) value = (value >> ((bit_address & 4) ? 0 : 4)) & 15;
    else if (size == 2) value = address + 1 < bytes ? (value << 8) | data[address + 1] : 0;
    else if (size == 3) return address + 3 < bytes ? ((uint32_t)value << 24) | ((uint32_t)data[address + 1] << 16) |
        ((uint32_t)data[address + 2] << 8) | data[address + 3] : 0;
    if (fmt == 0 && size == 2) return n64_rgba16(value);
    if (fmt == 2) {
        unsigned entry = g->tlut[(size == 0 ? palette * 16 + value : value) & 255];
        if (((g->mode_hi >> 14) & 3) == 3) return ((entry >> 8) * 0x01010100u) | (entry & 255);
        return n64_rgba16(entry);
    }
    if (fmt == 3) {
        unsigned intensity, alpha;
        if (size == 0) {intensity = (value >> 1) * 255 / 7; alpha = (value & 1) * 255;}
        else if (size == 1) {intensity = (value >> 4) * 17; alpha = (value & 15) * 17;}
        else {intensity = value >> 8; alpha = value & 255;}
        return intensity * 0x01010100u | alpha;
    }
    if (fmt == 4) {unsigned intensity = size == 0 ? value * 17 : value; return intensity * 0x01010101u;}
    return 0;
}
static int n64_gfx_wrap(int coord, unsigned mask, unsigned mode, unsigned maximum) {
    if (mode & 2) {if (coord < 0) coord = 0; if ((unsigned)coord > maximum) coord = (int)maximum;}
    if (mask) {unsigned period = 1u << mask, x = (unsigned)coord; coord = (int)(x & (period - 1));
        if ((mode & 1) && (x & period)) coord = (int)period - 1 - coord;}
    return coord;
}
static uint32_t n64_gfx_sample(MipsCpuContext* ctx, unsigned tile, float s, float t) {
    N64Tile* p = &ctx->n64.gfx.tile[tile & 7];
    s *= p->shifts <= 10 ? 1.0f / (float)(1u << p->shifts) : (float)(1u << (16 - p->shifts));
    t *= p->shiftt <= 10 ? 1.0f / (float)(1u << p->shiftt) : (float)(1u << (16 - p->shiftt));
    int x = n64_gfx_wrap(n64_gfx_floor(s - p->sl * 0.25f), p->masks, p->cms, (p->sh - p->sl) / 4);
    int y = n64_gfx_wrap(n64_gfx_floor(t - p->tl * 0.25f), p->maskt, p->cmt, (p->th - p->tl) / 4);
    unsigned stride = p->line * 8; if (!stride) stride = ((p->sh - p->sl) / 4 + 1) * (4u << p->size) / 8;
    unsigned bit = p->tmem * 64 + (unsigned)y * stride * 8 + (unsigned)x * (4u << p->size);
    return n64_gfx_texel(ctx, ctx->n64.gfx.tmem, 4096, bit, p->fmt, p->size, p->palette);
}
static unsigned n64_gfx_source(N64Graphics* g, unsigned mux, unsigned channel, unsigned kind,
                               uint32_t texel, uint32_t shade, uint32_t combined) {
    uint32_t color = 0;
    if (kind == 3) {
        switch (mux) {case 0: color = combined; break; case 1: case 2: color = texel; break;
            case 3: color = g->primitive_color; break; case 4: color = shade; break;
            case 5: color = g->environment_color; break; case 6: return 255; default: return 0;}
        return color & 255;
    }
    if (kind == 2 && mux >= 7 && mux <= 12) {
        switch (mux) {case 7: color = combined; break; case 8: case 9: color = texel; break;
            case 10: color = g->primitive_color; break; case 11: color = shade; break; default: color = g->environment_color;}
        return color & 255;
    }
    switch (mux) {case 0: color = combined; break; case 1: case 2: color = texel; break;
        case 3: color = g->primitive_color; break; case 4: color = shade; break;
        case 5: color = g->environment_color; break; case 6: return 255; default: return 0;}
    return (color >> (24 - channel * 8)) & 255;
}
static uint32_t n64_gfx_combine(MipsCpuContext* ctx, uint32_t texel, uint32_t shade) {
    N64Graphics* g = &ctx->n64.gfx;
    if (((g->mode_hi >> 20) & 3) == 2 || !(g->combine_hi | g->combine_lo)) return texel;
    uint32_t result = 0, hi = g->combine_hi, lo = g->combine_lo;
    unsigned cycles = ((g->mode_hi >> 20) & 3) == 1 ? 2 : 1;
    for (unsigned cycle = 0; cycle < cycles; cycle++) {
        unsigned a = cycle ? (hi >> 5) & 15 : (hi >> 20) & 15, b = cycle ? (lo >> 24) & 15 : lo >> 28;
        unsigned c = cycle ? hi & 31 : (hi >> 15) & 31, d = cycle ? (lo >> 6) & 7 : (lo >> 15) & 7;
        unsigned aa = cycle ? (lo >> 21) & 7 : (hi >> 12) & 7, ab = cycle ? (lo >> 3) & 7 : (lo >> 12) & 7;
        unsigned ac = cycle ? (lo >> 18) & 7 : (hi >> 9) & 7, ad = cycle ? lo & 7 : (lo >> 9) & 7;
        uint32_t out = 0;
        for (unsigned channel = 0; channel < 4; channel++) {
            unsigned k = channel == 3 ? 3 : 0;
            int av = (int)n64_gfx_source(g, channel == 3 ? aa : a, channel, k, texel, shade, result);
            int bv = (int)n64_gfx_source(g, channel == 3 ? ab : b, channel, k == 3 ? 3 : 1, texel, shade, result);
            int cv = (int)n64_gfx_source(g, channel == 3 ? ac : c, channel, k == 3 ? 3 : 2, texel, shade, result);
            int dv = (int)n64_gfx_source(g, channel == 3 ? ad : d, channel, k == 3 ? 3 : 0, texel, shade, result);
            out |= n64_gfx_clamp((av - bv) * cv / 255 + dv) << (24 - channel * 8);
        }
        result = out;
    }
    return result;
}
static void n64_gfx_pixel(MipsCpuContext* ctx, int x, int y, uint32_t rgba, bool fill) {
    N64Graphics* g = &ctx->n64.gfx;
    if (x < 0 || y < 0 || (unsigned)x >= g->color_width || (unsigned)x < g->scissor_x0 ||
        (unsigned)y < g->scissor_y0 || (unsigned)x >= g->scissor_x1 || (unsigned)y >= g->scissor_y1) return;
    unsigned size = g->color_size == 3 ? 4 : 2;
    uint64_t address = g->color_address + ((uint64_t)(unsigned)y * g->color_width + (unsigned)x) * size;
    if (address + size > sizeof(ctx->rdram)) {ctx->fault = true; return;}
    if (!fill && (g->mode_lo & 3) && (rgba & 255) <= (g->blend_color & 255)) return;
    if (!fill && (g->mode_lo & 0x4000) && (rgba & 255) < 255) {
        unsigned alpha = rgba & 255; uint32_t old = size == 2 ? n64_rgba16(n64_gfx_half(ctx, (uint32_t)address)) : n64_gfx_word(ctx, (uint32_t)address);
        uint32_t blend = 255;
        for (unsigned c = 0; c < 3; c++) {unsigned shift = 24 - c * 8;
            blend |= ((((rgba >> shift) & 255) * alpha + ((old >> shift) & 255) * (255 - alpha)) / 255) << shift;}
        rgba = blend;
    }
    if (size == 2) {
        unsigned value = fill ? ((x & 1) ? g->fill_color & 65535 : g->fill_color >> 16) :
            ((rgba >> 27) << 11) | (((rgba >> 19) & 31) << 6) | (((rgba >> 11) & 31) << 1) | ((rgba & 255) >= 128);
        ctx->rdram[address] = (uint8_t)(value >> 8); ctx->rdram[address + 1] = (uint8_t)value;
    } else {uint32_t value = fill ? g->fill_color : rgba;
        for (unsigned i = 0; i < 4; i++) ctx->rdram[address + i] = (uint8_t)(value >> (24 - i * 8));}
    g->pixels++;
}
static void n64_gfx_texture_rect(MipsCpuContext* ctx, uint32_t w0, uint32_t w1, uint32_t st, uint32_t delta, bool flip) {
    N64Graphics* g = &ctx->n64.gfx;
    float x0 = ((w1 >> 12) & 4095) * 0.25f, y0 = (w1 & 4095) * 0.25f;
    float x1 = ((w0 >> 12) & 4095) * 0.25f, y1 = (w0 & 4095) * 0.25f;
    unsigned cycle = (g->mode_hi >> 20) & 3;
    if (cycle >= 2) {x1 += 1; y1 += 1;}
    float s = (int16_t)(st >> 16) / 32.0f, t = (int16_t)st / 32.0f;
    float ds = (int16_t)(delta >> 16) / 1024.0f, dt = (int16_t)delta / 1024.0f;
    if (cycle == 2) ds *= 0.25f;
    int right = n64_gfx_ceil(x1), bottom = n64_gfx_ceil(y1);
    if (right > 1024) right = 1024; if (bottom > 1024) bottom = 1024;
    for (int y = n64_gfx_ceil(y0); y < bottom; y++) for (int x = n64_gfx_ceil(x0); x < right; x++) {
        float ss = s + (flip ? y - y0 : x - x0) * ds, tt = t + (flip ? x - x0 : y - y0) * dt;
        n64_gfx_pixel(ctx, x, y, n64_gfx_combine(ctx, n64_gfx_sample(ctx, (w1 >> 24) & 7, ss, tt), 0xFFFFFFFF), false);
    }
}
static bool n64_rdp_command(MipsCpuContext* ctx, uint32_t w0, uint32_t w1) {
    N64Graphics* g = &ctx->n64.gfx; unsigned op = w0 >> 24;
    N64Tile* p = &g->tile[(w1 >> 24) & 7];
    switch (op) {
        case 0xE6: case 0xE7: case 0xE8: case 0xEA: case 0xEB: case 0xEC: case 0xEE: case 0xF9: return true;
        case 0xE9: ctx->n64.mi[2] |= 32; return true;
        case 0xED: g->scissor_x0 = (w0 >> 12 & 4095) / 4; g->scissor_y0 = (w0 & 4095) / 4;
            g->scissor_x1 = (w1 >> 12 & 4095) / 4; g->scissor_y1 = (w1 & 4095) / 4; return true;
        case 0xEF: g->mode_hi = w0 & 0xFFFFFF; g->mode_lo = w1; return true;
        case 0xF5:
            p->fmt = (w0 >> 21) & 7; p->size = (w0 >> 19) & 3; p->line = (w0 >> 9) & 511; p->tmem = w0 & 511;
            p->palette = (w1 >> 20) & 15; p->cmt = (w1 >> 18) & 3; p->maskt = (w1 >> 14) & 15; p->shiftt = (w1 >> 10) & 15;
            p->cms = (w1 >> 8) & 3; p->masks = (w1 >> 4) & 15; p->shifts = w1 & 15; return true;
        case 0xF2: p->sl = (w0 >> 12) & 4095; p->tl = w0 & 4095; p->sh = (w1 >> 12) & 4095; p->th = w1 & 4095; return true;
        case 0xF0: {unsigned count = ((w1 >> 14) & 1023) + 1, head = p->tmem >= 256 ? p->tmem - 256 : 0;
            for (unsigned i = 0; i < count && head + i < 256; i++) g->tlut[head + i] = n64_gfx_half(ctx, g->texture_address + i * 2); return true;}
        case 0xF3: {unsigned first = (((w0 & 4095) / 4) * g->texture_width + ((w0 >> 12) & 4095) / 4) * (4u << g->texture_size) / 8;
            unsigned bytes = ((((w1 >> 12) & 4095) + 1) * (4u << g->texture_size) + 7) / 8;
            for (unsigned i = 0; i < bytes && p->tmem * 8 + i < 4096; i++) g->tmem[p->tmem * 8 + i] = n64_gfx_byte(ctx, g->texture_address + first + i); return true;}
        case 0xF4: {unsigned x0 = ((w0 >> 12) & 4095) / 4, y0 = (w0 & 4095) / 4;
            unsigned x1 = ((w1 >> 12) & 4095) / 4, y1 = (w1 & 4095) / 4;
            if (x1 < x0 || y1 < y0) return true;
            unsigned rowbytes = ((x1 - x0 + 1) * (4u << g->texture_size) + 7) / 8;
            unsigned stride = p->line ? p->line * 8 : rowbytes;
            for (unsigned y = 0; y <= y1 - y0 && y < 1024; y++) for (unsigned x = 0; x < rowbytes; x++) {
                unsigned dest = p->tmem * 8 + y * stride + x;
                unsigned source = ((y + y0) * g->texture_width + x0) * (4u << g->texture_size) / 8 + x;
                if (dest < 4096) g->tmem[dest] = n64_gfx_byte(ctx, g->texture_address + source);
            } return true;}
        case 0xF6: {int x0 = (int)((w1 >> 12) & 4095) / 4, y0 = (int)(w1 & 4095) / 4;
            int x1 = (int)((w0 >> 12) & 4095) / 4, y1 = (int)(w0 & 4095) / 4;
            bool fill = ((g->mode_hi >> 20) & 3) == 3;
            if (!fill) {x1--; y1--;}
            for (int y = y0; y <= y1; y++) for (int x = x0; x <= x1; x++)
                n64_gfx_pixel(ctx, x, y, n64_gfx_combine(ctx, 0xFFFFFFFF, 0xFFFFFFFF), fill);
            return true;}
        case 0xF7: g->fill_color = w1; return true;
        case 0xF8: g->blend_color = w1; return true;
        case 0xFA: g->primitive_color = w1; return true;
        case 0xFB: g->environment_color = w1; return true;
        case 0xFC: g->combine_hi = w0 & 0xFFFFFF; g->combine_lo = w1; return true;
        case 0xFD: g->texture_format = (w0 >> 21) & 7; g->texture_size = (w0 >> 19) & 3;
            g->texture_width = (w0 & 4095) + 1; g->texture_address = w1 & 0x1FFFFFFF; return true;
        case 0xFE: g->depth_address = w1 & 0x1FFFFFFF; return true;
        case 0xFF: g->color_format = (w0 >> 21) & 7; g->color_size = (w0 >> 19) & 3;
            g->color_width = (w0 & 4095) + 1; g->color_address = w1 & 0x1FFFFFFF; return true;
        default: return false;
    }
}
static void n64_s2dex_load(MipsCpuContext* ctx, uint32_t address) {
    N64Graphics* g = &ctx->n64.gfx; uint32_t type = n64_gfx_word(ctx, address);
    uint32_t source = n64_gfx_address(ctx, n64_gfx_word(ctx, address + 4));
    unsigned head = n64_gfx_half(ctx, address + 8), count = n64_gfx_half(ctx, address + 10);
    unsigned sid = (n64_gfx_half(ctx, address + 14) / 4) & 3;
    uint32_t flag = n64_gfx_word(ctx, address + 16), mask = n64_gfx_word(ctx, address + 20);
    if ((g->object_status[sid] & mask) == flag && mask) return;
    g->object_status[sid] = (g->object_status[sid] & ~mask) | (flag & mask);
    if (type == 0x30) {
        if (head < 256) {ctx->fault = true; return;}
        for (unsigned i = 0; i <= count && head - 256 + i < 256; i++) g->tlut[head - 256 + i] = n64_gfx_half(ctx, source + i * 2);
    } else if (type == 0x1033 || type == 0xFC1034) {
        unsigned bytes = type == 0x1033 ? (count + 1) * 8 : ((count + 1) / 4) * 8 * ((n64_gfx_half(ctx, address + 12) + 1) / 4);
        for (unsigned i = 0; i < bytes && head * 8 + i < 4096; i++) g->tmem[head * 8 + i] = n64_gfx_byte(ctx, source + i);
    } else {fprintf(stderr, "Unsupported S2DEX texture load type %08X\n", type); ctx->fault = true;}
}
static void n64_s2dex_background(MipsCpuContext* ctx, uint32_t address, bool scaled) {
    N64Graphics* g = &ctx->n64.gfx;
    unsigned width = n64_gfx_half(ctx, address + 2) / 4, height = n64_gfx_half(ctx, address + 10) / 4;
    uint32_t source = n64_gfx_address(ctx, n64_gfx_word(ctx, address + 16));
    float x0 = (int16_t)n64_gfx_half(ctx, address + 4) * 0.25f, y0 = (int16_t)n64_gfx_half(ctx, address + 12) * 0.25f;
    float sx = scaled ? n64_gfx_half(ctx, address + 28) / 1024.0f : 1, sy = scaled ? n64_gfx_half(ctx, address + 30) / 1024.0f : 1;
    float s0 = n64_gfx_half(ctx, address) / 32.0f, t0 = n64_gfx_half(ctx, address + 8) / 32.0f;
    unsigned fmt = n64_gfx_byte(ctx, address + 22), size = n64_gfx_byte(ctx, address + 23), palette = n64_gfx_half(ctx, address + 24);
    unsigned flags = n64_gfx_half(ctx, address + 26);
    int right = n64_gfx_ceil(x0 + n64_gfx_half(ctx, address + 6) / 4.0f), bottom = n64_gfx_ceil(y0 + n64_gfx_half(ctx, address + 14) / 4.0f);
    if (!width || !height || source >= sizeof(ctx->rdram)) return;
    if (right > 1024) right = 1024; if (bottom > 1024) bottom = 1024;
    for (int y = n64_gfx_ceil(y0); y < bottom; y++) for (int x = n64_gfx_ceil(x0); x < right; x++) {
        int s = n64_gfx_floor(s0 + (x - x0) * sx), t = n64_gfx_floor(t0 + (y - y0) * sy);
        s = ((s % (int)width) + (int)width) % (int)width; t = ((t % (int)height) + (int)height) % (int)height;
        if (flags & 1) s = (int)width - 1 - s;
        uint32_t color = n64_gfx_texel(ctx, ctx->rdram + source, (unsigned)sizeof(ctx->rdram) - source,
            ((unsigned)t * width + (unsigned)s) * (4u << size), fmt, size, palette);
        n64_gfx_pixel(ctx, x, y, n64_gfx_combine(ctx, color, 0xFFFFFFFF), false);
    }
    (void)g;
}
static void n64_s2dex_object(MipsCpuContext* ctx, uint32_t address, unsigned transform) {
    N64Graphics* g = &ctx->n64.gfx;
    float x0 = (int16_t)n64_gfx_half(ctx, address) / 4.0f, y0 = (int16_t)n64_gfx_half(ctx, address + 8) / 4.0f;
    float sx = n64_gfx_half(ctx, address + 2) / 1024.0f, sy = n64_gfx_half(ctx, address + 10) / 1024.0f;
    unsigned width = n64_gfx_half(ctx, address + 4) / 32, height = n64_gfx_half(ctx, address + 12) / 32;
    unsigned stride = n64_gfx_half(ctx, address + 16) * 8, head = n64_gfx_half(ctx, address + 18) * 8;
    unsigned fmt = n64_gfx_byte(ctx, address + 20), size = n64_gfx_byte(ctx, address + 21);
    unsigned palette = n64_gfx_byte(ctx, address + 22), flags = n64_gfx_byte(ctx, address + 23);
    if (sx <= 0 || sy <= 0 || !width || !height) return;
    float a = 1, b = 0, c = 0, d = 1, tx = 0, ty = 0;
    if (transform) {tx = g->object_x; ty = g->object_y;
        if (transform == 2) {a = g->object_a; b = g->object_b; c = g->object_c; d = g->object_d;}
        else {a = 1 / g->object_sx; d = 1 / g->object_sy;}}
    float det = a * d - b * c; if (det > -0.000001f && det < 0.000001f) return;
    float left = 1e9f, top = 1e9f, right = -1e9f, bottom = -1e9f;
    for (unsigned i = 0; i < 4; i++) {float ox = x0 + ((i & 1) ? width / sx : 0), oy = y0 + ((i & 2) ? height / sy : 0);
        float x = a * ox + b * oy + tx, y = c * ox + d * oy + ty;
        if (x < left) left = x; if (x > right) right = x; if (y < top) top = y; if (y > bottom) bottom = y;}
    int xstart = n64_gfx_ceil(left), ystart = n64_gfx_ceil(top), xend = n64_gfx_ceil(right), yend = n64_gfx_ceil(bottom);
    if (xstart < 0) xstart = 0; if (ystart < 0) ystart = 0; if (xend > 1024) xend = 1024; if (yend > 1024) yend = 1024;
    for (int y = ystart; y < yend; y++) for (int x = xstart; x < xend; x++) {
        float ox = (d * (x - tx) - b * (y - ty)) / det, oy = (-c * (x - tx) + a * (y - ty)) / det;
        int s = n64_gfx_floor((ox - x0) * sx), t = n64_gfx_floor((oy - y0) * sy);
        if (s < 0 || t < 0 || (unsigned)s >= width || (unsigned)t >= height) continue;
        if (flags & 1) s = (int)width - 1 - s; if (flags & 16) t = (int)height - 1 - t;
        uint32_t color = n64_gfx_texel(ctx, g->tmem, 4096, (head + (unsigned)t * stride) * 8 + (unsigned)s * (4u << size), fmt, size, palette);
        n64_gfx_pixel(ctx, x, y, n64_gfx_combine(ctx, color, 0xFFFFFFFF), false);
    }
}
static void n64_gfx_list(MipsCpuContext* ctx, uint32_t start, bool s2dex) {
    N64Graphics* g = &ctx->n64.gfx; uint32_t stack[32], pc = start; unsigned depth = 0;
    uint32_t half1 = 0, half0 = 0, select_word = 0;
    for (unsigned count = 0; count < 1000000 && !ctx->fault; count++) {
        if ((uint64_t)pc + 8 > sizeof(ctx->rdram)) {fprintf(stderr, "N64 display list outside RDRAM: %08X\n", pc); ctx->fault = true; return;}
        uint32_t w0 = n64_gfx_word(ctx, pc), w1 = n64_gfx_word(ctx, pc + 4); unsigned op = w0 >> 24;
        pc += 8; g->commands++;
        if (op == 0xB8 || op == 0xDF) {if (!depth) return; pc = stack[--depth]; continue;}
        if (op == 6 || op == 0xDE) {if (!((w0 >> 16) & 1)) {
                if (depth == 32) {ctx->fault = true; return;} stack[depth++] = pc;}
            pc = n64_gfx_address(ctx, w1); continue;}
        if (op == 0xBC) {unsigned index = w0 & 255, offset = (w0 >> 8) & 65535;
            if (index == 6) g->segments[(offset / 4) & 15] = w1 & 0x1FFFFFFF;
            else if (index == 8 && s2dex) g->object_status[(offset / 4) & 3] = w1;
            continue;}
        if (op == 0xBA || op == 0xB9) {unsigned shift = (w0 >> 8) & 255, bits = w0 & 255;
            if (shift < 32 && bits && bits <= 32 - shift) {uint32_t mask = bits == 32 ? ~0u : ((1u << bits) - 1) << shift;
                uint32_t* mode = op == 0xBA ? &g->mode_hi : &g->mode_lo; *mode = (*mode & ~mask) | (w1 & mask);} continue;}
        if (op == 0xE1 || op == 0xB4) {half1 = w1; continue;}
        if (op == 0xE4 || op == 0xE5) {
            uint32_t next0 = n64_gfx_word(ctx, pc), next1 = n64_gfx_word(ctx, pc + 4);
            if ((next0 >> 24) == 0xB4 || (next0 >> 24) == 0xE1) {
                uint32_t delta = n64_gfx_word(ctx, pc + 12); pc += 16;
                n64_gfx_texture_rect(ctx, w0, w1, next1, delta, op == 0xE5);
            } else {half0 = w1; select_word = w0;}
            continue;
        }
        if (op == 0xB3 || op == 0xF1) {half0 = w1; continue;}
        if (s2dex && (op == 1 || op == 2)) {n64_s2dex_background(ctx, n64_gfx_address(ctx, w1), op == 1); continue;}
        if (s2dex && (op == 3 || op == 4 || op == 0xB2)) {n64_s2dex_object(ctx, n64_gfx_address(ctx, w1), op == 4 ? 2 : op == 0xB2 ? 1 : 0); continue;}
        if (s2dex && op == 5) {uint32_t addr = n64_gfx_address(ctx, w1); unsigned offset = w0 & 65535;
            if (offset == 0) {g->object_a = (int32_t)n64_gfx_word(ctx, addr) / 65536.0f; g->object_b = (int32_t)n64_gfx_word(ctx, addr + 4) / 65536.0f;
                g->object_c = (int32_t)n64_gfx_word(ctx, addr + 8) / 65536.0f; g->object_d = (int32_t)n64_gfx_word(ctx, addr + 12) / 65536.0f; addr += 16;}
            g->object_x = (int16_t)n64_gfx_half(ctx, addr) / 4.0f; g->object_y = (int16_t)n64_gfx_half(ctx, addr + 2) / 4.0f;
            g->object_sx = n64_gfx_half(ctx, addr + 4) / 1024.0f; g->object_sy = n64_gfx_half(ctx, addr + 6) / 1024.0f;
            if (!g->object_sx) g->object_sx = 1; if (!g->object_sy) g->object_sy = 1; continue;}
        if (s2dex && op >= 0xC1 && op <= 0xC4) {uint32_t addr = n64_gfx_address(ctx, w1); n64_s2dex_load(ctx, addr);
            if (op != 0xC1) n64_s2dex_object(ctx, addr + 24, op == 0xC2 ? 2 : op == 0xC4 ? 1 : 0); continue;}
        if (s2dex && op == 0xB0) {unsigned sid = (select_word >> 16) & 255; uint32_t dest = ((w0 & 65535) << 16) | (select_word & 65535);
            if ((g->object_status[(sid / 4) & 3] & w1) != half0) {g->object_status[(sid / 4) & 3] = (g->object_status[(sid / 4) & 3] & ~w1) | (half0 & w1);
                if (!((w0 >> 16) & 255)) {if (depth == 32) {ctx->fault = true; return;} stack[depth++] = pc;} pc = n64_gfx_address(ctx, dest);} continue;}
        if (op >= 0xE6 && n64_rdp_command(ctx, w0, w1)) continue;
        if (op == 0 || op == 0xB1 || op == 0xBB || op == 0xB6 || op == 0xB7 || op == 0xBE || op == 0xBF) {
            if (op == 0xBF || (!s2dex && op == 0xB1)) {fprintf(stderr, "N64 F3DEX triangle rendering is not implemented\n"); ctx->fault = true;}
            continue;}
        fprintf(stderr, "Unsupported N64 %s display-list command %08X %08X at %08X\n", s2dex ? "S2DEX" : "F3DEX", w0, w1, pc - 8);
        ctx->fault = true; return;
    }
    if (!ctx->fault) {fprintf(stderr, "N64 display list exceeded command budget\n"); ctx->fault = true;}
    (void)half1;
}
static void n64_run_rdp(MipsCpuContext* ctx) {
    uint32_t pc = ctx->n64.dp[2] & 0xFFFFFF, end = ctx->n64.dp[1] & 0xFFFFFF;
    bool dmem = (ctx->n64.dp[3] & 1) != 0;
    for (unsigned count = 0; pc < end && count < 1000000 && !ctx->fault; count++) {
        uint32_t w0, w1;
        if (dmem) {unsigned p = pc & 4095; w0 = ((uint32_t)ctx->n64.dmem[p] << 24) | ((uint32_t)ctx->n64.dmem[(p + 1) & 4095] << 16) |
            ((uint32_t)ctx->n64.dmem[(p + 2) & 4095] << 8) | ctx->n64.dmem[(p + 3) & 4095];
            w1 = ((uint32_t)ctx->n64.dmem[(p + 4) & 4095] << 24) | ((uint32_t)ctx->n64.dmem[(p + 5) & 4095] << 16) |
                ((uint32_t)ctx->n64.dmem[(p + 6) & 4095] << 8) | ctx->n64.dmem[(p + 7) & 4095];
        } else {w0 = n64_gfx_word(ctx, pc); w1 = n64_gfx_word(ctx, pc + 4);}
        pc += 8; ctx->n64.gfx.commands++;
        w0 |= 0xC0000000u;
        if ((w0 >> 24) == 0xE4 || (w0 >> 24) == 0xE5) {
            if (dmem) {fprintf(stderr, "N64 DMEM texture rectangle parameters unsupported\n"); ctx->fault = true; break;}
            n64_gfx_texture_rect(ctx, w0, w1, n64_gfx_word(ctx, pc), n64_gfx_word(ctx, pc + 4), (w0 >> 24) == 0xE5); pc += 8;
        } else if (!n64_rdp_command(ctx, w0, w1)) {fprintf(stderr, "Unsupported N64 RDP command %08X at %08X\n", w0, pc - 8); ctx->fault = true;}
    }
    ctx->n64.dp[2] = pc; ctx->n64.dp[3] &= ~0x600u;
}
static void n64_run_rsp(MipsCpuContext* ctx) {
    N64Graphics* g = &ctx->n64.gfx; uint32_t task[16];
    for (unsigned i = 0; i < 16; i++) {unsigned p = 0xFC0 + i * 4;
        task[i] = ((uint32_t)ctx->n64.dmem[p] << 24) | ((uint32_t)ctx->n64.dmem[p + 1] << 16) |
            ((uint32_t)ctx->n64.dmem[p + 2] << 8) | ctx->n64.dmem[p + 3];}
    if (task[0] == 1) {
        bool s2dex = false; uint32_t data = task[6] & 0x1FFFFFFF, size = task[7];
        if (size > 4096) size = 4096;
        for (unsigned i = 0; i + 5 <= size && (uint64_t)data + i + 5 <= sizeof(ctx->rdram); i++)
            if (!memcmp(ctx->rdram + data + i, "S2DEX", 5)) {s2dex = true; break;}
        memset(g->segments, 0, sizeof(g->segments)); memset(g->object_status, 0, sizeof(g->object_status));
        g->object_a = g->object_d = g->object_sx = g->object_sy = 1; g->object_b = g->object_c = g->object_x = g->object_y = 0;
        if (!g->scissor_x1) {g->scissor_x1 = 1024; g->scissor_y1 = 1024;}
        if (!g->primitive_color) g->primitive_color = 0xFFFFFFFF;
        if (g->tasks < 3) fprintf(stderr, "N64 graphics task %llu: %s data=%08X bytes=%u\n", (unsigned long long)g->tasks, s2dex ? "S2DEX" : "F3DEX", task[12], task[13]);
        g->tasks++; n64_gfx_list(ctx, task[12] & 0x1FFFFFFF, s2dex);
    } else if (task[0] == 2) {g->audio_tasks++; /* Audio synthesis is separate from graphics task scheduling. */}
    else {fprintf(stderr, "Unsupported N64 RSP task type %u\n", task[0]); ctx->fault = true;}
    ctx->n64.sp[4] |= 0x203; if (ctx->n64.sp[4] & 0x40) ctx->n64.mi[2] |= 1;
}
'''
