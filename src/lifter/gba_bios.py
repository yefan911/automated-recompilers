"""GBA BIOS asset decoders, preserving byte data on the halfword VRAM bus."""

GBA_BIOS_DATA = r'''
static uint8_t gba_data_read(ArmCpuContext* ctx, uint32_t* src) {
    uint32_t addr = (*src)++, region = addr >> 24;
    bool valid = region == 2 || region == 3 ||
        (region >= 8 && region <= 13 && (addr & 0x1FFFFFFu) < sizeof(gba_rom));
    if (!valid) { ctx->fault = true; return 0; }
    return mem_read8(ctx, addr);
}
static void gba_bios_decode(ArmCpuContext* ctx, unsigned swi) {
    uint32_t src = ctx->r[0], dst = ctx->r[1], header = 0;
    for (unsigned i = 0; i < 4; i++) header |= (uint32_t)gba_data_read(ctx, &src) << (i * 8);
    unsigned size = header >> 8, type = header & 255, region = dst >> 24;
    unsigned available = region == 2 ? 0x40000 - (dst & 0x3FFFF) :
        region == 3 ? 0x8000 - (dst & 0x7FFF) : region == 6 ?
        0x18000 - ((dst & 0x1FFFF) >= 0x18000 ? (dst & 0x1FFFF) - 0x8000 : dst & 0x1FFFF) : 0;
    bool halfword = swi == 0x12 || swi == 0x15 || swi == 0x17 || swi == 0x18 || region == 6;
    bool valid_type = (swi == 0x11 || swi == 0x12) ? type == 0x10 :
        swi == 0x13 ? (type == 0x24 || type == 0x28) :
        (swi == 0x14 || swi == 0x15) ? type == 0x30 :
        swi == 0x18 ? type == 0x81 : type == 0x80;
    if (ctx->fault || !valid_type || size > available || (halfword && (dst & 1)) ||
        (swi == 0x18 && (size & 1))) {
        fprintf(stderr, "Invalid GBA BIOS asset stream for SWI %02X at %08X\n", swi, ctx->r[0]);
        ctx->fault = true; return;
    }
    if (!size) return;
    uint8_t* output = (uint8_t*)malloc(size);
    if (!output) { ctx->fault = true; return; }
    unsigned pos = 0;
    if (swi == 0x11 || swi == 0x12) {
        while (pos < size && !ctx->fault) {
            unsigned flags = gba_data_read(ctx, &src);
            for (unsigned mask = 128; mask && pos < size && !ctx->fault; mask >>= 1) {
                if (flags & mask) {
                    unsigned a = gba_data_read(ctx, &src), b = gba_data_read(ctx, &src);
                    unsigned count = (a >> 4) + 3, distance = ((a & 15) << 8 | b) + 1;
                    if (distance > pos) { ctx->fault = true; break; }
                    while (count-- && pos < size) { output[pos] = output[pos - distance]; pos++; }
                } else output[pos++] = gba_data_read(ctx, &src);
            }
        }
    } else if (swi == 0x14 || swi == 0x15) {
        while (pos < size && !ctx->fault) {
            unsigned control = gba_data_read(ctx, &src), count = (control & 127) + ((control & 128) ? 3 : 1);
            if (control & 128) {
                uint8_t value = gba_data_read(ctx, &src);
                while (count-- && pos < size) output[pos++] = value;
            } else while (count-- && pos < size) output[pos++] = gba_data_read(ctx, &src);
        }
    } else if (swi == 0x13) {
        uint32_t table_size_addr = src, tree_bytes = ((unsigned)gba_data_read(ctx, &src) + 1) * 2;
        uint32_t root = src, tree_end = root + tree_bytes, node = root;
        src = tree_end;
        uint32_t bits = 0; unsigned remaining = 0, nibble = 0;
        while (pos < size && !ctx->fault) {
            if (!remaining) {
                bits = 0; for (unsigned i = 0; i < 4; i++) bits |= (uint32_t)gba_data_read(ctx, &src) << (i * 8);
                remaining = 32;
            }
            unsigned branch = bits >> 31; bits <<= 1; remaining--;
            uint32_t cursor = node;
            unsigned info = gba_data_read(ctx, &cursor);
            uint32_t child = (node & ~1u) + ((info & 63) + 1) * 2 + branch;
            if (child < root || child >= tree_end) { ctx->fault = true; break; }
            if (info & (branch ? 64 : 128)) {
                cursor = child; unsigned value = gba_data_read(ctx, &cursor);
                if (type == 0x28) output[pos++] = (uint8_t)value;
                else {
                    if (!nibble) output[pos] = (uint8_t)(value & 15);
                    else output[pos++] |= (uint8_t)((value & 15) << 4);
                    nibble ^= 1;
                }
                node = root;
            } else node = child;
        }
    } else if (swi == 0x18) {
        uint16_t sum = 0;
        while (pos < size && !ctx->fault) {
            unsigned lo = gba_data_read(ctx, &src), hi = gba_data_read(ctx, &src);
            sum = (uint16_t)(sum + lo + (hi << 8));
            output[pos++] = (uint8_t)sum; output[pos++] = (uint8_t)(sum >> 8);
        }
    } else {
        uint8_t sum = 0;
        while (pos < size && !ctx->fault) { sum = (uint8_t)(sum + gba_data_read(ctx, &src)); output[pos++] = sum; }
    }
    if (!ctx->fault) {
        if (halfword) {
            for (pos = 0; pos + 1 < size; pos += 2)
                mem_write16(ctx, dst + pos, output[pos] | ((uint16_t)output[pos + 1] << 8));
            if (size & 1) mem_write16(ctx, dst + size - 1, output[size - 1]);
        } else for (pos = 0; pos < size; pos++) mem_write8(ctx, dst + pos, output[pos]);
    } else fprintf(stderr, "Malformed GBA BIOS asset stream for SWI %02X\n", swi);
    free(output);
}
'''
