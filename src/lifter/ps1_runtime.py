"""PS1 GPU, DMA, selected BIOS services and CD command/status registers.

GPU timing, general BIOS event callbacks and CD audio remain incomplete.
"""

from src.lifter.ps1_spu import SPU, SPU_TYPES

PS1_GPU_TYPES = SPU_TYPES + r'''
typedef struct {
    uint32_t category, spec, mode, handler;
    bool allocated, enabled, pending;
} Ps1BiosEvent;
typedef struct {
    uint8_t index, enable, irq, status, mode, params[16], count;
    uint8_t response, completion;
    bool ready, disc, reading, muted;
    FILE* image;
    unsigned stride, user_offset, sectors, lba, delay, sectors_read;
    uint8_t sector[2340], data[2340];
    unsigned size, pos, remaining;
} Ps1Cdrom;
typedef struct {
    uint32_t r[32], hi, lo, pc, status, cause, epc;
    uint32_t node, callback, priority, visited, counter_irqs, event_index;
    bool active;
} Ps1InterruptFrame;
typedef struct {
    uint16_t vram[1024 * 512];
    uint8_t scratchpad[1024];
    uint32_t packet[16], packet_count, packet_words;
    uint32_t transfer_x, transfer_y, transfer_w, transfer_h, transfer_pos, transfer_remaining;
    unsigned transfer_mode;
    uint32_t read_latch, draw_mode, texture_window, display_mode, display_x, display_y;
    unsigned draw_x1, draw_y1, draw_x2, draw_y2;
    int draw_offset_x, draw_offset_y;
    bool display_disabled, mask_set, mask_check, gpu_irq;
    unsigned dma_direction, unsupported_commands, unsupported_dma;
    unsigned bios_syscalls, unsupported_syscalls;
    uint32_t exception_hook, pad_ack, counter_ack[4];
    Ps1InterruptFrame interrupted;
    uint32_t irq_chain[4];
    bool card_running, pad_running, joy_ready, joy_irq;
    uint32_t pad_buf[2], pad_len[2];
    uint16_t joy_mode, joy_control, joy_baud;
    uint8_t joy_rx, joy_step;
    uint32_t vblank_ticks, vblanks, tick_phase;
    uint16_t timer2_count, timer2_mode, timer2_target;
    unsigned timer2_phase;
    bool timer2_fired, timer2_low;
    uint16_t spu_regs[256], spu_ram[0x40000];
    Ps1Audio sound;
    void (*flush_audio)(Ps1Audio*);
    unsigned spu_pos, spu_dma_words;
    Ps1BiosEvent events[32];
    Ps1Cdrom cd;
    uint32_t mdec_control, mdec_command;
    unsigned mdec_remaining, mdec_pos;
    uint8_t quant[128];
    int16_t scale[64];
    uint32_t dma[7][3], dpcr, dicr, irq_status, irq_mask;
    unsigned polyline_mode, polyline_count;
    uint32_t polyline_color, polyline_coord, polyline_pending_color;
    uint32_t heap_start, heap_end, heap_cursor;
} Ps1Gpu;
'''

