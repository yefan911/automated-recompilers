"""Execute VR4300 COP1 vectors as native C, including register and FCSR effects."""

from src.lifter.n64_fpu import N64_FPU


HEADER = r'''
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
typedef struct {
    uint64_t r[32], fpr[32];
    uint32_t cop0[32], fcr31;
    bool fault;
} MipsCpuContext;
#define CHECK(expr) do { if (!(expr)) { fprintf(stderr, "Check failed at line %d: %s\n", __LINE__, #expr); return 1; } } while (0)
#define COP1(fmt,ft,fs,fd,fn) (0x44000000u | ((fmt) << 21) | ((ft) << 16) | ((fs) << 11) | ((fd) << 6) | (fn))
'''


def test_cop1_control_transfers_and_fr_register_pairing(run_native):
    run_native(HEADER + N64_FPU + r'''
int main(void) {
    MipsCpuContext cpu = {0};
    cpu.fcr31 = 0x01000003;
    CHECK(n64_cop1_instruction(&cpu, 0x8008E380, 0x4442F800)); /* CFC1 v0,FCR31: Yoshi's former boot failure. */
    CHECK(cpu.r[2] == 0x01000003 && !cpu.fault);
    cpu.r[3] = 0xFFFFFFFF; CHECK(n64_cop1_instruction(&cpu, 0, COP1(4,3,4,0,0))); /* MTC1 */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(0,5,4,0,0)) && cpu.r[5] == UINT64_MAX); /* MFC1 sign extension */
    n64_fpr_write64(&cpu, 4, 0x1122334455667788ull);
    CHECK(n64_fpr_read32(&cpu, 4) == 0x11223344 && n64_fpr_read32(&cpu, 5) == 0x55667788);
    n64_fpr_write32(&cpu, 5, 0xAABBCCDD);
    CHECK(n64_fpr_read64(&cpu, 4) == 0x11223344AABBCCDDull);
    cpu.r[6] = 0xFEDCBA9876543210ull;
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(5,6,8,0,0))); /* DMTC1 */
    CHECK(n64_fpr_read32(&cpu, 8) == 0xFEDCBA98 && n64_fpr_read32(&cpu, 9) == 0x76543210);
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(1,7,8,0,0)) && cpu.r[7] == cpu.r[6]);
    cpu.cop0[12] |= 0x04000000;
    n64_fpr_write64(&cpu, 5, 0x0123456789ABCDEFull);
    CHECK(n64_fpr_read64(&cpu, 5) == 0x0123456789ABCDEFull && n64_fpr_read64(&cpu, 4) != n64_fpr_read64(&cpu, 5));
    cpu.r[3] = 0x00800002; CHECK(n64_cop1_instruction(&cpu, 0, COP1(6,3,31,0,0)));
    CHECK(cpu.fcr31 == 0x00800002 && !cpu.fault);
    return 0;
}
''')


def test_cop1_single_double_math_and_compare(run_native):
    run_native(HEADER + N64_FPU + r'''
int main(void) {
    MipsCpuContext cpu = {0};
    n64_fpr_write32(&cpu, 0, 0x3FC00000); /* 1.5 */
    n64_fpr_write32(&cpu, 2, 0x40100000); /* 2.25 */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,2,0,4,0)) && n64_fpr_read32(&cpu, 4) == 0x40700000); /* 3.75 */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,0,2,4,1)) && n64_fpr_read32(&cpu, 4) == 0x3F400000); /* .75 */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,2,0,4,2)) && n64_fpr_read32(&cpu, 4) == 0x40580000); /* 3.375 */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,0,2,4,3)) && n64_fpr_read32(&cpu, 4) == 0x3FC00000); /* 1.5 */
    n64_fpr_write32(&cpu, 6, 0x41100000); /* sqrt(9) = 3 */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,0,6,4,4)) && n64_fpr_read32(&cpu, 4) == 0x40400000);
    n64_fpr_write64(&cpu, 8, 0x3FF8000000000000ull); /* double 1.5 */
    n64_fpr_write64(&cpu, 10, 0x4002000000000000ull); /* double 2.25 */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,10,8,12,0)) && n64_fpr_read64(&cpu, 12) == 0x400E000000000000ull);
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,10,8,0,0x3C)) && (cpu.fcr31 & 0x00800000)); /* C.LT.D */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,8,10,0,0x3E)) && !(cpu.fcr31 & 0x00800000)); /* C.LE.D */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,8,8,0,0x32)) && (cpu.fcr31 & 0x00800000)); /* C.EQ.D */
    CHECK(n64_fpr_read64(&cpu, 8) == 0x3FF8000000000000ull && !n64_fp_unimplemented_input(&cpu, 8, false));
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,0,8,14,0x20)) && n64_fpr_read32(&cpu, 14) == 0x3FC00000); /* CVT.S.D */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,0,2,16,0x21)) && n64_fpr_read64(&cpu, 16) == 0x4002000000000000ull); /* CVT.D.S */
    return 0;
}
''')


