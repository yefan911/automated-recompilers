"""Instruction fallback for unresolved MIPS jumps and code installed into RAM."""

MIPS_CPU = r'''
static inline void mips_unsupported(MipsCpuContext* ctx, uint32_t pc, uint32_t raw) {
    if ((raw & 0xFC00003Fu) == 0x0000000Cu)
        fprintf(stderr, "MIPS SYSCALL/BIOS exception handling is not implemented\n");
    fprintf(stderr, "Unsupported MIPS instruction %08X at %08X\n", raw, pc); ctx->fault = true;
}
static inline void mips_set_word(MipsCpuContext* ctx, unsigned rd, uint32_t value) {
    if (!rd) return;
#if MIPS_IS_N64
    ctx->r[rd] = (uint64_t)(int64_t)(int32_t)value;
#else
    ctx->r[rd] = value;
#endif
}
#if MIPS_IS_N64
static inline void n64_multiply_64(uint64_t a, uint64_t b, uint64_t* hi, uint64_t* lo) {
    uint64_t a0 = (uint32_t)a, a1 = a >> 32;
    uint64_t b0 = (uint32_t)b, b1 = b >> 32;
    uint64_t p0 = a0 * b0, p1 = a0 * b1, p2 = a1 * b0;
    uint64_t middle = (p0 >> 32) + (uint32_t)p1 + (uint32_t)p2;
    *lo = (middle << 32) | (uint32_t)p0;
    *hi = a1 * b1 + (p1 >> 32) + (p2 >> 32) + (middle >> 32);
}
static inline uint64_t mips_read64(MipsCpuContext* ctx, uint64_t address) {
    uint32_t addr = (uint32_t)address;
    return ((uint64_t)mips_read32(ctx, addr) << 32) | mips_read32(ctx, addr + 4);
}
static inline void mips_write64(MipsCpuContext* ctx, uint64_t address, uint64_t value) {
    uint32_t addr = (uint32_t)address;
    mips_write32(ctx, addr, (uint32_t)(value >> 32)); mips_write32(ctx, addr + 4, (uint32_t)value);
}
#endif
static inline uint32_t mips_merge_load(MipsCpuContext* ctx, uint32_t addr, uint32_t old, bool left) {
    unsigned lane = addr & 3;
#if MIPS_IS_N64
    unsigned shift = left ? lane * 8 : (3 - lane) * 8;
#else
    unsigned shift = left ? (3 - lane) * 8 : lane * 8;
#endif
    uint32_t value = mips_read32(ctx, addr & ~3u);
    if (!shift) return value;
    return left ? (old & ((1u << shift) - 1)) | (value << shift) :
        (old & (~0u << (32 - shift))) | (value >> shift);
}
static inline void mips_merge_store(MipsCpuContext* ctx, uint32_t addr, uint32_t value, bool left) {
    unsigned lane = addr & 3;
#if MIPS_IS_N64
    unsigned shift = left ? lane * 8 : (3 - lane) * 8;
#else
    unsigned shift = left ? (3 - lane) * 8 : lane * 8;
#endif
    uint32_t old = mips_read32(ctx, addr & ~3u), result;
    if (!shift) result = value;
    else result = left ? (old & (~0u << (32 - shift))) | (value >> shift) : (old & ((1u << shift) - 1)) | (value << shift);
    mips_write32(ctx, addr & ~3u, result);
}
static inline bool mips_data_instruction(MipsCpuContext* ctx, uint32_t pc, uint32_t raw) {
    unsigned op = raw >> 26, rs = (raw >> 21) & 31, rt = (raw >> 16) & 31, rd = (raw >> 11) & 31;
    unsigned function = raw & 63, shift = (raw >> 6) & 31;
    uint32_t a = (uint32_t)ctx->r[rs], b = (uint32_t)ctx->r[rt], immediate = raw & 65535;
    int32_t signed_immediate = (int16_t)immediate;
    uint32_t address = (uint32_t)(ctx->r[rs] + (uint64_t)(int64_t)signed_immediate);
    if (op == 0) {
        switch (function) {
            case 0: mips_set_word(ctx, rd, b << shift); return true;
            case 2: mips_set_word(ctx, rd, b >> shift); return true;
            case 3: mips_set_word(ctx, rd, (uint32_t)((int32_t)b >> shift)); return true;
            case 4: mips_set_word(ctx, rd, b << (a & 31)); return true;
            case 6: mips_set_word(ctx, rd, b >> (a & 31)); return true;
            case 7: mips_set_word(ctx, rd, (uint32_t)((int32_t)b >> (a & 31))); return true;
#if MIPS_IS_PS1
            case 0xC: return ps1_bios_syscall(ctx, pc);
#endif
#if MIPS_IS_N64
            case 0xC: n64_exception(ctx, 8, pc); return true;
            case 0xD: n64_exception(ctx, 9, pc); return true;
            case 0xF: return true; /* SYNC orders host memory accesses. */
            case 0x34: /* TEQ: compilers emit this after integer division. */
            case 0x36: /* TNE */
                if ((ctx->r[rs] == ctx->r[rt]) == (function == 0x34)) n64_exception(ctx, 13, pc);
                return true;
#endif
            case 0x10: if (rd) ctx->r[rd] = ctx->hi; return true;
            case 0x11: ctx->hi = ctx->r[rs]; return true;
            case 0x12: if (rd) ctx->r[rd] = ctx->lo; return true;
            case 0x13: ctx->lo = ctx->r[rs]; return true;
            case 0x18: case 0x19: {
                uint64_t product = function == 0x18 ? (uint64_t)((int64_t)(int32_t)a * (int32_t)b) : (uint64_t)a * b;
#if MIPS_IS_N64
                ctx->lo = (uint64_t)(int64_t)(int32_t)product; ctx->hi = (uint64_t)(int64_t)(int32_t)(product >> 32);
#else
                ctx->lo = (uint32_t)product; ctx->hi = (uint32_t)(product >> 32);
#endif
                return true;
            }
            case 0x1A: case 0x1B: {
                uint32_t lo, hi;
                if (function == 0x1A) {
                    int64_t dividend = (int32_t)a, divisor = (int32_t)b;
                    lo = divisor ? (uint32_t)(dividend / divisor) : dividend < 0 ? 1u : ~0u;
                    hi = divisor ? (uint32_t)(dividend % divisor) : a;
                } else {lo = b ? a / b : ~0u; hi = b ? a % b : a;}
#if MIPS_IS_N64
                ctx->lo = (uint64_t)(int64_t)(int32_t)lo; ctx->hi = (uint64_t)(int64_t)(int32_t)hi;
#else
                ctx->lo = lo; ctx->hi = hi;
#endif
                return true;
            }
            case 0x20: case 0x21: mips_set_word(ctx, rd, a + b); return true;
            case 0x22: case 0x23: mips_set_word(ctx, rd, a - b); return true;
            case 0x24: if (rd) ctx->r[rd] = ctx->r[rs] & ctx->r[rt]; return true;
            case 0x25: if (rd) ctx->r[rd] = ctx->r[rs] | ctx->r[rt]; return true;
            case 0x26: if (rd) ctx->r[rd] = ctx->r[rs] ^ ctx->r[rt]; return true;
            case 0x27: if (rd) ctx->r[rd] = ~(ctx->r[rs] | ctx->r[rt]); return true;
            case 0x2A:
#if MIPS_IS_N64
                if (rd) ctx->r[rd] = (int64_t)ctx->r[rs] < (int64_t)ctx->r[rt];
#else
                if (rd) ctx->r[rd] = (int32_t)a < (int32_t)b;
#endif
                return true;
            case 0x2B: if (rd) ctx->r[rd] = ctx->r[rs] < ctx->r[rt]; return true;
#if MIPS_IS_N64
            case 0x14: if (rd) ctx->r[rd] = ctx->r[rt] << (ctx->r[rs] & 63); return true;
            case 0x16: if (rd) ctx->r[rd] = ctx->r[rt] >> (ctx->r[rs] & 63); return true;
            case 0x17: if (rd) ctx->r[rd] = (uint64_t)((int64_t)ctx->r[rt] >> (ctx->r[rs] & 63)); return true;
            case 0x1C: case 0x1D: {
                uint64_t high, low, left = ctx->r[rs], right = ctx->r[rt];
                n64_multiply_64(left, right, &high, &low);
                if (function == 0x1C) {
                    if (left >> 63) high -= right;
                    if (right >> 63) high -= left;
                }
                ctx->hi = high; ctx->lo = low; return true;
            }
            case 0x1E: case 0x1F: {
                uint64_t left = ctx->r[rs], right = ctx->r[rt];
                if (!right) {
                    ctx->lo = (function == 0x1E && (int64_t)left < 0) ? 1u : UINT64_MAX;
                    ctx->hi = left;
                } else if (function == 0x1E && left == UINT64_C(0x8000000000000000) && right == UINT64_MAX) {
                    ctx->lo = left; ctx->hi = 0;
                } else if (function == 0x1E) {
                    ctx->lo = (uint64_t)((int64_t)left / (int64_t)right);
                    ctx->hi = (uint64_t)((int64_t)left % (int64_t)right);
                } else {
                    ctx->lo = left / right; ctx->hi = left % right;
                }
                return true;
            }
            case 0x2C: case 0x2D: if (rd) ctx->r[rd] = ctx->r[rs] + ctx->r[rt]; return true;
            case 0x2E: case 0x2F: if (rd) ctx->r[rd] = ctx->r[rs] - ctx->r[rt]; return true;
            case 0x38: case 0x3C: if (rd) ctx->r[rd] = ctx->r[rt] << (shift + (function == 0x3C ? 32 : 0)); return true;
            case 0x3A: case 0x3E: if (rd) ctx->r[rd] = ctx->r[rt] >> (shift + (function == 0x3E ? 32 : 0)); return true;
            case 0x3B: case 0x3F: if (rd) ctx->r[rd] = (uint64_t)((int64_t)ctx->r[rt] >> (shift + (function == 0x3F ? 32 : 0))); return true;
#endif
        }
    } else switch (op) {
        case 8: case 9: mips_set_word(ctx, rt, a + (uint32_t)signed_immediate); return true;
        case 0xA:
#if MIPS_IS_N64
            if (rt) ctx->r[rt] = (int64_t)ctx->r[rs] < signed_immediate;
#else
            if (rt) ctx->r[rt] = (int32_t)a < signed_immediate;
#endif
            return true;
        case 0xB: if (rt) ctx->r[rt] = ctx->r[rs] < (MipsRegister)(int64_t)signed_immediate; return true;
        case 0xC: if (rt) ctx->r[rt] = ctx->r[rs] & immediate; return true;
        case 0xD: if (rt) ctx->r[rt] = ctx->r[rs] | immediate; return true;
        case 0xE: if (rt) ctx->r[rt] = ctx->r[rs] ^ immediate; return true;
        case 0xF: mips_set_word(ctx, rt, immediate << 16); return true;
        case 0x10: {
            unsigned sub = (raw >> 21) & 31;
            if (sub == 0) { mips_set_word(ctx, rt, ctx->cop0[rd]); return true; }
            if (sub == 4) {
#if MIPS_IS_N64
                n64_cp0_write(ctx, rd, b);
#else
                ctx->cop0[rd] = b;
#endif
                return true;
            }
#if MIPS_IS_N64
            if (sub >= 16 && n64_cp0_operation(ctx, raw)) return true;
#endif
            break;
        }
#if MIPS_IS_N64
        case 0x11: return n64_cop1_instruction(ctx, pc, raw);
#endif
#if !MIPS_IS_N64
        case 0x12: {
            if (raw & 0x02000000) {
                switch (raw & 63) {case 1: gte_rtps(ctx); return true; case 0x30: gte_rtpt(ctx); return true;
                    case 6: gte_nclip(ctx); return true; case 0x2D: gte_avsz3(ctx); return true;
                    case 0x2E: gte_avsz4(ctx); return true; case 0x28: gte_sqr(ctx); return true;}
            } else { switch ((raw >> 21) & 31) {
                case 0: if (rt) { ctx->r[rt] = ctx->gte_data[rd]; } return true;
                case 2: if (rt) { ctx->r[rt] = ctx->gte_ctrl[rd]; } return true;
                case 4: ctx->gte_data[rd] = b; return true;
                case 6: ctx->gte_ctrl[rd] = b; return true;
            } }
            break;
        }
        case 0x32: ctx->gte_data[rt] = mips_read32(ctx, address); return true;
        case 0x3A: mips_write32(ctx, address, ctx->gte_data[rt]); return true;
#endif
        case 0x20: mips_set_word(ctx, rt, (uint32_t)(int32_t)(int8_t)mips_read8(ctx, address)); return true;
        case 0x21: mips_set_word(ctx, rt, (uint32_t)(int32_t)(int16_t)mips_read16(ctx, address)); return true;
        case 0x22: mips_set_word(ctx, rt, mips_merge_load(ctx, address, b, true)); return true;
        case 0x23: mips_set_word(ctx, rt, mips_read32(ctx, address)); return true;
        case 0x24: if (rt) ctx->r[rt] = mips_read8(ctx, address); return true;
        case 0x25: if (rt) ctx->r[rt] = mips_read16(ctx, address); return true;
        case 0x26: mips_set_word(ctx, rt, mips_merge_load(ctx, address, b, false)); return true;
        case 0x28: mips_write8(ctx, address, (uint8_t)b); return true;
        case 0x29: mips_write16(ctx, address, (uint16_t)b); return true;
        case 0x2A: mips_merge_store(ctx, address, b, true); return true;
        case 0x2B: mips_write32(ctx, address, b); return true;
        case 0x2E: mips_merge_store(ctx, address, b, false); return true;
#if MIPS_IS_N64
        case 0x1A: case 0x1B: /* LDL/LDR, big endian */
        case 0x2C: case 0x2D: { /* SDL/SDR: touch only the selected byte lanes. */
            bool left = !(op & 1), store = op >= 0x2C;
            unsigned lane = address & 7, count = left ? 8 - lane : lane + 1;
            uint64_t value = ctx->r[rt];
            for (unsigned i = 0; i < count; i++) {
                unsigned bits = (left ? 7 - i : i) * 8;
                uint32_t addr = left ? address + i : address - i;
                if (store) mips_write8(ctx, addr, (uint8_t)(value >> bits));
                else value = (value & ~(0xFFull << bits)) | ((uint64_t)mips_read8(ctx, addr) << bits);
            }
            if (!store && rt) ctx->r[rt] = value;
            return true;
        }
        case 0x31: n64_fpr_write32(ctx, rt, mips_read32(ctx, address)); return true;
        case 0x35: n64_fpr_write64(ctx, rt, mips_read64(ctx, address)); return true;
        case 0x39: mips_write32(ctx, address, n64_fpr_read32(ctx, rt)); return true;
        case 0x3D: mips_write64(ctx, address, n64_fpr_read64(ctx, rt)); return true;
        case 0x30: mips_set_word(ctx, rt, mips_read32(ctx, address)); ctx->ll_valid = true; ctx->ll_address = address & ~3u; return true;
        case 0x34: if (rt) ctx->r[rt] = mips_read64(ctx, address); ctx->ll_valid = true; ctx->ll_address = address & ~7u; return true;
        case 0x38: {
            bool ok = ctx->ll_valid && ctx->ll_address == (address & ~3u);
            if (ok) mips_write32(ctx, address, b);
            ctx->ll_valid = false; mips_set_word(ctx, rt, ok); return true;
        }
        case 0x3C: {
            bool ok = ctx->ll_valid && ctx->ll_address == (address & ~7u);
            if (ok) mips_write64(ctx, address, ctx->r[rt]);
            ctx->ll_valid = false; mips_set_word(ctx, rt, ok); return true;
        }
        case 0x18: case 0x19: if (rt) ctx->r[rt] = ctx->r[rs] + (uint64_t)(int64_t)signed_immediate; return true;
        case 0x27: if (rt) ctx->r[rt] = mips_read32(ctx, address); return true;
        case 0x2F: return true; /* Cache management: writes invalidate AOT through byte comparison. */
        case 0x37: if (rt) ctx->r[rt] = mips_read64(ctx, address); return true;
        case 0x3F: mips_write64(ctx, address, ctx->r[rt]); return true;
#endif
    }
    mips_unsupported(ctx, pc, raw); return false;
}
static inline bool mips_fetch(MipsCpuContext* ctx, uint32_t pc, uint32_t* raw) {
    uint32_t phys = pc & 0x1FFFFFFF;
    if ((pc & 3) || !((phys <= sizeof(ctx->rdram) - 4) ||
#if MIPS_IS_N64
        (phys >= 0x04000000u && phys <= 0x04001FFCu) || /* CPU boot code in SP DMEM/IMEM */
        (phys >= 0x10000000 && (uint64_t)(phys - 0x10000000) + 4 <= sizeof(n64_cartridge)) ||
#endif
        false)) {
        fprintf(stderr, "MIPS execution reached unmapped/unaligned code at %08X\n", pc); ctx->fault = true; return false;
    }
    if (phys < sizeof(ctx->rdram)) {
#if MIPS_IS_PS1
        unsigned off = phys & 0x1FFFFF;
#else
        unsigned off = phys;
#endif
        unsigned word = off >> 2;
        if (!(ctx->loaded_ram[word >> 3] & (1u << (word & 7)))) {
            fprintf(stderr, "MIPS execution reached unavailable RAM code at %08X (not loaded from the ROM or written by the guest)\n", pc);
            ctx->fault = true; return false;
        }
    }
    *raw = mips_read32(ctx, pc); return true;
}
static inline bool mips_branch_instruction(MipsCpuContext* ctx, uint32_t pc, uint32_t raw, uint32_t* target, bool* slot) {
    unsigned op = raw >> 26, rs = (raw >> 21) & 31, rt = (raw >> 16) & 31, rd = (raw >> 11) & 31;
    unsigned function = raw & 63;
    uint32_t fallthrough = pc + 8, branch = pc + 4 + (uint32_t)((int32_t)(int16_t)raw * 4);
    bool taken = false, likely = false, link = false;
#if MIPS_IS_N64
    int64_t signed_rs = (int64_t)ctx->r[rs];
#else
    int32_t signed_rs = (int32_t)ctx->r[rs];
#endif
    *slot = true;
    if (op == 0 && (function == 8 || function == 9)) {
        *target = (uint32_t)ctx->r[rs]; if (function == 9) mips_set_word(ctx, rd, fallthrough); return true;
    }
#if MIPS_IS_N64
    if (op == 0x10 && raw == 0x42000018u) { *target = n64_eret(ctx); *slot = false; return true; }
    if (op == 0x11 && rs == 8) {
        taken = ((ctx->fcr31 & 0x00800000u) != 0) == ((rt & 1) != 0); likely = (rt & 2) != 0;
        *target = taken ? branch : fallthrough; *slot = !likely || taken; return true;
    }
#endif
    if (op == 2 || op == 3) { *target = ((pc + 4) & 0xF0000000) | ((raw & 0x3FFFFFF) << 2); if (op == 3) mips_set_word(ctx, 31, fallthrough); return true; }
    if (op == 1 && (rt == 0 || rt == 1 || rt == 2 || rt == 3 || rt == 16 || rt == 17 || rt == 18 || rt == 19)) {
        taken = (rt & 1) ? signed_rs >= 0 : signed_rs < 0; likely = (rt & 2) != 0; link = (rt & 16) != 0;
    } else if (op == 4 || op == 0x14) {taken = ctx->r[rs] == ctx->r[rt]; likely = op == 0x14;}
    else if (op == 5 || op == 0x15) {taken = ctx->r[rs] != ctx->r[rt]; likely = op == 0x15;}
    else if (op == 6 || op == 0x16) {taken = signed_rs <= 0; likely = op == 0x16;}
    else if (op == 7 || op == 0x17) {taken = signed_rs > 0; likely = op == 0x17;}
    else return false;
#if !MIPS_IS_N64
    if (likely) {mips_unsupported(ctx, pc, raw); return true;}
#endif
    if (link) mips_set_word(ctx, 31, fallthrough);
    *target = taken ? branch : fallthrough; *slot = !likely || taken; return true;
}
static uint32_t mips_cpu_step(MipsCpuContext* ctx, uint32_t pc) {
    uint32_t raw, target = pc + 4;
#if MIPS_IS_PS1
    /* Prefer actual guest-installed vector code over the firmware shim. */
    uint32_t vector = pc & 0x1FFFFFFFu;
    if ((vector == 0x4C54 || vector == 0x4C64) && ps1_ram_read32(ctx, 0x9E0) == 0x43D0 &&
        !(ctx->loaded_ram[vector >> 5] & (1u << ((vector >> 2) & 7)))) {
        ctx->ps1_gpu.pad_running = vector == 0x4C54; return ctx->r[31];
    }
    if ((vector == 0xA0 || vector == 0xB0 || vector == 0xC0) &&
        !(ctx->loaded_ram[vector >> 5] & (1u << ((vector >> 2) & 7))))
        return ps1_bios_call(ctx, vector);
#endif
    if (!mips_fetch(ctx, pc, &raw)) return 0;
    ctx->pc = pc; ctx->fallback_steps++;
    bool slot;
    if (mips_branch_instruction(ctx, pc, raw, &target, &slot)) {
        if (ctx->fault) return 0;
        if (slot) {
            uint32_t delay_raw;
            if (!mips_fetch(ctx, pc + 4, &delay_raw)) return 0;
            ctx->pc = pc + 4;
            if (!mips_data_instruction(ctx, pc + 4, delay_raw)) return 0;
            ctx->fallback_steps++;
        }
    } else if (!mips_data_instruction(ctx, pc, raw)) return 0;
    ctx->r[0] = 0;
#if MIPS_IS_N64
    if (ctx->exception_pc) return ctx->exception_pc;
#endif
    return ctx->fault ? 0 : target;
}
'''
