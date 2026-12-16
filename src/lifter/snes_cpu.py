"""65816 instruction fallback for runtime widths, indirect targets, and RAM code."""

SNES_CPU = r'''
static inline uint32_t snes_next_pc(uint32_t pc, unsigned amount) { return (pc & 0xFF0000) | ((pc + amount) & 65535); }
static inline uint8_t snes_fetch8(SnesCpuContext* ctx, uint32_t* pc) { uint8_t value = snes_read8(ctx, *pc); *pc = snes_next_pc(*pc, 1); return value; }
static inline uint16_t snes_fetch16(SnesCpuContext* ctx, uint32_t* pc) { uint16_t value = snes_fetch8(ctx, pc); return (uint16_t)(value | ((uint16_t)snes_fetch8(ctx, pc) << 8)); }
static inline uint32_t snes_fetch24(SnesCpuContext* ctx, uint32_t* pc) { uint32_t value = snes_fetch16(ctx, pc); return value | ((uint32_t)snes_fetch8(ctx, pc) << 16); }
static inline uint16_t snes_dp_pointer(SnesCpuContext* ctx, unsigned address) {
    unsigned next = ctx->e && !(ctx->dp & 255) ? (address & 0xFF00) | ((address + 1) & 255) : (address + 1) & 65535;
    return (uint16_t)(snes_read8(ctx, address) | ((unsigned)snes_read8(ctx, next) << 8));
}
static inline uint32_t snes_alu_address(SnesCpuContext* ctx, uint32_t* pc, unsigned mode) {
    unsigned d, pointer; uint32_t bank = (uint32_t)ctx->db << 16;
    switch (mode) {
        case 1: d = (ctx->dp + snes_fetch8(ctx, pc) + ctx->x) & 65535; return bank | snes_dp_pointer(ctx, d);
        case 3: return (ctx->sp + snes_fetch8(ctx, pc)) & 65535;
        case 5: return (ctx->dp + snes_fetch8(ctx, pc)) & 65535;
        case 7: d = (ctx->dp + snes_fetch8(ctx, pc)) & 65535; return snes_read16(ctx, d) | ((uint32_t)snes_read8(ctx, (d + 2) & 65535) << 16);
        case 13: return bank | snes_fetch16(ctx, pc);
        case 15: return snes_fetch24(ctx, pc);
        case 17: d = (ctx->dp + snes_fetch8(ctx, pc)) & 65535; return bank | ((snes_dp_pointer(ctx, d) + ctx->y) & 65535);
        case 18: d = (ctx->dp + snes_fetch8(ctx, pc)) & 65535; return bank | snes_dp_pointer(ctx, d);
        case 19: d = (ctx->sp + snes_fetch8(ctx, pc)) & 65535; pointer = snes_read16(ctx, d); return bank | ((pointer + ctx->y) & 65535);
        case 21: return (ctx->dp + snes_fetch8(ctx, pc) + ctx->x) & 65535;
        case 23: d = (ctx->dp + snes_fetch8(ctx, pc)) & 65535; return ((snes_read16(ctx, d) | ((uint32_t)snes_read8(ctx, (d + 2) & 65535) << 16)) + ctx->y) & 0xFFFFFF;
        case 25: return bank | ((snes_fetch16(ctx, pc) + ctx->y) & 65535);
        case 29: return bank | ((snes_fetch16(ctx, pc) + ctx->x) & 65535);
        case 31: return (snes_fetch24(ctx, pc) + ctx->x) & 0xFFFFFF;
        default: ctx->fault = true; return 0;
    }
}
static inline uint16_t snes_load_width(SnesCpuContext* ctx, uint32_t address, unsigned bits, bool long_address) {
    uint16_t lo = snes_read8(ctx, address); if (bits == 8) return lo;
    uint32_t high = long_address ? (address + 1) & 0xFFFFFF : snes_next_pc(address, 1);
    return (uint16_t)(lo | ((uint16_t)snes_read8(ctx, high) << 8));
}
static inline void snes_store_width(SnesCpuContext* ctx, uint32_t address, uint16_t value, unsigned bits, bool long_address) {
    if (bits == 16 && !long_address) { snes_write16(ctx, address, value); return; }
    snes_write8(ctx, address, (uint8_t)value);
    if (bits == 16) snes_write8(ctx, long_address ? (address + 1) & 0xFFFFFF : snes_next_pc(address, 1), (uint8_t)(value >> 8));
}
static inline uint32_t snes_interrupt(SnesCpuContext* ctx, uint32_t pc, bool nmi, bool software) {
    if (!ctx->e) snes_push8(ctx, (uint8_t)(pc >> 16));
    snes_push16(ctx, (uint16_t)pc); snes_push8(ctx, ctx->e ? (uint8_t)((ctx->p & ~16u) | (software ? 16 : 0)) : ctx->p);
    ctx->p = (uint8_t)((ctx->p | 4) & ~8u); ctx->waiting = false;
    unsigned vector = ctx->e ? (nmi ? 0xFFFA : 0xFFFE) : nmi ? 0xFFEA : software ? 0xFFE6 : 0xFFEE;
    return snes_read16(ctx, vector);
}
static inline uint32_t snes_cpu_step(SnesCpuContext* ctx, uint32_t start) {
    unsigned bank = (start >> 16) & 255, off = start & 65535;
    if (!(bank == 0x7E || bank == 0x7F || ((bank & 0x7F) < 0x40 && off < 0x2000) ||
        (SNES_LOROM ? off >= 0x8000 || ((bank & 0x7F) >= 0x40 && (bank & 0x7F) <= 0x6F) : (bank & 0x7F) >= 0x40 || off >= 0x8000))) {
        fprintf(stderr, "SNES execution reached unavailable code at %06X\n", start); ctx->fault = true; return 0;
    }
    if (!(bank == 0x7E || bank == 0x7F || ((bank & 0x7F) < 0x40 && off < 0x2000))) {
        unsigned rom_offset = SNES_LOROM ? ((bank & 0x7F) << 15) | (off & 0x7FFF) : ((bank & 63) << 16) | off;
        if (SNES_EXHIROM && bank < 0x80) rom_offset += 0x400000;
        if (rom_offset >= sizeof(snes_rom)) { fprintf(stderr, "SNES code outside cartridge at %06X\n", start); ctx->fault = true; return 0; }
    }
    uint32_t pc = start; unsigned op = snes_fetch8(ctx, &pc), m = (ctx->p & 32) ? 8 : 16, ix = (ctx->p & 16) ? 8 : 16;
    uint16_t mask = m == 8 ? 255 : 65535, xmask = ix == 8 ? 255 : 65535;
    ctx->fallback_steps++; ctx->cycles += 18;
    unsigned mode = op & 31, kind = op >> 5;
    if (mode == 1 || mode == 3 || mode == 5 || mode == 7 || mode == 9 || mode == 13 || mode == 15 ||
        mode == 17 || mode == 18 || mode == 19 || mode == 21 || mode == 23 || mode == 25 || mode == 29 || mode == 31) {
        if (op != 0x89) {
            uint32_t address = 0; uint16_t operand;
            bool wide_address = mode == 7 || mode == 15 || mode == 23 || mode == 31;
            if (mode == 9) operand = m == 8 ? snes_fetch8(ctx, &pc) : snes_fetch16(ctx, &pc);
            else { address = snes_alu_address(ctx, &pc, mode); operand = snes_load_width(ctx, address, m, wide_address); }
            if (ctx->fault) return 0;
            if (kind == 4) snes_store_width(ctx, address, ctx->a, m, wide_address);
            else if (kind == 3 || kind == 7) snes_arithmetic(ctx, operand, m, kind == 7);
            else if (kind == 6) snes_compare(ctx, ctx->a, operand, m);
            else {
                uint16_t result = kind == 0 ? (ctx->a | operand) & mask : kind == 1 ? (ctx->a & operand) & mask : kind == 2 ? (ctx->a ^ operand) & mask : operand;
                ctx->a = m == 8 ? (uint16_t)((ctx->a & 0xFF00) | result) : result; snes_set_nz(ctx, result, m);
            }
            return pc;
        }
    }
    if ((op & 31) == 16) {
        int8_t delta = (int8_t)snes_fetch8(ctx, &pc); bool take;
        switch (op >> 5) {
            case 0: take = !(ctx->p & 128); break; case 1: take = (ctx->p & 128) != 0; break;
            case 2: take = !(ctx->p & 64); break; case 3: take = (ctx->p & 64) != 0; break;
            case 4: take = !(ctx->p & 1); break; case 5: take = (ctx->p & 1) != 0; break;
            case 6: take = !(ctx->p & 2); break; default: take = (ctx->p & 2) != 0; break;
        }
        return take ? snes_next_pc(pc, delta) : pc;
    }
    uint16_t value; uint32_t address;
    switch (op) {
        case 0xEA: return pc; case 0x42: (void)snes_fetch8(ctx, &pc); return pc;
        case 0x18: ctx->p &= ~1u; return pc; case 0x38: ctx->p |= 1; return pc;
        case 0x58: ctx->p &= ~4u; return pc; case 0x78: ctx->p |= 4; return pc;
        case 0xB8: ctx->p &= ~64u; return pc; case 0xD8: ctx->p &= ~8u; return pc; case 0xF8: ctx->p |= 8; return pc;
        case 0xC2: snes_set_p(ctx, (uint8_t)(ctx->p & ~snes_fetch8(ctx, &pc))); return pc;
        case 0xE2: snes_set_p(ctx, (uint8_t)(ctx->p | snes_fetch8(ctx, &pc))); return pc;
        case 0xFB: { bool old = ctx->e; ctx->e = (ctx->p & 1) != 0; snes_set_p(ctx, (uint8_t)((ctx->p & ~1u) | old)); if (ctx->e) ctx->sp = 0x100 | (ctx->sp & 255); return pc; }
        case 0xEB: ctx->a = (uint16_t)((ctx->a << 8) | (ctx->a >> 8)); snes_set_nz(ctx, ctx->a & 255, 8); return pc;
        case 0xCB: ctx->waiting = true; return pc; case 0xDB: ctx->stopped = true; return 0;
        case 0x00: case 0x02: { (void)snes_fetch8(ctx, &pc); uint32_t target = snes_interrupt(ctx, pc, false, true); return op == 2 ? snes_read16(ctx, ctx->e ? 0xFFF4 : 0xFFE4) : target; }
        case 0x40: snes_set_p(ctx, snes_pop8(ctx)); value = snes_pop16(ctx); return (ctx->e ? 0 : (uint32_t)snes_pop8(ctx) << 16) | value;
        case 0x80: { int8_t d = (int8_t)snes_fetch8(ctx, &pc); return snes_next_pc(pc, d); }
        case 0x82: { int16_t d = (int16_t)snes_fetch16(ctx, &pc); return snes_next_pc(pc, d); }
        case 0x4C: return (pc & 0xFF0000) | snes_fetch16(ctx, &pc);
        case 0x5C: return snes_fetch24(ctx, &pc);
        case 0x6C: address = snes_fetch16(ctx, &pc); return (pc & 0xFF0000) | snes_read16(ctx, address);
        case 0x7C: address = (pc & 0xFF0000) | ((snes_fetch16(ctx, &pc) + ctx->x) & 65535); return (pc & 0xFF0000) | snes_read16(ctx, address);
        case 0xDC: address = snes_fetch16(ctx, &pc); return snes_read16(ctx, address) | ((uint32_t)snes_read8(ctx, (address + 2) & 65535) << 16);
        case 0x20: address = snes_fetch16(ctx, &pc); snes_push16(ctx, (uint16_t)(pc - 1)); return (pc & 0xFF0000) | address;
        case 0x22: address = snes_fetch24(ctx, &pc); snes_push8(ctx, (uint8_t)(pc >> 16)); snes_push16(ctx, (uint16_t)(pc - 1)); return address;
        case 0xFC: address = (pc & 0xFF0000) | ((snes_fetch16(ctx, &pc) + ctx->x) & 65535); value = snes_read16(ctx, address); snes_push16(ctx, (uint16_t)(pc - 1)); return (pc & 0xFF0000) | value;
        case 0x60: value = snes_pop16(ctx); return (pc & 0xFF0000) | ((value + 1) & 65535);
        case 0x6B: value = snes_pop16(ctx); return ((uint32_t)snes_pop8(ctx) << 16) | ((value + 1) & 65535);
        case 0x48: if (m == 8) snes_push8(ctx, (uint8_t)ctx->a); else snes_push16(ctx, ctx->a); return pc;
        case 0x68: value = m == 8 ? snes_pop8(ctx) : snes_pop16(ctx); ctx->a = m == 8 ? (uint16_t)((ctx->a & 0xFF00) | value) : value; snes_set_nz(ctx, value, m); return pc;
        case 0xDA: if (ix == 8) snes_push8(ctx, (uint8_t)ctx->x); else snes_push16(ctx, ctx->x); return pc;
        case 0x5A: if (ix == 8) snes_push8(ctx, (uint8_t)ctx->y); else snes_push16(ctx, ctx->y); return pc;
        case 0xFA: ctx->x = ix == 8 ? snes_pop8(ctx) : snes_pop16(ctx); snes_set_nz(ctx, ctx->x, ix); return pc;
        case 0x7A: ctx->y = ix == 8 ? snes_pop8(ctx) : snes_pop16(ctx); snes_set_nz(ctx, ctx->y, ix); return pc;
        case 0x08: snes_push8(ctx, ctx->p); return pc; case 0x28: snes_set_p(ctx, snes_pop8(ctx)); return pc;
        case 0x8B: snes_push8(ctx, ctx->db); return pc; case 0xAB: ctx->db = snes_pop8(ctx); snes_set_nz(ctx, ctx->db, 8); return pc;
        case 0x4B: snes_push8(ctx, (uint8_t)(pc >> 16)); return pc;
        case 0x0B: snes_push16(ctx, ctx->dp); return pc; case 0x2B: ctx->dp = snes_pop16(ctx); snes_set_nz(ctx, ctx->dp, 16); return pc;
        case 0xF4: snes_push16(ctx, snes_fetch16(ctx, &pc)); return pc;
        case 0xD4: address = (ctx->dp + snes_fetch8(ctx, &pc)) & 65535; snes_push16(ctx, snes_read16(ctx, address)); return pc;
        case 0x62: { int16_t d = (int16_t)snes_fetch16(ctx, &pc); snes_push16(ctx, (uint16_t)(pc + d)); return pc; }
        case 0x44: case 0x54: {
            unsigned dst = snes_fetch8(ctx, &pc), src = snes_fetch8(ctx, &pc); ctx->db = (uint8_t)dst;
            snes_write8(ctx, (dst << 16) | ctx->y, snes_read8(ctx, (src << 16) | ctx->x));
            int step = op == 0x54 ? 1 : -1; ctx->x = (uint16_t)(ctx->x + step); ctx->y = (uint16_t)(ctx->y + step);
            ctx->a--; return ctx->a == 65535 ? pc : start;
        }
        case 0xAA: ctx->x = ctx->a & xmask; snes_set_nz(ctx, ctx->x, ix); return pc;
        case 0xA8: ctx->y = ctx->a & xmask; snes_set_nz(ctx, ctx->y, ix); return pc;
        case 0x8A: value = ctx->x & mask; ctx->a = m == 8 ? (uint16_t)((ctx->a & 0xFF00) | value) : value; snes_set_nz(ctx, value, m); return pc;
        case 0x98: value = ctx->y & mask; ctx->a = m == 8 ? (uint16_t)((ctx->a & 0xFF00) | value) : value; snes_set_nz(ctx, value, m); return pc;
        case 0xBA: ctx->x = ctx->sp & xmask; snes_set_nz(ctx, ctx->x, ix); return pc;
        case 0x9A: ctx->sp = ctx->e ? 0x100 | (ctx->x & 255) : ctx->x; return pc;
        case 0x1B: ctx->sp = ctx->e ? 0x100 | (ctx->a & 255) : ctx->a; return pc;
        case 0x3B: ctx->a = ctx->sp; snes_set_nz(ctx, ctx->a, 16); return pc;
        case 0x5B: ctx->dp = ctx->a; snes_set_nz(ctx, ctx->dp, 16); return pc;
        case 0x7B: ctx->a = ctx->dp; snes_set_nz(ctx, ctx->a, 16); return pc;
        case 0x9B: ctx->y = ctx->x & xmask; snes_set_nz(ctx, ctx->y, ix); return pc;
        case 0xBB: ctx->x = ctx->y & xmask; snes_set_nz(ctx, ctx->x, ix); return pc;
        case 0xE8: ctx->x = (ctx->x + 1) & xmask; snes_set_nz(ctx, ctx->x, ix); return pc;
        case 0xC8: ctx->y = (ctx->y + 1) & xmask; snes_set_nz(ctx, ctx->y, ix); return pc;
        case 0xCA: ctx->x = (ctx->x - 1) & xmask; snes_set_nz(ctx, ctx->x, ix); return pc;
        case 0x88: ctx->y = (ctx->y - 1) & xmask; snes_set_nz(ctx, ctx->y, ix); return pc;
        case 0x1A: case 0x3A: value = (ctx->a + (op == 0x1A ? 1 : -1)) & mask; ctx->a = m == 8 ? (uint16_t)((ctx->a & 0xFF00) | value) : value; snes_set_nz(ctx, value, m); return pc;
        case 0x0A: case 0x4A: case 0x2A: case 0x6A: snes_shift_accumulator(ctx, op == 0x0A ? 0 : op == 0x4A ? 1 : op == 0x2A ? 2 : 3, m); return pc;
        case 0x89: value = m == 8 ? snes_fetch8(ctx, &pc) : snes_fetch16(ctx, &pc); ctx->p = (uint8_t)((ctx->p & ~2u) | ((ctx->a & value) ? 0 : 2)); return pc;
        default: break;
    }
    if (op == 0xA2 || op == 0xA0 || op == 0xE0 || op == 0xC0) {
        value = ix == 8 ? snes_fetch8(ctx, &pc) : snes_fetch16(ctx, &pc);
        if (op == 0xA2) { ctx->x = value; snes_set_nz(ctx, value, ix); }
        else if (op == 0xA0) { ctx->y = value; snes_set_nz(ctx, value, ix); }
        else snes_compare(ctx, op == 0xE0 ? ctx->x : ctx->y, value, ix);
        return pc;
    }
    if (op == 0xA6 || op == 0xAE || op == 0xB6 || op == 0xBE || op == 0xA4 || op == 0xAC || op == 0xB4 || op == 0xBC ||
        op == 0x86 || op == 0x8E || op == 0x96 || op == 0x84 || op == 0x8C || op == 0x94 || op == 0xE4 || op == 0xEC || op == 0xC4 || op == 0xCC) {
        /* CPX/CPY select the register with bit 5, unlike LDX/Y and STX/Y. */
        bool x = op >= 0xC0 ? (op & 0x20) != 0 : (op & 2) != 0;
        bool absolute = (op & 8) != 0, indexed = (op & 16) != 0;
        address = absolute ? ((uint32_t)ctx->db << 16) | snes_fetch16(ctx, &pc) : (ctx->dp + snes_fetch8(ctx, &pc)) & 65535;
        if (indexed) address = (address & 0xFF0000) | ((address + (x ? ctx->y : ctx->x)) & 65535);
        if (op < 0xA0) snes_store_width(ctx, address, x ? ctx->x : ctx->y, ix, false);
        else {
            value = snes_load_width(ctx, address, ix, false);
            if (op >= 0xC0) snes_compare(ctx, x ? ctx->x : ctx->y, value, ix);
            else { if (x) ctx->x = value; else ctx->y = value; snes_set_nz(ctx, value, ix); }
        }
        return pc;
    }
    if (op == 0x64 || op == 0x74 || op == 0x9C || op == 0x9E) {
        address = op < 0x80 ? (ctx->dp + snes_fetch8(ctx, &pc) + (op == 0x74 ? ctx->x : 0)) & 65535 :
            ((uint32_t)ctx->db << 16) | ((snes_fetch16(ctx, &pc) + (op == 0x9E ? ctx->x : 0)) & 65535);
        snes_store_width(ctx, address, 0, m, false); return pc;
    }
    if (op == 0x24 || op == 0x2C || op == 0x34 || op == 0x3C || op == 0x04 || op == 0x0C || op == 0x14 || op == 0x1C) {
        address = (op & 8) ? ((uint32_t)ctx->db << 16) | snes_fetch16(ctx, &pc) : (ctx->dp + snes_fetch8(ctx, &pc)) & 65535;
        if (op & 0x20 && op & 0x10) address = (address & 0xFF0000) | ((address + ctx->x) & 65535);
        value = snes_load_width(ctx, address, m, false);
        ctx->p = (uint8_t)((ctx->p & ~2u) | ((ctx->a & value & mask) ? 0 : 2));
        if (op & 0x20) ctx->p = (uint8_t)((ctx->p & ~0xC0u) | ((value >> (m - 8)) & 0xC0));
        else snes_store_width(ctx, address, op & 16 ? value & ~ctx->a : value | ctx->a, m, false);
        return pc;
    }
    if ((op & 7) == 6) {
        /* Memory shift/rotate and INC/DEC groups. */
        unsigned row = op >> 5;
        if (row == 0 || row == 1 || row == 2 || row == 3 || row == 6 || row == 7) {
            address = (op & 8) ? ((uint32_t)ctx->db << 16) | snes_fetch16(ctx, &pc) : (ctx->dp + snes_fetch8(ctx, &pc)) & 65535;
            if (op & 16) address = (address & 0xFF0000) | ((address + ctx->x) & 65535);
            value = snes_load_width(ctx, address, m, false);
            if (row >= 6) { value = (value + (row == 7 ? 1 : -1)) & mask; snes_set_nz(ctx, value, m); }
            else { uint16_t a = ctx->a; ctx->a = value; snes_shift_accumulator(ctx, row == 0 ? 0 : row == 1 ? 2 : row == 2 ? 1 : 3, m); value = ctx->a & mask; ctx->a = a; }
            snes_store_width(ctx, address, value, m, false); return pc;
        }
    }
    fprintf(stderr, "Unsupported SNES opcode %02X at %06X\n", op, start); ctx->fault = true; return 0;
}
static inline uint32_t snes_advance(SnesCpuContext* ctx, uint32_t pc) {
    snes_apu_sync(ctx);
    if (ctx->fault) return 0;
    uint64_t line = ctx->cycles / 1364;
    while (ctx->last_line < line) {
        ctx->last_line++;
        if (ctx->last_line % SNES_SCANLINES == 225) {
            ctx->io[0x4210] |= 128;
            if (ctx->io[0x4200] & 128) pc = snes_interrupt(ctx, pc, true, false);
        }
    }
    if (ctx->waiting) { ctx->cycles = (ctx->cycles / 1364 + 1) * 1364; return pc; }
    return recomp_snes_dispatch(ctx, pc);
}
'''
