"""ARMv4T fallback for indirect branches and code copied into GBA RAM.

The generated executable keeps its AOT blocks. Instructions outside those
blocks use the same memory bus and flag helpers, without a separate emulator.
"""

GBA_CPU = r'''
static bool gba_condition(ArmCpuContext* ctx, unsigned c) {
    bool n = (ctx->cpsr >> 31) != 0, z = ctx->flag_z;
    bool carry = (ctx->cpsr & 0x20000000u) != 0, v = (ctx->cpsr & 0x10000000u) != 0;
    switch (c) {
        case 0: return z; case 1: return !z; case 2: return carry; case 3: return !carry;
        case 4: return n; case 5: return !n; case 6: return v; case 7: return !v;
        case 8: return carry && !z; case 9: return !carry || z;
        case 10: return n == v; case 11: return n != v;
        case 12: return !z && n == v; case 13: return z || n != v;
        case 14: return true; default: return false;
    }
}
static uint32_t gba_ror(uint32_t v, unsigned shift) {
    shift &= 31; return shift ? (v >> shift) | (v << (32 - shift)) : v;
}
static uint32_t gba_load32(ArmCpuContext* ctx, uint32_t addr) {
    return gba_ror(mem_read32(ctx, addr & ~3u), (addr & 3) * 8);
}
static uint32_t gba_exchange(ArmCpuContext* ctx, uint32_t target) {
    ctx->cpsr = (ctx->cpsr & ~0x20u) | ((target & 1) << 5);
    return target & ((target & 1) ? ~1u : ~3u);
}
static void gba_set_status(ArmCpuContext* ctx, uint32_t value) {
    unsigned old_mode = ctx->cpsr & 31, new_mode = value & 31;
    if (old_mode != new_mode) {
        ctx->bank_sp[old_mode] = ctx->r[13]; ctx->bank_lr[old_mode] = ctx->r[14];
        ctx->r[13] = ctx->bank_sp[new_mode]; ctx->r[14] = ctx->bank_lr[new_mode];
    }
    ctx->cpsr = value; ctx->flag_z = (value & 0x40000000u) != 0;
}
static uint32_t gba_cpu_step(ArmCpuContext* ctx, uint32_t pc) {
    bool thumb = (ctx->cpsr & 0x20) != 0;
    unsigned region = pc >> 24;
    if (!(region == 2 || region == 3 || (region >= 8 && region <= 13)) ||
        (region >= 8 && (uint64_t)(pc & 0x1FFFFFF) + (thumb ? 2u : 4u) > sizeof(gba_rom))) {
        fprintf(stderr, "Guest execution reached unavailable code at %08X\n", pc);
        ctx->fault = true; return 0;
    }
    ctx->r[15] = pc + (thumb ? 4 : 8);
    ctx->cycles += 3;
    ctx->fallback_steps++;
    if (thumb) {
        uint16_t op = mem_read16(ctx, pc);
        unsigned rd = op & 7, rs = (op >> 3) & 7;
        uint32_t next = pc + 2, a, b, result, addr;
        if ((op & 0xF800) < 0x1800) {
            rd = op & 7; rs = (op >> 3) & 7;
            ctx->r[rd] = arm_shift(ctx, ctx->r[rs], (op >> 11) & 3, (op >> 6) & 31, false, true);
        } else if ((op & 0xF800) == 0x1800) {
            b = (op & 0x400) ? (op >> 6) & 7 : ctx->r[(op >> 6) & 7];
            ctx->r[rd] = (op & 0x200) ? arm_sub(ctx, ctx->r[rs], b, 1, true) : arm_add(ctx, ctx->r[rs], b, 0, true);
        } else if ((op & 0xE000) == 0x2000) {
            rd = (op >> 8) & 7; b = op & 255;
            switch ((op >> 11) & 3) {
                case 0: ctx->r[rd] = b; arm_set_nz(ctx, b); break;
                case 1: (void)arm_sub(ctx, ctx->r[rd], b, 1, true); break;
                case 2: ctx->r[rd] = arm_add(ctx, ctx->r[rd], b, 0, true); break;
                case 3: ctx->r[rd] = arm_sub(ctx, ctx->r[rd], b, 1, true); break;
            }
        } else if ((op & 0xFC00) == 0x4000) {
            a = ctx->r[rd]; b = ctx->r[rs]; result = a;
            unsigned kind = (op >> 6) & 15;
            switch (kind) {
                case 0: result = a & b; break; case 1: result = a ^ b; break;
                case 2: case 3: case 4: result = arm_shift(ctx, a, kind - 2, b & 255, true, true); break;
                case 5: result = arm_add(ctx, a, b, (ctx->cpsr >> 29) & 1, true); break;
                case 6: result = arm_sub(ctx, a, b, (ctx->cpsr >> 29) & 1, true); break;
                case 7: result = arm_shift(ctx, a, 3, b & 255, true, true); break;
                case 8: arm_set_nz(ctx, a & b); break;
                case 9: result = arm_sub(ctx, 0, b, 1, true); break;
                case 10: (void)arm_sub(ctx, a, b, 1, true); break;
                case 11: (void)arm_add(ctx, a, b, 0, true); break;
                case 12: result = a | b; break; case 13: result = a * b; break;
                case 14: result = a & ~b; break; case 15: result = ~b; break;
            }
            if (kind != 8 && kind != 10 && kind != 11) {
                ctx->r[rd] = result; arm_set_nz(ctx, result);
            }
        } else if ((op & 0xFC00) == 0x4400) {
            rd |= (op >> 4) & 8; rs = (op >> 3) & 15;
            switch ((op >> 8) & 3) {
                case 0: ctx->r[rd] += ctx->r[rs]; break;
                case 1: (void)arm_sub(ctx, ctx->r[rd], ctx->r[rs], 1, true); break;
                case 2: ctx->r[rd] = ctx->r[rs]; break;
                case 3: return gba_exchange(ctx, ctx->r[rs]);
            }
            if (rd == 15 && ((op >> 8) & 3) != 1) return ctx->r[15] & ~1u;
        } else if ((op & 0xF800) == 0x4800) {
            ctx->r[(op >> 8) & 7] = mem_read32(ctx, ((pc + 4) & ~3u) + ((op & 255) << 2));
        } else if ((op & 0xF000) == 0x5000) {
            addr = ctx->r[rs] + ctx->r[(op >> 6) & 7];
            switch ((op >> 9) & 7) {
                case 0: mem_write32(ctx, addr & ~3u, ctx->r[rd]); break;
                case 1: mem_write16(ctx, addr & ~1u, (uint16_t)ctx->r[rd]); break;
                case 2: mem_write8(ctx, addr, (uint8_t)ctx->r[rd]); break;
                case 3: ctx->r[rd] = (uint32_t)(int32_t)(int8_t)mem_read8(ctx, addr); break;
                case 4: ctx->r[rd] = gba_load32(ctx, addr); break;
                case 5: ctx->r[rd] = gba_ror(mem_read16(ctx, addr & ~1u), (addr & 1) * 8); break;
                case 6: ctx->r[rd] = mem_read8(ctx, addr); break;
                case 7: ctx->r[rd] = (addr & 1) ? (uint32_t)(int32_t)(int8_t)mem_read8(ctx, addr)
                    : (uint32_t)(int32_t)(int16_t)mem_read16(ctx, addr); break;
            }
        } else if ((op & 0xE000) == 0x6000) {
            bool byte = (op & 0x1000) != 0, load = (op & 0x800) != 0;
            addr = ctx->r[rs] + (((op >> 6) & 31) << (byte ? 0 : 2));
            if (load) ctx->r[rd] = byte ? mem_read8(ctx, addr) : gba_load32(ctx, addr);
            else if (byte) mem_write8(ctx, addr, (uint8_t)ctx->r[rd]);
            else mem_write32(ctx, addr & ~3u, ctx->r[rd]);
        } else if ((op & 0xF000) == 0x8000) {
            addr = ctx->r[rs] + (((op >> 6) & 31) << 1);
            if (op & 0x800) ctx->r[rd] = mem_read16(ctx, addr);
            else mem_write16(ctx, addr, (uint16_t)ctx->r[rd]);
        } else if ((op & 0xF000) == 0x9000) {
            rd = (op >> 8) & 7; addr = ctx->r[13] + ((op & 255) << 2);
            if (op & 0x800) ctx->r[rd] = gba_load32(ctx, addr);
            else mem_write32(ctx, addr & ~3u, ctx->r[rd]);
        } else if ((op & 0xF000) == 0xA000) {
            ctx->r[(op >> 8) & 7] = ((op & 0x800) ? ctx->r[13] : (pc + 4) & ~3u) + ((op & 255) << 2);
        } else if ((op & 0xFF00) == 0xB000) {
            ctx->r[13] += (op & 0x80) ? (uint32_t)-(int32_t)((op & 127) << 2) : (op & 127) << 2;
        } else if ((op & 0xF600) == 0xB400) {
            if (op & 0x800) {
                for (unsigned i = 0; i < 8; i++) if (op & (1u << i)) {
                    ctx->r[i] = mem_read32(ctx, ctx->r[13]); ctx->r[13] += 4;
                }
                if (op & 0x100) { next = mem_read32(ctx, ctx->r[13]) & ~1u; ctx->r[13] += 4; }
            } else {
                if (op & 0x100) { ctx->r[13] -= 4; mem_write32(ctx, ctx->r[13], ctx->r[14]); }
                for (int i = 7; i >= 0; i--) if (op & (1u << i)) {
                    ctx->r[13] -= 4; mem_write32(ctx, ctx->r[13], ctx->r[i]);
                }
            }
        } else if ((op & 0xF000) == 0xC000) {
            unsigned rb = (op >> 8) & 7; addr = ctx->r[rb];
            for (unsigned i = 0; i < 8; i++) if (op & (1u << i)) {
                if (op & 0x800) ctx->r[i] = mem_read32(ctx, addr);
                else mem_write32(ctx, addr, ctx->r[i]);
                addr += 4;
            }
            if (!(op & 0x800) || !(op & (1u << rb))) ctx->r[rb] = addr;
        } else if ((op & 0xFF00) == 0xDF00) {
            gba_bios_swi(ctx, op & 255);
        } else if ((op & 0xF000) == 0xD000 && ((op >> 8) & 15) < 14) {
            if (gba_condition(ctx, (op >> 8) & 15)) next = pc + 4 + (int8_t)op * 2;
        } else if ((op & 0xF800) == 0xE000) {
            next = pc + 4 + (int32_t)((op & 0x7FF) ^ 0x400) * 2 - 0x800;
        } else if ((op & 0xF800) == 0xF000) {
            ctx->r[14] = pc + 4 + (uint32_t)((int32_t)((op & 0x7FF) ^ 0x400) - 0x400) * 4096;
        } else if ((op & 0xF800) == 0xF800) {
            next = ctx->r[14] + ((op & 0x7FF) << 1); ctx->r[14] = (pc + 2) | 1;
        } else {
            fprintf(stderr, "Unsupported Thumb instruction %04X at %08X\n", op, pc); ctx->fault = true; return 0;
        }
        return next;
    }
    uint32_t op = mem_read32(ctx, pc), next = pc + 4;
    if (!gba_condition(ctx, op >> 28)) return next;
    unsigned rd = (op >> 12) & 15, rn = (op >> 16) & 15, rm = op & 15;
    if ((op & 0x0FFFFFF0) == 0x012FFF10) return gba_exchange(ctx, ctx->r[rm]);
    if ((op & 0x0E000000) == 0x0A000000) {
        if (op & 0x1000000) ctx->r[14] = pc + 4;
        return pc + 8 + (uint32_t)((int32_t)((op & 0xFFFFFF) ^ 0x800000) - 0x800000) * 4;
    }
    if ((op & 0x0F000000) == 0x0F000000) { gba_bios_swi(ctx, (op >> 16) & 255); return next; }
    if ((op & 0x0FBF0FFF) == 0x010F0000) { ctx->r[rd] = (op & 0x400000) ? ctx->spsr : ctx->cpsr; return next; }
    if ((op & 0x0FB0FFF0) == 0x0120F000 || (op & 0x0FB0F000) == 0x0320F000) {
        uint32_t value = (op & 0x2000000) ? gba_ror(op & 255, ((op >> 8) & 15) * 2) : ctx->r[rm];
        uint32_t mask = 0;
        for (unsigned i = 0; i < 4; i++) if (op & (1u << (16 + i))) mask |= 255u << (i * 8);
        if (op & 0x400000) ctx->spsr = (ctx->spsr & ~mask) | (value & mask);
        else gba_set_status(ctx, (ctx->cpsr & ~mask) | (value & mask));
        return next;
    }
    if ((op & 0x0F8000F0) == 0x00800090) {
        uint64_t product = (op & 0x400000) ? (uint64_t)((int64_t)(int32_t)ctx->r[rm] * (int32_t)ctx->r[(op >> 8) & 15])
            : (uint64_t)ctx->r[rm] * ctx->r[(op >> 8) & 15];
        if (op & 0x200000) product += ((uint64_t)ctx->r[rn] << 32) | ctx->r[rd];
        ctx->r[rd] = (uint32_t)product; ctx->r[rn] = (uint32_t)(product >> 32);
        if (op & 0x100000) { arm_set_nz(ctx, ctx->r[rn]); ctx->flag_z = product == 0;
            ctx->cpsr = (ctx->cpsr & ~0x40000000u) | (ctx->flag_z ? 0x40000000u : 0); }
        return next;
    }
    if ((op & 0x0FC000F0) == 0x00000090) {
        uint32_t result = ctx->r[rm] * ctx->r[(op >> 8) & 15];
        if (op & 0x200000) result += ctx->r[rd];
        ctx->r[rn] = result; if (op & 0x100000) arm_set_nz(ctx, result); return next;
    }
    if ((op & 0x0FB00FF0) == 0x01000090) {
        uint32_t addr = ctx->r[rn], value = ctx->r[rm];
        ctx->r[rd] = (op & 0x400000) ? mem_read8(ctx, addr) : gba_load32(ctx, addr);
        if (op & 0x400000) mem_write8(ctx, addr, (uint8_t)value); else mem_write32(ctx, addr & ~3u, value);
        return next;
    }
    if ((op & 0x0E000090) == 0x00000090 && (op & 0x60)) {
        uint32_t base = ctx->r[rn], offset = (op & 0x400000) ? ((op >> 4) & 0xF0) | (op & 15) : ctx->r[rm];
        uint32_t adjusted = (op & 0x800000) ? base + offset : base - offset;
        uint32_t addr = (op & 0x1000000) ? adjusted : base;
        unsigned kind = (op >> 5) & 3;
        if (op & 0x100000) {
            ctx->r[rd] = kind == 1 ? gba_ror(mem_read16(ctx, addr & ~1u), (addr & 1) * 8)
                : kind == 2 || (addr & 1) ? (uint32_t)(int32_t)(int8_t)mem_read8(ctx, addr)
                : (uint32_t)(int32_t)(int16_t)mem_read16(ctx, addr);
        } else mem_write16(ctx, addr & ~1u, (uint16_t)ctx->r[rd]);
        if ((op & 0x200000) || !(op & 0x1000000)) ctx->r[rn] = adjusted;
        return rd == 15 ? ctx->r[15] & ~3u : next;
    }
    if ((op & 0x0C000000) == 0x04000000) {
        uint32_t offset = (op & 0x2000000) ? arm_shift(ctx, ctx->r[rm], (op >> 5) & 3, (op >> 7) & 31, false, false) : op & 0xFFF;
        uint32_t base = ctx->r[rn], adjusted = (op & 0x800000) ? base + offset : base - offset;
        uint32_t addr = (op & 0x1000000) ? adjusted : base;
        if (op & 0x100000) ctx->r[rd] = (op & 0x400000) ? mem_read8(ctx, addr) : gba_load32(ctx, addr);
        else if (op & 0x400000) mem_write8(ctx, addr, (uint8_t)(rd == 15 ? pc + 12 : ctx->r[rd]));
        else mem_write32(ctx, addr & ~3u, rd == 15 ? pc + 12 : ctx->r[rd]);
        if ((op & 0x200000) || !(op & 0x1000000)) ctx->r[rn] = adjusted;
        return (op & 0x100000) && rd == 15 ? ctx->r[15] & ~3u : next;
    }
    if ((op & 0x0E000000) == 0x08000000) {
        unsigned count = 0; for (unsigned i = 0; i < 16; i++) if (op & (1u << i)) count++;
        uint32_t base = ctx->r[rn];
        uint32_t addr = (op & 0x800000) ? base + ((op & 0x1000000) ? 4 : 0)
            : base - count * 4 + ((op & 0x1000000) ? 0 : 4);
        for (unsigned i = 0; i < 16; i++) if (op & (1u << i)) {
            if (op & 0x100000) ctx->r[i] = mem_read32(ctx, addr & ~3u);
            else mem_write32(ctx, addr & ~3u, i == 15 ? pc + 12 : ctx->r[i]);
            addr += 4;
        }
        if ((op & 0x200000) && (!(op & 0x100000) || !(op & (1u << rn))))
            ctx->r[rn] = (op & 0x800000) ? base + count * 4 : base - count * 4;
        if ((op & 0x100000) && (op & 0x8000)) {
            if (op & 0x400000) gba_set_status(ctx, ctx->spsr);
            return ctx->r[15] & ((ctx->cpsr & 0x20) ? ~1u : ~3u);
        }
        return next;
    }
    if ((op & 0x0C000000) == 0) {
        unsigned kind = (op >> 21) & 15;
        bool flags = (op & 0x100000) != 0, logical = kind == 0 || kind == 1 || kind == 8 || kind == 9 || kind >= 12;
        uint32_t a = ctx->r[rn], carry = (ctx->cpsr >> 29) & 1, b;
        if (op & 0x2000000) {
            unsigned rotate = ((op >> 8) & 15) * 2; b = gba_ror(op & 255, rotate);
            if (flags && logical && rotate) ctx->cpsr = (ctx->cpsr & ~0x20000000u) | ((b >> 31) << 29);
        } else {
            bool reg = (op & 16) != 0; unsigned count = reg ? ctx->r[(op >> 8) & 15] & 255 : (op >> 7) & 31;
            uint32_t value = ctx->r[rm] + ((reg && rm == 15) ? 4 : 0);
            b = arm_shift(ctx, value, (op >> 5) & 3, count, reg, flags && logical);
        }
        uint32_t result = 0;
        switch (kind) {
            case 0: case 8: result = a & b; break; case 1: case 9: result = a ^ b; break;
            case 2: case 10: result = arm_sub(ctx, a, b, 1, flags); break;
            case 3: result = arm_sub(ctx, b, a, 1, flags); break;
            case 4: case 11: result = arm_add(ctx, a, b, 0, flags); break;
            case 5: result = arm_add(ctx, a, b, carry, flags); break;
            case 6: result = arm_sub(ctx, a, b, carry, flags); break;
            case 7: result = arm_sub(ctx, b, a, carry, flags); break;
            case 12: result = a | b; break; case 13: result = b; break;
            case 14: result = a & ~b; break; case 15: result = ~b; break;
        }
        if (flags && logical) arm_set_nz(ctx, result);
        if (kind < 8 || kind >= 12) {
            ctx->r[rd] = result;
            if (rd == 15) { if (flags) gba_set_status(ctx, ctx->spsr); return result & ((ctx->cpsr & 0x20) ? ~1u : ~3u); }
        }
        return next;
    }
    fprintf(stderr, "Unsupported ARM instruction %08X at %08X\n", op, pc); ctx->fault = true; return 0;
}
'''