def test_cop1_integer_conversions_rounding_and_bounds(run_native):
    run_native(HEADER + N64_FPU + r'''
int main(void) {
    MipsCpuContext cpu = {0};
    n64_fpr_set_float(&cpu, 0, 2.5f);
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,0,0,2,0x0C)) && n64_fpr_read32(&cpu, 2) == 2); /* ROUND.W ties even */
    n64_fpr_set_float(&cpu, 0, 3.5f);
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,0,0,2,0x0C)) && n64_fpr_read32(&cpu, 2) == 4);
    n64_fpr_set_double(&cpu, 4, -2.75);
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,0,4,6,0x0D)) && n64_fpr_read32(&cpu, 6) == 0xFFFFFFFE); /* TRUNC.W */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,0,4,6,0x0E)) && n64_fpr_read32(&cpu, 6) == 0xFFFFFFFE); /* CEIL.W */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,0,4,6,0x0F)) && n64_fpr_read32(&cpu, 6) == 0xFFFFFFFD); /* FLOOR.W */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,0,4,8,0x09)) && n64_fpr_read64(&cpu, 8) == 0xFFFFFFFFFFFFFFFEull); /* TRUNC.L */
    cpu.fcr31 = 2;
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,0,4,6,0x24)) && n64_fpr_read32(&cpu, 6) == 0xFFFFFFFE); /* CVT.W, ceil */
    cpu.fcr31 = 3;
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,0,4,6,0x24)) && n64_fpr_read32(&cpu, 6) == 0xFFFFFFFD);
    n64_fpr_set_double(&cpu, 4, 2147483648.0); cpu.fcr31 = 0;
    n64_fpr_write32(&cpu, 6, 0x12345678);
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(17,0,4,6,0x24)) && n64_fpr_read32(&cpu, 6) == 0x80000000 && (cpu.fcr31 & 0x10040) == 0x10040 && !cpu.fault);
    cpu.fcr31 = 0x800; n64_fpr_write32(&cpu, 6, 0x12345678);
    CHECK(!n64_cop1_instruction(&cpu, 0, COP1(17,0,4,6,0x24)) && n64_fpr_read32(&cpu, 6) == 0x12345678 && (cpu.fcr31 & 0x10000) && cpu.fault);
    cpu.fault = false; cpu.fcr31 = 0;
    n64_fpr_write32(&cpu, 10, 0xFFFFFFD6); /* -42 signed word */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(20,0,10,12,0x20)) && n64_fpr_float(&cpu, 12) == -42.0f);
    n64_fpr_write64(&cpu, 14, 0xFFFFFFFF00000000ull);
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(21,0,14,16,0x21)) && n64_fpr_double(&cpu, 16) == -4294967296.0);
    return 0;
}
''')


def test_cop1_exceptions_and_bit_preserving_moves(run_native):
    run_native(HEADER + N64_FPU + r'''
int main(void) {
    MipsCpuContext cpu = {0};
    n64_fpr_set_float(&cpu, 0, 1.0f); n64_fpr_set_float(&cpu, 2, 0.0f);
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,2,0,4,3)) && n64_fpr_read32(&cpu, 4) == 0x7F800000);
    CHECK((cpu.fcr31 & 0x8020) == 0x8020 && !cpu.fault); /* Divide by zero cause + sticky flag. */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,0,0,4,0)) && !(cpu.fcr31 & 0x3F000) && (cpu.fcr31 & 0x20));
    n64_fpr_write32(&cpu, 6, 0xFFC01234); cpu.fcr31 = 0x00808020;
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,0,6,8,6)) && n64_fpr_read32(&cpu, 8) == 0xFFC01234 && cpu.fcr31 == 0x00808020);
    n64_fpr_write32(&cpu, 6, 0x80000000);
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,0,6,8,5)) && n64_fpr_read32(&cpu, 8) == 0); /* ABS(-0) */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,0,8,6,7)) && n64_fpr_read32(&cpu, 6) == 0x80000000); /* NEG(+0) */
    cpu.fcr31 = 0x400; n64_fpr_write32(&cpu, 4, 0x12345678); /* Enable divide by zero. */
    CHECK(!n64_cop1_instruction(&cpu, 0x80001000, COP1(16,2,0,4,3)) && cpu.fault && n64_fpr_read32(&cpu, 4) == 0x12345678);
    return 0;
}
''')


def test_cop1_legacy_nan_compare_and_arithmetic(run_native):
    run_native(HEADER + N64_FPU + r'''
int main(void) {
    MipsCpuContext cpu = {0};
    n64_fpr_write32(&cpu, 0, 0x7FBFFFFF); /* VR4300 quiet NaN has the high mantissa bit CLEAR. */
    n64_fpr_set_float(&cpu, 2, 1.0f);
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,2,0,0,0x31)) && (cpu.fcr31 & 0x00800000) && !(cpu.fcr31 & 0x10000)); /* C.UN.S */
    n64_fpr_write32(&cpu, 4, 0x12345678);
    CHECK(!n64_cop1_instruction(&cpu, 0, COP1(16,2,0,4,0)) && n64_fpr_read32(&cpu, 4) == 0x12345678 && (cpu.fcr31 & 0x20000) && cpu.fault);
    cpu.fault = false; cpu.fcr31 = 0;
    n64_fpr_write32(&cpu, 0, 0x7FC00001); /* VR4300 signaling NaN. */
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,2,0,0,0x31)) && (cpu.fcr31 & 0x10040) == 0x10040);
    CHECK(n64_cop1_instruction(&cpu, 0, COP1(16,2,0,4,0)) && n64_fpr_read32(&cpu, 4) == 0x7FBFFFFF && (cpu.fcr31 & 0x10000));
    return 0;
}
''')
