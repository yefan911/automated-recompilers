"""N64 bus/DMA/Joybus and VI scanout. Device timing remains approximate.

SP DMA and command bits follow SGI's RSP Programmer's Guide, chapter 4.
"""

N64_TYPES = r'''
typedef struct {
    uint32_t vi[14], pi[13], mi[4], sp[8], dp[8], ai[6], si[7], ri[8];
    uint32_t rdram_regs[10], sp_pc, sp_ibist;
    uint8_t dmem[0x1000], imem[0x1000];
    uint8_t pif[64], eeprom[2048]; /* One controller, no accessory; volatile 16-Kbit EEPROM. */
    bool pif_commands;
    int8_t stick_x, stick_y;
    uint32_t ai_address[2], ai_length[2];
    unsigned ai_count;
    uint64_t ai_fraction, ai_consumed_bytes, hardware_ticks, dma_bytes;
    N64Graphics gfx;
} N64Hardware;
'''

N64_BUS = r'''
static void n64_run_rsp(MipsCpuContext* ctx);
static void n64_run_rdp(MipsCpuContext* ctx);
static inline void n64_init_hardware(MipsCpuContext* ctx) {
    /* Entry is post-IPL, with RDRAM already configured and the ROM copied. */
    ctx->n64.ri[0] = 0x0E; ctx->n64.ri[3] = 0x14; /* RI_MODE, RI_SELECT */
    ctx->n64.mi[1] = 0x02020102; ctx->n64.sp[4] = 1;
    ctx->n64.dp[3] = 0x80; /* RDP command buffer ready. */
    memset(ctx->n64.eeprom, 0xFF, sizeof(ctx->n64.eeprom));
}
static inline void n64_update_interrupts(MipsCpuContext* ctx) {
    if (ctx->n64.mi[2] & ctx->n64.mi[3]) ctx->cop0[13] |= 0x400;
    else ctx->cop0[13] &= ~0x400u;
}
static inline uint32_t n64_flag_command(uint32_t state, uint32_t value, unsigned clear, unsigned set, uint32_t mask) {
    bool c = (value & (1u << clear)) != 0, s = (value & (1u << set)) != 0;
    if (c != s) state = c ? state & ~mask : state | mask;
    return state;
}
static inline void n64_hardware_tick(MipsCpuContext* ctx) {
    ctx->n64.hardware_ticks++;
    if (!(ctx->n64.hardware_ticks & 31)) {
        unsigned total = ctx->n64.vi[6] & 1023;
        if (!total) total = 525;
        ctx->n64.vi[4] = (ctx->n64.vi[4] + 1) % total;
        if (ctx->n64.vi[4] == (ctx->n64.vi[3] & 1023)) ctx->n64.mi[2] |= 8;
    }
    if (ctx->n64.ai_count && (ctx->n64.ai[2] & 1)) {
        /* NTSC DAC clock; approximate shared dispatch clock = 525*32*60 Hz. */
        ctx->n64.ai_fraction += 48681818;
        uint64_t period = ((uint64_t)(ctx->n64.ai[4] & 0x3FFF) + 1) * 1008000;
        uint64_t bytes = (ctx->n64.ai_fraction / period) * 4;
        ctx->n64.ai_fraction %= period;
        while (bytes && ctx->n64.ai_count) {
            uint32_t consume = bytes > ctx->n64.ai_length[0] ? ctx->n64.ai_length[0] : (uint32_t)bytes;
            ctx->n64.ai_length[0] -= consume; ctx->n64.ai_address[0] += consume;
            ctx->n64.ai_consumed_bytes += consume; bytes -= consume;
            if (!ctx->n64.ai_length[0]) {
                ctx->n64.ai_count--; ctx->n64.mi[2] |= 4;
                ctx->n64.ai_address[0] = ctx->n64.ai_address[1]; ctx->n64.ai_length[0] = ctx->n64.ai_length[1];
                ctx->n64.ai_length[1] = 0;
            }
        }
    }
    n64_update_interrupts(ctx);
}
static inline uint16_t n64_controller_buttons(MipsCpuContext* ctx) {
    uint32_t value = ctx->controller_state;
    return (uint16_t)(((value & 1) ? 0x100 : 0) | ((value & 2) ? 0x200 : 0) |
        ((value & 4) ? 0x400 : 0) | ((value & 8) ? 0x800 : 0) |
        ((value & 16) ? 0x1000 : 0) | ((value & 32) ? 0x8000 : 0) |
        ((value & 64) ? 0x4000 : 0) | ((value & 128) ? 0x2000 : 0));
}
static inline void n64_pif_process(MipsCpuContext* ctx) {
    uint8_t* pif = ctx->n64.pif;
    if (pif[63] & 1) ctx->n64.pif_commands = true;
    if (pif[63] & 8) { pif[63] &= (uint8_t)~8u; ctx->n64.pif_commands = false; }
    if (!ctx->n64.pif_commands) return;
    unsigned pos = 0, channel = 0;
    while (pos < 63 && channel < 6) {
        uint8_t token = pif[pos];
        if (token == 0xFE) break;
        if (token == 0xFF) {pos++; continue;}
        if (!token || token == 0xFD) {pos++; channel++; continue;}
        if (pos + 2 > 63) break;
        unsigned tx = token & 63, rx = pif[pos + 1] & 63;
        if (!tx || pos + 2 + tx + rx > 63) {pif[pos + 1] |= 0x40; break;}
        uint8_t* request = pif + pos + 2; uint8_t* reply = request + tx;
        pif[pos + 1] &= 63; memset(reply, 0, rx);
        bool response = false;
        if (channel == 0) {
            if ((request[0] == 0 || request[0] == 0xFF) && rx >= 3) {
                reply[0] = 5; reply[1] = 0; reply[2] = 0; response = true;
            } else if (request[0] == 1 && rx >= 4) {
                uint16_t buttons = n64_controller_buttons(ctx);
                reply[0] = (uint8_t)(buttons >> 8); reply[1] = (uint8_t)buttons;
                reply[2] = (uint8_t)ctx->n64.stick_x; reply[3] = (uint8_t)ctx->n64.stick_y; response = true;
            }
        } else if (channel == 4) {
            if ((request[0] == 0 || request[0] == 0xFF) && rx >= 3) {
                reply[0] = 0; reply[1] = 0xC0; reply[2] = 0; response = true;
            } else if (request[0] == 4 && tx >= 2 && rx >= 8) {
                memcpy(reply, ctx->n64.eeprom + (unsigned)request[1] * 8, 8); response = true;
            } else if (request[0] == 5 && tx >= 10 && rx >= 1) {
                memcpy(ctx->n64.eeprom + (unsigned)request[1] * 8, request + 2, 8); reply[0] = 0; response = true;
            }
        }
        if (!response) pif[pos + 1] |= 0x80; /* Timeout for absent ports/accessories. */
        pos += 2 + tx + rx; channel++;
    }
    pif[63] &= (uint8_t)~1u;
}
static inline void n64_si_dma(MipsCpuContext* ctx, bool to_pif, uint32_t pif_address) {
    uint32_t dram = ctx->n64.si[0] & 0xFFFFF8;
    if ((pif_address & 0x1FFFFFFF) != 0x1FC007C0 || (uint64_t)dram + 64 > sizeof(ctx->rdram)) {
        fprintf(stderr, "N64 SI DMA outside PIF/RDRAM: %08X, %08X\n", pif_address, dram); ctx->fault = true; return;
    }
    if (to_pif) {memcpy(ctx->n64.pif, ctx->rdram + dram, 64); n64_pif_process(ctx);}
    else {n64_pif_process(ctx); memcpy(ctx->rdram + dram, ctx->n64.pif, 64); mips_mark_loaded(ctx, dram, 64);}
    ctx->n64.si[6] = 0x1000; ctx->n64.mi[2] |= 2; ctx->n64.dma_bytes += 64;
}
static inline void n64_sp_dma(MipsCpuContext* ctx, bool to_rdram, uint32_t value) {
    uint32_t mem = ctx->n64.sp[0] & 0x1FF8, dram = ctx->n64.sp[1] & 0xFFFFF8;
    unsigned length = ((value & 4095) | 7) + 1, count = ((value >> 12) & 255) + 1, skip = (value >> 20) & 4095;
    uint8_t* ram = (mem & 4096) ? ctx->n64.imem : ctx->n64.dmem;
    unsigned bank = mem & 4096;
    for (unsigned row = 0; row < count; row++) {
        /* Unpopulated RDRAM banks read as zero. libdragon's IPL3 uses an
           entire DMA row from an absent bank to clear SP memory. */
        bool empty_bank = !to_rdram && dram >= sizeof(ctx->rdram) && dram <= 0x1000000u - length;
        if (!empty_bank && (uint64_t)dram + length > sizeof(ctx->rdram)) {
            fprintf(stderr, "N64 SP DMA outside RDRAM at %08X (%u bytes)\n", dram, length); ctx->fault = true; return;
        }
        for (unsigned i = 0; i < length; i++) {
            if (to_rdram) ctx->rdram[dram + i] = ram[(mem + i) & 4095];
            else ram[(mem + i) & 4095] = empty_bank ? 0 : ctx->rdram[dram + i];
        }
        if (to_rdram) mips_mark_loaded(ctx, dram, length);
        ctx->n64.dma_bytes += length;
        mem = bank | ((mem + length) & 4095); dram += length + skip;
    }
    ctx->n64.sp[0] = mem; ctx->n64.sp[1] = dram;
    ctx->n64.sp[2] = ctx->n64.sp[3] = (value & 0xFFF00000) | 0xFF8;
}
static inline uint8_t n64_cart_read8(uint32_t phys) {
    uint32_t off = phys - 0x10000000u;
    return off < sizeof(n64_cartridge) ? n64_cartridge[off] : 0;
}
static inline uint32_t n64_io_read32(MipsCpuContext* ctx, uint32_t phys) {
    uint32_t bank = phys & 0xFFF00000u, off = (phys & 0xFFFFFu) / 4;
    if (phys >= 0x1FC007C0 && phys <= 0x1FC007FC) {
        off = phys - 0x1FC007C0;
        return ((uint32_t)ctx->n64.pif[off] << 24) | ((uint32_t)ctx->n64.pif[off + 1] << 16) |
            ((uint32_t)ctx->n64.pif[off + 2] << 8) | ctx->n64.pif[off + 3];
    }
    if (bank == 0x03F00000u && off < 10) return ctx->n64.rdram_regs[off];
    if (bank == 0x04400000u && off < 14) {
        return ctx->n64.vi[off];
    }
    if (bank == 0x04600000u && off < 13) return ctx->n64.pi[off];
    if (bank == 0x04300000u && off < 4) return ctx->n64.mi[off];
    if (phys == 0x04080000) return ctx->n64.sp_pc;
    if (phys == 0x04080004) return ctx->n64.sp_ibist;
    if (bank == 0x04000000u && (phys & 0xFFFFFu) >= 0x40000 && off - 0x10000 < 8) {
        unsigned reg = off - 0x10000;
        if (reg == 7) {uint32_t old = ctx->n64.sp[7]; ctx->n64.sp[7] = 1; return old;}
        return ctx->n64.sp[reg];
    }
    if (bank == 0x04100000u && off < 8) return ctx->n64.dp[off];
    if (bank == 0x04500000u && off < 6) {
        if (off == 1) return ctx->n64.ai_count ? ctx->n64.ai_length[0] : 0;
        if (off == 3) return (ctx->n64.ai_count ? 0x40000000u : 0) | (ctx->n64.ai_count == 2 ? 0x80000000u : 0);
        return ctx->n64.ai[off];
    }
    if (bank == 0x04700000u && off < 8) return ctx->n64.ri[off];
    if (bank == 0x04800000u && off < 7) return ctx->n64.si[off];
    return 0;
}
static inline void n64_io_write32(MipsCpuContext* ctx, uint32_t phys, uint32_t value) {
    uint32_t bank = phys & 0xFFF00000u, off = (phys & 0xFFFFFu) / 4;
    if (phys >= 0x1FC007C0 && phys <= 0x1FC007FC) {
        off = phys - 0x1FC007C0;
        for (unsigned i = 0; i < 4; i++) ctx->n64.pif[off + i] = (uint8_t)(value >> (24 - i * 8));
        if (off == 60) n64_pif_process(ctx);
    } else if (bank == 0x03F00000u && off < 10) ctx->n64.rdram_regs[off] = value;
    else if (phys == 0x04080000) ctx->n64.sp_pc = value & 0xFFC;
    else if (phys == 0x04080004) ctx->n64.sp_ibist = value;
    else if (bank == 0x04400000u && off < 14) {
        if (off == 4) ctx->n64.mi[2] &= ~8u; else ctx->n64.vi[off] = value;
    } else if (bank == 0x04600000u && off < 13) {
        if (off != 4) ctx->n64.pi[off] = value;
        if (off == 3) { /* PI_WR_LEN: cartridge -> RDRAM, encoded length is bytes minus one. */
            uint32_t dram = ctx->n64.pi[0] & 0xFFFFFF, cart = ctx->n64.pi[1];
            uint64_t count = (uint64_t)(value & 0xFFFFFF) + 1;
            uint64_t cart_off = (uint64_t)cart - 0x10000000u;
            if (cart < 0x10000000u || cart_off + count > 0x04000000u || dram >= sizeof(ctx->rdram) || count > 0x04000000u) {
                fprintf(stderr, "N64 PI DMA outside cartridge bus/RDRAM: %08X -> %08X (%llu bytes)\n", cart, dram, (unsigned long long)count);
                ctx->fault = true; return;
            }
            for (uint64_t i = 0; i < count; i++) {
                uint64_t source = cart_off + i;
                uint32_t target = (uint32_t)((dram + i) & (sizeof(ctx->rdram) - 1));
                ctx->rdram[target] = source < sizeof(n64_cartridge) ? n64_cartridge[source] : (uint8_t)(((0x10000000u + (source & ~3ull)) & 0xFFFFu) >> ((source & 1u) ? 0u : 8u));
            }
            if ((uint64_t)dram + count <= sizeof(ctx->rdram)) mips_mark_loaded(ctx, dram, (size_t)count);
            else { mips_mark_loaded(ctx, dram, sizeof(ctx->rdram) - dram); mips_mark_loaded(ctx, 0, (size_t)(count - (sizeof(ctx->rdram) - dram))); }
            ctx->n64.dma_bytes += count;
            ctx->n64.pi[0] = dram + (uint32_t)count; ctx->n64.pi[1] = cart + (uint32_t)count;
            ctx->n64.pi[4] = 8; ctx->n64.mi[2] |= 16;
        } else if (off == 2) {
            fprintf(stderr, "N64 PI DMA to cartridge/save hardware is not implemented\n"); ctx->fault = true;
        } else if (off == 4) {
            if (value & 1) ctx->n64.pi[4] &= ~7u;
            if (value & 2) {ctx->n64.pi[4] &= ~8u; ctx->n64.mi[2] &= ~16u;}
        }
    } else if (bank == 0x04300000u && off < 4) {
        if (off == 3) {
            for (unsigned i = 0; i < 6; i++) { if (value & (1u << (i * 2))) ctx->n64.mi[3] &= ~(1u << i); if (value & (2u << (i * 2))) ctx->n64.mi[3] |= 1u << i; }
        } else if (off == 0) {
            ctx->n64.mi[0] = (ctx->n64.mi[0] & ~127u) | (value & 127);
            ctx->n64.mi[0] = n64_flag_command(ctx->n64.mi[0], value, 7, 8, 0x80);
            ctx->n64.mi[0] = n64_flag_command(ctx->n64.mi[0], value, 9, 10, 0x100);
            ctx->n64.mi[0] = n64_flag_command(ctx->n64.mi[0], value, 12, 13, 0x200);
            if (value & 0x800) ctx->n64.mi[2] &= ~32u;
        }
    } else if (bank == 0x04000000u && (phys & 0xFFFFFu) >= 0x40000 && off - 0x10000 < 8) {
        unsigned reg = off - 0x10000;
        if (reg == 4) {
            uint32_t status = ctx->n64.sp[4];
            status = n64_flag_command(status, value, 0, 1, 1);
            if (value & 4) status &= ~2u;
            ctx->n64.mi[2] = n64_flag_command(ctx->n64.mi[2], value, 3, 4, 1);
            status = n64_flag_command(status, value, 5, 6, 32);
            status = n64_flag_command(status, value, 7, 8, 64);
            for (unsigned i = 0; i < 8; i++) status = n64_flag_command(status, value, 9 + i * 2, 10 + i * 2, 128u << i);
            ctx->n64.sp[4] = status;
            if (!(status & 1)) n64_run_rsp(ctx);
        } else if (reg == 2 || reg == 3) n64_sp_dma(ctx, reg == 3, value);
        else if (reg == 7) ctx->n64.sp[7] = 0;
        else if (reg < 2) ctx->n64.sp[reg] = value & (reg ? 0xFFFFFFu : 0x1FFFu);
    } else if (bank == 0x04100000u && off < 8) {
        if (off == 0) {ctx->n64.dp[0] = value & 0xFFFFF8; ctx->n64.dp[2] = ctx->n64.dp[0];}
        else if (off == 1) {ctx->n64.dp[1] = value & 0xFFFFF8; if (!(ctx->n64.dp[3] & 2)) n64_run_rdp(ctx);}
        else if (off == 3) {
            uint32_t status = ctx->n64.dp[3];
            for (unsigned i = 0; i < 3; i++) status = n64_flag_command(status, value, i * 2, i * 2 + 1, 1u << i);
            ctx->n64.dp[3] = status;
            for (unsigned i = 0; i < 4; i++) if (value & (1u << (6 + i))) ctx->n64.dp[7 - i] = 0;
            if (!(status & 2) && ctx->n64.dp[2] != ctx->n64.dp[1]) n64_run_rdp(ctx);
        }
    } else if (bank == 0x04500000u && off < 6) {
        if (off == 1) {
            uint32_t length = value & 0x3FFF8, addr = ctx->n64.ai[0] & 0xFFFFF8;
            if ((uint64_t)addr + length > sizeof(ctx->rdram)) {fprintf(stderr, "N64 AI DMA outside RDRAM\n"); ctx->fault = true; return;}
            if (length && ctx->n64.ai_count < 2) {
                unsigned slot = ctx->n64.ai_count++;
                ctx->n64.ai_address[slot] = addr; ctx->n64.ai_length[slot] = length;
            }
        } else if (off == 3) ctx->n64.mi[2] &= ~4u;
        else ctx->n64.ai[off] = value;
    } else if (bank == 0x04700000u && off < 8) ctx->n64.ri[off] = value;
    else if (bank == 0x04800000u && off < 7) {
        ctx->n64.si[off] = value;
        if (off == 1 || off == 4) n64_si_dma(ctx, off == 4, value);
        else if (off == 6) {ctx->n64.si[6] = 0; ctx->n64.mi[2] &= ~2u;}
    }
    n64_update_interrupts(ctx);
}
'''

