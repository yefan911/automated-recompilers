#!/usr/bin/env python3
"""
MIPS I / III Static Lifter (N64 / PS1)
Part of Automated Recompiler Framework.

Translates 32-bit MIPS machine code into structured C basic blocks,
handles branch delay slots, constructs a Control Flow Graph, and
emits native C source code with hardware shims.
"""

import os
import sys
import struct
import re
from collections import deque
from typing import List, Dict, Any, Tuple, Optional

# Ensure project root is on sys.path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from src.lifter.cfg import BasicBlock, ControlFlowGraph, JumpTableRecovery
from src.core.rom_detector import inspect_file
from src.core.data_block_reader import create_block_reader
from src.lifter.n64_runtime import N64_TYPES, N64_BUS, N64_VIDEO
from src.lifter.mips_runtime import MIPS_CPU
from src.lifter.ps1_runtime import PS1_GPU_TYPES, PS1_GPU
from src.lifter.gba_audio import stereo_output
from src.lifter.n64_cpu import N64_CPU
from src.lifter.n64_fpu import N64_FPU
from src.lifter.n64_graphics import N64_GRAPHICS_TYPES, N64_GRAPHICS

MIPS_REG_NAMES = [
    "zero", "at", "v0", "v1", "a0", "a1", "a2", "a3",
    "t0", "t1", "t2", "t3", "t4", "t5", "t6", "t7",
    "s0", "s1", "s2", "s3", "s4", "s5", "s6", "s7",
    "t8", "t9", "k0", "k1", "gp", "sp", "fp", "ra"
]