PS1_GPU = SPU + r'''
#ifndef PS1_MARK_RAM_LOADED
#define PS1_MARK_RAM_LOADED(ctx, offset, count) ((void)0)
#endif
/* Narrow syscall HLE, from documented BIOS service contracts:
   https://psx-spx.consoledev.net/kernelbios/#sys01h-entercriticalsection-syscall-with-r401h
   These apply the observable Status state after the BIOS returns from exception.
   Unimplemented thread/event/exception services fail rather than pretending to return. */
static inline bool ps1_bios_syscall(MipsCpuContext* ctx, uint32_t pc) {
    ctx->ps1_gpu.bios_syscalls++;
    if (ctx->r[4] == 1) {
        uint32_t status = ctx->cop0[12];
        ctx->r[2] = (status & 0x401u) == 0x401u ? 1 : 0;
        ctx->cop0[12] = status & ~0x401u;
        return true;
    }
    if (ctx->r[4] == 2) { ctx->cop0[12] |= 0x401u; return true; }
    ctx->ps1_gpu.unsupported_syscalls++;
    fprintf(stderr, "Unsupported PS1 BIOS syscall service %08X at %08X\n", (unsigned)ctx->r[4], pc);
    ctx->fault = true; return false;
}
static inline unsigned ps1_ram_offset(uint32_t addr) { return addr & 0x1FFFFFu; }
static inline uint32_t ps1_ram_read32(MipsCpuContext* ctx, uint32_t addr) {
    unsigned off = ps1_ram_offset(addr) & ~3u;
    return ctx->rdram[off] | ((uint32_t)ctx->rdram[off + 1] << 8) |
        ((uint32_t)ctx->rdram[off + 2] << 16) | ((uint32_t)ctx->rdram[off + 3] << 24);
}
static inline void ps1_ram_write32(MipsCpuContext* ctx, uint32_t addr, uint32_t value) {
    unsigned off = ps1_ram_offset(addr) & ~3u;
    for (unsigned i = 0; i < 4; i++) ctx->rdram[off + i] = (uint8_t)(value >> (i * 8));
    PS1_MARK_RAM_LOADED(ctx, off, 4);
}
static inline bool ps1_chain_valid(uint32_t ptr) {
    return ptr && !(ptr & 3) && (ptr & 0x1FFFFFFFu) < 0x800000 && ps1_ram_offset(ptr) <= 0x200000 - 12;
}
static inline uint32_t ps1_irq_return(MipsCpuContext* ctx) {
    Ps1Gpu* g = &ctx->ps1_gpu; Ps1InterruptFrame* f = &g->interrupted;
    memcpy(ctx->r, f->r, sizeof(f->r)); ctx->hi = f->hi; ctx->lo = f->lo;
    ctx->cop0[12] = f->status; ctx->cop0[13] = (f->cause & ~0x400u) | ((g->irq_status & g->irq_mask) ? 0x400 : 0);
    ctx->cop0[14] = f->epc; f->active = false;
    return f->pc;
}
/* Guest chains run their test function, then their service function on a
   nonzero result. Use the dispatch loop, not recursive calls into guest code. */
#define PS1_CHAIN_RETURN 0xBFC001F0u
static inline uint32_t ps1_chain_next(MipsCpuContext* ctx) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    Ps1InterruptFrame* f = &g->interrupted;
    if (f->callback) {
        uint32_t callback = f->callback; f->callback = 0;
        if (ctx->r[2]) { ctx->r[31] = PS1_CHAIN_RETURN; return callback; }
    }
    while (f->node || f->priority < 4) {
        if (!f->node) { f->node = g->irq_chain[f->priority++]; continue; }
        uint32_t node = f->node;
        if (!ps1_chain_valid(node) || ++f->visited > 128) {
            fprintf(stderr, "Invalid PS1 interrupt chain %08X\n", node); ctx->fault = true; return 0;
        }
        f->node = ps1_ram_read32(ctx, node);
        uint32_t test = ps1_ram_read32(ctx, node + 8);
        if (!test) continue;
        f->callback = ps1_ram_read32(ctx, node + 4); ctx->r[31] = PS1_CHAIN_RETURN; return test;
    }
    /* BIOS root-counter events use the same interrupt return trampoline.
       Snapshot once: a slow callback may span another timer edge. */
    if (f->event_index == 0) f->counter_irqs = g->irq_status & g->irq_mask & 0x41;
    while (f->counter_irqs && f->event_index < 32) {
        Ps1BiosEvent* e = &g->events[f->event_index++];
        if (!e->enabled || e->spec != 2) continue;
        unsigned counter = e->category - 0xF2000000u;
        if (counter != 2 && counter != 3) continue;
        unsigned bit = counter == 2 ? 64 : 1;
        if (!(f->counter_irqs & bit)) continue;
        if (g->counter_ack[counter]) g->irq_status &= ~bit;
        if (e->mode == 0x2000) { e->pending = true; continue; }
        if (e->mode != 0x1000 || !e->handler || (e->handler & 3) || (e->handler & 0x1FFFFFFFu) >= 0x800000) {
            fprintf(stderr, "Invalid PS1 counter event handler %08X\n", e->handler); ctx->fault = true; return 0;
        }
        ctx->r[31] = PS1_CHAIN_RETURN; return e->handler;
    }
    uint32_t buf = g->exception_hook;
    if (!buf) return ps1_irq_return(ctx);
    if ((buf & 3) || (buf & 0x1FFFFFFFu) >= 0x800000 || ps1_ram_offset(buf) > 0x200000 - 48) {
        fprintf(stderr, "Invalid PS1 interrupt jump buffer %08X\n", buf); ctx->fault = true; return 0;
    }
    uint32_t handler = ps1_ram_read32(ctx, buf);
    if (!handler || (handler & 3) || (handler & 0x1FFFFFFFu) >= 0x800000) {
        fprintf(stderr, "Invalid PS1 interrupt handler %08X\n", handler); ctx->fault = true; return 0;
    }
    ctx->r[31] = handler; ctx->r[29] = ps1_ram_read32(ctx, buf + 4);
    ctx->r[30] = ps1_ram_read32(ctx, buf + 8);
    for (unsigned i = 0; i < 8; i++) ctx->r[16 + i] = ps1_ram_read32(ctx, buf + 12 + 4*i);
    ctx->r[28] = ps1_ram_read32(ctx, buf + 44); ctx->r[2] = 1;
    return handler;
}
/* Enter between dispatches, never in a branch delay slot. */
static inline uint32_t ps1_interrupt(MipsCpuContext* ctx, uint32_t pc) {
    Ps1Gpu* g = &ctx->ps1_gpu; Ps1InterruptFrame* f = &g->interrupted;
    if (f->active && pc == PS1_CHAIN_RETURN) return ps1_chain_next(ctx);
    if (!(g->irq_status & g->irq_mask)) { ctx->cop0[13] &= ~0x400u; return pc; }
    ctx->cop0[13] |= 0x400;
    uint32_t status = ctx->cop0[12];
    if (f->active || (status & 0x401) != 0x401) return pc;
    if (!(g->exception_hook | g->irq_chain[0] | g->irq_chain[1] | g->irq_chain[2] | g->irq_chain[3])) {
        bool found = false;
        for (unsigned i = 0; i < 32; i++) {
            Ps1BiosEvent* e = &g->events[i];
            if (e->enabled && e->spec == 2 && (e->category == 0xF2000002 || e->category == 0xF2000003)) { found = true; break; }
        }
        if (!found) return pc;
    }
    memcpy(f->r, ctx->r, sizeof(f->r)); f->hi = ctx->hi; f->lo = ctx->lo;
    f->pc = pc; f->status = status; f->cause = ctx->cop0[13]; f->epc = ctx->cop0[14]; f->active = true;
    f->callback = f->node = f->priority = f->visited = f->event_index = 0;
    ctx->cop0[12] = (status & ~63u) | ((status << 2) & 63);
    ctx->cop0[13] &= ~0x8000007Cu; ctx->cop0[14] = pc;
    return ps1_chain_next(ctx);
}
static inline void ps1_gpu_gp0(MipsCpuContext* ctx, uint32_t word);
static inline void ps1_gpu_gp1(MipsCpuContext* ctx, uint32_t word);
static inline uint32_t ps1_gpu_status(MipsCpuContext* ctx);
/* One digital pad, active low. Second socket and memory cards are empty. */
static inline uint16_t ps1_pad_buttons(MipsCpuContext* ctx) {
    static const uint8_t bits[] = {5,7,6,4,3,14,13,15};
    unsigned pressed = 0;
    for (unsigned i = 0; i < 8; i++) if (ctx->controller_state & (1u << i)) pressed |= 1u << bits[i];
    return (uint16_t)~pressed;
}
static inline void ps1_pad_poll(MipsCpuContext* ctx) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    uint16_t buttons = ps1_pad_buttons(ctx);
    uint8_t data[] = {0, 0x41, (uint8_t)buttons, (uint8_t)(buttons >> 8)};
    if (g->pad_len[0]) memcpy(ctx->rdram + g->pad_buf[0], data, g->pad_len[0] < 4 ? g->pad_len[0] : 4);
    if (g->pad_len[1]) ctx->rdram[g->pad_buf[1]] = 0xFF;
}
static inline void ps1_joy_tx(MipsCpuContext* ctx, uint8_t value) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    uint16_t buttons = ps1_pad_buttons(ctx);
    uint8_t reply[] = {0xFF, 0x41, 0x5A, (uint8_t)buttons, (uint8_t)(buttons >> 8)};
    bool selected = (g->joy_control & 0x2002) == 2;
    if (!selected || (!g->joy_step && value != 1) || (g->joy_step == 1 && value != 0x42)) {
        g->joy_step = 0; g->joy_rx = 0xFF;
    } else {
        g->joy_rx = reply[g->joy_step++];
        if (g->joy_step == 5) g->joy_step = 0;
        else if (g->joy_control & 0x1000) { g->joy_irq = true; g->irq_status |= 128; }
    }
    g->joy_ready = true;
}
/* BIOS jump tables: t1 selects the service, a0-a3 carry arguments. */
static inline uint32_t ps1_bios_call(MipsCpuContext* ctx, unsigned vector) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    uint32_t fn = ctx->r[9], a0 = ctx->r[4], a1 = ctx->r[5], a2 = ctx->r[6];
    g->bios_syscalls++;
    if (vector == 0xB0 && fn == 8) { /* OpenEvent */
        ctx->r[2] = 0xFFFFFFFFu;
        for (unsigned i = 0; i < 32; i++) {
            Ps1BiosEvent* e = &g->events[i];
            if (e->allocated) continue;
            e->allocated = true; e->category = a0; e->spec = a1; e->mode = a2; e->handler = ctx->r[7];
            ctx->r[2] = 0xF1000000u | i; break;
        }
    } else if (vector == 0xB0 && (fn == 9 || fn == 11 || fn == 12 || fn == 13)) {
        Ps1BiosEvent* e = &g->events[a0 & 31];
        ctx->r[2] = 0;
        if ((a0 & ~31u) == 0xF1000000u && e->allocated) {
            ctx->r[2] = 1;
            if (fn == 9) memset(e, 0, sizeof(*e)); /* CloseEvent */
            else if (fn == 11) { ctx->r[2] = e->pending; e->pending = false; } /* TestEvent */
            else { e->enabled = fn == 12; e->pending = false; }
        }
    } else if ((vector == 0xB0 && fn == 7) || (vector == 0xA0 && fn == 0x70)) {
        /* DeliverEvent or the paired hardware/software _bu_init events. */
        for (unsigned i = 0; i < 32; i++) {
            Ps1BiosEvent* e = &g->events[i];
            if (!e->enabled) continue;
            if (fn == 7) { if (e->category != a0 || e->spec != a1) continue; }
            else if (e->spec != 4 || (e->category != 0xF0000011 && e->category != 0xF4000001)) continue;
            if (e->mode != 0x2000) {
                fprintf(stderr, "PS1 BIOS event callback %08X unavailable\n", e->handler);
                g->unsupported_syscalls++; ctx->fault = true; return 0;
            }
            e->pending = true;
        }
    } else if (vector == 0xB0 && fn == 0x12) { /* InitPAD */
        for (unsigned i = 0; i < 2; i++) {
            uint32_t addr = ctx->r[4+2*i], length = ctx->r[5+2*i];
            if (length && (!addr || (addr & 0x1FFFFFFFu) >= 0x800000 || length > 0x200000 - ps1_ram_offset(addr))) {
                fprintf(stderr, "Invalid PS1 pad buffer %08X length %u\n", addr, length); ctx->fault = true; return 0;
            }
        }
        for (unsigned i = 0; i < 2; i++) {
            g->pad_buf[i] = ps1_ram_offset(ctx->r[4+2*i]); g->pad_len[i] = ctx->r[5+2*i];
            memset(ctx->rdram + g->pad_buf[i], 0, g->pad_len[i]);
        }
        ctx->r[2] = 1;
    } else if (vector == 0xB0 && (fn == 0x13 || fn == 0x14)) { /* StartPAD / StopPAD */
        g->pad_running = fn == 0x13; g->counter_ack[3] = !g->pad_running;
        if (g->pad_running) { g->irq_status &= ~1u; g->irq_mask |= 1; g->pad_ack = 1; ctx->r[2] = 1; }
        ctx->cop0[12] |= 0x401;
    } else if (vector == 0xB0 && fn == 0x17 && g->interrupted.active) { /* ReturnFromException */
        return ps1_irq_return(ctx);
    } else if (vector == 0xB0 && (fn == 0x18 || fn == 0x19)) {
        g->exception_hook = fn == 0x19 ? a0 : 0; /* HookEntryInt / ResetEntryInt */
    } else if (vector == 0xB0 && fn == 0x4A) { /* InitCARD, no inserted cards */
        g->card_running = false; ctx->r[2] = 0;
    } else if (vector == 0xB0 && (fn == 0x4B || fn == 0x4C)) {
        g->card_running = fn == 0x4B;
        g->counter_ack[3] = !g->card_running;
        if (g->card_running) { g->irq_mask |= 1; g->pad_ack = 1; ctx->r[2] = 1; }
        ctx->cop0[12] |= 0x401;
    } else if (vector == 0xB0 && (fn == 0x56 || fn == 0x57)) {
        ctx->r[2] = fn == 0x56 ? 0x674 : 0x874; /* GetC0Table/GetB0Table */
    } else if (vector == 0xB0 && fn == 0x5B) { /* ChangeClearPAD */
        ctx->r[2] = g->pad_ack; g->pad_ack = a0;
    } else if (vector == 0xC0 && (fn == 2 || fn == 3) && a0 < 4 && ps1_chain_valid(a1)) {
        /* SysEnqIntRP / SysDeqIntRP: guest linked lists per priority. */
        uint32_t prev = 0, node = g->irq_chain[a0];
        unsigned count = 0;
        while (node && node != a1) {
            if (!ps1_chain_valid(node) || ++count > 128) {
                fprintf(stderr, "Invalid PS1 interrupt chain %08X\n", node); ctx->fault = true; return 0;
            }
            prev = node; node = ps1_ram_read32(ctx, node);
        }
        ctx->r[2] = 0;
        if (fn == 2 && !node) {
            ps1_ram_write32(ctx, a1, g->irq_chain[a0]); g->irq_chain[a0] = a1;
        } else if (fn == 3 && node) {
            uint32_t next = ps1_ram_read32(ctx, node);
            if (prev) ps1_ram_write32(ctx, prev, next); else g->irq_chain[a0] = next;
            ctx->r[2] = prev ? prev : node;
        }
    } else if (vector == 0xC0 && fn == 0x0A && a0 < 4) { /* ChangeClearRCnt */
        ctx->r[2] = g->counter_ack[a0]; g->counter_ack[a0] = a1;
    } else if (vector == 0xA0 && fn == 0x44) {
        /* FlushCache: dispatch already compares compiled blocks to guest memory. */
        return ctx->r[31];
    } else if (vector == 0xA0 && fn == 0x48) {
        ps1_gpu_gp1(ctx, a0);
    } else if (vector == 0xA0 && fn == 0x49) {
        ps1_gpu_gp0(ctx, a0);
    } else if (vector == 0xA0 && fn == 0x4D) {
        ctx->r[2] = ps1_gpu_status(ctx);
    } else if (vector == 0xA0 && (fn == 0x56 || fn == 0x72)) {
        /* CdRemove leaves the BIOS CD interrupt disabled in a critical section.
           No BIOS CD events exist in the direct-EXE boot environment. */
        g->irq_mask &= ~4u;
        ctx->r[2] = (ctx->cop0[12] & 0x401u) == 0x401u;
        ctx->cop0[12] &= ~0x401u;
    } else if ((vector == 0xB0 && fn == 0x35) || (vector == 0xA0 && fn == 3)) {
        /* FileWrite: the emulated console accepts text, never host file paths. */
        uint32_t off = ps1_ram_offset(a1);
        if (a0 != 1 || (a1 & 0x1FFFFFFFu) >= 0x800000 || a2 > 0x200000 - off) ctx->r[2] = 0xFFFFFFFFu;
        else {
            for (unsigned i = 0; i < a2; i++) {
                unsigned ch = ctx->rdram[off + i];
                if ((ch >= 32 && ch < 127) || ch == '\n' || ch == '\t') putchar((int)ch);
            }
            ctx->r[2] = a2;
        }
    } else {
        fprintf(stderr, "Unsupported PS1 BIOS %02X(%02X) return PC %08X\n", vector, fn, (unsigned)ctx->r[31]);
        g->unsupported_syscalls++; ctx->fault = true; return 0;
    }
    return ctx->r[31];
}
static inline void ps1_gpu_reset(MipsCpuContext* ctx) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    g->packet_count = g->packet_words = g->transfer_remaining = g->transfer_mode = 0;
    g->polyline_mode = g->polyline_count = 0;
    g->draw_mode = g->texture_window = g->display_x = g->display_y = 0;
    g->draw_x1 = g->draw_y1 = g->draw_x2 = g->draw_y2 = 0;
    g->draw_offset_x = g->draw_offset_y = 0;
    g->display_mode = 0; g->display_disabled = true;
    g->dma_direction = 0; g->mask_set = g->mask_check = false;
    g->gpu_irq = false;
}
static inline int ps1_signed11(unsigned value) { return (int)(value & 1023) - (int)(value & 1024); }
static inline uint16_t ps1_color15(uint32_t rgb) {
    return (uint16_t)(((rgb >> 3) & 31) | ((rgb >> 6) & 0x3E0) | ((rgb >> 9) & 0x7C00));
}
static inline void ps1_gpu_store(Ps1Gpu* g, unsigned x, unsigned y, uint16_t color) {
    unsigned off = (y & 511) * 1024 + (x & 1023);
    if (g->mask_check && (g->vram[off] & 0x8000)) return;
    g->vram[off] = color | (g->mask_set ? 0x8000 : 0);
}
static inline void ps1_draw_pixel(Ps1Gpu* g, int x, int y, uint16_t color, bool semi) {
    if (x < (int)g->draw_x1 || x > (int)g->draw_x2 || y < (int)g->draw_y1 || y > (int)g->draw_y2 || x < 0 || x >= 1024 || y < 0 || y >= 512) return;
    if (semi) {
        unsigned old = g->vram[y * 1024 + x], mixed = 0;
        for (unsigned i = 0; i < 3; i++) {
            int b = (old >> (i * 5)) & 31, f = (color >> (i * 5)) & 31;
            unsigned mode = (g->draw_mode >> 5) & 3;
            int value = mode == 0 ? b / 2 + f / 2 : mode == 1 ? b + f : mode == 2 ? b - f : b + f / 4;
            if (value < 0) value = 0;
            if (value > 31) value = 31;
            mixed |= (unsigned)value << (i * 5);
        }
        color = (uint16_t)(mixed | (color & 0x8000));
    }
    ps1_gpu_store(g, (unsigned)x, (unsigned)y, color);
}
static inline void ps1_draw_line(Ps1Gpu* g, uint32_t a, uint32_t b, uint32_t color, bool semi) {
    int x = ps1_signed11(a) + g->draw_offset_x, y = ps1_signed11(a >> 16) + g->draw_offset_y;
    int end_x = ps1_signed11(b) + g->draw_offset_x, end_y = ps1_signed11(b >> 16) + g->draw_offset_y;
    int dx = end_x >= x ? end_x - x : x - end_x, dy = end_y >= y ? y - end_y : end_y - y;
    int sx = x < end_x ? 1 : -1, sy = y < end_y ? 1 : -1, error = dx + dy;
    uint16_t pixel = ps1_color15(color);
    for (;;) {
        ps1_draw_pixel(g, x, y, pixel, semi);
        if (x == end_x && y == end_y) break;
        int twice = error * 2;
        if (twice >= dy) { error += dy; x += sx; }
        if (twice <= dx) { error += dx; y += sy; }
    }
}
static inline int64_t ps1_edge(int ax, int ay, int bx, int by, int x, int y) {
    return (int64_t)(bx - ax) * (y - ay) - (int64_t)(by - ay) * (x - ax);
}
/* Page coordinates count VRAM halfwords; UVs count individual texels. */
static inline void ps1_texel(Ps1Gpu* g, int x, int y, unsigned u, unsigned v, unsigned clut, uint32_t rgb, unsigned op) {
    unsigned win = g->texture_window, page = g->draw_mode;
    unsigned mx = (win & 31) << 3, my = ((win >> 5) & 31) << 3;
    u = ((u & ~mx) | ((win >> 7) & mx)) & 255;
    v = ((v & ~my) | ((win >> 12) & my)) & 255;
    unsigned depth = (page >> 7) & 3, shift = depth < 2 ? 2 - depth : 0;
    unsigned tx = ((page & 15) * 64 + (u >> shift)) & 1023;
    unsigned ty = ((page & 16) << 4) + v;
    uint16_t color = g->vram[ty * 1024 + tx];
    if (shift) {
        unsigned index = shift == 2 ? (color >> ((u & 3) * 4)) & 15 : (color >> ((u & 1) * 8)) & 255;
        color = g->vram[((clut >> 6) & 511) * 1024 + (((clut & 63) * 16 + index) & 1023)];
    }
    if (!color) return;
    if (!(op & 1)) {
        unsigned modulated = color & 0x8000;
        for (unsigned i = 0; i < 3; i++) {
            unsigned level = ((color >> (i*5)) & 31) * ((rgb >> (i*8)) & 255) >> 7;
            modulated |= (level > 31 ? 31 : level) << (i*5);
        }
        color = (uint16_t)modulated;
    }
    ps1_draw_pixel(g, x, y, color, (op & 2) && (color & 0x8000));
}
static inline void ps1_draw_triangle(Ps1Gpu* g, const uint32_t* xy, const uint32_t* colors, const uint32_t* uv, unsigned clut, unsigned op) {
    int x[3], y[3];
    for (unsigned i = 0; i < 3; i++) { x[i] = ps1_signed11(xy[i]) + g->draw_offset_x; y[i] = ps1_signed11(xy[i] >> 16) + g->draw_offset_y; }
    int64_t area = ps1_edge(x[0], y[0], x[1], y[1], x[2], y[2]);
    if (!area) return;
    int min_x = x[0], max_x = x[0], min_y = y[0], max_y = y[0];
    for (unsigned i = 1; i < 3; i++) {
        if (x[i] < min_x) min_x = x[i];
        if (x[i] > max_x) max_x = x[i];
        if (y[i] < min_y) min_y = y[i];
        if (y[i] > max_y) max_y = y[i];
    }
    if (min_x < (int)g->draw_x1) min_x = (int)g->draw_x1;
    if (max_x > (int)g->draw_x2) max_x = (int)g->draw_x2;
    if (min_y < (int)g->draw_y1) min_y = (int)g->draw_y1;
    if (max_y > (int)g->draw_y2) max_y = (int)g->draw_y2;
    for (int py = min_y; py <= max_y; py++) for (int px = min_x; px <= max_x; px++) {
        int64_t w[3] = {ps1_edge(x[1],y[1],x[2],y[2],px,py), ps1_edge(x[2],y[2],x[0],y[0],px,py), ps1_edge(x[0],y[0],x[1],y[1],px,py)};
        if ((area > 0 && (w[0] < 0 || w[1] < 0 || w[2] < 0)) || (area < 0 && (w[0] > 0 || w[1] > 0 || w[2] > 0))) continue;
        uint32_t rgb = 0;
        for (unsigned ch = 0; ch < 3; ch++) {
            int64_t value = 0;
            for (unsigned i = 0; i < 3; i++) value += ((colors[i] >> (ch * 8)) & 255) * w[i];
            rgb |= (uint32_t)(value / area) << (ch * 8);
        }
        if (op & 4) {
            int64_t u = 0, v = 0;
            for (unsigned i = 0; i < 3; i++) { u += (uv[i] & 255) * w[i]; v += ((uv[i] >> 8) & 255) * w[i]; }
            ps1_texel(g, px, py, (unsigned)(u / area), (unsigned)(v / area), clut, rgb, op);
        } else ps1_draw_pixel(g, px, py, ps1_color15(rgb), (op & 2) != 0);
    }
}
static inline unsigned ps1_gpu_packet_words(unsigned op) {
    if (op == 2 || (op >= 0xA0 && op <= 0xDF)) return 3;
    if (op >= 0x80 && op <= 0x9F) return 4;
    if (op >= 0x20 && op <= 0x3F) {
        unsigned vertices = (op & 8) ? 4 : 3, textured = (op >> 2) & 1, gouraud = (op >> 4) & 1;
        return 1 + vertices * (1 + textured + gouraud) - gouraud;
    }
    if (op >= 0x40 && op <= 0x5F) return (op & 16) ? 4 : 3;
    if (op >= 0x60 && op <= 0x7F) return 2 + ((op >> 2) & 1) + ((op & 0x18) ? 0 : 1);
    return 1;
}
static inline void ps1_gpu_unsupported(MipsCpuContext* ctx, unsigned op, const char* port) {
    if (!ctx->ps1_gpu.unsupported_commands++) fprintf(stderr, "Unsupported PS1 GPU %s command %02X\n", port, op);
    ctx->fault = true;
}
static inline void ps1_gpu_execute(MipsCpuContext* ctx) {
    Ps1Gpu* g = &ctx->ps1_gpu; uint32_t* p = g->packet;
    unsigned op = p[0] >> 24;
    if (op == 0 || op == 1) return;
    if (op == 0x1F) { g->gpu_irq = true; g->irq_status |= 2; return; }
    if (op == 2) {
        unsigned x = p[1] & 0x3F0, y = (p[1] >> 16) & 511, width = ((p[2] & 1023) + 15) & ~15u, height = (p[2] >> 16) & 511;
        uint16_t color = ps1_color15(p[0]);
        for (unsigned dy = 0; dy < height; dy++) for (unsigned dx = 0; dx < width; dx++) g->vram[((y + dy) & 511) * 1024 + ((x + dx) & 1023)] = color;
        return;
    }
    if (op >= 0x80 && op <= 0x9F) {
        unsigned sx = p[1] & 1023, sy = (p[1] >> 16) & 511, dx = p[2] & 1023, dy = (p[2] >> 16) & 511;
        unsigned width = ((p[3] - 1) & 1023) + 1, height = (((p[3] >> 16) - 1) & 511) + 1;
        /* Hardware copies sequentially, including overlaps. */
        for (unsigned y = 0; y < height; y++) for (unsigned x = 0; x < width; x++)
            ps1_gpu_store(g, dx + x, dy + y, g->vram[((sy + y) & 511) * 1024 + ((sx + x) & 1023)]);
        return;
    }
    if (op >= 0xA0 && op <= 0xDF) {
        g->transfer_x = p[1] & 1023; g->transfer_y = (p[1] >> 16) & 511;
        g->transfer_w = ((p[2] - 1) & 1023) + 1; g->transfer_h = (((p[2] >> 16) - 1) & 511) + 1;
        g->transfer_pos = 0; g->transfer_remaining = g->transfer_w * g->transfer_h;
        g->transfer_mode = op < 0xC0 ? 1 : 2; return;
    }
    if (op >= 0x20 && op <= 0x3F) {
        unsigned count = (op & 8) ? 4 : 3; bool gouraud = (op & 16) != 0;
        uint32_t xy[4], colors[4], uv[4] = {0}; unsigned cursor = 1;
        for (unsigned i = 0; i < count; i++) {
            colors[i] = gouraud && i ? p[cursor++] : p[0]; xy[i] = p[cursor++];
            if (op & 4) uv[i] = p[cursor++];
        }
        if (op & 4) g->draw_mode = (g->draw_mode & ~511u) | ((uv[1] >> 16) & 511);
        ps1_draw_triangle(g, xy, colors, uv, uv[0] >> 16, op);
        if (count == 4) ps1_draw_triangle(g, xy+1, colors+1, uv+1, uv[0] >> 16, op);
        return;
    }
    if (op >= 0x40 && op <= 0x5F) {
        unsigned end = (op & 16) ? 3 : 2;
        if (op & 16) ps1_gpu_unsupported(ctx, op, "GP0"); /* Gouraud line interpolation still open. */
        else ps1_draw_line(g, p[1], p[end], p[0], (op & 2) != 0);
        if (op & 8) { g->polyline_mode = (op & 16) ? 2 : 1; g->polyline_count = 0; g->polyline_color = p[0]; g->polyline_coord = p[end]; }
        return;
    }
    if (op >= 0x60 && op <= 0x7F) {
        unsigned size = op & 0x18, dims = size ? 0 : p[(op & 4) ? 3 : 2];
        unsigned width = size == 8 ? 1 : size == 16 ? 8 : size == 24 ? 16 : dims & 1023;
        unsigned height = size ? width : (dims >> 16) & 511;
        int x = ps1_signed11(p[1]) + g->draw_offset_x, y = ps1_signed11(p[1] >> 16) + g->draw_offset_y;
        for (unsigned dy = 0; dy < height; dy++) for (unsigned dx = 0; dx < width; dx++) {
            if (op & 4) {
                unsigned u = (g->draw_mode & 0x1000) ? p[2] - dx : p[2] + dx;
                unsigned v = (g->draw_mode & 0x2000) ? (p[2] >> 8) - dy : (p[2] >> 8) + dy;
                ps1_texel(g, x + (int)dx, y + (int)dy, u, v, p[2] >> 16, p[0], op);
            } else ps1_draw_pixel(g, x + (int)dx, y + (int)dy, ps1_color15(p[0]), (op & 2) != 0);
        }
        return;
    }
    if (op == 0xE1) { g->draw_mode = p[0] & 0x37FF; return; }
    if (op == 0xE2) { g->texture_window = p[0] & 0xFFFFF; return; }
    if (op == 0xE3) { g->draw_x1 = p[0] & 1023; g->draw_y1 = (p[0] >> 10) & 511; return; }
    if (op == 0xE4) { g->draw_x2 = p[0] & 1023; g->draw_y2 = (p[0] >> 10) & 511; return; }
    if (op == 0xE5) { g->draw_offset_x = ps1_signed11(p[0]); g->draw_offset_y = ps1_signed11(p[0] >> 11); return; }
    if (op == 0xE6) { g->mask_set = (p[0] & 1) != 0; g->mask_check = (p[0] & 2) != 0; return; }
    ps1_gpu_unsupported(ctx, op, "GP0");
}
static inline void ps1_gpu_gp0(MipsCpuContext* ctx, uint32_t word) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    if (g->transfer_mode == 1 && g->transfer_remaining) {
        for (unsigned i = 0; i < 2 && g->transfer_remaining; i++) {
            unsigned pos = g->transfer_pos++;
            ps1_gpu_store(g, g->transfer_x + pos % g->transfer_w, g->transfer_y + pos / g->transfer_w, (uint16_t)(word >> (i * 16)));
            if (!--g->transfer_remaining) g->transfer_mode = 0;
        }
        return;
    }
    if (g->polyline_mode) {
        if ((word & 0xF000F000u) == 0x50005000u) { g->polyline_mode = g->polyline_count = 0; return; }
        if (g->polyline_mode == 2 && !(g->polyline_count++ & 1)) { g->polyline_pending_color = word; return; }
        if (g->polyline_mode == 1) ps1_draw_line(g, g->polyline_coord, word, g->polyline_color, (g->polyline_color & 0x02000000u) != 0);
        g->polyline_coord = word; return;
    }
    if (!g->packet_count) g->packet_words = ps1_gpu_packet_words(word >> 24);
    g->packet[g->packet_count++] = word;
    if (g->packet_count == g->packet_words) { ps1_gpu_execute(ctx); g->packet_count = g->packet_words = 0; }
}
static inline uint32_t ps1_gpu_read(MipsCpuContext* ctx) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    if (g->transfer_mode != 2 || !g->transfer_remaining) return g->read_latch;
    uint32_t word = 0;
    for (unsigned i = 0; i < 2 && g->transfer_remaining; i++) {
        unsigned pos = g->transfer_pos++, x = (g->transfer_x + pos % g->transfer_w) & 1023, y = (g->transfer_y + pos / g->transfer_w) & 511;
        word |= (uint32_t)g->vram[y * 1024 + x] << (i * 16);
        if (!--g->transfer_remaining) g->transfer_mode = 0;
    }
    g->read_latch = word; return word;
}
static inline void ps1_gpu_gp1(MipsCpuContext* ctx, uint32_t word) {
    Ps1Gpu* g = &ctx->ps1_gpu; unsigned op = word >> 24;
    if (op == 0) { ps1_gpu_reset(ctx); return; }
    if (op == 1) { g->packet_count = g->packet_words = g->transfer_remaining = g->transfer_mode = g->polyline_mode = 0; return; }
    if (op == 2) { g->gpu_irq = false; return; }
    if (op == 3) { g->display_disabled = (word & 1) != 0; return; }
    if (op == 4) { g->dma_direction = word & 3; return; }
    if (op == 5) { g->display_x = word & 1023; g->display_y = (word >> 10) & 511; return; }
    if (op == 6 || op == 7) return; /* Cropping ranges require dot-clock timing. */
    if (op == 8) { g->display_mode = word & 255; return; }
    if (op == 0x10) {
        unsigned index = word & 15;
        if (index == 2) g->read_latch = g->texture_window;
        else if (index == 3) g->read_latch = g->draw_x1 | (g->draw_y1 << 10);
        else if (index == 4) g->read_latch = g->draw_x2 | (g->draw_y2 << 10);
        else if (index == 5) g->read_latch = ((unsigned)g->draw_offset_x & 2047) | (((unsigned)g->draw_offset_y & 2047) << 11);
        else if (index == 7) g->read_latch = 2;
        return;
    }
    ps1_gpu_unsupported(ctx, op, "GP1");
}
static inline uint32_t ps1_gpu_status(MipsCpuContext* ctx) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    uint32_t status = (g->draw_mode & 0x7FF) | (g->mask_set ? 1u << 11 : 0) | (g->mask_check ? 1u << 12 : 0);
    status |= (g->display_mode & 3) << 17 | ((g->display_mode >> 6) & 1) << 16;
    status |= ((g->display_mode >> 2) & 1) << 19 | ((g->display_mode >> 3) & 1) << 20;
    status |= ((g->display_mode >> 4) & 1) << 21 | ((g->display_mode >> 5) & 1) << 22;
    status |= (g->display_disabled ? 1u << 23 : 0) | (g->gpu_irq ? 1u << 24 : 0);
    status |= 1u << 26 | 1u << 28 | g->dma_direction << 29;
    if (g->transfer_mode == 2 && g->transfer_remaining) status |= 1u << 27;
    if (g->dma_direction == 1 || g->dma_direction == 2 || (g->dma_direction == 3 && (status & (1u << 27)))) status |= 1u << 25;
    return status;
}
static inline void ps1_dma_irq(Ps1Gpu* g, unsigned ch) {
    g->dicr |= 1u << (24 + ch);
    if ((g->dicr & (1u << 15)) || ((g->dicr & (1u << 23)) && ((g->dicr >> 16) & (g->dicr >> 24) & 127))) {
        g->dicr |= 0x80000000u; g->irq_status |= 8;
    } else g->dicr &= ~0x80000000u;
}
/* The SPU address latch is in eight-byte units and stays readable while
   the internal halfword transfer pointer advances. */
static inline void ps1_spu_write(Ps1Gpu* g, unsigned phys, uint16_t value) {
    unsigned reg = (phys & 511) >> 1;
    if (reg == 0x1AE / 2) return;
    g->spu_regs[reg] = value;
    if (reg >= 0x188/2 && reg <= 0x18E / 2) ps1_spu_key(g, reg, value);
    if (reg == 0x1A6 / 2) g->spu_pos = (unsigned)value * 4;
    if (reg == 0x1A8 / 2) {
        g->spu_ram[g->spu_pos] = value; g->spu_pos = (g->spu_pos + 1) & 0x3FFFF;
    }
    if (reg == 0x1AA / 2) g->spu_regs[0x1AE / 2] = value & 63;
}
/* MDEC table commands accept parameters over either CPU or DMA writes. */
static inline void ps1_mdec_write(MipsCpuContext* ctx, uint32_t value) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    if (!g->mdec_remaining) {
        g->mdec_command = value; g->mdec_pos = 0;
        switch (value >> 29) {
            case 2: g->mdec_remaining = (value & 1) ? 32 : 16; return;
            case 3: g->mdec_remaining = 32; return;
            default:
                fprintf(stderr, "Unsupported PS1 MDEC command %08X\n", value); ctx->fault = true; return;
        }
    }
    unsigned i = g->mdec_pos++;
    if ((g->mdec_command >> 29) == 2) {
        for (unsigned j = 0; j < 4; j++) g->quant[i*4+j] = (uint8_t)(value >> (j*8));
    } else {
        g->scale[i*2] = (int16_t)value; g->scale[i*2+1] = (int16_t)(value >> 16);
    }
    g->mdec_remaining--;
}
static inline void ps1_dma_run(MipsCpuContext* ctx, unsigned ch) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    uint32_t control = g->dma[ch][2], addr = g->dma[ch][0] & 0x1FFFFC;
    unsigned sync = (control >> 9) & 3;
    if (!(control & 0x01000000u) || !(g->dpcr & (8u << (ch * 4))) || (!sync && !(control & 0x10000000u))) return;
    if (ch == 2 && sync == 2 && (control & 1)) {
        unsigned nodes = 0x10000, budget = 0x100000;
        for (;;) {
            if (!nodes--) { ctx->fault = true; fprintf(stderr, "PS1 GPU DMA linked list exceeded bounded transfer budget\n"); break; }
            uint32_t header = ps1_ram_read32(ctx, addr), next = header & 0xFFFFFF;
            unsigned count = header >> 24;
            if (count > budget) { ctx->fault = true; fprintf(stderr, "PS1 GPU DMA linked list exceeded bounded word budget\n"); break; }
            budget -= count;
            for (unsigned i = 0; i < count; i++) ps1_gpu_gp0(ctx, ps1_ram_read32(ctx, addr + (i + 1) * 4));
            if (next & 0x800000) { addr = next; break; }
            addr = next & 0x1FFFFC;
        }
    } else if (ch == 0 && sync == 1 && (control & 3) == 1) {
        unsigned words = (g->dma[ch][1] >> 16) * (g->dma[ch][1] & 65535u);
        if (!words || words > g->mdec_remaining || !(g->mdec_control & 0x40000000)) {
            fprintf(stderr, "Invalid PS1 MDEC DMA %08X (%u words expected)\n", g->dma[ch][1], g->mdec_remaining);
            ctx->fault = true; return;
        }
        for (unsigned i = 0; i < words; i++) {
            ps1_mdec_write(ctx, ps1_ram_read32(ctx, addr)); addr = (addr + 4) & 0x1FFFFF;
        }
    } else if (ch == 4 && sync == 1 && !(control & 2)) {
        unsigned blocks = g->dma[ch][1] >> 16, words = g->dma[ch][1] & 0xFFFF;
        if (!blocks || !words || blocks * words > 0x20000) {
            fprintf(stderr, "Invalid PS1 SPU DMA size %08X\n", g->dma[ch][1]); ctx->fault = true; return;
        }
        for (unsigned i = 0; i < blocks * words; i++) {
            unsigned pos = g->spu_pos, next = (pos + 1) & 0x3FFFF;
            if (control & 1) {
                uint32_t data = ps1_ram_read32(ctx, addr);
                g->spu_ram[pos] = (uint16_t)data; g->spu_ram[next] = (uint16_t)(data >> 16);
            } else ps1_ram_write32(ctx, addr, g->spu_ram[pos] | ((uint32_t)g->spu_ram[next] << 16));
            g->spu_pos = (next + 1) & 0x3FFFF; addr = (addr + 4) & 0x1FFFFF;
        }
        g->spu_dma_words += blocks * words;
    } else if (ch == 3 && !sync && !(control & 3)) {
        Ps1Cdrom* cd = &g->cd;
        unsigned words = g->dma[ch][1] & 0xFFFF;
        if (!words || words > cd->remaining / 4) {
            fprintf(stderr, "PS1 CD DMA requested %u words with %u bytes ready\n", words, cd->remaining);
            ctx->fault = true; return;
        }
        for (unsigned i = 0; i < words; i++) {
            const uint8_t* p = cd->data + cd->pos;
            ps1_ram_write32(ctx, addr, p[0] | ((uint32_t)p[1]<<8) | ((uint32_t)p[2]<<16) | ((uint32_t)p[3]<<24));
            cd->pos += 4; cd->remaining -= 4; addr = (addr + 4) & 0x1FFFFF;
        }
    } else if ((ch == 2 && sync <= 1) || (ch == 6 && sync == 0 && !(control & 1))) {
        unsigned words = g->dma[ch][1] & 0xFFFF, blocks = sync ? g->dma[ch][1] >> 16 : 1;
        uint64_t count = (uint64_t)(words ? words : 0x10000) * (blocks ? blocks : 0x10000);
        if (count > 0x100000) { ctx->fault = true; fprintf(stderr, "PS1 DMA transfer exceeds bounded word budget\n"); return; }
        int step = ch == 6 || (control & 2) ? -4 : 4;
        for (uint64_t i = 0; i < count; i++) {
            if (ch == 6) ps1_ram_write32(ctx, addr, i + 1 == count ? 0xFFFFFF : (addr - 4) & 0x1FFFFF);
            else if (control & 1) ps1_gpu_gp0(ctx, ps1_ram_read32(ctx, addr));
            else ps1_ram_write32(ctx, addr, ps1_gpu_read(ctx));
            addr = (addr + step) & 0x1FFFFF;
        }
    } else { g->unsupported_dma++; ctx->fault = true; fprintf(stderr, "Unsupported PS1 DMA channel %u control %08X\n", ch, control); }
    g->dma[ch][0] = addr & 0xFFFFFF;
    g->dma[ch][2] &= ~0x11000000u; ps1_dma_irq(g, ch);
}
/* CD registers are indexed byte ports, not a read/modify/write word. Reading
   the result FIFO consumes it; acknowledging an INT3 can expose an INT2. */
static inline void ps1_cd_irq(Ps1Gpu* g) {
    if (g->cd.irq & g->cd.enable) g->irq_status |= 4;
}
static inline bool ps1_cd_location(Ps1Cdrom* cd) {
    if (cd->count != 3) return false;
    unsigned msf[3];
    for (unsigned i = 0; i < 3; i++) {
        unsigned b = cd->params[i];
        if ((b & 15) > 9 || (b >> 4) > 9) return false;
        msf[i] = (b >> 4) * 10 + (b & 15);
    }
    unsigned frame = (msf[0] * 60 + msf[1]) * 75 + msf[2];
    if (msf[1] >= 60 || msf[2] >= 75 || frame < 150 || frame - 150 >= cd->sectors) return false;
    cd->lba = frame - 150; return true;
}
/* Approximate 60 Hz using the dispatch budget. Keep data-ready separate
   from the command ACK; never overwrite an unread sector or result. */
static inline void ps1_tick(MipsCpuContext* ctx) {
    Ps1Gpu* g = &ctx->ps1_gpu; Ps1Cdrom* cd = &g->cd;
    g->sound.clock += 735;
    if (g->sound.clock >= 100000) { g->sound.clock -= 100000; ps1_spu_sample(g); }
    /* 33.8688 MHz / 60 frames, spread across 100000 device ticks per frame.
       The fractional clock also keeps the /8 source in phase. */
    unsigned sync = g->timer2_mode & 7;
    if (!(g->timer2_mode & 128)) g->timer2_low = false;
    if (sync != 1 && sync != 7) {
        unsigned period = (g->timer2_mode & 0x200) ? 800000 : 100000;
        g->timer2_phase += 564480;
        while (g->timer2_phase >= period) {
            g->timer2_phase -= period;
            g->timer2_count++;
            bool target = g->timer2_count == g->timer2_target, maximum = g->timer2_count == 0xFFFF;
            if (maximum) g->timer2_mode |= 0x1000;
            if (target) {
                g->timer2_mode |= 0x800;
                if (g->timer2_mode & 8) g->timer2_count = 0;
            }
            if (((target && (g->timer2_mode & 16)) || (maximum && (g->timer2_mode & 32))) &&
                (!g->timer2_fired || (g->timer2_mode & 64))) {
                g->timer2_fired = true;
                g->timer2_low = !(g->timer2_mode & 128) || !g->timer2_low;
                if (g->timer2_low) g->irq_status |= 64;
            }
        }
    }
    if (++g->vblank_ticks == 100000) {
        g->vblank_ticks = 0; g->vblanks++; g->irq_status |= 1;
        if (g->pad_running) ps1_pad_poll(ctx);
    }
    if (!cd->reading || cd->irq || cd->ready) return;
    if (cd->delay && --cd->delay) return;
    bool raw = (cd->mode & 0x20) != 0;
    unsigned offset = raw ? 12 : cd->user_offset, size = raw ? 2340 : 2048;
    uint64_t pos = (uint64_t)cd->lba * cd->stride + offset;
    cd->size = 0;
    if (!cd->image || cd->lba >= cd->sectors || offset + size > cd->stride || pos > 0x7FFFFFFF ||
        fseek(cd->image, (long)pos, SEEK_SET) || fread(cd->sector, 1, size, cd->image) != size) {
        fprintf(stderr, "PS1 CD sector %u unavailable (%u bytes)\n", cd->lba, size);
        ctx->fault = true; cd->reading = false; return;
    }
    cd->size = size; cd->lba++; cd->sectors_read++;
    cd->status = 0x22; cd->response = cd->status; cd->ready = true; cd->irq = 1;
    cd->delay = (cd->mode & 0x80) ? 40000 : 80000; ps1_cd_irq(g);
}
/* Approximate two system clocks per retired instruction. A lifted block and
   its single-step fallback must cost the same, including branch delay slots.
   Deliver pending interrupts at the next safe dispatch boundary. */
static inline void ps1_advance(MipsCpuContext* ctx, unsigned instructions) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    g->tick_phase += instructions * 200000u;
    while (g->tick_phase >= 564480 && !ctx->fault) {
        g->tick_phase -= 564480; ps1_tick(ctx);
    }
}
static inline uint8_t ps1_cd_read(MipsCpuContext* ctx, unsigned port) {
    Ps1Cdrom* cd = &ctx->ps1_gpu.cd;
    if (port == 0) return (uint8_t)(cd->index | (!cd->count ? 8 : 0) | (cd->count < 16 ? 16 : 0) | (cd->ready ? 32 : 0) | (cd->remaining ? 64 : 0));
    if (port == 1 && cd->ready) { cd->ready = false; return cd->response; }
    if (port == 2 && cd->remaining) { cd->remaining--; return cd->data[cd->pos++]; }
    if (port == 3) return (uint8_t)(0xE0 | ((cd->index & 1) ? cd->irq : cd->enable));
    return 0;
}
static inline void ps1_cd_write(MipsCpuContext* ctx, unsigned port, uint8_t value) {
    Ps1Gpu* g = &ctx->ps1_gpu; Ps1Cdrom* cd = &g->cd;
    if (!port) { cd->index = value & 3; return; }
    if (cd->index == 1) {
        if (port == 2) cd->enable = value & 31;
        if (port == 3) {
            if (value & 64) cd->count = 0;
            cd->irq &= ~value;
            if (!cd->irq && cd->completion) {
                cd->irq = cd->completion; cd->completion = 0;
                cd->response = cd->status; cd->ready = true;
            }
        }
        ps1_cd_irq(g); return;
    }
    if (cd->index != 0) return;
    if (port == 3) {
        if (!(value & 128)) cd->remaining = 0;
        else if (!cd->remaining && cd->size) {
            /* The drive can produce the next sector while the CPU still has
               trailing ECC bytes in its separate data FIFO. */
            memcpy(cd->data, cd->sector, cd->size); cd->pos = 0; cd->remaining = cd->size;
        }
        return;
    }
    if (port == 2) { if (cd->count < 16) cd->params[cd->count++] = value; return; }
    if (port != 1) return;
    if (cd->irq || cd->ready || !cd->disc) {
        fprintf(stderr, "PS1 CD command %02X with %s\n", value, cd->disc ? "outstanding response" : "no disc image");
        ctx->fault = true; return;
    }
    switch (value) {
        case 0x01: break; /* Getstat */
        case 0x02: /* Setloc */
            if (!ps1_cd_location(cd)) { fprintf(stderr, "Invalid PS1 CD location\n"); ctx->fault = true; return; }
            break;
        case 0x06: case 0x1B: /* ReadN, ReadS */
            cd->reading = true; cd->size = cd->remaining = 0;
            cd->delay = (cd->mode & 0x80) ? 40000 : 80000; break;
        case 0x09: /* Pause */
            cd->reading = false; cd->status = 2; cd->completion = 2; break;
        case 0x0A: /* Init */
            cd->reading = cd->muted = false; cd->size = cd->remaining = 0;
            cd->mode = 0x20; cd->status = 2; cd->completion = 2; break;
        case 0x0B: case 0x0C: cd->muted = value == 0x0B; break;
        case 0x0E: /* Setmode */
            if (cd->count != 1) { fprintf(stderr, "Invalid PS1 CD Setmode parameter count\n"); ctx->fault = true; return; }
            cd->mode = cd->params[0]; break;
        default:
            fprintf(stderr, "Unsupported PS1 CD command %02X (%u parameters)\n", value, cd->count);
            ctx->fault = true; return;
    }
    cd->count = 0; cd->irq = 3; cd->response = cd->status; cd->ready = true;
    ps1_cd_irq(g);
}
static inline uint32_t ps1_io_read32(MipsCpuContext* ctx, uint32_t phys) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    if (phys == 0x1F801040) { g->joy_ready = false; return g->joy_rx; }
    if (phys == 0x1F801044) return 5 | (g->joy_ready ? 2 : 0) | (g->joy_irq ? 512 : 0);
    if (phys == 0x1F801048) return g->joy_mode | ((uint32_t)g->joy_control << 16);
    if (phys == 0x1F80104C) return (uint32_t)g->joy_baud << 16;
    if (phys == 0x1F801120) return g->timer2_count;
    if (phys == 0x1F801124) {
        unsigned mode = g->timer2_mode | (g->timer2_low ? 0 : 0x400); g->timer2_mode &= 0x3FF; return mode;
    }
    if (phys == 0x1F801128) return g->timer2_target;
    if (phys >= 0x1F801C00 && phys <= 0x1F801DFC) {
        unsigned i = (phys & 511) >> 1;
        return g->spu_regs[i] | ((uint32_t)g->spu_regs[i+1] << 16);
    }
    if (phys == 0x1F801810) return ps1_gpu_read(ctx);
    if (phys == 0x1F801814) return ps1_gpu_status(ctx);
    if (phys == 0x1F801824) {
        uint32_t status = 0x80040000u | ((g->mdec_remaining - 1) & 65535);
        if (g->mdec_remaining) status |= 0x20000000;
        if (g->mdec_control & 0x40000000) status |= 0x10000000;
        return status;
    }
    if (phys == 0x1F801070) return g->irq_status;
    if (phys == 0x1F801074) return g->irq_mask;
    if (phys == 0x1F8010F0) return g->dpcr;
    if (phys == 0x1F8010F4) return g->dicr;
    if (phys >= 0x1F801080 && phys < 0x1F8010F0) {
        unsigned ch = (phys - 0x1F801080) / 16, reg = (phys & 15) / 4;
        return reg < 3 ? g->dma[ch][reg] : 0;
    }
    return 0;
}
static inline void ps1_io_write32(MipsCpuContext* ctx, uint32_t phys, uint32_t value) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    if (phys == 0x1F801040) { ps1_joy_tx(ctx, (uint8_t)value); return; }
    if (phys == 0x1F801048) {
        uint16_t control = (uint16_t)(value >> 16);
        if ((control & 0x40) || !(control & 2)) g->joy_step = 0;
        if (control & 0x50) g->joy_irq = false;
        if (control & 0x40) { g->joy_ready = false; g->joy_mode = g->joy_control = g->joy_baud = 0; }
        else { g->joy_mode = (uint16_t)value; g->joy_control = control & 0xFFEF; }
        return;
    }
    if (phys == 0x1F80104C) { g->joy_baud = (uint16_t)(value >> 16); return; }
    if (phys == 0x1F801120) { g->timer2_count = (uint16_t)value; return; }
    if (phys == 0x1F801124) {
        g->timer2_mode = value & 0x3FF; g->timer2_count = 0; g->timer2_phase = 0;
        g->timer2_fired = g->timer2_low = false; return;
    }
    if (phys == 0x1F801128) { g->timer2_target = (uint16_t)value; return; }
    if (phys >= 0x1F801C00 && phys <= 0x1F801DFC) {
        ps1_spu_write(g, phys, (uint16_t)value); ps1_spu_write(g, phys+2, (uint16_t)(value >> 16)); return;
    }
    if (phys == 0x1F801810) { ps1_gpu_gp0(ctx, value); return; }
    if (phys == 0x1F801814) { ps1_gpu_gp1(ctx, value); return; }
    if (phys == 0x1F801820) { ps1_mdec_write(ctx, value); return; }
    if (phys == 0x1F801824) {
        if (value & 0x80000000) g->mdec_remaining = g->mdec_pos = g->mdec_command = 0;
        g->mdec_control = value & 0x60000000; return;
    }
    if (phys == 0x1F801070) { g->irq_status &= value; return; }
    if (phys == 0x1F801074) { g->irq_mask = value & 0x7FF; return; }
    if (phys == 0x1F8010F0) { g->dpcr = value; for (unsigned ch = 0; ch < 7; ch++) ps1_dma_run(ctx, ch); return; }
    if (phys == 0x1F8010F4) {
        g->dicr = (g->dicr & 0x7F000000u & ~(value & 0x7F000000u)) | (value & 0x00FFFFFFu);
        if ((g->dicr & (1u << 15)) || ((g->dicr & (1u << 23)) && ((g->dicr >> 16) & (g->dicr >> 24) & 127))) { g->dicr |= 0x80000000u; g->irq_status |= 8; }
        return;
    }
    if (phys >= 0x1F801080 && phys < 0x1F8010F0) {
        unsigned ch = (phys - 0x1F801080) / 16, reg = (phys & 15) / 4;
        if (reg < 3) { g->dma[ch][reg] = value; if (reg == 2) ps1_dma_run(ctx, ch); }
    }
}
static inline unsigned ps1_gpu_width(MipsCpuContext* ctx) {
    static const unsigned widths[4] = {256,320,512,640};
    return (ctx->ps1_gpu.display_mode & 64) ? 368 : widths[ctx->ps1_gpu.display_mode & 3];
}
static inline unsigned ps1_gpu_height(MipsCpuContext* ctx) {
    return (ctx->ps1_gpu.display_mode & 4) ? 480 : 240;
}
static inline void ps1_gpu_render(MipsCpuContext* ctx, uint32_t* pixels, unsigned width, unsigned height) {
    Ps1Gpu* g = &ctx->ps1_gpu;
    unsigned source_width = ps1_gpu_width(ctx), source_height = ps1_gpu_height(ctx);
    for (unsigned y = 0; y < height; y++) for (unsigned x = 0; x < width; x++) {
        uint32_t color = 0;
        if (!g->display_disabled) {
            unsigned sx = x * source_width / width, sy = (g->display_y + y * source_height / height) & 511;
            if (g->display_mode & 16) {
                unsigned byte = g->display_x * 2 + sx * 3;
                for (unsigned i = 0; i < 3; i++) {
                    unsigned address = (byte + i) & 2047, value = g->vram[sy * 1024 + address / 2];
                    color |= ((value >> ((address & 1) * 8)) & 255) << ((2 - i) * 8);
                }
            } else {
                unsigned value = g->vram[sy * 1024 + ((g->display_x + sx) & 1023)];
                unsigned r = value & 31, green = (value >> 5) & 31, b = (value >> 10) & 31;
                color = ((r * 255 / 31) << 16) | ((green * 255 / 31) << 8) | (b * 255 / 31);
            }
        }
        pixels[y * width + x] = color;
    }
}
static inline int ps1_dump_framebuffer(MipsCpuContext* ctx, const char* path) {
    unsigned width = ps1_gpu_width(ctx), height = ps1_gpu_height(ctx);
    static uint32_t pixels[640 * 480]; ps1_gpu_render(ctx, pixels, width, height);
    FILE* f = fopen(path, "wb"); if (!f) { perror("PS1 framebuffer"); return 1; }
    bool ok = fprintf(f, "P6\n%u %u\n255\n", width, height) > 0;
    for (unsigned i = 0; ok && i < width * height; i++) {
        uint8_t rgb[3] = {(uint8_t)(pixels[i] >> 16), (uint8_t)(pixels[i] >> 8), (uint8_t)pixels[i]};
        ok = fwrite(rgb, 1, 3, f) == 3;
    }
    if (fclose(f)) ok = false;
    return ok ? 0 : 1;
}
'''