GBA_BUS = r'''
static void gba_sync_hardware(ArmCpuContext* ctx);
static void gba_audio_write(ArmCpuContext* ctx, unsigned off, uint8_t value);
static void gba_fifo_write(ArmCpuContext* ctx, unsigned channel, uint8_t value);
static inline uint8_t mem_read8(ArmCpuContext* ctx, uint32_t addr);
static inline uint16_t mem_read16(ArmCpuContext* ctx, uint32_t addr);
static inline uint32_t mem_read32(ArmCpuContext* ctx, uint32_t addr);
static inline void mem_write8(ArmCpuContext* ctx, uint32_t addr, uint8_t value);
static inline void mem_write16(ArmCpuContext* ctx, uint32_t addr, uint16_t value);
static inline void mem_write32(ArmCpuContext* ctx, uint32_t addr, uint32_t value);
static uint16_t gba_io16(ArmCpuContext* ctx, unsigned offset) {
    return (uint16_t)(ctx->io[offset] | ((uint16_t)ctx->io[offset + 1] << 8));
}
static uint32_t gba_io32(ArmCpuContext* ctx, unsigned offset) {
    return gba_io16(ctx, offset) | ((uint32_t)gba_io16(ctx, offset + 2) << 16);
}
static void gba_put_io16(ArmCpuContext* ctx, unsigned offset, uint16_t value) {
    ctx->io[offset] = (uint8_t)value; ctx->io[offset + 1] = (uint8_t)(value >> 8);
}
static void gba_dma(ArmCpuContext* ctx, unsigned timing) {
    if (ctx->dma_active) return;
    ctx->dma_active = true;
    for (unsigned ch = 0; ch < 4; ch++) {
        unsigned offset = 0xB0 + ch * 12;
        uint16_t control = gba_io16(ctx, offset + 10);
        if (!(control & 0x8000) || ((control >> 12) & 3) != timing) continue;
        uint32_t src = ctx->dma_src[ch], dst = ctx->dma_dst[ch];
        unsigned count = gba_io16(ctx, offset + 8);
        if (!count) count = ch == 3 ? 0x10000 : 0x4000;
        unsigned width = (control & 0x400) ? 4 : 2;
        int src_step = ((control >> 7) & 3) == 0 ? (int)width : ((control >> 7) & 3) == 1 ? -(int)width : 0;
        int dst_step = ((control >> 5) & 3) == 1 ? -(int)width : ((control >> 5) & 3) == 2 ? 0 : (int)width;
        src &= ~(width - 1); dst &= ~(width - 1);
        for (unsigned i = 0; i < count; i++) {
            if (width == 4) mem_write32(ctx, dst, mem_read32(ctx, src));
            else mem_write16(ctx, dst, mem_read16(ctx, src));
            src += src_step; dst += dst_step;
        }
        ctx->dma_src[ch] = src;
        ctx->dma_dst[ch] = ((control >> 5) & 3) == 3 ? gba_io32(ctx, offset + 4) : dst;
        if (control & 0x4000) gba_put_io16(ctx, 0x202, gba_io16(ctx, 0x202) | (0x100u << ch));
        if (!(control & 0x200) || timing == 0) gba_put_io16(ctx, offset + 10, control & ~0x8000u);
    }
    ctx->dma_active = false;
}
static void gba_fifo_dma(ArmCpuContext* ctx, unsigned fifo) {
    if (ctx->dma_active) return;
    ctx->dma_active = true;
    for (unsigned ch = 1; ch <= 2; ch++) {
        unsigned base = 0xB0 + ch * 12;
        unsigned control = gba_io16(ctx, base + 10);
        uint32_t dst = ctx->dma_dst[ch] & ~3u;
        if ((control & 0xB000) != 0xB000 || dst != 0x040000A0u + fifo * 4) continue;
        uint32_t src = ctx->dma_src[ch] & ~3u;
        int step = ((control >> 7) & 3) == 0 ? 4 : ((control >> 7) & 3) == 1 ? -4 : 0;
        for (unsigned i = 0; i < 4; i++) { mem_write32(ctx, dst, mem_read32(ctx, src)); src += step; }
        ctx->dma_src[ch] = src;
        if (control & 0x4000) gba_put_io16(ctx, 0x202, gba_io16(ctx, 0x202) | (0x100u << ch));
        if (!(control & 0x200)) gba_put_io16(ctx, base + 10, control & ~0x8000u);
    }
    ctx->dma_active = false;
}
static inline uint8_t mem_read8(ArmCpuContext* ctx, uint32_t addr) {
    unsigned region = addr >> 24;
    if (region >= 8 && region <= 13) { unsigned off = addr & 0x1FFFFFF; return off < sizeof(gba_rom) ? gba_rom[off] : 0; }
    if (region == 2) return ctx->ewram[addr & 0x3FFFF];
    if (region == 3) return ctx->iwram[addr & 0x7FFF];
    if (region == 5) return ctx->pram[addr & 0x3FF];
    if (region == 6) { unsigned off = addr & 0x1FFFF; if (off >= 0x18000) off -= 0x8000; return ctx->vram[off]; }
    if (region == 7) return ctx->oam[addr & 0x3FF];
    if (region == 14 || region == 15) return ctx->sram[addr & 0xFFFF];
    if (region == 4 && (addr & 0xFFFFFF) < 0x400) {
        unsigned off = addr & 0x3FF;
        if (off == 0 || off == 1) return (uint8_t)(ctx->dispcnt >> ((off & 1) * 8));
        if (off == 6 || off == 7) return (uint8_t)((ctx->cycles / 1232 % 228) >> ((off & 1) * 8));
        if (off == 4 || off == 5) {
            unsigned line = (unsigned)(ctx->cycles / 1232 % 228);
            uint16_t status = (gba_io16(ctx, 4) & ~7u) | (line >= 160 ? 1 : 0)
                | (ctx->cycles % 1232 >= 960 ? 2 : 0) | (line == ctx->io[5] ? 4 : 0);
            return (uint8_t)(status >> ((off & 1) * 8));
        }
        if (off == 0x130 || off == 0x131) return (uint8_t)(ctx->keyinput >> ((off & 1) * 8));
        if (off == 0x84) {
            unsigned status = ctx->io[0x84] & 0x80;
            for (unsigned ch = 0; ch < 4; ch++) if (ctx->psg[ch].enabled) status |= 1u << ch;
            return (uint8_t)status;
        }
        if (off >= 0x90 && off < 0xA0) {
            unsigned bank = (ctx->io[0x70] >> 6) & 1;
            if (ctx->psg[2].enabled) bank ^= 1;
            return ctx->wave_ram[bank * 16 + off - 0x90];
        }
        if (off >= 0x100 && off < 0x110 && (off & 3) < 2) {
            unsigned ch = (off - 0x100) / 4;
            gba_sync_hardware(ctx);
            uint16_t value = ctx->timer_value[ch];
            return (uint8_t)(value >> ((off & 1) * 8));
        }
        return ctx->io[off];
    }
    return 0;
}
static inline uint16_t mem_read16(ArmCpuContext* ctx, uint32_t addr) {
    return mem_read8(ctx, addr) | ((uint16_t)mem_read8(ctx, addr + 1) << 8);
}
static inline uint32_t mem_read32(ArmCpuContext* ctx, uint32_t addr) {
    return mem_read16(ctx, addr) | ((uint32_t)mem_read16(ctx, addr + 2) << 16);
}
static void gba_write_io(ArmCpuContext* ctx, unsigned off, uint8_t value) {
    gba_sync_hardware(ctx);
    uint8_t old = ctx->io[off];
    if (off == 0x202 || off == 0x203) { ctx->io[off] &= ~value; return; }
    ctx->io[off] = value;
    if (off >= 0xA0 && off < 0xA8) gba_fifo_write(ctx, (off - 0xA0) / 4, value);
    if (off >= 0x60 && off <= 0x84) gba_audio_write(ctx, off, value);
    if (off >= 0x90 && off < 0xA0) {
        unsigned bank = (ctx->io[0x70] >> 6) & 1;
        if (ctx->psg[2].enabled) bank ^= 1;
        ctx->wave_ram[bank * 16 + off - 0x90] = value;
    }
    if (off < 2) ctx->dispcnt = gba_io16(ctx, 0);
    if (off >= 8 && off < 16) {
        uint16_t v = gba_io16(ctx, off & ~1u);
        switch ((off - 8) / 2) { case 0: ctx->bg0cnt = v; break; case 1: ctx->bg1cnt = v; break;
            case 2: ctx->bg2cnt = v; break; case 3: ctx->bg3cnt = v; break; }
    }
    if (off >= 0x10 && off < 0x20) {
        unsigned bg = (off - 0x10) / 4; uint16_t v = gba_io16(ctx, off & ~1u);
        if (off & 2) ctx->bg_vofs[bg] = v; else ctx->bg_hofs[bg] = v;
    }
    if (off >= 0x20 && off < 0x28) {
        int16_t v = (int16_t)gba_io16(ctx, off & ~1u);
        switch ((off - 0x20) / 2) { case 0: ctx->bg2_pa = v; break; case 1: ctx->bg2_pb = v; break;
            case 2: ctx->bg2_pc = v; break; case 3: ctx->bg2_pd = v; break; }
    }
    if (off >= 0x28 && off < 0x30) {
        uint32_t v = gba_io32(ctx, off & ~3u); int32_t signed_v = (int32_t)(v << 4) >> 4;
        if (off < 0x2C) ctx->bg2_x = signed_v; else ctx->bg2_y = signed_v;
    }
    if (off >= 0xB0 && off < 0xE0 && ((off - 0xB0) % 12) == 11 && (value & 0x80) && !(old & 0x80)) {
        unsigned ch = (off - 0xB0) / 12, base = 0xB0 + ch * 12;
        ctx->dma_src[ch] = gba_io32(ctx, base); ctx->dma_dst[ch] = gba_io32(ctx, base + 4);
        gba_dma(ctx, 0);
    }
    if (off >= 0x100 && off < 0x110) {
        unsigned ch = (off - 0x100) / 4;
        if ((off & 3) < 2) {
            ctx->timer_reload[ch] = gba_io16(ctx, off & ~3u);
            if (!(ctx->io[0x102 + ch * 4] & 0x80)) ctx->timer_value[ch] = ctx->timer_reload[ch];
        }
        if ((off & 3) == 2 && (value & 0x80) && !(old & 0x80)) {
            ctx->timer_value[ch] = ctx->timer_reload[ch]; ctx->timer_fraction[ch] = 0;
        }
    }
    if (off == 0x301) ctx->halted = true;
}
static inline void mem_write8(ArmCpuContext* ctx, uint32_t addr, uint8_t value) {
    unsigned region = addr >> 24;
    if (region == 2) ctx->ewram[addr & 0x3FFFF] = value;
    else if (region == 3) ctx->iwram[addr & 0x7FFF] = value;
    else if (region == 4 && (addr & 0xFFFFFF) < 0x400) gba_write_io(ctx, addr & 0x3FF, value);
    else if (region == 5) { unsigned off = addr & 0x3FE; ctx->pram[off] = ctx->pram[off + 1] = value; }
    else if (region == 6) { unsigned off = addr & 0x1FFFE; if (off >= 0x18000) off -= 0x8000;
        if (off < ((ctx->dispcnt & 7) >= 3 ? 0x14000u : 0x10000u)) { ctx->vram[off] = ctx->vram[off + 1] = value; ctx->pixels_written++; } }
    else if (region == 14 || region == 15) ctx->sram[addr & 0xFFFF] = value;
}
static inline void mem_write16(ArmCpuContext* ctx, uint32_t addr, uint16_t value) {
    unsigned region = addr >> 24;
    if (region == 5 || region == 6 || region == 7) {
        unsigned off; uint8_t* data;
        if (region == 5) { off = addr & 0x3FE; data = ctx->pram; }
        else if (region == 7) { off = addr & 0x3FE; data = ctx->oam; }
        else { off = addr & 0x1FFFE; if (off >= 0x18000) off -= 0x8000; data = ctx->vram; ctx->pixels_written++; }
        data[off] = (uint8_t)value; data[off + 1] = (uint8_t)(value >> 8);
    } else { mem_write8(ctx, addr, (uint8_t)value); mem_write8(ctx, addr + 1, (uint8_t)(value >> 8)); }
}
static inline void mem_write32(ArmCpuContext* ctx, uint32_t addr, uint32_t value) {
    mem_write16(ctx, addr, (uint16_t)value); mem_write16(ctx, addr + 2, (uint16_t)(value >> 16));
}
'''