N64_VIDEO = r'''
static inline void n64_render_framebuffer(MipsCpuContext* ctx, uint32_t* pixels, unsigned width, unsigned height) {
    uint32_t origin = ctx->n64.vi[1] & 0xFFFFFF, stride = ctx->n64.vi[2] & 0xFFF;
    unsigned format = ctx->n64.vi[0] & 3;
    memset(pixels, 0, (size_t)width * height * sizeof(*pixels));
    if (format < 2 || !stride) return;
    unsigned h = ctx->n64.vi[9], v = ctx->n64.vi[10];
    unsigned xs = ctx->n64.vi[12] & 0xFFF, ys = ctx->n64.vi[13] & 0xFFF;
    unsigned visible_width = (h & 1023) > (h >> 16 & 1023) && xs ? ((h & 1023) - (h >> 16 & 1023)) * xs / 1024 : stride;
    unsigned visible_height = (v & 1023) > (v >> 16 & 1023) && ys ? ((v & 1023) - (v >> 16 & 1023)) * ys / 2048 : height;
    if (!visible_width || !visible_height) return;
    if (visible_width > stride) visible_width = stride;
    for (unsigned y = 0; y < height; y++) for (unsigned x = 0; x < width; x++) {
        unsigned sx = x * visible_width / width, sy = y * visible_height / height;
        uint64_t address = (uint64_t)origin + ((uint64_t)sy * stride + sx) * (format == 2 ? 2 : 4);
        if (address + (format == 2 ? 2u : 4u) > sizeof(ctx->rdram)) continue;
        if (format == 2) {
            unsigned c = ((unsigned)ctx->rdram[address] << 8) | ctx->rdram[address + 1];
            unsigned r = c >> 11, g = (c >> 6) & 31, b = (c >> 1) & 31;
            pixels[y * width + x] = ((r * 255 / 31) << 16) | ((g * 255 / 31) << 8) | (b * 255 / 31);
        } else pixels[y * width + x] = ((uint32_t)ctx->rdram[address] << 16) | ((uint32_t)ctx->rdram[address + 1] << 8) | ctx->rdram[address + 2];
    }
}
'''
