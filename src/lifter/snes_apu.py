"""SPC700 IPL upload, bounded instruction fallback and directional APU ports."""

SNES_APU = r'''
/* S-SMP ports are two independent sets of latches. */
static uint8_t spc_read(SnesCpuContext* c, uint16_t addr) {
    if (addr >= 0xF4 && addr <= 0xF7) return c->spc_to_apu[addr - 0xF4];
    if (addr == 0xF3) return c->spc_dsp[c->spc_ram[0xF2] & 127];
    if (addr >= 0xFD && addr <= 0xFF) {
        uint8_t result = c->spc_timer[addr - 0xFD];
        c->spc_timer[addr - 0xFD] = 0; return result;
    }
    if (addr == 0xF0 || addr == 0xF1 || (addr >= 0xFA && addr <= 0xFC)) return 0;
    return c->spc_ram[addr];
}
static void spc_write(SnesCpuContext* c, uint16_t addr, uint8_t v) {
    if (addr >= 0xF4 && addr <= 0xF7) { c->spc700_ports[addr - 0xF4] = v; return; }
    if (addr == 0xF1) {
        if (v & 0x10) c->spc_to_apu[0] = c->spc_to_apu[1] = 0;
        if (v & 0x20) c->spc_to_apu[2] = c->spc_to_apu[3] = 0;
        for (unsigned t = 0; t < 3; t++) if ((v & ~c->spc_ram[addr]) & (1u << t)) {
            c->spc_timer[t] = 0; c->spc_timer_stage[t] = 0;
        }
    }
    if (addr == 0xF3) snes_dsp_write(c, c->spc_ram[0xF2], v);
    c->spc_ram[addr] = v;
}
static inline uint8_t spc_fetch(SnesCpuContext* c) { return spc_read(c, c->spc_pc++); }
static inline uint16_t spc_absolute(SnesCpuContext* c) {
    unsigned lo = spc_fetch(c); return (uint16_t)(lo | (spc_fetch(c) << 8));
}
static inline uint16_t spc_dp(SnesCpuContext* c, unsigned off) { return ((c->spc_psw & 32) << 3) | (off & 255); }
static inline uint16_t spc_word(SnesCpuContext* c, unsigned off) {
    unsigned lo = spc_read(c, spc_dp(c, off));
    return (uint16_t)(lo | (spc_read(c, spc_dp(c, off + 1)) << 8));
}
static inline void spc_flag(SnesCpuContext* c, unsigned mask, bool enabled) {
    c->spc_psw = (uint8_t)((c->spc_psw & ~mask) | (enabled ? mask : 0));
}
static inline void spc_nz(SnesCpuContext* c, uint16_t v, bool wide) {
    spc_flag(c, 2, v == 0); spc_flag(c, 128, (v & (wide ? 32768 : 128)) != 0);
}
static inline void spc_branch(SnesCpuContext* c, bool take) {
    int8_t offset = (int8_t)spc_fetch(c);
    if (take) { c->spc_pc = (uint16_t)(c->spc_pc + offset); c->spc_clocks += 2; }
}
static inline void spc_push(SnesCpuContext* c, uint8_t value) { c->spc_ram[256 + c->spc_sp--] = value; }
static inline uint8_t spc_pop(SnesCpuContext* c) { return c->spc_ram[256 + ++c->spc_sp]; }
static uint8_t spc_alu(SnesCpuContext* c, unsigned kind, uint8_t a, uint8_t b) {
    uint8_t result;
    switch (kind) {
        case 0: result = a | b; break;
        case 1: result = a & b; break;
        case 2: result = a ^ b; break;
        case 3: spc_flag(c, 1, a >= b); result = (uint8_t)(a - b); break;
        default: {
            if (kind == 5) b ^= 255;
            unsigned carry = c->spc_psw & 1, sum = a + b + carry;
            result = (uint8_t)sum;
            spc_flag(c, 1, sum > 255); spc_flag(c, 8, (a & 15) + (b & 15) + carry > 15);
            spc_flag(c, 64, (~(a ^ b) & (a ^ result) & 128) != 0); break;
        }
    }
    spc_nz(c, result, false); return result;
}
static void spc_step(SnesCpuContext* c) {
    unsigned pc = c->spc_pc, op = spc_fetch(c), mode = op & 31, kind = op >> 5;
    uint16_t addr = 0, word, ya = c->spc_a | (c->spc_y << 8);
    uint8_t v, off, *reg;
    c->spc_steps++;
    /* Approximate instruction timing; taken branches cost two extra clocks. */
    c->spc_clocks += 3;
    if (mode == 16) {
        static const uint8_t flags[] = {128, 64, 1, 2};
        spc_branch(c, !!(c->spc_psw & flags[op >> 6]) == !!(op & 32)); return;
    }
    if ((op & 15) == 2 || (op & 15) == 3) { /* SET1/CLR1 and BBS/BBC */
        addr = spc_dp(c, spc_fetch(c)); v = spc_read(c, addr);
        unsigned bit = 1u << kind;
        if (op & 1) spc_branch(c, !!(v & bit) != !!(op & 16));
        else spc_write(c, addr, (uint8_t)((op & 16) ? v & ~bit : v | bit));
        return;
    }
    /* Accumulator ALU and MOV share the same eight memory modes. */
    if ((mode >= 4 && mode <= 7) || (mode >= 20 && mode <= 23) || (mode == 8 && kind != 6)) {
        switch (mode) {
            case 4: addr = spc_dp(c, spc_fetch(c)); break;
            case 5: addr = spc_absolute(c); break;
            case 6: addr = spc_dp(c, c->spc_x); break;
            case 7: addr = spc_word(c, spc_fetch(c) + c->spc_x); break;
            case 20: addr = spc_dp(c, spc_fetch(c) + c->spc_x); break;
            case 21: addr = (uint16_t)(spc_absolute(c) + c->spc_x); break;
            case 22: addr = (uint16_t)(spc_absolute(c) + c->spc_y); break;
            case 23: addr = (uint16_t)(spc_word(c, spc_fetch(c)) + c->spc_y); break;
        }
        if (kind == 6) { spc_write(c, addr, c->spc_a); return; }
        v = mode == 8 ? spc_fetch(c) : spc_read(c, addr);
        if (kind == 7) { c->spc_a = v; spc_nz(c, v, false); }
        else { v = spc_alu(c, kind, c->spc_a, v); if (kind != 3) c->spc_a = v; }
        return;
    }
    if (kind < 6 && (mode == 9 || mode == 24 || mode == 25)) {
        if (mode == 25) { v = spc_read(c, spc_dp(c, c->spc_y)); addr = spc_dp(c, c->spc_x); }
        else { v = spc_fetch(c); if (mode == 9) v = spc_read(c, spc_dp(c, v)); addr = spc_dp(c, spc_fetch(c)); }
        v = spc_alu(c, kind, spc_read(c, addr), v);
        if (kind != 3) spc_write(c, addr, v);
        return;
    }
    if (kind < 6 && (mode == 11 || mode == 12 || mode == 27 || mode == 28)) {
        if (mode != 28) addr = mode == 12 ? spc_absolute(c) : spc_dp(c, spc_fetch(c) + (mode == 27 ? c->spc_x : 0));
        v = mode == 28 ? c->spc_a : spc_read(c, addr);
        unsigned carry = c->spc_psw & 1;
        if (kind < 2) { spc_flag(c, 1, v >= 128); v = (uint8_t)((v << 1) | (kind ? carry : 0)); }
        else if (kind < 4) { spc_flag(c, 1, v & 1); v = (uint8_t)((v >> 1) | (kind == 3 ? carry << 7 : 0)); }
        else v = (uint8_t)(v + (kind == 4 ? -1 : 1));
        if (mode == 28) c->spc_a = v; else spc_write(c, addr, v);
        spc_nz(c, v, false); return;
    }
    switch (op) {
        case 0: return;
        case 0x20: case 0x40: spc_flag(c, 32, op == 0x40); return;
        case 0x60: case 0x80: spc_flag(c, 1, op == 0x80); return;
        case 0xED: c->spc_psw ^= 1; return;
        case 0xCD: c->spc_x = spc_fetch(c); spc_nz(c, c->spc_x, false); return;
        case 0x8D: c->spc_y = spc_fetch(c); spc_nz(c, c->spc_y, false); return;
        case 0xBD: c->spc_sp = c->spc_x; return;
        case 0x9D: c->spc_x = c->spc_sp; spc_nz(c, c->spc_x, false); return;
        case 0x7D: case 0xDD: c->spc_a = op == 0x7D ? c->spc_x : c->spc_y; spc_nz(c, c->spc_a, false); return;
        case 0x5D: case 0xFD:
            if (op == 0x5D) c->spc_x = c->spc_a; else c->spc_y = c->spc_a;
            spc_nz(c, c->spc_a, false); return;
        case 0x1D: case 0x3D: case 0xDC: case 0xFC:
            reg = (op & 1) ? &c->spc_x : &c->spc_y;
            *reg = (uint8_t)(*reg + ((op & 32) ? 1 : -1)); spc_nz(c, *reg, false); return;
        case 0x8F: case 0xFA:
            v = spc_fetch(c); if (op == 0xFA) v = spc_read(c, spc_dp(c, v));
            spc_write(c, spc_dp(c, spc_fetch(c)), v); return;
        case 0xC9: case 0xCC: case 0xD8: case 0xD9: case 0xCB: case 0xDB:
        case 0xE9: case 0xEC: case 0xF8: case 0xF9: case 0xEB: case 0xFB:
            reg = (op & 6) ? &c->spc_y : &c->spc_x;
            if (mode == 9 || mode == 12) addr = spc_absolute(c);
            else addr = spc_dp(c, spc_fetch(c) + (mode == 25 ? c->spc_y : mode == 27 ? c->spc_x : 0));
            if (op & 32) { *reg = spc_read(c, addr); spc_nz(c, *reg, false); }
            else spc_write(c, addr, *reg);
            return;
        case 0xC8: case 0xAD: case 0x3E: case 0x7E: case 0x1E: case 0x5E:
            if (op == 0xC8 || op == 0xAD) v = spc_fetch(c);
            else v = spc_read(c, (op & 32) ? spc_dp(c, spc_fetch(c)) : spc_absolute(c));
            spc_alu(c, 3, (op == 0xAD || op == 0x7E || op == 0x5E) ? c->spc_y : c->spc_x, v); return;
        case 0xDA: case 0xBA: case 0x5A: case 0x7A: case 0x9A: case 0x1A: case 0x3A:
            off = spc_fetch(c);
            if (op == 0xDA) word = ya;
            else {
                word = spc_word(c, off);
                if (op == 0x5A) { spc_flag(c, 1, ya >= word); spc_nz(c, (uint16_t)(ya - word), true); return; }
                if (op == 0x7A || op == 0x9A) {
                    unsigned carry = op == 0x9A;
                    if (carry) word ^= 65535;
                    unsigned sum = ya + word + carry;
                    spc_flag(c, 1, sum > 65535); spc_flag(c, 8, (ya & 4095) + (word & 4095) + carry > 4095);
                    spc_flag(c, 64, (~(ya ^ word) & (ya ^ sum) & 32768) != 0); word = (uint16_t)sum;
                }
                if (op >= 0x7A) { c->spc_a = (uint8_t)word; c->spc_y = (uint8_t)(word >> 8); spc_nz(c, word, true); return; }
                word = (uint16_t)(word + (op == 0x1A ? -1 : 1)); spc_nz(c, word, true);
            }
            spc_write(c, spc_dp(c, off), (uint8_t)word); spc_write(c, spc_dp(c, off + 1), (uint8_t)(word >> 8)); return;
        case 0x0E: case 0x4E: /* TSET1/TCLR1 compare without changing carry. */
            addr = spc_absolute(c); v = spc_read(c, addr); spc_nz(c, (uint8_t)(c->spc_a - v), false);
            spc_write(c, addr, op == 0x0E ? v | c->spc_a : v & ~c->spc_a); return;
        case 0xAF: spc_write(c, spc_dp(c, c->spc_x++), c->spc_a); return;
        case 0xBF: c->spc_a = spc_read(c, spc_dp(c, c->spc_x++)); spc_nz(c, c->spc_a, false); return;
        case 0xCF: word = c->spc_a * c->spc_y; c->spc_a = (uint8_t)word; c->spc_y = (uint8_t)(word >> 8); spc_nz(c, c->spc_y, false); return;
        case 0x9E: { /* DIV YA,X includes the hardware's overflow quotient. */
            unsigned x = c->spc_x;
            spc_flag(c, 8, (c->spc_y & 15u) >= (x & 15u)); spc_flag(c, 64, c->spc_y >= x);
            if (c->spc_y < 2 * x) { c->spc_a = (uint8_t)(ya / x); c->spc_y = (uint8_t)(ya % x); }
            else { c->spc_a = (uint8_t)(255 - (ya - 512 * x) / (256 - x)); c->spc_y = (uint8_t)(x + (ya - 512 * x) % (256 - x)); }
            spc_nz(c, c->spc_a, false); return;
        }
        case 0x0A: case 0x2A: case 0x4A: case 0x6A: case 0x8A: case 0xAA: case 0xCA: case 0xEA: {
            /* Operand packs the bit number above a 13-bit address. */
            word = spc_absolute(c); addr = word & 8191; v = spc_read(c, addr);
            unsigned mask = 1u << (word >> 13);
            bool bit = (v & mask) != 0, carry = (c->spc_psw & 1) != 0;
            if (op == 0xCA) spc_write(c, addr, (uint8_t)(carry ? v | mask : v & ~mask));
            else if (op == 0xEA) spc_write(c, addr, (uint8_t)(v ^ mask));
            else {
                if (op == 0x2A || op == 0x6A) bit = !bit;
                spc_flag(c, 1, op < 0x40 ? carry || bit : op < 0x80 ? carry && bit : op == 0x8A ? carry != bit : bit);
            }
            return;
        }
        case 0x9F: c->spc_a = (uint8_t)((c->spc_a << 4) | (c->spc_a >> 4)); spc_nz(c, c->spc_a, false); return;
        case 0x2F: spc_branch(c, true); return;
        case 0x2E: case 0xDE: addr = spc_dp(c, spc_fetch(c) + (op == 0xDE ? c->spc_x : 0)); spc_branch(c, spc_read(c, addr) != c->spc_a); return;
        case 0xFE: spc_branch(c, --c->spc_y != 0); return;
        case 0x6E: addr = spc_dp(c, spc_fetch(c)); v = (uint8_t)(spc_read(c, addr) - 1); spc_write(c, addr, v); spc_branch(c, v != 0); return;
        case 0x5F: c->spc_pc = spc_absolute(c); return;
        case 0x1F: addr = (uint16_t)(spc_absolute(c) + c->spc_x); v = spc_read(c, addr); c->spc_pc = v | (spc_read(c, (uint16_t)(addr + 1)) << 8); return;
        case 0x3F: addr = spc_absolute(c); spc_push(c, (uint8_t)(c->spc_pc >> 8)); spc_push(c, (uint8_t)c->spc_pc); c->spc_pc = addr; return;
        case 0x6F: v = spc_pop(c); c->spc_pc = v | (spc_pop(c) << 8); return;
        case 0x0D: case 0x2D: case 0x4D: case 0x6D:
            spc_push(c, op == 0x0D ? c->spc_psw : op == 0x2D ? c->spc_a : op == 0x4D ? c->spc_x : c->spc_y); return;
        case 0x8E: c->spc_psw = spc_pop(c); return;
        case 0xAE: c->spc_a = spc_pop(c); return;
        case 0xCE: c->spc_x = spc_pop(c); return;
        case 0xEE: c->spc_y = spc_pop(c); return;
        case 0xFF: case 0xEF: c->spc_halted = true; return;
        default: fprintf(stderr, "Unsupported SPC700 instruction %02X at %04X\n", op, pc); c->fault = true; return;
    }
}
static void snes_spc_run(SnesCpuContext* c) {
    unsigned hz = SNES_PAL ? 21281370u : 21477272u;
    uint64_t target = (c->cycles - c->spc_epoch) * 1024000ull / hz;
    uint64_t epoch = c->spc_epoch * 1024000ull / hz;
    for (unsigned n = 0; n < 16384 && c->spc_clocks < target && !c->fault && !c->spc_halted; n++) {
        uint64_t prev = c->spc_clocks;
        spc_step(c);
        if ((epoch + (c->spc_clocks < target ? c->spc_clocks : target)) / 32 > c->sound.samples)
            snes_dsp_sample(c);
        for (unsigned t = 0; t < 3; t++) {
            unsigned period = t == 2 ? 16 : 128;
            if (!(c->spc_ram[0xF1] & (1u << t)) || prev / period == c->spc_clocks / period) continue;
            if ((uint8_t)++c->spc_timer_stage[t] == c->spc_ram[0xFA + t]) {
                c->spc_timer_stage[t] = 0; c->spc_timer[t] = (c->spc_timer[t] + 1) & 15;
            }
        }
    }
    if (c->spc_halted || c->spc_clocks >= target) snes_dsp_sync(c);
}
static inline void snes_apu_sync(SnesCpuContext* ctx) {
    if (ctx->spc_loaded) { snes_spc_run(ctx); return; }
    snes_dsp_sync(ctx);
    if (!ctx->spc_pending) return;
    ctx->spc_pending = false;
    unsigned counter = ctx->spc_to_apu[0];
    if (!ctx->spc_transfer) {
        if (counter != 0xCC) return;
        ctx->spc_addr = (uint16_t)(ctx->spc_to_apu[2] | ((uint16_t)ctx->spc_to_apu[3] << 8));
        ctx->spc_transfer = ctx->spc_to_apu[1] != 0;
        ctx->spc_counter = (uint8_t)counter; ctx->spc_first = true;
        ctx->spc700_ports[0] = (uint8_t)counter;
        return;
    }
    if ((ctx->spc_first && counter == 0) || (!ctx->spc_first && counter == (uint8_t)(ctx->spc_counter + 1))) {
        ctx->spc_ram[ctx->spc_addr++] = ctx->spc_to_apu[1]; ctx->spc_first = false;
        ctx->spc_counter = (uint8_t)counter; ctx->spc700_ports[0] = (uint8_t)counter; ctx->spc_uploaded++;
    } else if (counter != ctx->spc_counter) {
        ctx->spc_addr = (uint16_t)(ctx->spc_to_apu[2] | ((uint16_t)ctx->spc_to_apu[3] << 8));
        ctx->spc_counter = (uint8_t)counter; ctx->spc700_ports[0] = (uint8_t)counter; ctx->spc_first = true;
        if (!ctx->spc_to_apu[1]) {
            ctx->spc_transfer = false; ctx->spc_loaded = true;
            ctx->spc_pc = ctx->spc_addr; ctx->spc_epoch = ctx->cycles; ctx->spc_sp = 0xEF;
        }
    }
}
'''