class MipsLifter:
    def __init__(self, data: bytes, base_vram: int = 0x80000000, is_big_endian: bool = True, is_n64: bool = False, is_ps1: bool = False):
        self.data = data
        self.base_vram = base_vram
        self.fmt = ">I" if is_big_endian else "<I"
        self.is_n64 = is_n64
        self.is_ps1 = is_ps1

    def is_valid_vram(self, vram_addr: int) -> bool:
        offset = vram_addr - self.base_vram
        return 0 <= offset <= len(self.data) - 4

    def read_u32(self, vram_addr: int) -> int:
        offset = vram_addr - self.base_vram
        if 0 <= offset <= len(self.data) - 4:
            return struct.unpack(self.fmt, self.data[offset:offset+4])[0]
        return 0

    def lift_instruction(self, vram_addr: int, raw: int) -> Dict[str, Any]:
        info = self._lift_instruction32(vram_addr, raw)
        op, function = raw >> 26, raw & 63
        rs, rt, rd = (raw >> 21) & 31, (raw >> 16) & 31, (raw >> 11) & 31
        if self.is_ps1 and op == 0 and function == 0x0C:
            return {"vram": vram_addr, "asm": "syscall", "c": f"if (!ps1_bios_syscall(ctx, 0x{vram_addr:08X})) return 0;"}
        if op == 0 and function in (4, 6, 7):
            value = f"ctx->r[{rt}] << (ctx->r[{rs}] & 31)" if function == 4 else f"ctx->r[{rt}] >> (ctx->r[{rs}] & 31)" if function == 6 else f"(uint32_t)((int32_t)ctx->r[{rt}] >> (ctx->r[{rs}] & 31))"
            info = {"vram": vram_addr, "asm": ("sllv" if function == 4 else "srlv" if function == 6 else "srav"), "c": f"ctx->r[{rd}] = {value};" if rd else "/* zero register */"}
        if op in (0x22, 0x26, 0x2A, 0x2E):
            immediate = (raw & 65535) - (65536 if raw & 32768 else 0)
            address = f"(uint32_t)(ctx->r[{rs}] + ({immediate}))"
            if op in (0x22, 0x26):
                info = {"vram": vram_addr, "asm": "lwl" if op == 0x22 else "lwr", "c": f"mips_set_word(ctx, {rt}, mips_merge_load(ctx, {address}, (uint32_t)ctx->r[{rt}], {'true' if op == 0x22 else 'false'}));"}
            else:
                info = {"vram": vram_addr, "asm": "swl" if op == 0x2A else "swr", "c": f"mips_merge_store(ctx, {address}, (uint32_t)ctx->r[{rt}], {'true' if op == 0x2A else 'false'});"}
        if not self.is_n64:
            return info
        if op == 0x11 and rs == 8:
            target = (vram_addr + 4 + ((raw & 65535) - (65536 if raw & 32768 else 0)) * 4) & 0xFFFFFFFF
            fallthrough = (vram_addr + 8) & 0xFFFFFFFF
            cond = f"((ctx->fcr31 & 0x00800000u) {'!=' if rt & 1 else '=='} 0)"
            result = {"vram": vram_addr, "asm": "bc1", "c": "", "next_pc": f"{cond} ? 0x{target:08X} : 0x{fallthrough:08X}", "is_branch": True, "targets": [target, fallthrough]}
            if rt & 2: result["likely_condition"] = cond
            return result
        if op == 0 and function in (0x34, 0x36):
            return {"vram": vram_addr, "asm": "teq" if function == 0x34 else "tne",
                    "c": f"mips_data_instruction(ctx, 0x{vram_addr:08X}, 0x{raw:08X}); if (ctx->exception_pc) return ctx->exception_pc;"}
        if op == 0x10 and rs >= 16 and (raw & 63) == 0x18:
            return {"vram": vram_addr, "asm": "eret", "c": "return n64_eret(ctx);", "exception_return": True}
        if op == 0x10 or op == 0x11 or op in (0x1A, 0x1B, 0x2C, 0x2D, 0x30, 0x31, 0x34, 0x35, 0x38, 0x39, 0x3C, 0x3D) or (op == 0 and function in (0xC, 0xD, 0xF, 0x1C, 0x1D, 0x1E, 0x1F)):
            return {"vram": vram_addr, "asm": f"vr4300_{raw:08X}", "c": f"if (!mips_data_instruction(ctx, 0x{vram_addr:08X}, 0x{raw:08X})) return 0;"}
        if op in (0x14, 0x15, 0x16, 0x17) or (op == 1 and rt in (2, 3, 18, 19)):
            ordinary = (raw - (0x10 << 26)) if op in (0x14, 0x15, 0x16, 0x17) else raw - (2 << 16)
            info = self._lift_instruction32(vram_addr, ordinary)
            info["asm"] = info["asm"].split()[0] + "l " + " ".join(info["asm"].split()[1:])
            info["likely_condition"] = info["next_pc"].split(" ? ", 1)[0]
        extended = (op == 0 and function in (0x14, 0x16, 0x17, 0x2C, 0x2D, 0x2E, 0x2F, 0x38, 0x3A, 0x3B, 0x3C, 0x3E, 0x3F)) or op in (0x18, 0x19, 0x27, 0x2F, 0x37, 0x3F)
        if extended:
            return {"vram": vram_addr, "asm": f"mips64_{raw:08X}", "c": f"if (!mips_data_instruction(ctx, 0x{vram_addr:08X}, 0x{raw:08X})) return 0;"}
        if op in (0x12, 0x32, 0x3A):
            return {"vram": vram_addr, "asm": f"unsupported_cop2_{raw:08X}", "c": f"mips_unsupported(ctx, 0x{vram_addr:08X}, 0x{raw:08X}); return 0;", "unsupported": True}
        if op == 0 and function in (0x18, 0x19, 0x1A, 0x1B):
            return {"vram": vram_addr, "asm": info["asm"], "c": f"if (!mips_data_instruction(ctx, 0x{vram_addr:08X}, 0x{raw:08X})) return 0;"}
        signed_word = op in (8, 9, 0xB, 0xF, 0x20, 0x21, 0x23) or (op == 0 and function in (0, 2, 3, 4, 6, 7, 0x20, 0x21, 0x22, 0x23))
        if signed_word:
            return {"vram": vram_addr, "asm": info["asm"], "c": f"if (!mips_data_instruction(ctx, 0x{vram_addr:08X}, 0x{raw:08X})) return 0;"}
        for key in ("c", "next_pc", "likely_condition"):
            if key in info:
                info[key] = info[key].replace("(int32_t)ctx->r", "(int64_t)ctx->r")
                info[key] = re.sub(r"return ctx->r\[(\d+)\]", r"return (uint32_t)ctx->r[\1]", info[key])
        if "next_pc" in info and info["next_pc"].startswith("ctx->r["):
            info["next_pc"] = "(uint32_t)" + info["next_pc"]
        if op == 0x10:
            if rs == 0 and rt: info["c"] = f"mips_set_word(ctx, {rt}, ctx->cop0[{rd}]);"
            elif rs == 4: info["c"] = f"ctx->cop0[{rd}] = (uint32_t)ctx->r[{rt}];"
        return info

    def _lift_instruction32(self, vram_addr: int, raw: int) -> Dict[str, Any]:
        op = (raw >> 26) & 0x3F
        rs = (raw >> 21) & 0x1F
        rt = (raw >> 16) & 0x1F
        rd = (raw >> 11) & 0x1F
        shamt = (raw >> 6) & 0x1F
        funct = raw & 0x3F
        imm = raw & 0xFFFF
        simm = imm if imm < 0x8000 else imm - 0x10000
        target26 = raw & 0x03FFFFFF

        # 1. SPECIAL (R-Type)
        if op == 0x00:
            if raw == 0:
                return {"vram": vram_addr, "asm": "nop", "c": "/* nop */"}

            elif funct == 0x08:  # JR
                return {
                    "vram": vram_addr,
                    "asm": f"jr ${MIPS_REG_NAMES[rs]}",
                    "c": f"return ctx->r[{rs}]; /* indirect jump / return */",
                    "next_pc": f"ctx->r[{rs}]",
                    "is_branch": True,
                    "is_indirect": True,
                    "is_terminal": True,
                    "targets": []
                }

            elif funct == 0x09:  # JALR
                link = f"ctx->r[{rd}] = 0x{(vram_addr + 8) & 0xFFFFFFFF:08X};" if rd else ""
                return {
                    "vram": vram_addr,
                    "asm": f"jalr ${MIPS_REG_NAMES[rd]}, ${MIPS_REG_NAMES[rs]}",
                    "c": f"{{ uint32_t target = ctx->r[{rs}]; {link} return target; }}",
                    "is_call": True,
                    "next_pc": f"ctx->r[{rs}]",
                    "link_register": rd,
                    "targets": [(vram_addr + 8) & 0xFFFFFFFF],
                }

            elif funct == 0x20 or funct == 0x21:  # ADD / ADDU
                c_code = f"ctx->r[{rd}] = ctx->r[{rs}] + ctx->r[{rt}];" if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"addu ${MIPS_REG_NAMES[rd]}, ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}", "c": c_code}

            elif funct == 0x22 or funct == 0x23:  # SUB / SUBU
                c_code = f"ctx->r[{rd}] = ctx->r[{rs}] - ctx->r[{rt}];" if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"subu ${MIPS_REG_NAMES[rd]}, ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}", "c": c_code}

            elif funct == 0x24:  # AND
                c_code = f"ctx->r[{rd}] = ctx->r[{rs}] & ctx->r[{rt}];" if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"and ${MIPS_REG_NAMES[rd]}, ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}", "c": c_code}

            elif funct == 0x25:  # OR
                c_code = f"ctx->r[{rd}] = ctx->r[{rs}] | ctx->r[{rt}];" if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"or ${MIPS_REG_NAMES[rd]}, ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}", "c": c_code}

            elif funct == 0x26:  # XOR
                c_code = f"ctx->r[{rd}] = ctx->r[{rs}] ^ ctx->r[{rt}];" if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"xor ${MIPS_REG_NAMES[rd]}, ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}", "c": c_code}

            elif funct == 0x2A or funct == 0x2B:  # SLT / SLTU
                cast = "(int32_t)" if funct == 0x2A else ""
                mnemonic = "slt" if funct == 0x2A else "sltu"
                c_code = (f"ctx->r[{rd}] = 0;" if rs == rt else f"ctx->r[{rd}] = ({cast}ctx->r[{rs}] < {cast}ctx->r[{rt}]) ? 1 : 0;") if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"{mnemonic} ${MIPS_REG_NAMES[rd]}, ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}", "c": c_code}

            elif funct == 0x00:  # SLL
                c_code = f"ctx->r[{rd}] = ctx->r[{rt}] << {shamt};" if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"sll ${MIPS_REG_NAMES[rd]}, ${MIPS_REG_NAMES[rt]}, {shamt}", "c": c_code}

            elif funct == 0x02:  # SRL
                c_code = f"ctx->r[{rd}] = ctx->r[{rt}] >> {shamt};" if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"srl ${MIPS_REG_NAMES[rd]}, ${MIPS_REG_NAMES[rt]}, {shamt}", "c": c_code}

            elif funct == 0x03:  # SRA
                c_code = f"ctx->r[{rd}] = (uint32_t)((int32_t)ctx->r[{rt}] >> {shamt});" if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"sra ${MIPS_REG_NAMES[rd]}, ${MIPS_REG_NAMES[rt]}, {shamt}", "c": c_code}

            elif funct == 0x18:  # MULT
                return {"vram": vram_addr, "asm": f"mult ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}", "c": f"{{ int64_t prod = (int64_t)(int32_t)ctx->r[{rs}] * (int64_t)(int32_t)ctx->r[{rt}]; ctx->lo = (uint32_t)prod; ctx->hi = (uint32_t)(prod >> 32); }}"}

            elif funct == 0x19:  # MULTU
                return {"vram": vram_addr, "asm": f"multu ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}", "c": f"{{ uint64_t prod = (uint64_t)ctx->r[{rs}] * (uint64_t)ctx->r[{rt}]; ctx->lo = (uint32_t)prod; ctx->hi = (uint32_t)(prod >> 32); }}"}

            elif funct == 0x1A:  # DIV
                return {"vram": vram_addr, "asm": f"div ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}", "c": f"{{ int64_t dividend = (int32_t)ctx->r[{rs}]; int64_t divisor = (int32_t)ctx->r[{rt}]; if (divisor != 0) {{ ctx->lo = (uint32_t)(dividend / divisor); ctx->hi = (uint32_t)(dividend % divisor); }} else {{ ctx->lo = dividend < 0 ? 1u : 0xFFFFFFFFu; ctx->hi = ctx->r[{rs}]; }} }}"}

            elif funct == 0x1B:  # DIVU
                return {"vram": vram_addr, "asm": f"divu ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}", "c": f"if (ctx->r[{rt}] != 0) {{ ctx->lo = ctx->r[{rs}] / ctx->r[{rt}]; ctx->hi = ctx->r[{rs}] % ctx->r[{rt}]; }} else {{ ctx->lo = 0xFFFFFFFFu; ctx->hi = ctx->r[{rs}]; }}"}

            elif funct == 0x10:  # MFHI
                c_code = f"ctx->r[{rd}] = ctx->hi;" if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"mfhi ${MIPS_REG_NAMES[rd]}", "c": c_code}

            elif funct == 0x12:  # MFLO
                c_code = f"ctx->r[{rd}] = ctx->lo;" if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"mflo ${MIPS_REG_NAMES[rd]}", "c": c_code}

            elif funct == 0x11:  # MTHI
                return {"vram": vram_addr, "asm": f"mthi ${MIPS_REG_NAMES[rs]}", "c": f"ctx->hi = ctx->r[{rs}];"}

            elif funct == 0x13:  # MTLO
                return {"vram": vram_addr, "asm": f"mtlo ${MIPS_REG_NAMES[rs]}", "c": f"ctx->lo = ctx->r[{rs}];"}

            elif funct == 0x27:  # NOR
                c_code = f"ctx->r[{rd}] = ~(ctx->r[{rs}] | ctx->r[{rt}]);" if rd != 0 else "/* nop: r0 */"
                return {"vram": vram_addr, "asm": f"nor ${MIPS_REG_NAMES[rd]}, ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}", "c": c_code}

        # 2. J (Jump)
        elif op == 0x02:
            target = ((vram_addr + 4) & 0xF0000000) | (target26 << 2)
            return {
                "vram": vram_addr,
                "asm": f"j 0x{target:08X}",
                "c": f"return 0x{target:08X};",
                "next_pc": f"0x{target:08X}",
                "is_branch": True,
                "is_terminal": True,
                "targets": [target]
            }

        # 3. JAL (Jump and Link)
        elif op == 0x03:
            target = ((vram_addr + 4) & 0xF0000000) | (target26 << 2)
            return {
                "vram": vram_addr,
                "asm": f"jal 0x{target:08X}",
                "c": f"ctx->r[31] = 0x{(vram_addr + 8) & 0xFFFFFFFF:08X};\n    return 0x{target:08X};",
                "is_call": True,
                "next_pc": f"0x{target:08X}",
                "link_register": 31,
                "targets": [target, (vram_addr + 8) & 0xFFFFFFFF]
            }

        # 4. BEQ
        elif op == 0x04:
            target = (vram_addr + 4 + (simm << 2)) & 0xFFFFFFFF
            fallthrough = (vram_addr + 8) & 0xFFFFFFFF
            cond = "1" if rs == rt else f"ctx->r[{rs}] == ctx->r[{rt}]"
            return {
                "vram": vram_addr,
                "asm": f"beq ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}, 0x{target:08X}",
                "c": f"if ({cond}) return 0x{target:08X};\n    else return 0x{fallthrough:08X};",
                "next_pc": f"({cond}) ? 0x{target:08X} : 0x{fallthrough:08X}",
                "is_branch": True,
                "is_terminal": True,
                "targets": [target, fallthrough]
            }

        # 5. BNE
        elif op == 0x05:
            target = (vram_addr + 4 + (simm << 2)) & 0xFFFFFFFF
            fallthrough = (vram_addr + 8) & 0xFFFFFFFF
            cond = "0" if rs == rt else f"ctx->r[{rs}] != ctx->r[{rt}]"
            return {
                "vram": vram_addr,
                "asm": f"bne ${MIPS_REG_NAMES[rs]}, ${MIPS_REG_NAMES[rt]}, 0x{target:08X}",
                "c": f"if ({cond}) return 0x{target:08X};\n    else return 0x{fallthrough:08X};",
                "next_pc": f"({cond}) ? 0x{target:08X} : 0x{fallthrough:08X}",
                "is_branch": True,
                "is_terminal": True,
                "targets": [target, fallthrough]
            }

        # 6. ADDI / ADDIU
        elif op == 0x08 or op == 0x09:
            c_code = f"ctx->r[{rt}] = ctx->r[{rs}] + (uint32_t)({simm});" if rt != 0 else "/* nop */"
            mnemonic = "addi" if op == 0x08 else "addiu"
            return {"vram": vram_addr, "asm": f"{mnemonic} ${MIPS_REG_NAMES[rt]}, ${MIPS_REG_NAMES[rs]}, {simm}", "c": c_code}

        # 7. LUI
        elif op == 0x0F:
            c_code = f"ctx->r[{rt}] = 0x{imm << 16:08X};" if rt != 0 else "/* nop */"
            return {"vram": vram_addr, "asm": f"lui ${MIPS_REG_NAMES[rt]}, 0x{imm:04X}", "c": c_code}

        # 8. ORI
        elif op == 0x0D:
            c_code = f"ctx->r[{rt}] = ctx->r[{rs}] | 0x{imm:04X};" if rt != 0 else "/* nop */"
            return {"vram": vram_addr, "asm": f"ori ${MIPS_REG_NAMES[rt]}, ${MIPS_REG_NAMES[rs]}, 0x{imm:04X}", "c": c_code}

        # 9. ANDI
        elif op == 0x0C:
            c_code = f"ctx->r[{rt}] = ctx->r[{rs}] & 0x{imm:04X};" if rt != 0 else "/* nop */"
            return {"vram": vram_addr, "asm": f"andi ${MIPS_REG_NAMES[rt]}, ${MIPS_REG_NAMES[rs]}, 0x{imm:04X}", "c": c_code}

        # 10. LW
        elif op == 0x23:
            c_code = f"ctx->r[{rt}] = mips_read32(ctx, ctx->r[{rs}] + ({simm}));" if rt != 0 else f"mips_read32(ctx, ctx->r[{rs}] + ({simm}));"
            return {"vram": vram_addr, "asm": f"lw ${MIPS_REG_NAMES[rt]}, {simm}(${MIPS_REG_NAMES[rs]})", "c": c_code}

        # 11. SW
        elif op == 0x2B:
            return {"vram": vram_addr, "asm": f"sw ${MIPS_REG_NAMES[rt]}, {simm}(${MIPS_REG_NAMES[rs]})", "c": f"mips_write32(ctx, ctx->r[{rs}] + ({simm}), ctx->r[{rt}]);"}

        # 12. LH / LHU
        elif op == 0x21 or op == 0x25:
            is_signed = (op == 0x21)
            mnemonic = "lh" if is_signed else "lhu"
            val_expr = f"(uint32_t)(int32_t)(int16_t)mips_read16(ctx, ctx->r[{rs}] + ({simm}))" if is_signed else f"mips_read16(ctx, ctx->r[{rs}] + ({simm}))"
            c_code = f"ctx->r[{rt}] = {val_expr};" if rt != 0 else f"mips_read16(ctx, ctx->r[{rs}] + ({simm}));"
            return {"vram": vram_addr, "asm": f"{mnemonic} ${MIPS_REG_NAMES[rt]}, {simm}(${MIPS_REG_NAMES[rs]})", "c": c_code}

        # 13. SH
        elif op == 0x29:
            return {"vram": vram_addr, "asm": f"sh ${MIPS_REG_NAMES[rt]}, {simm}(${MIPS_REG_NAMES[rs]})", "c": f"mips_write16(ctx, ctx->r[{rs}] + ({simm}), (uint16_t)ctx->r[{rt}]);"}

        # 14. LB / LBU
        elif op == 0x20 or op == 0x24:
            is_signed = (op == 0x20)
            mnemonic = "lb" if is_signed else "lbu"
            val_expr = f"(uint32_t)(int32_t)(int8_t)mips_read8(ctx, ctx->r[{rs}] + ({simm}))" if is_signed else f"mips_read8(ctx, ctx->r[{rs}] + ({simm}))"
            c_code = f"ctx->r[{rt}] = {val_expr};" if rt != 0 else f"mips_read8(ctx, ctx->r[{rs}] + ({simm}));"
            return {"vram": vram_addr, "asm": f"{mnemonic} ${MIPS_REG_NAMES[rt]}, {simm}(${MIPS_REG_NAMES[rs]})", "c": c_code}

        # 15. SB
        elif op == 0x28:
            return {"vram": vram_addr, "asm": f"sb ${MIPS_REG_NAMES[rt]}, {simm}(${MIPS_REG_NAMES[rs]})", "c": f"mips_write8(ctx, ctx->r[{rs}] + ({simm}), (uint8_t)ctx->r[{rt}]);"}

        # 16. REGIMM (BLTZ, BGEZ, BLTZAL, BGEZAL). Branch-likely
        # variants have different delay-slot semantics and are not ordinary BLTZ.
        elif op == 0x01 and rt in (0x00, 0x01, 0x10, 0x11):
            target = (vram_addr + 4 + (simm << 2)) & 0xFFFFFFFF
            fallthrough = (vram_addr + 8) & 0xFFFFFFFF
            is_bgez = (rt in (0x01, 0x11))
            is_link = rt in (0x10, 0x11)
            cond = f"(int32_t)ctx->r[{rs}] >= 0" if is_bgez else f"(int32_t)ctx->r[{rs}] < 0"
            mnemonic = "bgez" if is_bgez else "bltz"
            if is_link:
                mnemonic += "al"
            link = f"ctx->r[31] = 0x{fallthrough:08X};" if is_link else ""
            return {
                "vram": vram_addr,
                "asm": f"{mnemonic} ${MIPS_REG_NAMES[rs]}, 0x{target:08X}",
                "c": f"{{ uint32_t target = ({cond}) ? 0x{target:08X} : 0x{fallthrough:08X}; {link} return target; }}",
                "next_pc": f"({cond}) ? 0x{target:08X} : 0x{fallthrough:08X}",
                "is_branch": True,
                "is_terminal": True,
                "is_call": is_link,
                "link_register": 31 if is_link else 0,
                "targets": [target, fallthrough]
            }

        # 17. BLEZ
        elif op == 0x06:
            target = (vram_addr + 4 + (simm << 2)) & 0xFFFFFFFF
            fallthrough = (vram_addr + 8) & 0xFFFFFFFF
            cond = f"(int32_t)ctx->r[{rs}] <= 0"
            return {
                "vram": vram_addr,
                "asm": f"blez ${MIPS_REG_NAMES[rs]}, 0x{target:08X}",
                "c": f"if ({cond}) return 0x{target:08X};\n    else return 0x{fallthrough:08X};",
                "next_pc": f"({cond}) ? 0x{target:08X} : 0x{fallthrough:08X}",
                "is_branch": True,
                "is_terminal": True,
                "targets": [target, fallthrough]
            }

        # 18. BGTZ
        elif op == 0x07:
            target = (vram_addr + 4 + (simm << 2)) & 0xFFFFFFFF
            fallthrough = (vram_addr + 8) & 0xFFFFFFFF
            cond = f"(int32_t)ctx->r[{rs}] > 0"
            return {
                "vram": vram_addr,
                "asm": f"bgtz ${MIPS_REG_NAMES[rs]}, 0x{target:08X}",
                "c": f"if ({cond}) return 0x{target:08X};\n    else return 0x{fallthrough:08X};",
                "next_pc": f"({cond}) ? 0x{target:08X} : 0x{fallthrough:08X}",
                "is_branch": True,
                "is_terminal": True,
                "targets": [target, fallthrough]
            }

        # 19. SLTI / SLTIU
        elif op == 0x0A:
            c_code = f"ctx->r[{rt}] = ((int32_t)ctx->r[{rs}] < {simm}) ? 1 : 0;" if rt != 0 else "/* nop */"
            return {"vram": vram_addr, "asm": f"slti ${MIPS_REG_NAMES[rt]}, ${MIPS_REG_NAMES[rs]}, {simm}", "c": c_code}

        elif op == 0x0B:
            c_code = (f"ctx->r[{rt}] = 0;" if simm == 0 else f"ctx->r[{rt}] = (ctx->r[{rs}] < (uint32_t){simm}) ? 1 : 0;") if rt != 0 else "/* nop */"
            return {"vram": vram_addr, "asm": f"sltiu ${MIPS_REG_NAMES[rt]}, ${MIPS_REG_NAMES[rs]}, {simm}", "c": c_code}

        # 20. XORI
        elif op == 0x0E:
            c_code = f"ctx->r[{rt}] = ctx->r[{rs}] ^ 0x{imm:04X};" if rt != 0 else "/* nop */"
            return {"vram": vram_addr, "asm": f"xori ${MIPS_REG_NAMES[rt]}, ${MIPS_REG_NAMES[rs]}, 0x{imm:04X}", "c": c_code}

        # 21. COP0 (System Control)
        elif op == 0x10:
            sub = (raw >> 21) & 0x1F
            if sub == 0x00:  # MFC0
                c_code = f"ctx->r[{rt}] = ctx->cop0[{rd}];" if rt != 0 else "/* nop */"
                return {"vram": vram_addr, "asm": f"mfc0 ${MIPS_REG_NAMES[rt]}, ${rd}", "c": c_code}
            elif sub == 0x04:  # MTC0
                return {"vram": vram_addr, "asm": f"mtc0 ${MIPS_REG_NAMES[rt]}, ${rd}", "c": f"ctx->cop0[{rd}] = ctx->r[{rt}];"}
            return {"vram": vram_addr, "asm": f"cop0 0x{sub:02X}", "c": f"mips_unsupported(ctx, 0x{vram_addr:08X}, 0x{raw:08X}); return 0;", "unsupported": True}

        # 22. COP2 / PS1 GTE (Geometry Transformation Engine)
        elif op == 0x12:
            if raw & 0x02000000:  # GTE Command
                gte_cmd = raw & 0x3F
                gte_names = {
                    0x01: ("rtps", "gte_rtps(ctx);"),
                    0x30: ("rtpt", "gte_rtpt(ctx);"),
                    0x06: ("nclip", "gte_nclip(ctx);"),
                    0x2D: ("avsz3", "gte_avsz3(ctx);"),
                    0x2E: ("avsz4", "gte_avsz4(ctx);"),
                    0x28: ("sqr", "gte_sqr(ctx);"),
                    0x10: ("dpcs", "gte_dpcs(ctx);"),
                    0x11: ("intpl", "gte_intpl(ctx);"),
                    0x14: ("nccs", "gte_nccs(ctx);"),
                }
                name, c_call = gte_names.get(gte_cmd, (f"gte_0x{gte_cmd:02X}", f"mips_unsupported(ctx, 0x{vram_addr:08X}, 0x{raw:08X}); return 0;"))
                return {"vram": vram_addr, "asm": name, "c": c_call}
            else:
                sub = (raw >> 21) & 0x1F
                if sub == 0x00:  # MFC2
                    c_code = f"ctx->r[{rt}] = ctx->gte_data[{rd}];" if rt != 0 else "/* nop */"
                    return {"vram": vram_addr, "asm": f"mfc2 ${MIPS_REG_NAMES[rt]}, $c2d{rd}", "c": c_code}
                elif sub == 0x02:  # CFC2
                    c_code = f"ctx->r[{rt}] = ctx->gte_ctrl[{rd}];" if rt != 0 else "/* nop */"
                    return {"vram": vram_addr, "asm": f"cfc2 ${MIPS_REG_NAMES[rt]}, $c2c{rd}", "c": c_code}
                elif sub == 0x04:  # MTC2
                    return {"vram": vram_addr, "asm": f"mtc2 ${MIPS_REG_NAMES[rt]}, $c2d{rd}", "c": f"ctx->gte_data[{rd}] = ctx->r[{rt}];"}
                elif sub == 0x06:  # CTC2
                    return {"vram": vram_addr, "asm": f"ctc2 ${MIPS_REG_NAMES[rt]}, $c2c{rd}", "c": f"ctx->gte_ctrl[{rd}] = ctx->r[{rt}];"}
                return {"vram": vram_addr, "asm": f"cop2 0x{sub:02X}", "c": f"mips_unsupported(ctx, 0x{vram_addr:08X}, 0x{raw:08X}); return 0;", "unsupported": True}

        elif op == 0x32:  # LWC2
            return {"vram": vram_addr, "asm": f"lwc2 $c2d{rt}, {simm}(${MIPS_REG_NAMES[rs]})", "c": f"ctx->gte_data[{rt}] = mips_read32(ctx, ctx->r[{rs}] + ({simm}));"}

        elif op == 0x3A:  # SWC2
            return {"vram": vram_addr, "asm": f"swc2 $c2d{rt}, {simm}(${MIPS_REG_NAMES[rs]})", "c": f"mips_write32(ctx, ctx->r[{rs}] + ({simm}), ctx->gte_data[{rt}]);"}

        return {
            "vram": vram_addr,
            "asm": f"unknown_op_0x{op:02X} (0x{raw:08X})",
            "c": f"mips_unsupported(ctx, 0x{vram_addr:08X}, 0x{raw:08X}); return 0;",
            "unsupported": True,
        }

    def lift_block(self, start_vram: int) -> Tuple[List[Dict[str, Any]], List[int]]:
        """
        Disassembles a MIPS basic block, lifting branch delay slots before terminal jumps.
        """
        ir_ops = []
        pc = start_vram
        targets = []
        max_instructions = 500

        while max_instructions > 0:
            max_instructions -= 1
            if not self.is_valid_vram(pc):
                ir_ops.append({"pc": pc, "op": "HALT", "c_code": "return 0; /* out of bounds */"})
                break

            raw = self.read_u32(pc)
            info = self.lift_instruction(pc, raw)

            if info.get("exception_return"):
                ir_ops.append({"pc": pc, "op": "ERET", "c_code": info["c"]})
                break

            if info.get("is_branch") or info.get("is_call"):
                # MIPS decides the transfer before executing the delay slot.
                # Calls also expose their link register to that instruction.
                target_var = f"next_pc_{pc:08X}"
                if info.get("likely_condition"):
                    ir_ops.append({"pc": pc, "op": "LIKELY_STATE", "c_code": f"bool taken_{pc:08X} = {info['likely_condition']};"})
                ir_ops.append({
                    "pc": pc,
                    "op": "BRANCH_STATE",
                    "c_code": f"uint32_t {target_var} = {info['next_pc']};",
                })
                link_register = info.get("link_register", 0)
                if link_register:
                    ir_ops.append({
                        "pc": pc,
                        "op": "CALL_LINK",
                        "c_code": f"{'mips_set_word(ctx, ' + str(link_register) + ', ' if self.is_n64 else 'ctx->r[' + str(link_register) + '] = '}0x{(pc + 8) & 0xFFFFFFFF:08X}{');' if self.is_n64 else ';'}",
                    })
                slot_pc = (pc + 4) & 0xFFFFFFFF
                delay_slot_raw = self.read_u32(slot_pc)
                delay_slot_info = self.lift_instruction(slot_pc, delay_slot_raw)
                if info.get("likely_condition"):
                    ir_ops.append({"pc": slot_pc, "op": "LIKELY_SLOT", "c_code": f"if (taken_{pc:08X}) {{"})
                if delay_slot_info.get("c") and delay_slot_info.get("c") != "/* nop */":
                    ir_ops.append({
                        "pc": slot_pc,
                        "op": "DELAY_SLOT",
                        "c_code": f"/* Delay Slot */ {delay_slot_info['c']}",
                        "asm": delay_slot_info.get("asm", "")
                    })
                if info.get("likely_condition"):
                    ir_ops.append({"pc": slot_pc, "op": "LIKELY_SLOT", "c_code": "}"})
                ir_ops.append({
                    "pc": pc,
                    "op": "CALL" if info.get("is_call") else info.get("asm", "").split()[0].upper(),
                    "c_code": f"return {target_var};",
                    "asm": info.get("asm", "")
                })
                targets.extend(info.get("targets", []))
                break

            else:
                ir_ops.append({
                    "pc": pc,
                    "op": "INSN",
                    "c_code": info["c"],
                    "asm": info.get("asm", "")
                })
                pc = (pc + 4) & 0xFFFFFFFF
        else:
            ir_ops.append({"pc": pc, "op": "FALLTHROUGH", "c_code": f"return 0x{pc:08X};"})
            targets.append(pc)

        return ir_ops, targets

    def build_cfg(self, entry_vram: int, max_blocks: int = 1500) -> ControlFlowGraph:
        cfg = ControlFlowGraph(entry_vram)
        worklist = deque([entry_vram])
        visited = set()
        queued = {entry_vram}

        while worklist and len(cfg) < max_blocks:
            vram = worklist.popleft()
            if vram in visited or not self.is_valid_vram(vram):
                continue
            visited.add(vram)

            ops, targets = self.lift_block(vram)
            jt = None

            # Check for indirect switch statement / jump table targets
            if not targets:
                jt = JumpTableRecovery.recover_mips_jump_table(ops, self.read_u32)
                if jt:
                    targets.extend(jt.targets)

            block = BasicBlock(
                start_vram=vram,
                end_vram=ops[-1]["pc"] if ops else vram,
                instructions=ops,
                successors=targets,
                is_terminal=len(targets) == 0
            )

            if not ops or (len(targets) > 0 and ops[-1].get("op") == "JR" and "$ra" not in ops[-1].get("asm", "").lower()):
                if jt:
                    block.is_indirect = True
                    block.terminator_type = "SWITCH"
                    block.jump_table = jt
                    cfg.add_jump_table(jt)

            cfg.add_block(block)

            for target in targets:
                if target not in visited and target not in queued and self.is_valid_vram(target):
                    queued.add(target)
                    worklist.append(target)

        return cfg