GBA_TIMING = r'''
static uint32_t gba_advance(ArmCpuContext* ctx, uint32_t pc) {
    if (pc == 0xFFFFFFF0u && ctx->in_irq) {
        uint32_t result = ctx->irq_pc;
        for (unsigned i = 0; i < 4; i++) ctx->r[i] = ctx->irq_regs[i];
        ctx->r[12] = ctx->irq_regs[4];
        gba_set_status(ctx, ctx->spsr); ctx->in_irq = false;
        return result;
    }
    if (ctx->halted) ctx->cycles = (ctx->cycles / 1232 + 1) * 1232;
    else pc = recomp_dispatch(ctx, pc);
    gba_sync_hardware(ctx);
    uint64_t line = ctx->cycles / 1232;
    while (ctx->last_line < line) {
        ctx->last_line++;
        unsigned y = (unsigned)(ctx->last_line % 228);
        uint16_t status = gba_io16(ctx, 4), pending = gba_io16(ctx, 0x202);
        if (y == 160) { gba_dma(ctx, 1); if (status & 8) pending |= 1; }
        if (y < 160) { gba_dma(ctx, 2); if (status & 16) pending |= 2; }
        if (y == (status >> 8) && (status & 32)) pending |= 4;
        gba_put_io16(ctx, 0x202, gba_io16(ctx, 0x202) | pending);
    }
    uint16_t pending = gba_io16(ctx, 0x200) & gba_io16(ctx, 0x202);
    if (pending) ctx->halted = false;
    if (pending && (ctx->io[0x208] & 1) && !(ctx->cpsr & 0x80) && !ctx->in_irq) {
        uint32_t handler = mem_read32(ctx, 0x03007FFC);
        if (handler) {
            ctx->irq_pc = pc; ctx->spsr = ctx->cpsr;
            for (unsigned i = 0; i < 4; i++) ctx->irq_regs[i] = ctx->r[i];
            ctx->irq_regs[4] = ctx->r[12]; ctx->in_irq = true;
            gba_set_status(ctx, (ctx->cpsr & ~0x3Fu) | 0x92);
            ctx->r[14] = 0xFFFFFFF0u; ctx->r[0] = 0x04000000;
            return gba_exchange(ctx, handler);
        }
    }
    return pc;
}
'''
