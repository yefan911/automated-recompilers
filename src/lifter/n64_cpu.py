"""VR4300 privileged instructions and interrupt delivery (NEC manual chapter 5)."""

N64_CPU = r'''
static inline uint32_t n64_exception(MipsCpuContext* ctx, unsigned code, uint32_t pc) {
    if (!(ctx->cop0[12] & 2u)) ctx->cop0[14] = pc;
    ctx->cop0[13] = (ctx->cop0[13] & 0x0000FF00u) | (code << 2);
    ctx->cop0[12] |= 2u;
    ctx->exception_pc = (ctx->cop0[12] & 0x00400000u) ? 0xBFC00380u : 0x80000180u;
    return ctx->exception_pc;
}
static inline uint32_t n64_eret(MipsCpuContext* ctx) {
    uint32_t pc;
    if (ctx->cop0[12] & 4u) { pc = ctx->cop0[30]; ctx->cop0[12] &= ~4u; }
    else { pc = ctx->cop0[14]; ctx->cop0[12] &= ~2u; }
    ctx->exception_pc = 0; ctx->ll_valid = false;
    return pc;
}
static inline void n64_cp0_write(MipsCpuContext* ctx, unsigned reg, uint32_t value) {
    if (reg == 11) ctx->cop0[13] &= ~0x8000u;
    if (reg == 13) ctx->cop0[13] = (ctx->cop0[13] & ~0x300u) | (value & 0x300u);
    else if (reg != 1 && reg != 15) ctx->cop0[reg] = value;
}
static inline void n64_tlb_write(MipsCpuContext* ctx, unsigned index) {
    index &= 31;
    ctx->tlb[index][0] = ctx->cop0[10]; ctx->tlb[index][1] = ctx->cop0[5] & 0x01FFE000u;
    ctx->tlb[index][2] = ctx->cop0[2]; ctx->tlb[index][3] = ctx->cop0[3];
}
static inline bool n64_cp0_operation(MipsCpuContext* ctx, uint32_t raw) {
    switch (raw & 63) {
        case 1: {
            unsigned i = ctx->cop0[0] & 31;
            ctx->cop0[10] = ctx->tlb[i][0]; ctx->cop0[5] = ctx->tlb[i][1];
            ctx->cop0[2] = ctx->tlb[i][2]; ctx->cop0[3] = ctx->tlb[i][3]; return true;
        }
        case 2: n64_tlb_write(ctx, ctx->cop0[0]); return true;
        case 6: n64_tlb_write(ctx, ctx->cop0[1]); return true;
        case 8:
            ctx->cop0[0] = 0x80000000u;
            for (unsigned i = 0; i < 32; i++) {
                uint32_t mask = ctx->tlb[i][1] | 0x1FFFu;
                if ((ctx->tlb[i][0] & ~mask) == (ctx->cop0[10] & ~mask) &&
                    (((ctx->tlb[i][2] & ctx->tlb[i][3]) & 1u) || (uint8_t)ctx->tlb[i][0] == (uint8_t)ctx->cop0[10])) {
                    ctx->cop0[0] = i; break;
                }
            }
            return true;
        default: return false;
    }
}
static inline uint32_t n64_physical(MipsCpuContext* ctx, uint64_t address) {
    uint32_t addr = (uint32_t)address;
    if ((addr & 0xC0000000u) == 0x80000000u) return addr & 0x1FFFFFFFu;
    for (unsigned i = 0; i < 32; i++) {
        uint32_t mask = ctx->tlb[i][1] | 0x1FFFu, page = (mask + 1u) >> 1;
        if ((ctx->tlb[i][0] & ~mask) != (addr & ~mask)) continue;
        if (!((ctx->tlb[i][2] & ctx->tlb[i][3]) & 1u) && (uint8_t)ctx->tlb[i][0] != (uint8_t)ctx->cop0[10]) continue;
        uint32_t lo = ctx->tlb[i][2 + ((addr & page) != 0)];
        if (lo & 2u) return ((lo & 0x3FFFFFC0u) << 6 & ~(page - 1u)) | (addr & (page - 1u));
    }
    return addr & 0x1FFFFFFFu;
}
static inline uint32_t n64_cpu_tick(MipsCpuContext* ctx, uint32_t pc) {
    uint32_t old = ctx->cop0[9]; ctx->cop0[9] += 3;
    if ((uint32_t)(ctx->cop0[11] - old - 1u) < 3u) ctx->cop0[13] |= 0x8000u;
    unsigned wired = ctx->cop0[6] & 31;
    ctx->cop0[1] = ctx->cop0[1] <= wired ? 31 : ctx->cop0[1] - 1;
    ctx->exception_pc = 0;
    if ((ctx->cop0[12] & 7u) == 1u && (ctx->cop0[12] & ctx->cop0[13] & 0xFF00u))
        return n64_exception(ctx, 0, pc);
    return pc;
}
'''
