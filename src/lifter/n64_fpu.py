"""VR4300 COP1 operations for the generated N64 runtime.

Register pairing and FCR fields follow NEC VR4300 User's Manual, chapters 7,
8 and 17: https://hack64.net/docs/VR43XX.pdf . Host floating-point operations
provide normal arithmetic; guest exception causes are retained in FCR31.
"""

N64_FPU = r'''
#include <math.h>
#include <float.h>
#include <fenv.h>

static inline uint32_t n64_fpr_read32(MipsCpuContext* ctx, unsigned reg) {
    return (uint32_t)ctx->fpr[reg & 31];
}
static inline void n64_fpr_write32(MipsCpuContext* ctx, unsigned reg, uint32_t value) {
    reg &= 31; ctx->fpr[reg] = (ctx->fpr[reg] & 0xFFFFFFFF00000000ull) | value;
}
static inline uint64_t n64_fpr_read64(MipsCpuContext* ctx, unsigned reg) {
    if (ctx->cop0[12] & 0x04000000u) return ctx->fpr[reg & 31];
    reg &= 30;
    return ((uint64_t)n64_fpr_read32(ctx, reg) << 32) | n64_fpr_read32(ctx, reg + 1);
}
static inline void n64_fpr_write64(MipsCpuContext* ctx, unsigned reg, uint64_t value) {
    if (ctx->cop0[12] & 0x04000000u) ctx->fpr[reg & 31] = value;
    else {reg &= 30; n64_fpr_write32(ctx, reg, (uint32_t)(value >> 32)); n64_fpr_write32(ctx, reg + 1, (uint32_t)value);}
}
static inline float n64_fpr_float(MipsCpuContext* ctx, unsigned reg) {
    uint32_t bits = n64_fpr_read32(ctx, reg); float value; memcpy(&value, &bits, sizeof(value)); return value;
}
static inline double n64_fpr_double(MipsCpuContext* ctx, unsigned reg) {
    uint64_t bits = n64_fpr_read64(ctx, reg); double value; memcpy(&value, &bits, sizeof(value)); return value;
}
static inline void n64_fpr_set_float(MipsCpuContext* ctx, unsigned reg, float value) {
    uint32_t bits; memcpy(&bits, &value, sizeof(bits)); n64_fpr_write32(ctx, reg, bits);
}
static inline void n64_fpr_set_double(MipsCpuContext* ctx, unsigned reg, double value) {
    uint64_t bits; memcpy(&bits, &value, sizeof(bits)); n64_fpr_write64(ctx, reg, bits);
}
static inline bool n64_fp_signaling_nan(MipsCpuContext* ctx, unsigned reg, bool single) {
    if (single) {uint32_t bits = n64_fpr_read32(ctx, reg); return (bits & 0x7F800000u) == 0x7F800000u && (bits & 0x00400000u) != 0;}
    uint64_t bits = n64_fpr_read64(ctx, reg);
    return (bits & 0x7FF0000000000000ull) == 0x7FF0000000000000ull && (bits & 0x0008000000000000ull) != 0;
}
static inline bool n64_fp_unimplemented_input(MipsCpuContext* ctx, unsigned reg, bool single) {
    if (single) {
        uint32_t bits = n64_fpr_read32(ctx, reg), exponent = bits & 0x7F800000u, fraction = bits & 0x007FFFFFu;
        return fraction && (exponent == 0 || (exponent == 0x7F800000u && !(fraction & 0x00400000u)));
    }
    uint64_t bits = n64_fpr_read64(ctx, reg), exponent = bits & 0x7FF0000000000000ull, fraction = bits & 0x000FFFFFFFFFFFFFull;
    return fraction && (exponent == 0 || (exponent == 0x7FF0000000000000ull && !(fraction & 0x0008000000000000ull)));
}
static inline int n64_fp_rounding(uint32_t fcr31) {
    switch (fcr31 & 3) {case 1: return FE_TOWARDZERO; case 2: return FE_UPWARD; case 3: return FE_DOWNWARD; default: return FE_TONEAREST;}
}
static inline unsigned n64_fp_host_flags(void) {
    int flags = fetestexcept(FE_ALL_EXCEPT);
    return ((flags & FE_INEXACT) ? 1u : 0u) | ((flags & FE_UNDERFLOW) ? 2u : 0u) |
        ((flags & FE_OVERFLOW) ? 4u : 0u) | ((flags & FE_DIVBYZERO) ? 8u : 0u) | ((flags & FE_INVALID) ? 16u : 0u);
}
static inline bool n64_fp_finish(MipsCpuContext* ctx, uint32_t pc, unsigned flags) {
    ctx->fcr31 = (ctx->fcr31 & ~0x0003F000u) | ((flags & 63u) << 12);
    if ((flags & 32u) || (flags & (ctx->fcr31 >> 7) & 31u)) {
        fprintf(stderr, "N64 floating-point exception %02X at %08X (FCR31=%08X)\n", flags, pc, ctx->fcr31);
        ctx->fault = true; return false;
    }
    ctx->fcr31 |= (flags & 31u) << 2; return true;
}
static inline double n64_fp_round_integer(double value, unsigned rounding) {
    if (rounding == 1) return trunc(value);
    if (rounding == 2) return ceil(value);
    if (rounding == 3) return floor(value);
    /* Round-to-nearest, ties-to-even, independently of the host control word. */
    double low = floor(value), fraction = value - low;
    return fraction < 0.5 ? low : fraction > 0.5 ? low + 1.0 : fmod(low, 2.0) == 0.0 ? low : low + 1.0;
}
static inline bool n64_cop1_instruction(MipsCpuContext* ctx, uint32_t pc, uint32_t raw) {
    unsigned fmt = (raw >> 21) & 31, ft = (raw >> 16) & 31, fs = (raw >> 11) & 31, fd = (raw >> 6) & 31, fn = raw & 63;
    if (fmt == 0) {if (ft) ctx->r[ft] = (uint64_t)(int64_t)(int32_t)n64_fpr_read32(ctx, fs); return true;}
    if (fmt == 1) {if (ft) ctx->r[ft] = n64_fpr_read64(ctx, fs); return true;}
    if (fmt == 2 && (fs == 0 || fs == 31)) {
        if (ft) ctx->r[ft] = (uint64_t)(int64_t)(int32_t)(fs == 31 ? ctx->fcr31 : 0x00000511u);
        return true;
    }
    if (fmt == 4) {n64_fpr_write32(ctx, fs, (uint32_t)ctx->r[ft]); return true;}
    if (fmt == 5) {n64_fpr_write64(ctx, fs, ctx->r[ft]); return true;}
    if (fmt == 6 && (fs == 0 || fs == 31)) {
        if (fs == 31) {
            ctx->fcr31 = (uint32_t)ctx->r[ft] & 0x0183FFFFu;
            if ((ctx->fcr31 & 0x20000u) || ((ctx->fcr31 >> 12) & (ctx->fcr31 >> 7) & 31u)) {
                fprintf(stderr, "N64 floating-point control exception at %08X (FCR31=%08X)\n", pc, ctx->fcr31);
                ctx->fault = true; return false;
            }
        }
        return true;
    }
    if (fmt != 16 && fmt != 17 && fmt != 20 && fmt != 21) {
        fprintf(stderr, "Unsupported N64 COP1 instruction %08X at %08X\n", raw, pc); ctx->fault = true; return false;
    }
    bool single = fmt == 16, floating = single || fmt == 17;
    /* MOV preserves every payload bit and never changes FCR31. */
    if (floating && fn == 6) {
        if (single) n64_fpr_write32(ctx, fd, n64_fpr_read32(ctx, fs));
        else n64_fpr_write64(ctx, fd, n64_fpr_read64(ctx, fs));
        return true;
    }
    if (floating && fn < 0x30 && (n64_fp_unimplemented_input(ctx, fs, single) || (fn <= 3 && n64_fp_unimplemented_input(ctx, ft, single)))) {
        return n64_fp_finish(ctx, pc, 32u);
    }
    if (floating && (fn == 5 || fn == 7)) {
        bool signaling = n64_fp_signaling_nan(ctx, fs, single);
        if (!n64_fp_finish(ctx, pc, signaling ? 16u : 0u)) return false;
        if (signaling) {
            if (single) n64_fpr_write32(ctx, fd, 0x7FBFFFFFu); else n64_fpr_write64(ctx, fd, 0x7FF7FFFFFFFFFFFFull);
            return true;
        }
        if (single) {uint32_t bits = n64_fpr_read32(ctx, fs); n64_fpr_write32(ctx, fd, fn == 5 ? bits & 0x7FFFFFFFu : bits ^ 0x80000000u);}
        else {uint64_t bits = n64_fpr_read64(ctx, fs); n64_fpr_write64(ctx, fd, fn == 5 ? bits & 0x7FFFFFFFFFFFFFFFull : bits ^ 0x8000000000000000ull);}
        return true;
    }
    double a = single ? (double)n64_fpr_float(ctx, fs) : fmt == 17 ? n64_fpr_double(ctx, fs) :
        fmt == 20 ? (double)(int32_t)n64_fpr_read32(ctx, fs) : (double)(int64_t)n64_fpr_read64(ctx, fs);
    double b = single ? (double)n64_fpr_float(ctx, ft) : n64_fpr_double(ctx, ft);
    if (floating && fn >= 0x30) {
        bool unordered = isnan(a) || isnan(b);
        unsigned flags = unordered && ((fn & 8) || n64_fp_signaling_nan(ctx, fs, single) || n64_fp_signaling_nan(ctx, ft, single)) ? 16u : 0u;
        if (!n64_fp_finish(ctx, pc, flags)) return false;
        bool condition = ((fn & 1) && unordered) || ((fn & 2) && a == b) || ((fn & 4) && !unordered && a < b);
        ctx->fcr31 = (ctx->fcr31 & ~0x00800000u) | (condition ? 0x00800000u : 0);
        return true;
    }
    if (floating && ((fn >= 8 && fn <= 15) || fn == 0x24 || fn == 0x25)) {
        unsigned rounding = fn >= 8 && fn <= 15 ? fn & 3 : ctx->fcr31 & 3;
        bool wide = (fn >= 8 && fn <= 11) || fn == 0x25;
        double rounded = n64_fp_round_integer(a, rounding);
        /* Test bounds before converting: a C cast outside the range is undefined. */
        bool invalid = !isfinite(rounded) || (wide ? rounded < -9223372036854775808.0 || rounded >= 9223372036854775808.0 :
            rounded < -2147483648.0 || rounded >= 2147483648.0);
        unsigned flags = invalid ? 16u : rounded != a ? 1u : 0u;
        if (!n64_fp_finish(ctx, pc, flags)) return false;
        if (wide) n64_fpr_write64(ctx, fd, invalid ? UINT64_C(0x8000000000000000) : (uint64_t)(int64_t)rounded);
        else n64_fpr_write32(ctx, fd, invalid ? 0x80000000u : (uint32_t)(int32_t)rounded);
        return true;
    }
    if (!((floating && fn <= 4) || (fn == 0x20 && fmt != 16) || (fn == 0x21 && fmt != 17))) {
        fprintf(stderr, "Unsupported N64 COP1 instruction %08X at %08X\n", raw, pc); ctx->fault = true; return false;
    }
    bool result_single = fn == 0x20 || (single && fn != 0x21);
    if (floating && (isnan(a) || (fn <= 3 && isnan(b)))) {
        unsigned flags = n64_fp_signaling_nan(ctx, fs, single) || (fn <= 3 && n64_fp_signaling_nan(ctx, ft, single)) ? 16u : 0u;
        if (!n64_fp_finish(ctx, pc, flags)) return false;
        if (result_single) n64_fpr_write32(ctx, fd, 0x7FBFFFFFu);
        else n64_fpr_write64(ctx, fd, 0x7FF7FFFFFFFFFFFFull);
        return true;
    }
    int host_rounding = fegetround();
    if (host_rounding != n64_fp_rounding(ctx->fcr31)) fesetround(n64_fp_rounding(ctx->fcr31));
    feclearexcept(FE_ALL_EXCEPT);
    double result;
    if (result_single) {
        volatile float x = (float)a, y = fn <= 3 ? (float)b : 0.0f, z;
        if (fmt == 21) {volatile int64_t integer = (int64_t)n64_fpr_read64(ctx, fs); z = (float)integer;}
        else switch (fn) {case 0: z = x + y; break; case 1: z = x - y; break; case 2: z = x * y; break;
            case 3: z = x / y; break; case 4: z = sqrtf(x); break; default: z = (float)a; break;}
        result = z;
    } else {
        volatile double x = a, y = fn <= 3 ? b : 0.0, z;
        if (fmt == 21) {volatile int64_t integer = (int64_t)n64_fpr_read64(ctx, fs); z = (double)integer;}
        else switch (fn) {case 0: z = x + y; break; case 1: z = x - y; break; case 2: z = x * y; break;
            case 3: z = x / y; break; case 4: z = sqrt(x); break; default: z = a; break;}
        result = z;
    }
    unsigned flags = n64_fp_host_flags();
    if (host_rounding != n64_fp_rounding(ctx->fcr31)) fesetround(host_rounding);
    if ((flags & 2u) || (result != 0 && fabs(result) < (result_single ? FLT_MIN : DBL_MIN))) {
        if (!(ctx->fcr31 & 0x01000000u) || (ctx->fcr31 & 0x180u)) flags = 32u;
        else {
            bool negative = signbit(result) != 0;
            unsigned rounding = ctx->fcr31 & 3;
            result = (rounding == 2 && !negative) || (rounding == 3 && negative) ?
                (negative ? -1.0 : 1.0) * (result_single ? FLT_MIN : DBL_MIN) : copysign(0.0, result);
            flags |= 3u;
        }
    }
    if (!n64_fp_finish(ctx, pc, flags)) return false;
    if (result_single) {
        if (isnan(result)) n64_fpr_write32(ctx, fd, 0x7FBFFFFFu);
        else n64_fpr_set_float(ctx, fd, (float)result);
    } else {
        if (isnan(result)) n64_fpr_write64(ctx, fd, 0x7FF7FFFFFFFFFFFFull);
        else n64_fpr_set_double(ctx, fd, result);
    }
    return true;
}
'''