def lift_mips_rom_to_c(rom_path: str, entry_point: Optional[int] = None, max_blocks: int = 1500) -> str:
    if isinstance(max_blocks, bool) or not isinstance(max_blocks, int) or max_blocks < 1:
        raise ValueError("max_blocks must be a positive integer")
    if entry_point is not None and (isinstance(entry_point, bool) or not isinstance(entry_point, int) or not 0 <= entry_point <= 0xFFFFFFFF):
        raise ValueError("MIPS entry point must be an unsigned 32-bit address")
    # Read first 128KB to detect header without loading whole CD image into RAM
    with open(rom_path, "rb") as f:
        header_sample = f.read(131072)

    # Determine endianness and entry point
    is_big_endian = True
    base_vram = 0x80000000
    ep = entry_point
    initial_gp = 0
    initial_sp = 0
    is_n64 = False
    is_ps1 = False
    cartridge_data = b""
    n64_cic_id = 0
    n64_tv_type = 1
    info = inspect_file(rom_path)
    n64_magic = header_sample[:4]
    if n64_magic in (b'\x80\x37\x12\x40', b'\x40\x12\x37\x80', b'\x37\x80\x40\x12'):
        is_n64 = True
        # Dump byte order is independent of the N64 CPU's big-endian memory.
        code_offset = 0x1000 if os.path.getsize(rom_path) > 0x1000 else 0x400
        with open(rom_path, "rb") as f:
            data = f.read(0x4000000 + 1)
        if len(data) > 0x4000000:
            raise ValueError("N64 cartridge exceeds the 64 MiB cartridge window")
        if n64_magic == b'\x40\x12\x37\x80':
            if len(data) % 4:
                raise ValueError("N64 word-swapped image has a partial trailing word")
            normalized = bytearray(len(data))
            for i in range(4):
                normalized[i::4] = data[3 - i::4]
            data = bytes(normalized)
        elif n64_magic == b'\x37\x80\x40\x12':
            if len(data) % 2:
                raise ValueError("N64 byte-swapped image has a partial trailing pair")
            normalized = bytearray(len(data))
            normalized[0::2], normalized[1::2] = data[1::2], data[0::2]
            data = bytes(normalized)
        if len(data) < 12:
            raise ValueError("Truncated N64 header")
        header_ep = struct.unpack(">I", data[0x08:0x0C])[0]
        cic = (info or {}).get("cic")
        n64_cic_id = {6103: 6103, 6105: 6105, 6106: 6104}.get(cic, 0)
        country = (info or {}).get("country_code", "")
        n64_tv_type = 0 if country in {"D", "F", "I", "P", "S", "W", "X", "Y"} else 2 if country == "B" else 1
        boot_ep = int((info or {}).get("boot_entry_point", f"0x{header_ep:08X}"), 0)
        ep = boot_ep if ep is None or ep == header_ep else ep
        base_vram = (ep - code_offset) & 0xFFFFFFFF
        cartridge_data = data
        initial_data = data[code_offset:code_offset + 0x100000]
        initial_vram = ep
    elif info and "PlayStation" in info.get("console", ""):
        is_ps1 = True
        reader = create_block_reader(rom_path)
        try:
            base_vram = reader.text_vram
            if (base_vram & 0x1FFFFFFF) >= 0x800000:
                raise ValueError("PS1 executable payload is outside mirrored guest RAM")
            available = 0x200000 - (base_vram & 0x1FFFFF)
            if available < reader.text_size:
                raise ValueError("PS1 executable payload exceeds mapped guest RAM")
            data = reader.read_bytes(base_vram, reader.text_size)
            if len(data) != reader.text_size:
                raise ValueError("Truncated PS1 executable payload")
        finally:
            reader.close()
        is_big_endian = False
        ep = ep if ep is not None else int(info["entry_point"], 0)
        initial_gp = int(info.get("initial_gp", "0"), 0)
        initial_sp = int(info.get("initial_sp", "0"), 0)
        initial_data = data
        initial_vram = base_vram
    else:
        with open(rom_path, "rb") as f:
            data = f.read(0x800000)
        initial_data = data
        initial_vram = base_vram

    ep = ep if ep is not None else 0x80000400
    initial_phys = initial_vram & (0x1FFFFF if is_ps1 else 0x1FFFFFFF)
    if initial_phys >= 0x800000:
        raise ValueError("Executable entry or text address is outside mapped guest RAM")
    initial_data = initial_data[:0x800000 - initial_phys]
    data = data[:((initial_vram - base_vram) & 0xFFFFFFFF) + len(initial_data)]
    lifter = MipsLifter(data, base_vram=base_vram, is_big_endian=is_big_endian, is_n64=is_n64, is_ps1=is_ps1)
    if not lifter.is_valid_vram(ep):
        raise ValueError("MIPS entry point is outside the executable payload")
    cfg = lifter.build_cfg(ep, max_blocks=max_blocks)

    has_disc = is_ps1 and bool(info.get('exe_offset'))
    if has_disc:
        # Keep large CD images external. Escape every byte as a C octal literal.
        disc_path = ''.join(f'\\{byte:03o}' for byte in os.fsencode(os.path.abspath(rom_path)))
        stride, user_offset = info['sector_size'], info['sector_user_offset']
        sectors = os.path.getsize(rom_path) // stride
    shifts32 = (24, 16, 8, 0) if is_big_endian else (0, 8, 16, 24)
    shifts16 = (8, 0) if is_big_endian else (0, 8)
    read32 = " | ".join(f"((uint32_t)ctx->rdram[phys + {i}] << {shift})" for i, shift in enumerate(shifts32))
    read16 = " | ".join(f"((uint16_t)ctx->rdram[phys + {i}] << {shift})" for i, shift in enumerate(shifts16))
    write32 = " ".join(f"ctx->rdram[phys + {i}] = (uint8_t)(val >> {shift});" for i, shift in enumerate(shifts32))
    write16 = " ".join(f"ctx->rdram[phys + {i}] = (uint8_t)(val >> {shift});" for i, shift in enumerate(shifts16))

    c_source = [
        '/* Automatically Generated by Automated Recompiler Framework (MIPS Target) */',
        '#define _CRT_SECURE_NO_WARNINGS',
        '#include <stdint.h>',
        '#include <stdio.h>',
        '#include <stdbool.h>',
        '#include <string.h>',
        '#include <stdlib.h>',
        '#include <math.h>',
        f'#define MIPS_IS_N64 {int(is_n64)}',
        f'#define MIPS_IS_PS1 {int(is_ps1)}',
        f'typedef {"uint64_t" if is_n64 else "uint32_t"} MipsRegister;',
        (N64_GRAPHICS_TYPES + N64_TYPES) if is_n64 else PS1_GPU_TYPES if is_ps1 else '',
        '',
        'typedef struct {',
        '    MipsRegister r[32];     /* N64 GPRs are 64-bit; PS1 GPRs are 32-bit. */',
        '    MipsRegister hi, lo;    /* Mult/Div registers */',
        '    uint32_t pc;            /* Program Counter */',
        '    uint32_t cop0[32];      /* COP0 system control registers */',
        '    uint64_t fpr[32]; uint32_t fcr31, tlb[32][4], exception_pc, ll_address; bool ll_valid;' if is_n64 else '',
        '    uint32_t gte_data[32];  /* PS1 GTE Coprocessor 2 Data Registers */',
        '    uint32_t gte_ctrl[32];  /* PS1 GTE Coprocessor 2 Control Registers */',
        '    uint32_t controller_state; /* Input bitmask: D-Pad, A, B, Start */',
        '    uint32_t frame_count;   /* Continuous 60 FPS frame counter */',
        '    bool fault;',
        '    uint64_t dispatch_steps, fallback_steps;',
        '    uint8_t loaded_ram[0x40000]; /* One initialized-code bit per RDRAM word. */',
        '    N64Hardware n64;' if is_n64 else '    Ps1Gpu ps1_gpu;' if is_ps1 else '',
        '    uint8_t  rdram[0x800000]; /* 8MB RDRAM */',
        '} MipsCpuContext;',
        'static inline void mips_mark_loaded(MipsCpuContext* ctx, uint32_t phys, size_t count) {',
        '    if (phys >= sizeof(ctx->rdram) || !count) return;',
        '    if (count > sizeof(ctx->rdram) - phys) count = sizeof(ctx->rdram) - phys;',
        '    unsigned first = phys >> 2, last = (unsigned)((phys + count + 3) >> 2);',
        '    for (unsigned word = first; word < last; word++) ctx->loaded_ram[word >> 3] |= (uint8_t)(1u << (word & 7));',
        '}',
        *([f'static const union {{ uint8_t chunks[{(len(cartridge_data) + 4095) // 4096}][4096]; uint8_t bytes[{len(cartridge_data)}]; }} n64_rom = {{ {{',
           *('    "' + ''.join(f'\\x{value:02X}' for value in cartridge_data[i:i + 4096]) + '",' for i in range(0, len(cartridge_data), 4096)),
           '} };', '#define n64_cartridge n64_rom.bytes'] if is_n64 else [
           'static const uint8_t mips_initial_data[] = {',
           *('    ' + ', '.join(f'0x{value:02X}' for value in initial_data[i:i + 32]) + ',' for i in range(0, len(initial_data), 32)), '};']),
        f'#define mips_initial_data (n64_cartridge + 0x{code_offset:X})' if is_n64 else '',
        '#define PS1_MARK_RAM_LOADED(ctx, phys, count) mips_mark_loaded(ctx, phys, count)' if is_ps1 else '',
        PS1_GPU if is_ps1 else '',
        'static inline void n64_init_hardware(MipsCpuContext* ctx);' if is_n64 else '',
        'static void mips_init_context(MipsCpuContext* ctx) {',
        '    memset(ctx, 0, sizeof(*ctx));',
        f'    memcpy(&ctx->rdram[0x{initial_phys:X}], mips_initial_data, 0x{len(initial_data):X});',
        f'    mips_mark_loaded(ctx, 0x{initial_phys:X}, 0x{len(initial_data):X});',
        f'    ctx->r[28] = 0x{initial_gp:08X};',
        f'    ctx->r[29] = 0x{initial_sp:08X};',
        '    n64_init_hardware(ctx);' if is_n64 else '    ps1_gpu_reset(ctx); ctx->ps1_gpu.dpcr = 0x07654321;' if is_ps1 else '',
        '    ctx->ps1_gpu.pad_ack = 1; for (unsigned i = 0; i < 4; i++) ctx->ps1_gpu.counter_ack[i] = 1;' if is_ps1 else '',
        '    /* SDK pad helpers are addressed relative to GetB0Table()[0x5B]. */' if is_ps1 else '',
        '    if (!(ctx->loaded_ram[0x9E0 >> 5] & 1)) ps1_ram_write32(ctx, 0x9E0, 0x43D0);' if is_ps1 else '',
        '    /* Post-BIOS disc boot: motor on, CD interrupts enabled. */' if has_disc else '',
        '    ctx->ps1_gpu.cd.disc = true; ctx->ps1_gpu.cd.status = 2; ctx->ps1_gpu.cd.enable = 0x1F;' if has_disc else '',
        f'    ctx->ps1_gpu.cd.stride = {stride}; ctx->ps1_gpu.cd.user_offset = {user_offset}; ctx->ps1_gpu.cd.sectors = {sectors};' if has_disc else '',
        f'    ctx->cop0[12] = 0x34000000; ctx->cop0[16] = 0x7006E463; ctx->cop0[15] = 0xB22; ctx->cop0[1] = 31; ctx->rdram[0x303] = {n64_tv_type}; ctx->rdram[0x308] = 0xB0; ctx->rdram[0x310] = (uint8_t)({n64_cic_id}u >> 24); ctx->rdram[0x311] = (uint8_t)({n64_cic_id}u >> 16); ctx->rdram[0x312] = (uint8_t)({n64_cic_id}u >> 8); ctx->rdram[0x313] = (uint8_t){n64_cic_id}; ctx->rdram[0x319] = 0x80;' if is_n64 else '',
        '}',
        '',
        '/* PS1 GTE (Geometry Transformation Engine) Shims */',
        'void gte_rtps(MipsCpuContext* ctx) {',
        '    int32_t vx = (int16_t)(ctx->gte_data[0] & 0xFFFF);',
        '    int32_t vy = (int16_t)(ctx->gte_data[0] >> 16);',
        '    int32_t vz = (int16_t)(ctx->gte_data[1] & 0xFFFF);',
        '    int32_t h = (int32_t)(ctx->gte_ctrl[27] & 0xFFFF);',
        '    if (h == 0) h = 440;',
        '    int32_t sz = vz > 0 ? vz : 1;',
        '    ctx->gte_data[12] = (uint32_t)((vx * h) / sz); /* SX2 */',
        '    ctx->gte_data[13] = (uint32_t)((vy * h) / sz); /* SY2 */',
        '    ctx->gte_data[19] = (uint32_t)sz;              /* SZ3 */',
        '}',
        '',
        'void gte_rtpt(MipsCpuContext* ctx) {',
        '    int32_t h = (int32_t)(ctx->gte_ctrl[27] & 0xFFFF);',
        '    if (h == 0) h = 440;',
        '    for (int v = 0; v < 3; v++) {',
        '        int32_t vx = (int16_t)(ctx->gte_data[v * 2] & 0xFFFF);',
        '        int32_t vy = (int16_t)(ctx->gte_data[v * 2] >> 16);',
        '        int32_t vz = (int16_t)(ctx->gte_data[v * 2 + 1] & 0xFFFF);',
        '        int32_t sz = vz > 0 ? vz : 1;',
        '        int32_t sx = (vx * h) / sz;',
        '        int32_t sy = (vy * h) / sz;',
        '        if (sx < -1024) sx = -1024; else if (sx > 1023) sx = 1023;',
        '        if (sy < -1024) sy = -1024; else if (sy > 1023) sy = 1023;',
        '        ctx->gte_data[12 + v] = (uint32_t)(uint16_t)sx | ((uint32_t)(uint16_t)sy << 16);',
        '        ctx->gte_data[17 + v] = (uint32_t)sz;',
        '    }',
        '}',
        '',
        'void gte_nclip(MipsCpuContext* ctx) {',
        '    int32_t sx0 = (int16_t)(ctx->gte_data[12] & 0xFFFF);',
        '    int32_t sy0 = (int16_t)(ctx->gte_data[12] >> 16);',
        '    int32_t sx1 = (int16_t)(ctx->gte_data[13] & 0xFFFF);',
        '    int32_t sy1 = (int16_t)(ctx->gte_data[13] >> 16);',
        '    int32_t sx2 = (int16_t)(ctx->gte_data[14] & 0xFFFF);',
        '    int32_t sy2 = (int16_t)(ctx->gte_data[14] >> 16);',
        '    int64_t nclip = ((int64_t)sx0 * sy1 + (int64_t)sx1 * sy2 + (int64_t)sx2 * sy0) - ((int64_t)sx0 * sy2 + (int64_t)sx1 * sy0 + (int64_t)sx2 * sy1);',
        '    ctx->gte_data[24] = (uint32_t)nclip; /* MAC0 */',
        '}',
        '',
        'void gte_avsz3(MipsCpuContext* ctx) {',
        '    uint32_t sz1 = ctx->gte_data[17];',
        '    uint32_t sz2 = ctx->gte_data[18];',
        '    uint32_t sz3 = ctx->gte_data[19];',
        '    ctx->gte_data[23] = (sz1 + sz2 + sz3) / 3; /* OTZ */',
        '}',
        '',
        'void gte_avsz4(MipsCpuContext* ctx) {',
        '    uint32_t sz0 = ctx->gte_data[16];',
        '    uint32_t sz1 = ctx->gte_data[17];',
        '    uint32_t sz2 = ctx->gte_data[18];',
        '    uint32_t sz3 = ctx->gte_data[19];',
        '    ctx->gte_data[23] = (sz0 + sz1 + sz2 + sz3) / 4; /* OTZ */',
        '}',
        '',
        'void gte_sqr(MipsCpuContext* ctx) {',
        '    int32_t ir1 = (int16_t)ctx->gte_data[9];',
        '    int32_t ir2 = (int16_t)ctx->gte_data[10];',
        '    int32_t ir3 = (int16_t)ctx->gte_data[11];',
        '    ctx->gte_data[24] = (uint32_t)((ir1 * ir1) >> 12);',
        '    ctx->gte_data[25] = (uint32_t)((ir2 * ir2) >> 12);',
        '    ctx->gte_data[26] = (uint32_t)((ir3 * ir3) >> 12);',
        '}',
        '',
        'void gte_dpcs(MipsCpuContext* ctx) {',
        '    ctx->gte_data[20] = ctx->gte_data[6];',
        '}',
        '',
        'void gte_intpl(MipsCpuContext* ctx) {',
        '    ctx->gte_data[20] = ctx->gte_data[6];',
        '}',
        '',
        'void gte_nccs(MipsCpuContext* ctx) {',
        '    ctx->gte_data[20] = ctx->gte_data[6];',
        '}',
        '',
        '/* Hardware Memory Shims */',
        N64_CPU if is_n64 else '',
        N64_BUS if is_n64 else '',
        'static inline uint32_t mips_read32(MipsCpuContext* ctx, uint64_t addr) {',
        ('    uint32_t phys = n64_physical(ctx, addr);' if is_n64 else '    uint32_t phys = (uint32_t)addr & 0x1FFFFFFF;'),
        '    if (phys >= 0x10000000 && (uint64_t)(phys - 0x10000000) + 4 <= sizeof(n64_cartridge)) return ((uint32_t)n64_cart_read8(phys) << 24) | ((uint32_t)n64_cart_read8(phys + 1) << 16) | ((uint32_t)n64_cart_read8(phys + 2) << 8) | n64_cart_read8(phys + 3);' if is_n64 else '',
        '    if ((phys >= 0x03F00000 && phys < 0x05000000 && (phys < 0x04000000 || phys >= 0x04002000)) || (phys >= 0x1FC007C0 && phys < 0x1FC00800)) return n64_io_read32(ctx, phys);' if is_n64 else '',
        '    if (phys >= 0x1F801000 && phys < 0x1F802000) return ps1_io_read32(ctx, phys);' if is_ps1 else '',
        '    if (phys >= 0x1F800000 && phys <= 0x1F8003FC) { unsigned off = phys & 1023; return ctx->ps1_gpu.scratchpad[off] | ((uint32_t)ctx->ps1_gpu.scratchpad[off + 1] << 8) | ((uint32_t)ctx->ps1_gpu.scratchpad[off + 2] << 16) | ((uint32_t)ctx->ps1_gpu.scratchpad[off + 3] << 24); }' if is_ps1 else '',
        f'    if (phys <= sizeof(ctx->rdram) - 4) {{ {"phys &= 0x1FFFFF;" if is_ps1 else ""} return {read32}; }}',
        '    if (phys >= 0x04000000 && phys <= 0x04001FFC) { uint8_t* ram = phys < 0x04001000 ? ctx->n64.dmem : ctx->n64.imem; unsigned off = phys & 4095; return ((uint32_t)ram[off] << 24) | ((uint32_t)ram[off + 1] << 16) | ((uint32_t)ram[off + 2] << 8) | ram[off + 3]; }' if is_n64 else '',
        '    return 0;',
        '}',
        '',
        'static inline void mips_write32(MipsCpuContext* ctx, uint64_t addr, uint64_t val) {',
        ('    uint32_t phys = n64_physical(ctx, addr);' if is_n64 else '    uint32_t phys = (uint32_t)addr & 0x1FFFFFFF;'),
        '    if ((phys >= 0x03F00000 && phys < 0x05000000 && (phys < 0x04000000 || phys >= 0x04002000)) || (phys >= 0x1FC007C0 && phys < 0x1FC00800)) { n64_io_write32(ctx, phys, (uint32_t)val); return; }' if is_n64 else '',
        '    if (phys >= 0x1F801000 && phys < 0x1F802000) { ps1_io_write32(ctx, phys, (uint32_t)val); return; }' if is_ps1 else '',
        '    if (phys >= 0x1F800000 && phys <= 0x1F8003FC) { unsigned off = phys & 1023; for (unsigned i = 0; i < 4; i++) ctx->ps1_gpu.scratchpad[off + i] = (uint8_t)(val >> (i * 8)); return; }' if is_ps1 else '',
        f'    if (phys <= sizeof(ctx->rdram) - 4) {{ {"phys &= 0x1FFFFF;" if is_ps1 else ""} {write32} mips_mark_loaded(ctx, phys, 4); }}',
        '    if (phys >= 0x04000000 && phys <= 0x04001FFC) { uint8_t* ram = phys < 0x04001000 ? ctx->n64.dmem : ctx->n64.imem; unsigned off = phys & 4095; for (unsigned i = 0; i < 4; i++) ram[off + i] = (uint8_t)(val >> (24 - i * 8)); }' if is_n64 else '',
        '}',
        '',
        'static inline uint16_t mips_read16(MipsCpuContext* ctx, uint64_t addr) {',
        ('    uint32_t phys = n64_physical(ctx, addr);' if is_n64 else '    uint32_t phys = (uint32_t)addr & 0x1FFFFFFF;'),
        f'    if (phys <= sizeof(ctx->rdram) - 2) {{ {"phys &= 0x1FFFFF;" if is_ps1 else ""} return (uint16_t)({read16}); }}',
        '    if (phys >= 0x10000000 && (uint64_t)(phys - 0x10000000) + 2 <= sizeof(n64_cartridge)) return (uint16_t)(((unsigned)n64_cart_read8(phys) << 8) | n64_cart_read8(phys + 1));' if is_n64 else '',
        '    if ((phys >= 0x03F00000 && phys < 0x05000000) || (phys >= 0x1FC007C0 && phys < 0x1FC00800)) return (uint16_t)(mips_read32(ctx, phys & ~3u) >> ((2 - (phys & 2)) * 8));' if is_n64 else '',
        '    if (phys >= 0x1F800000 && phys <= 0x1F8003FE) { unsigned off = phys & 1023; return (uint16_t)(ctx->ps1_gpu.scratchpad[off] | ((unsigned)ctx->ps1_gpu.scratchpad[off + 1] << 8)); }' if is_ps1 else '',
        '    if (phys >= 0x1F801000 && phys < 0x1F802000) return (uint16_t)(ps1_io_read32(ctx, phys & ~3u) >> ((phys & 2) * 8));' if is_ps1 else '',
        '    return 0;',
        '}',
        '',
        'static inline void mips_write16(MipsCpuContext* ctx, uint64_t addr, uint16_t val) {',
        ('    uint32_t phys = n64_physical(ctx, addr);' if is_n64 else '    uint32_t phys = (uint32_t)addr & 0x1FFFFFFF;'),
        f'    if (phys <= sizeof(ctx->rdram) - 2) {{ {"phys &= 0x1FFFFF;" if is_ps1 else ""} {write16} mips_mark_loaded(ctx, phys, 2); }}',
        '    if ((phys >= 0x03F00000 && phys < 0x05000000) || (phys >= 0x1FC007C0 && phys < 0x1FC00800)) { unsigned shift = (2 - (phys & 2)) * 8; uint32_t old = mips_read32(ctx, phys & ~3u); mips_write32(ctx, phys & ~3u, (old & ~(0xFFFFu << shift)) | ((uint32_t)val << shift)); }' if is_n64 else '',
        '    if (phys >= 0x1F800000 && phys <= 0x1F8003FE) { unsigned off = phys & 1023; ctx->ps1_gpu.scratchpad[off] = (uint8_t)val; ctx->ps1_gpu.scratchpad[off + 1] = (uint8_t)(val >> 8); }' if is_ps1 else '',
        '    if (phys >= 0x1F801C00 && phys <= 0x1F801DFE) { ps1_spu_write(&ctx->ps1_gpu, phys, (uint16_t)val); return; }' if is_ps1 else '',
        '    if (phys >= 0x1F801000 && phys < 0x1F802000) { unsigned shift = (phys & 2) * 8; uint32_t old = ps1_io_read32(ctx, phys & ~3u); ps1_io_write32(ctx, phys & ~3u, (old & ~(0xFFFFu << shift)) | ((uint32_t)val << shift)); }' if is_ps1 else '',
        '}',
        '',
        'static inline uint8_t mips_read8(MipsCpuContext* ctx, uint64_t addr) {',
        ('    uint32_t phys = n64_physical(ctx, addr);' if is_n64 else '    uint32_t phys = (uint32_t)addr & 0x1FFFFFFF;'),
        f'    if (phys < 0x800000) return ctx->rdram[phys{" & 0x1FFFFF" if is_ps1 else ""}];',
        '    if (phys >= 0x10000000 && (uint64_t)(phys - 0x10000000) < sizeof(n64_cartridge)) return n64_cart_read8(phys);' if is_n64 else '',
        '    if ((phys >= 0x03F00000 && phys < 0x05000000) || (phys >= 0x1FC007C0 && phys < 0x1FC00800)) return (uint8_t)(mips_read32(ctx, phys & ~3u) >> ((3 - (phys & 3)) * 8));' if is_n64 else '',
        '    if (phys >= 0x1F800000 && phys < 0x1F800400) return ctx->ps1_gpu.scratchpad[phys & 1023];' if is_ps1 else '',
        '    if (phys >= 0x1F801800 && phys <= 0x1F801803) return ps1_cd_read(ctx, phys & 3);' if is_ps1 else '',
        '    if (phys >= 0x1F801000 && phys < 0x1F802000) return (uint8_t)(ps1_io_read32(ctx, phys & ~3u) >> ((phys & 3) * 8));' if is_ps1 else '',
        '    return 0;',
        '}',
        '',
        'static inline void mips_write8(MipsCpuContext* ctx, uint64_t addr, uint8_t val) {',
        ('    uint32_t phys = n64_physical(ctx, addr);' if is_n64 else '    uint32_t phys = (uint32_t)addr & 0x1FFFFFFF;'),
        f'    if (phys < 0x800000) {{ unsigned off = phys{" & 0x1FFFFF" if is_ps1 else ""}; ctx->rdram[off] = val; mips_mark_loaded(ctx, off, 1); }}',
        '    if ((phys >= 0x03F00000 && phys < 0x05000000) || (phys >= 0x1FC007C0 && phys < 0x1FC00800)) { unsigned shift = (3 - (phys & 3)) * 8; uint32_t old = mips_read32(ctx, phys & ~3u); mips_write32(ctx, phys & ~3u, (old & ~(0xFFu << shift)) | ((uint32_t)val << shift)); }' if is_n64 else '',
        '    if (phys >= 0x1F800000 && phys < 0x1F800400) ctx->ps1_gpu.scratchpad[phys & 1023] = val;' if is_ps1 else '',
        '    if (phys >= 0x1F801800 && phys <= 0x1F801803) { ps1_cd_write(ctx, phys & 3, val); return; }' if is_ps1 else '',
        '    if (phys >= 0x1F801000 && phys < 0x1F802000) { unsigned shift = (phys & 3) * 8; uint32_t old = ps1_io_read32(ctx, phys & ~3u); ps1_io_write32(ctx, phys & ~3u, (old & ~(0xFFu << shift)) | ((uint32_t)val << shift)); }' if is_ps1 else '',
        '}',
        '',
        '/* Basic Block Prototypes */',
        N64_GRAPHICS if is_n64 else '',
        N64_FPU if is_n64 else '',
        MIPS_CPU,
        'uint32_t recomp_mips_dispatch(MipsCpuContext* ctx, uint32_t target_vram);',
    ]

    for b in cfg.sorted_blocks():
        c_source.append(f'uint32_t {b.func_name}(MipsCpuContext* ctx);')
    c_source.append('')

    # Emit all blocks
    for b in cfg.sorted_blocks():
        c_source.append(f'/* Basic Block 0x{b.start_vram:08X} */')
        c_source.append(f'uint32_t {b.func_name}(MipsCpuContext* ctx) {{')
        c_source.append('    (void)ctx;')
        for op in b.instructions:
            code = op.get("c_code", "")
            if code:
                c_source.append(f'    {code}')
        c_source.append('}\n')

    # Emit Dispatch Trampoline
    c_source.extend([
        '/* Global MIPS Dispatch Trampoline */',
        'uint32_t recomp_mips_dispatch(MipsCpuContext* ctx, uint32_t target_vram) {',
        '    if (!target_vram || ctx->fault) return 0;',
        '    ctx->dispatch_steps++; ctx->pc = target_vram; ctx->r[0] = 0;',
        '    target_vram = ps1_interrupt(ctx, target_vram); ctx->pc = target_vram; if (ctx->fault) return 0;' if is_ps1 else '',
        '    n64_hardware_tick(ctx); target_vram = n64_cpu_tick(ctx, target_vram); ctx->pc = target_vram;' if is_n64 else '',
        '    switch (target_vram) {',
    ])
    for b in cfg.sorted_blocks():
        offset = b.start_vram - initial_vram
        end = max((op['pc'] for op in b.instructions), default=b.start_vram) + 4
        length = end - b.start_vram
        if offset < 0 or offset + length > len(initial_data):
            continue
        c_source.append(f'        case 0x{b.start_vram:08X}:')
        c_source.append(f'            if (memcmp(ctx->rdram + 0x{initial_phys + offset:X}, mips_initial_data + 0x{offset:X}, {length}) == 0) {{')
        c_source.append(f'                uint32_t next = {b.func_name}(ctx); ctx->r[0] = 0;')
        if is_ps1:
            cost = sum(1 if op['op'] in ('INSN', 'ERET') else 2 if op['op'] == 'BRANCH_STATE' else 0
                       for op in b.instructions)
            c_source.append(f'                ps1_advance(ctx, {max(1, cost)});')
        c_source.append('                return ctx->fault ? 0 : next;')
        c_source.append('            }')
        c_source.append('            break;')
    c_source.extend([
        '        default:',
        '            break;',
        '    }',
        '    uint64_t before = ctx->fallback_steps;' if is_ps1 else '',
        '    uint32_t next = mips_cpu_step(ctx, target_vram);',
        '    ps1_advance(ctx, ctx->fallback_steps - before == 2 ? 2 : 1);' if is_ps1 else '',
        '    return ctx->fault ? 0 : next;',
        '}\n',
        N64_VIDEO if is_n64 else '',
        'static uint32_t s_screen_buffer[320 * 240];',
        'void update_screen_from_rdram(MipsCpuContext* ctx) {',
        '    n64_render_framebuffer(ctx, s_screen_buffer, 320, 240);' if is_n64 else '    ps1_gpu_render(ctx, s_screen_buffer, 320, 240);' if is_ps1 else '    (void)ctx; memset(s_screen_buffer, 0, sizeof(s_screen_buffer));',
        '}',
        'static inline int mips_dump_framebuffer(MipsCpuContext* ctx, const char* path) {',
        '    return ps1_dump_framebuffer(ctx, path);' if is_ps1 else '\n'.join([
            '    update_screen_from_rdram(ctx);',
            '    FILE* output = fopen(path, "wb"); if (!output) { perror("Framebuffer output"); return 1; }',
            '    bool ok = fprintf(output, "P6\\n320 240\\n255\\n") > 0;',
            '    for (unsigned i = 0; ok && i < 320 * 240; i++) { uint32_t p = s_screen_buffer[i]; uint8_t rgb[3] = {(uint8_t)(p >> 16), (uint8_t)(p >> 8), (uint8_t)p}; ok = fwrite(rgb, 1, 3, output) == 3; }',
            '    if (fclose(output)) ok = false; return ok ? 0 : 1;',
        ]),
        '}',
        '/* Main Entry & Win32 Presentation HAL */',
        '#ifdef _WIN32\n#include <windows.h>\n#endif' if is_ps1 else '',
        stereo_output('ps1', 'Ps1Audio', '') if is_ps1 else '',
        '#ifdef _WIN32',
        '#include <windows.h>',
        '',
        'void poll_mips_input(MipsCpuContext* ctx) {',
        '    uint32_t buttons = 0;',
        '    if (GetAsyncKeyState(VK_RIGHT) & 0x8000) buttons |= (1 << 0);',
        '    if (GetAsyncKeyState(VK_LEFT)  & 0x8000) buttons |= (1 << 1);',
        '    if (GetAsyncKeyState(VK_DOWN)  & 0x8000) buttons |= (1 << 2);',
        '    if (GetAsyncKeyState(VK_UP)    & 0x8000) buttons |= (1 << 3);',
        '    if (GetAsyncKeyState(VK_RETURN)& 0x8000) buttons |= (1 << 4); /* Start */',
        '    if (GetAsyncKeyState(\'Z\')       & 0x8000) buttons |= (1 << 5); /* Button A */',
        '    if (GetAsyncKeyState(\'X\')       & 0x8000) buttons |= (1 << 6); /* Button B */',
        '    if (GetAsyncKeyState(\'A\')       & 0x8000) buttons |= (1 << 7); /* Button C / Trigger */',
        '    ctx->controller_state = buttons;',
        '}',
        '',
        'LRESULT CALLBACK MipsWindowProc(HWND hwnd, UINT uMsg, WPARAM wParam, LPARAM lParam) {',
        '    if (uMsg == WM_DESTROY || (uMsg == WM_KEYDOWN && wParam == VK_ESCAPE)) {',
        '        PostQuitMessage(0);',
        '        return 0;',
        '    }',
        '    return DefWindowProc(hwnd, uMsg, wParam, lParam);',
        '}',
        '',
        'uint32_t run_mips_presentation_window(MipsCpuContext* ctx, uint32_t initial_pc, unsigned frame_limit) {',
        '    HINSTANCE hInstance = GetModuleHandle(NULL);',
        '    WNDCLASS wc = {0};',
        '    wc.lpfnWndProc = MipsWindowProc;',
        '    wc.hInstance = hInstance;',
        '    wc.lpszClassName = "RecompMIPSWindow";',
        '    wc.hCursor = LoadCursor(NULL, IDC_ARROW);',
        '    RegisterClass(&wc);',
        '    ',
        '    int scale = 2;',
        '    int win_w = 320 * scale;',
        '    int win_h = 240 * scale;',
        '    RECT rect = {0, 0, win_w, win_h};',
        '    AdjustWindowRect(&rect, WS_OVERLAPPEDWINDOW, FALSE);',
        '    ',
        '    HWND hwnd = CreateWindow("RecompMIPSWindow", "Automated Recompiled Game - MIPS (N64 / PS1) Live 60 FPS",',
        '        WS_OVERLAPPED | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX | WS_VISIBLE,',
        '        CW_USEDEFAULT, CW_USEDEFAULT, rect.right - rect.left, rect.bottom - rect.top,',
        '        NULL, NULL, hInstance, NULL);',
        '    if (!hwnd) { fprintf(stderr, "Could not create native MIPS display window\\n"); ctx->fault = true; return 0; }',
        '    ',
        '    BITMAPINFO bmi = {0};',
        '    bmi.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);',
        '    bmi.bmiHeader.biWidth = 320;',
        '    bmi.bmiHeader.biHeight = -240;',
        '    bmi.bmiHeader.biPlanes = 1;',
        '    bmi.bmiHeader.biBitCount = 32;',
        '    bmi.bmiHeader.biCompression = BI_RGB;',
        '    ',
        '    HDC hdc = GetDC(hwnd);',
        '    MSG msg;',
        '    int running = 1;',
        '    uint32_t curr_pc = initial_pc;',
        '    printf("[HAL 60 FPS] Interactive AOT Game Loop Active (Arrows=D-Pad, Z=A, X=B, Enter=Start, ESC=Exit)\\n");',
        '    ',
        '    while (running) {',
        '        while (PeekMessage(&msg, NULL, 0, 0, PM_REMOVE)) {',
        '            if (msg.message == WM_QUIT) {',
        '                running = 0;',
        '                break;',
        '            }',
        '            TranslateMessage(&msg);',
        '            DispatchMessage(&msg);',
        '        }',
        '        if (!running) break;',
        '        ',
        '        /* 1. Poll input controls */',
        '        poll_mips_input(ctx);',
        '        ',
        '        /* 2. Execute one frame slice. */',
        '        uint32_t start_frame = ctx->ps1_gpu.vblanks;' if is_ps1 else '        int frame_steps = 10000;',
        '#if defined(_MSC_VER) && defined(_WIN32)',
        '        __try {',
        '#endif',
        '        while (ctx->ps1_gpu.vblanks == start_frame && curr_pc && !ctx->fault) {' if is_ps1 else '        while (frame_steps-- > 0 && curr_pc != 0 && !ctx->fault) {',
        '            curr_pc = recomp_mips_dispatch(ctx, curr_pc);',
        '        }',
        '#if defined(_MSC_VER) && defined(_WIN32)',
        '        } __except(1) {',
        '            ctx->fault = true;',
        '        }',
        '#endif',
        '        ctx->frame_count++;',
        '        ps1_audio_flush(&ctx->ps1_gpu.sound);' if is_ps1 else '',
        '        ',
        '        /* 3. Scan & Blit Framebuffer at 60 FPS */',
        '        update_screen_from_rdram(ctx);',
        '        StretchDIBits(hdc, 0, 0, win_w, win_h, 0, 0, 320, 240, s_screen_buffer, &bmi, DIB_RGB_COLORS, SRCCOPY);',
        '        if (ctx->fault || !curr_pc || (frame_limit && ctx->frame_count >= frame_limit)) break;',
        '        ',
        '        /* 4. 60 FPS Frame Pacing */',
        '        Sleep(16);',
        '    }',
        '    ReleaseDC(hwnd, hdc);',
        '    DestroyWindow(hwnd);',
        '    return curr_pc;',
        '}',
        '',
        'static bool g_mips_window_requested = false;',
        'LONG WINAPI RecompCrashHandler(EXCEPTION_POINTERS* ep) {',
        '    char buf[512];',
        '    snprintf(buf, sizeof(buf),',
        '        "MIPS Recompiled Runtime Exception Caught!\\n\\n"',
        '        "Exception Code: 0x%08lX\\n"',
        '        "Fault Address:  0x%p\\n\\n"',
        '        "The process caught this exception cleanly to prevent a silent desktop exit.",',
        '        ep->ExceptionRecord->ExceptionCode,',
        '        ep->ExceptionRecord->ExceptionAddress);',
        '    fprintf(stderr, "\\n[CRASH PREVENTED] %s\\n", buf);',
        '    if (g_mips_window_requested) MessageBoxA(NULL, buf, "Recompiler Execution Protection", MB_ICONWARNING | MB_OK);',
        '    return EXCEPTION_EXECUTE_HANDLER;',
        '}',
        '#endif',
        '',
        'static MipsCpuContext s_ctx;',
        'int main(int argc, char** argv) {',
        '    bool want_window = false;',
        '    bool mute = false; const char* audio_path = NULL;' if is_ps1 else '',
        '    const char* framebuffer_path = NULL;',
        f'    const char* disc_path = "{disc_path}";' if has_disc else '',
        '    unsigned frame_limit = 0;',
        '    for (int i = 1; i < argc; i++) {',
        '        if (strcmp(argv[i], "--window") == 0 || strcmp(argv[i], "-w") == 0) want_window = true;',
        '        else if (strcmp(argv[i], "--headless") == 0) want_window = false;',
        '        else if (strcmp(argv[i], "--audio") == 0 && i + 1 < argc) audio_path = argv[++i];' if is_ps1 else '',
        '        else if (strcmp(argv[i], "--mute") == 0) mute = true;' if is_ps1 else '',
        '        else if (strcmp(argv[i], "--disc") == 0 && i + 1 < argc) disc_path = argv[++i];' if has_disc else '',
        '        else if (strcmp(argv[i], "--no-hold") == 0) { /* bounded mode */ }',
        '        else if (strcmp(argv[i], "--framebuffer") == 0 && i + 1 < argc) framebuffer_path = argv[++i];',
        '        else if (strcmp(argv[i], "--frames") == 0 && i + 1 < argc) {',
        '            char* end = NULL; unsigned long n = strtoul(argv[++i], &end, 10);',
        '            if (!argv[i][0] || *end || n < 1 || n > 36000) { fprintf(stderr, "Invalid frame count\\n"); return 2; } frame_limit = (unsigned)n;',
        '        }',
        '        else { fprintf(stderr, "Unknown option: %s\\n", argv[i]); return 2; }',
        '    }',
        '#ifdef _WIN32',
        '    g_mips_window_requested = want_window;',
        '    SetUnhandledExceptionFilter(RecompCrashHandler);',
        '#endif',
        '    printf("=== Starting Automated Recompiled MIPS Game ===\\n");',
        '    MipsCpuContext* ctx = &s_ctx;',
        '    mips_init_context(ctx);',
        '    ctx->ps1_gpu.cd.image = fopen(disc_path, "rb");' if has_disc else '',
        '    if (!ctx->ps1_gpu.cd.image) { perror("PS1 image unavailable; specify --disc PATH"); return 1; }' if has_disc else '',
        '    Ps1Audio* sound = &ctx->ps1_gpu.sound; ctx->ps1_gpu.flush_audio = ps1_audio_flush;' if is_ps1 else '',
        '    if (!ps1_audio_open(sound, audio_path, want_window && !mute)) {' if is_ps1 else '',
        '        fclose(ctx->ps1_gpu.cd.image);' if has_disc else '',
        '        return 1; }' if is_ps1 else '',
        f'    uint32_t next_pc = 0x{ep:08X};',
        '    uint64_t max_steps = 10000;' if is_ps1 else '    uint64_t max_steps = frame_limit ? (uint64_t)frame_limit * 100000 : 10000;',
        '#if defined(_MSC_VER) && defined(_WIN32)',
        '    __try {',
        '#endif',
        '#ifdef _WIN32',
        '        if (want_window) {',
        '            next_pc = run_mips_presentation_window(ctx, next_pc, frame_limit);',
        '        } else',
        '#else',
        '        (void)want_window;',
        '#endif',
        '        while ((frame_limit ? ctx->ps1_gpu.vblanks < frame_limit : max_steps-- > 0) && next_pc && !ctx->fault) {' if is_ps1 else '        while (max_steps-- > 0 && next_pc != 0 && !ctx->fault) {',
        '            next_pc = recomp_mips_dispatch(ctx, next_pc);',
        '        }',
        '#if defined(_MSC_VER) && defined(_WIN32)',
        '    } __except(RecompCrashHandler(GetExceptionInformation())) {',
        '        printf("[MIPS Runtime] Recovered from exception during dispatch.\\n");',
        '        ctx->fault = true;',
        '    }',
        '#endif',
        '    fclose(ctx->ps1_gpu.cd.image); ctx->ps1_gpu.cd.image = NULL;' if has_disc else '',
        '    printf("[PS1 CD] Sectors read: %u | Next LBA: %u\\n", ctx->ps1_gpu.cd.sectors_read, ctx->ps1_gpu.cd.lba);' if has_disc else '',
        '    if (!ps1_audio_close(sound)) { fprintf(stderr, "PS1 audio output failed\\n"); return 1; }' if is_ps1 else '',
        '    printf("[PS1 SPU] DMA words: %u | %llu stereo samples (%llu nonzero) at 44100 Hz\\n", ctx->ps1_gpu.spu_dma_words, (unsigned long long)sound->samples, (unsigned long long)sound->nonzero);' if is_ps1 else '',
        '    if (ctx->fault) {',
        '        if (framebuffer_path && mips_dump_framebuffer(ctx, framebuffer_path)) return 1;',
        '        return 1;',
        '    }',
        '    ctx->frame_count = ctx->ps1_gpu.vblanks;' if is_ps1 else '    if (!want_window) ctx->frame_count = frame_limit ? frame_limit : 1;',
        '    if (framebuffer_path && mips_dump_framebuffer(ctx, framebuffer_path)) return 1;',
        '    printf("[MIPS Runtime] Guest PC=%08X | Dispatches=%llu | Fallback instructions=%llu | Frames=%u\\n", next_pc, (unsigned long long)ctx->dispatch_steps, (unsigned long long)ctx->fallback_steps, ctx->frame_count);',
        '    printf("=== Recompiled execution finished successfully ===\\n");',
        '    return 0;',
        '}',
    ])

    return "\n".join(c_source)


if __name__ == "__main__":
    test_mips_bytes = struct.pack(">5I",
        0x27BDFFF8,  # addiu $sp, $sp, -8
        0xAFBF0004,  # sw $ra, 4($sp)
        0x00851021,  # addu $v0, $a0, $a1
        0x8FBF0004,  # lw $ra, 4($sp)
        0x03E00008,  # jr $ra
    )
    lifter = MipsLifter(test_mips_bytes, base_vram=0x80001000, is_big_endian=True)
    print("MIPS Lifting Demonstration:")
    print("=" * 60)
    for i in range(5):
        addr = 0x80001000 + i * 4
        raw = lifter.read_u32(addr)
        info = lifter.lift_instruction(addr, raw)
        print(f"0x{addr:08X}: {info['asm']:<30} -> {info['c']}")
    print("=" * 60)
