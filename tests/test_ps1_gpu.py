"""Execute PS1 GPU packets/DMA and prove VRAM/scanout bytes in native C."""

import subprocess
import struct

from src.lifter.ps1_runtime import PS1_GPU, PS1_GPU_TYPES


HEADER = r'''
#define _CRT_SECURE_NO_WARNINGS
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
''' + PS1_GPU_TYPES + r'''
typedef struct { uint8_t rdram[0x800000]; uint32_t r[32],cop0[32],hi,lo,controller_state; bool fault; Ps1Gpu ps1_gpu; } MipsCpuContext;
#define CHECK(e) do { if (!(e)) { fprintf(stderr,"Check failed at line %d: %s\n",__LINE__,#e); return 1; } } while (0)
''' + PS1_GPU


def test_ps1_vram_upload_readback_wrap_and_odd_pixel(run_native):
    run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; ps1_gpu_reset(&cpu);
    ps1_gpu_gp0(&cpu,0xA0000000); ps1_gpu_gp0(&cpu,0x01FF03FF); ps1_gpu_gp0(&cpu,0x00020003);
    ps1_gpu_gp0(&cpu,0x03E0001F); ps1_gpu_gp0(&cpu,0x12347C00); ps1_gpu_gp0(&cpu,0x56789ABC);
    CHECK(cpu.ps1_gpu.vram[511*1024+1023]==0x001F);
    CHECK(cpu.ps1_gpu.vram[511*1024]==0x03E0 && cpu.ps1_gpu.vram[511*1024+1]==0x7C00);
    CHECK(cpu.ps1_gpu.vram[1023]==0x1234 && cpu.ps1_gpu.vram[0]==0x9ABC && cpu.ps1_gpu.vram[1]==0x5678);
    CHECK(!cpu.ps1_gpu.transfer_remaining);
    ps1_gpu_gp0(&cpu,0xC0000000); ps1_gpu_gp0(&cpu,0x01FF03FF); ps1_gpu_gp0(&cpu,0x00020003);
    CHECK(ps1_gpu_status(&cpu)&(1u<<27));
    CHECK(ps1_gpu_read(&cpu)==0x03E0001F && ps1_gpu_read(&cpu)==0x12347C00 && ps1_gpu_read(&cpu)==0x56789ABC);
    CHECK(!(ps1_gpu_status(&cpu)&(1u<<27)));
    ps1_gpu_gp0(&cpu,0xA0000000); ps1_gpu_gp0(&cpu,10); ps1_gpu_gp0(&cpu,0x00010003);
    ps1_gpu_gp0(&cpu,0x22221111); ps1_gpu_gp0(&cpu,0xFFFF3333);
    CHECK(cpu.ps1_gpu.vram[10]==0x1111 && cpu.ps1_gpu.vram[12]==0x3333 && cpu.ps1_gpu.vram[13]==0);
    CHECK(!cpu.fault); return 0;
}
''')


def test_ps1_fill_alignment_copy_mask_and_readback_state(run_native):
    run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; ps1_gpu_reset(&cpu);
    ps1_gpu_gp0(&cpu,0x020000FF); ps1_gpu_gp0(&cpu,19); ps1_gpu_gp0(&cpu,0x00010001);
    CHECK(cpu.ps1_gpu.vram[15]==0 && cpu.ps1_gpu.vram[16]==31 && cpu.ps1_gpu.vram[31]==31 && cpu.ps1_gpu.vram[32]==0);
    ps1_gpu_gp0(&cpu,0xE6000001); /* force mask bit. */
    ps1_gpu_gp0(&cpu,0x80000000); ps1_gpu_gp0(&cpu,16); ps1_gpu_gp0(&cpu,32); ps1_gpu_gp0(&cpu,0x00010002);
    CHECK(cpu.ps1_gpu.vram[32]==0x801F && cpu.ps1_gpu.vram[33]==0x801F);
    ps1_gpu_gp0(&cpu,0xE6000002); /* do not overwrite mask-protected pixel. */
    ps1_gpu_gp0(&cpu,0xA0000000); ps1_gpu_gp0(&cpu,32); ps1_gpu_gp0(&cpu,0x00010001); ps1_gpu_gp0(&cpu,0x03E0);
    CHECK(cpu.ps1_gpu.vram[32]==0x801F);
    ps1_gpu_gp0(&cpu,0xE5000000|2047|(2046u<<11)); ps1_gpu_gp1(&cpu,0x10000005);
    CHECK(ps1_gpu_read(&cpu)==(2047|(2046u<<11)));
    ps1_gpu_gp0(&cpu,0x1F000000); CHECK(ps1_gpu_status(&cpu)&(1u<<24));
    ps1_gpu_gp1(&cpu,0x02000000); CHECK(!(ps1_gpu_status(&cpu)&(1u<<24)));
    CHECK(ps1_io_read32(&cpu,0x1F801070)&2); /* GPU acknowledge does not clear CPU I_STAT latch. */
    ps1_io_write32(&cpu,0x1F801070,~2u); CHECK(!(ps1_io_read32(&cpu,0x1F801070)&2));
    CHECK(!cpu.fault); return 0;
}
''')


def test_ps1_flat_polygons_rectangles_offsets_and_lines(run_native):
    run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; ps1_gpu_reset(&cpu);
    ps1_gpu_gp0(&cpu,0xE3000000); ps1_gpu_gp0(&cpu,0xE4000000|63|(63u<<10));
    ps1_gpu_gp0(&cpu,0x200000FF); ps1_gpu_gp0(&cpu,0x00040004); ps1_gpu_gp0(&cpu,0x00040010); ps1_gpu_gp0(&cpu,0x00100004);
    CHECK(cpu.ps1_gpu.vram[8*1024+8]==31 && cpu.ps1_gpu.vram[20*1024+20]==0);
    ps1_gpu_gp0(&cpu,0xE5000000|2|(3u<<11));
    ps1_gpu_gp0(&cpu,0x6000FF00); ps1_gpu_gp0(&cpu,0x00140014); ps1_gpu_gp0(&cpu,0x00020003);
    CHECK(cpu.ps1_gpu.vram[23*1024+22]==0x03E0 && cpu.ps1_gpu.vram[24*1024+24]==0x03E0);
    CHECK(cpu.ps1_gpu.vram[23*1024+21]==0);
    ps1_gpu_gp0(&cpu,0xE5000000);
    ps1_gpu_gp0(&cpu,0x48FF0000); ps1_gpu_gp0(&cpu,0x00200020); ps1_gpu_gp0(&cpu,0x00200024);
    ps1_gpu_gp0(&cpu,0x00240024); ps1_gpu_gp0(&cpu,0x50005000);
    CHECK(cpu.ps1_gpu.vram[32*1024+34]==0x7C00 && cpu.ps1_gpu.vram[34*1024+36]==0x7C00);
    CHECK(!cpu.ps1_gpu.polyline_mode && !cpu.fault); return 0;
}
''')


def test_ps1_gpu_block_linked_list_dma_and_otc(run_native):
    run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; ps1_gpu_reset(&cpu);
    ps1_io_write32(&cpu,0x1F8010F0,8u<<8|8u<<24);
    ps1_ram_write32(&cpu,0x100,0x0200FF00); ps1_ram_write32(&cpu,0x104,0); ps1_ram_write32(&cpu,0x108,0x00010010);
    ps1_io_write32(&cpu,0x1F8010A0,0x100); ps1_io_write32(&cpu,0x1F8010A4,0x00010003);
    ps1_io_write32(&cpu,0x1F8010A8,0x01000201);
    CHECK(cpu.ps1_gpu.vram[0]==0x03E0 && !(ps1_io_read32(&cpu,0x1F8010A8)&0x01000000));
    ps1_ram_write32(&cpu,0x200,0x03800000); /* 3 words, end bit set. */
    ps1_ram_write32(&cpu,0x204,0x02FF0000); ps1_ram_write32(&cpu,0x208,0x00010000); ps1_ram_write32(&cpu,0x20C,0x00010010);
    ps1_io_write32(&cpu,0x1F8010A0,0x200); ps1_io_write32(&cpu,0x1F8010A8,0x01000401);
    CHECK(cpu.ps1_gpu.vram[1024]==0x7C00);
    ps1_gpu_gp0(&cpu,0xC0000000); ps1_gpu_gp0(&cpu,0); ps1_gpu_gp0(&cpu,0x00010002);
    ps1_io_write32(&cpu,0x1F8010A0,0x300); ps1_io_write32(&cpu,0x1F8010A4,0x00010001); ps1_io_write32(&cpu,0x1F8010A8,0x01000200);
    CHECK(ps1_ram_read32(&cpu,0x300)==0x03E003E0);
    ps1_io_write32(&cpu,0x1F8010E0,0x400); ps1_io_write32(&cpu,0x1F8010E4,3); ps1_io_write32(&cpu,0x1F8010E8,0x11000002);
    CHECK(ps1_ram_read32(&cpu,0x400)==0x3FC && ps1_ram_read32(&cpu,0x3FC)==0x3F8 && ps1_ram_read32(&cpu,0x3F8)==0xFFFFFF);
    CHECK(!cpu.fault); return 0;
}
''')


def test_ps1_scanout_15bit_24bit_display_start_and_blank(run_native):
    run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; static uint32_t pixels[320*240]; ps1_gpu_reset(&cpu);
    cpu.ps1_gpu.vram[0]=0x1F; ps1_gpu_gp1(&cpu,0x08000001);
    ps1_gpu_render(&cpu,pixels,320,240); CHECK(pixels[0]==0);
    ps1_gpu_gp1(&cpu,0x03000000); ps1_gpu_render(&cpu,pixels,320,240); CHECK(pixels[0]==0xFF0000);
    ps1_gpu_gp1(&cpu,0x05000001); cpu.ps1_gpu.vram[1]=0x03E0;
    ps1_gpu_render(&cpu,pixels,320,240); CHECK(pixels[0]==0x00FF00);
    ps1_gpu_gp1(&cpu,0x08000011); /* 24-bit pixels occupy packed little-endian VRAM bytes. */
    cpu.ps1_gpu.vram[1]=0x3412; cpu.ps1_gpu.vram[2]=0x7856; cpu.ps1_gpu.vram[3]=0xBC9A;
    ps1_gpu_render(&cpu,pixels,320,240); CHECK(pixels[0]==0x123456 && pixels[1]==0x789ABC);
    CHECK(ps1_gpu_width(&cpu)==320 && ps1_gpu_height(&cpu)==240 && !cpu.fault);
    return 0;
}
''')


def test_ps1_dma_linked_list_cycle_fails_with_bounded_work(run_native):
    result=run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; ps1_gpu_reset(&cpu);
    ps1_io_write32(&cpu,0x1F8010F0,8u<<8);
    ps1_ram_write32(&cpu,0x200,0x00000200); /* Empty self-referential DMA node. */
    ps1_io_write32(&cpu,0x1F8010A0,0x200); ps1_io_write32(&cpu,0x1F8010A8,0x01000401);
    CHECK(cpu.fault && !(ps1_io_read32(&cpu,0x1F8010A8)&0x01000000));
    return 0;
}
''')
    assert "PS1 GPU DMA linked list exceeded bounded transfer budget" in result.stderr


def test_ps1_bios_critical_section_syscalls_and_unknown_failure(run_native):
    result=run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; ps1_gpu_reset(&cpu);
    cpu.cop0[12]=0x10900401; cpu.r[4]=1;
    CHECK(ps1_bios_syscall(&cpu,0x80085544));
    CHECK(cpu.cop0[12]==0x10900000 && cpu.r[2]==1);
    CHECK(ps1_bios_syscall(&cpu,0x80085544) && cpu.r[2]==0);
    cpu.r[2]=0xAABBCCDD; cpu.r[4]=2;
    CHECK(ps1_bios_syscall(&cpu,0x80085554));
    CHECK(cpu.cop0[12]==0x10900401 && cpu.r[2]==0xAABBCCDD);
    cpu.cop0[12]=0x10900400; cpu.r[4]=1;
    CHECK(ps1_bios_syscall(&cpu,0x80085544) && cpu.r[2]==0 && cpu.cop0[12]==0x10900000);
    cpu.r[4]=3;
    CHECK(!ps1_bios_syscall(&cpu,0x80085554) && cpu.fault && cpu.ps1_gpu.unsupported_syscalls==1);
    return 0;
}
''')
    assert "Unsupported PS1 BIOS syscall service 00000003" in result.stderr


def test_ps1_textured_rectangles_clut_window_flip_and_blend(run_native):
    run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; Ps1Gpu* g = &cpu.ps1_gpu;
    ps1_gpu_gp0(&cpu,0xE4000000|63|(63u<<10));
    ps1_gpu_gp0(&cpu,0xE1000001); /* 4-bit page starts at x=64 */
    g->vram[64]=0x3210; g->vram[512+1]=31; g->vram[512+2]=0x83E0; g->vram[512+3]=0x7C00;
    g->vram[0]=g->vram[1]=g->vram[2]=2;
    ps1_gpu_gp0(&cpu,0x67000000); ps1_gpu_gp0(&cpu,0); ps1_gpu_gp0(&cpu,32u<<16); ps1_gpu_gp0(&cpu,0x10004);
    CHECK(g->vram[0]==2 && g->vram[1]==31 && g->vram[2]==0x81E1 && g->vram[3]==0x7C00);
    ps1_gpu_gp0(&cpu,0xE1001081); /* flipped 8-bit, replace U bit 3 */
    ps1_gpu_gp0(&cpu,0xE2000401); g->vram[68]=0xFE01; g->vram[512+254]=0x7C00;
    ps1_gpu_gp0(&cpu,0x7C408080); ps1_gpu_gp0(&cpu,0x10000); ps1_gpu_gp0(&cpu,(32u<<16)|1);
    CHECK(g->vram[1024]==0x3C00 && g->vram[1025]==31 && !g->packet_count && !cpu.fault);
    return 0;
}
''')


def test_ps1_raw_texture_quad_page_and_uv_interpolation(run_native):
    run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; Ps1Gpu* g = &cpu.ps1_gpu;
    uint32_t words[]={0xE400FFFF,0x2D000000,0,0,4,0x01100004,0x40000,0x400,0x40004,0x404};
    g->vram[257*1024+1]=31; g->vram[259*1024+3]=0x7C00;
    for(unsigned i=0;i<sizeof(words)/sizeof(words[0]);i++) ps1_gpu_gp0(&cpu,words[i]);
    CHECK(g->vram[1025]==31 && g->vram[3*1024+3]==0x7C00);
    CHECK((ps1_gpu_status(&cpu)&511)==0x110 && !cpu.fault && !g->packet_count);
    return 0;
}
''')


def test_ps1_unsupported_gpu_packets_fail_explicitly_and_preserve_framing(run_native):
    result=run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; ps1_gpu_reset(&cpu);
    ps1_gpu_gp0(&cpu,0x500000FF); ps1_gpu_gp0(&cpu,0); ps1_gpu_gp0(&cpu,0); ps1_gpu_gp0(&cpu,0x00010001);
    CHECK(cpu.fault && cpu.ps1_gpu.unsupported_commands==1 && !cpu.ps1_gpu.packet_count);
    ps1_gpu_gp0(&cpu,0x020000FF); ps1_gpu_gp0(&cpu,0); ps1_gpu_gp0(&cpu,0x00010001);
    CHECK(cpu.ps1_gpu.vram[0]==31);
    return 0;
}
''')
    assert "Unsupported PS1 GPU GP0 command 50" in result.stderr


def test_ps1_bios_event_polling_lifetime_and_callback_failure(run_native):
    result = run_native(HEADER + r'''
static MipsCpuContext cpu;
static uint32_t event_call(unsigned fn, uint32_t arg) {
    cpu.r[9] = fn; cpu.r[4] = arg; cpu.r[31] = 0x80010000;
    ps1_bios_call(&cpu, 0xB0); return cpu.r[2];
}
int main(void) {
    cpu.r[5] = 2; cpu.r[6] = 0x2000;
    uint32_t id = event_call(8, 0xF2000002);
    CHECK(id == 0xF1000000 && event_call(12, id) == 1);
    event_call(7, 0xF2000001); CHECK(!event_call(11, id));
    event_call(7, 0xF2000002); CHECK(event_call(11, id) && !event_call(11, id));
    CHECK(event_call(13, id)); event_call(7, 0xF2000002); CHECK(!event_call(11, id));
    CHECK(event_call(9, id) && !event_call(12, id) && !cpu.fault);
    cpu.r[6] = 0x1000; cpu.r[7] = 0x80015000;
    CHECK(event_call(8, 0xF0000010) == id && event_call(12, id));
    event_call(7, 0xF0000010); CHECK(cpu.fault && cpu.ps1_gpu.unsupported_syscalls == 1);
    return 0;
}
''')
    assert 'event callback 80015000 unavailable' in result.stderr


def test_ps1_counter_interrupt_chain_callback_and_context_restore(run_native):
    run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; Ps1Gpu* g=&cpu.ps1_gpu;
    cpu.r[9]=2; cpu.r[4]=1; cpu.r[5]=0x100; ps1_bios_call(&cpu,0xC0);
    ps1_ram_write32(&cpu,0x104,0x80012000); ps1_ram_write32(&cpu,0x108,0x80011000);
    cpu.r[9]=8; cpu.r[4]=0xF2000002; cpu.r[5]=2; cpu.r[6]=0x1000; cpu.r[7]=0x80013000;
    ps1_bios_call(&cpu,0xB0); cpu.r[4]=cpu.r[2]; cpu.r[9]=12; ps1_bios_call(&cpu,0xB0);
    g->exception_hook=0x200; ps1_ram_write32(&cpu,0x200,0x80014000); ps1_ram_write32(&cpu,0x204,0x801F0000);
    cpu.cop0[12]=0x401; cpu.r[31]=42; cpu.r[29]=84; cpu.hi=99; g->irq_mask=64; g->counter_ack[2]=1;
    ps1_io_write32(&cpu,0x1F801128,42336); ps1_io_write32(&cpu,0x1F801124,0x258);
    for(unsigned i=0;i<59999;i++) ps1_tick(&cpu);
    CHECK(!g->irq_status && g->timer2_count==42335); ps1_tick(&cpu);
    CHECK(g->irq_status==64 && !g->timer2_count && (ps1_io_read32(&cpu,0x1F801124)&0x800));
    CHECK(!(ps1_io_read32(&cpu,0x1F801124)&0x800));
    CHECK(ps1_interrupt(&cpu,0x80010000)==0x80011000 && cpu.r[31]==PS1_CHAIN_RETURN);
    CHECK(ps1_interrupt(&cpu,0x80011004)==0x80011004);
    cpu.r[2]=1; CHECK(ps1_interrupt(&cpu,cpu.r[31])==0x80012000);
    CHECK(ps1_interrupt(&cpu,cpu.r[31])==0x80013000 && !g->irq_status);
    CHECK(ps1_interrupt(&cpu,cpu.r[31])==0x80014000 && cpu.r[29]==0x801F0000);
    cpu.hi=123; cpu.r[9]=0x17; CHECK(ps1_bios_call(&cpu,0xB0)==0x80010000);
    CHECK(cpu.r[31]==42 && cpu.r[29]==84 && cpu.hi==99 && cpu.cop0[12]==0x401 && !g->interrupted.active);
    cpu.r[9]=3; cpu.r[4]=1; cpu.r[5]=0x100; ps1_bios_call(&cpu,0xC0);
    CHECK(!g->irq_chain[1] && !cpu.fault); return 0;
}
''')


def test_ps1_instruction_timing_matches_single_steps_and_blocks(run_native):
    run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext a,b;
    for (unsigned i=0;i<282240;i++) ps1_advance(&a,1);
    for (unsigned i=0;i<20160;i++) { ps1_advance(&b,8); ps1_advance(&b,6); }
    CHECK(a.ps1_gpu.vblanks==1 && a.ps1_gpu.sound.samples==735 && a.ps1_gpu.irq_status==1);
    CHECK(b.ps1_gpu.vblanks==1 && b.ps1_gpu.sound.samples==735 && b.ps1_gpu.irq_status==1);
    CHECK(a.ps1_gpu.timer2_count==(564480&65535) && b.ps1_gpu.timer2_count==a.ps1_gpu.timer2_count);
    return 0;
}
''')


def test_ps1_pad_serial_and_vblank_update(run_native):
    run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; Ps1Gpu* g=&cpu.ps1_gpu;
    cpu.r[9]=0x12; cpu.r[4]=0x801FFFFC; cpu.r[5]=4; cpu.r[6]=0x200; cpu.r[7]=4;
    ps1_bios_call(&cpu,0xB0); cpu.r[9]=0x13; ps1_bios_call(&cpu,0xB0);
    cpu.controller_state=0x21; g->vblank_ticks=99999; ps1_tick(&cpu);
    CHECK((g->irq_status&1) && ps1_ram_read32(&cpu,0x1FFFFC)==0xBFDF4100 && cpu.rdram[512]==255);
    ps1_io_write32(&cpu,0x1F801048,0x10020000);
    uint8_t tx[]={1,0x42,0,0,0}, rx[]={0xFF,0x41,0x5A,0xDF,0xBF};
    for(unsigned i=0;i<5;i++) {
        ps1_io_write32(&cpu,0x1F801040,tx[i]); CHECK(ps1_io_read32(&cpu,0x1F801044)&2);
        CHECK(ps1_io_read32(&cpu,0x1F801040)==rx[i] && !(ps1_io_read32(&cpu,0x1F801044)&2));
    }
    CHECK((g->irq_status&128) && !cpu.fault);
    cpu.r[9]=0x12; cpu.r[5]=5; ps1_bios_call(&cpu,0xB0);
    CHECK(cpu.fault && ps1_ram_read32(&cpu,0x1FFFFC)==0xBFDF4100); return 0;
}
''')


def test_ps1_cd_indexed_ack_sector_dma_and_eof(run_native):
    result = run_native(HEADER + r'''
static MipsCpuContext cpu;
static void ack(void) {
    ps1_cd_read(&cpu,1); ps1_cd_write(&cpu,0,1); ps1_cd_write(&cpu,3,7); ps1_cd_write(&cpu,0,0);
}
int main(void) {
    Ps1Gpu* g=&cpu.ps1_gpu; Ps1Cdrom* cd=&g->cd;
    cd->image=tmpfile(); CHECK(cd->image); cd->stride=2352; cd->sectors=2;
    for(int n=0;n<4704;n++) CHECK(fputc(n&255,cd->image)!=EOF);
    cd->disc=true; cd->enable=31; cd->status=2;
    ps1_cd_write(&cpu,1,10); CHECK(cd->irq==3 && (g->irq_status&4)); ack();
    CHECK(cd->irq==2 && cd->ready); ack(); CHECK(!cd->irq);
    ps1_cd_write(&cpu,2,0); ps1_cd_write(&cpu,2,2); ps1_cd_write(&cpu,2,0);
    ps1_cd_write(&cpu,1,2); ack(); ps1_cd_write(&cpu,1,6); ack();
    g->dpcr=8u<<12;
    for(unsigned i=0;i<2;i++) {
        cd->delay=2; ps1_tick(&cpu); CHECK(!cd->irq); ps1_tick(&cpu); CHECK(cd->irq==1); ack();
        ps1_cd_write(&cpu,3,0); ps1_cd_write(&cpu,3,128);
        CHECK(cd->remaining==2340 && (ps1_cd_read(&cpu,0)&64));
        ps1_io_write32(&cpu,0x1F8010B0,0x1FFFFC); ps1_io_write32(&cpu,0x1F8010B4,512);
        ps1_io_write32(&cpu,0x1F8010B8,0x11000000);
        CHECK(cd->remaining==292 && ps1_ram_read32(&cpu,0)==(i ? 0x43424140 : 0x13121110));
    }
    CHECK(!cpu.fault && cd->sectors_read==2); cd->delay=1; ps1_tick(&cpu);
    CHECK(cpu.fault && !cd->reading && !cd->size); fclose(cd->image); return 0;
}
''')
    assert 'PS1 CD sector 2 unavailable' in result.stderr


def test_ps1_spu_transfer_latch_wrap_and_dma_limits(run_native):
    result = run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; Ps1Gpu* g=&cpu.ps1_gpu; g->dpcr=8u<<16;
    ps1_spu_write(g,0x1F801DA6,0xFFFF); ps1_spu_write(g,0x1F801DA8,0x1234);
    ps1_ram_write32(&cpu,0x100,0x56789ABC); ps1_ram_write32(&cpu,0x104,0xFEDCBA98);
    ps1_io_write32(&cpu,0x1F8010C0,0x100); ps1_io_write32(&cpu,0x1F8010C4,0x10002);
    ps1_io_write32(&cpu,0x1F8010C8,0x01000201);
    CHECK(g->spu_pos==1 && g->spu_ram[0]==0xFEDC && g->spu_ram[0x3FFFC]==0x1234);
    CHECK((ps1_io_read32(&cpu,0x1F801DA4)>>16)==0xFFFF);
    ps1_spu_write(g,0x1F801DA6,0xFFFF); ps1_io_write32(&cpu,0x1F8010C8,0x01000200);
    CHECK(ps1_ram_read32(&cpu,0x108)==0x9ABC1234 && g->spu_dma_words==4 && !cpu.fault);
    ps1_io_write32(&cpu,0x1F8010C4,0xFFFFFFFF); ps1_io_write32(&cpu,0x1F8010C8,0x01000201);
    CHECK(cpu.fault && g->spu_dma_words==4); return 0;
}
''')
    assert 'Invalid PS1 SPU DMA size' in result.stderr


def test_ps1_spu_adpcm_pitch_stereo_loop_key_off_and_mute(run_native):
    run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; Ps1Gpu* g=&cpu.ps1_gpu; Ps1Audio* audio=&g->sound;
    ps1_spu_write(g,0x1F801DAA,0xC000);
    ps1_io_write32(&cpu,0x1F801D80,0x3FFF3FFF);
    ps1_io_write32(&cpu,0x1F801C00,0x20003FFF);
    ps1_io_write32(&cpu,0x1F801C04,0xFFFF0800); /* last block, half pitch */
    ps1_spu_write(g,0x1F801C08,15);
    g->spu_ram[0x3FFF8]=0x0700; g->spu_ram[0x3FFF9]=0xFF81;
    ps1_spu_write(g,0x1F801D88,1); ps1_spu_sample(g);
    CHECK(audio->voices[0].pcm[0]==4096 && audio->voices[0].pcm[1]==-32768);
    CHECK(audio->audio_buffer[0]>audio->audio_buffer[1] && audio->audio_buffer[1]>0);
    ps1_spu_sample(g); ps1_spu_sample(g);
    CHECK(audio->audio_buffer[2]>0 && audio->audio_buffer[4]<0);
    for(unsigned i=3;i<57;i++) ps1_spu_sample(g);
    CHECK((g->spu_regs[0x19C/2]&1) && g->spu_regs[7]==0xFFFE && audio->audio_buffer[112]>0);
    ps1_spu_write(g,0x1F801DAA,0x8000); ps1_spu_sample(g);
    CHECK(!audio->audio_buffer[114] && !audio->audio_buffer[115]);
    ps1_spu_write(g,0x1F801D8C,1);
    for(unsigned i=0;i<4;i++) ps1_spu_sample(g);
    CHECK(!audio->voices[0].stage && !g->spu_regs[6]); return 0;
}
''')


def test_ps1_mdec_tables_mixed_cpu_dma_reset_and_decode_failure(run_native):
    result = run_native(HEADER + r'''
int main(void) {
    static MipsCpuContext cpu; Ps1Gpu* g=&cpu.ps1_gpu;
    ps1_io_write32(&cpu,0x1F801824,0x60000000); g->dpcr=8;
    ps1_io_write32(&cpu,0x1F801820,0x40000001);
    CHECK(ps1_io_read32(&cpu,0x1F801824)==0xB004001F);
    ps1_io_write32(&cpu,0x1F801820,0x04030201);
    ps1_ram_write32(&cpu,0x178,0xFFFEFDFC);
    ps1_io_write32(&cpu,0x1F801080,0x100); ps1_io_write32(&cpu,0x1F801084,0x1001F);
    ps1_io_write32(&cpu,0x1F801088,0x01000201);
    CHECK(g->quant[0]==1 && g->quant[3]==4 && g->quant[127]==255 && !g->mdec_remaining);
    CHECK(g->dma[0][0]==0x17C && !(g->dma[0][2]&0x01000000));
    ps1_io_write32(&cpu,0x1F801820,0x60000000); ps1_io_write32(&cpu,0x1F801820,0x80007FFF);
    CHECK(g->scale[0]==32767 && g->scale[1]==-32768);
    ps1_io_write32(&cpu,0x1F801824,0x80000000);
    CHECK(!cpu.fault && ps1_io_read32(&cpu,0x1F801824)==0x8004FFFF);
    ps1_io_write32(&cpu,0x1F801820,0x38000020); CHECK(cpu.fault); return 0;
}
''')
    assert 'Unsupported PS1 MDEC command 38000020' in result.stderr


def test_ps1_bios_vectors_guest_override_and_bounds(run_native, tmp_path):
    from src.core.create_test_rom import create_ps1_test_rom
    from src.lifter.mips_lifter import lift_mips_rom_to_c
    path = tmp_path / 'bios.exe'
    create_ps1_test_rom(str(path))
    source = lift_mips_rom_to_c(str(path), max_blocks=10).split('/* Main Entry & Win32 Presentation HAL */', 1)[0]
    result = run_native(source + r'''
#define CHECK(x) do { if (!(x)) return __LINE__; } while (0)
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    cpu.r[31]=0x80010200; cpu.r[9]=0x19; cpu.r[4]=0x80004000;
    CHECK(recomp_mips_dispatch(&cpu,0x800000B0)==cpu.r[31] && cpu.ps1_gpu.exception_hook==cpu.r[4]);
    cpu.r[9]=0x18; CHECK(recomp_mips_dispatch(&cpu,0xB0)==cpu.r[31] && !cpu.ps1_gpu.exception_hook);
    cpu.r[9]=0x5B; cpu.r[4]=0;
    CHECK(recomp_mips_dispatch(&cpu,0xB0)==cpu.r[31] && cpu.r[2]==1 && !cpu.ps1_gpu.pad_ack);
    cpu.r[9]=10; cpu.r[4]=3; cpu.r[5]=0;
    CHECK(recomp_mips_dispatch(&cpu,0xC0)==cpu.r[31] && cpu.r[2]==1 && !cpu.ps1_gpu.counter_ack[3]);
    cpu.r[9]=0x35; cpu.r[4]=1; cpu.r[5]=0x801FFFFF; cpu.r[6]=2;
    CHECK(recomp_mips_dispatch(&cpu,0xB0)==cpu.r[31] && cpu.r[2]==0xFFFFFFFF);
    cpu.r[9]=3; cpu.r[6]=1; cpu.rdram[0x1FFFFF]='Z';
    CHECK(recomp_mips_dispatch(&cpu,0xA0)==cpu.r[31] && cpu.r[2]==1);
    cpu.r[9]=0x49; cpu.r[4]=0xE1000007;
    CHECK(recomp_mips_dispatch(&cpu,0xA0)==cpu.r[31] && cpu.ps1_gpu.draw_mode==7);
    mips_write32(&cpu,0xB0,0x2402002A);
    cpu.r[9]=0xFF; CHECK(recomp_mips_dispatch(&cpu,0xB0)==0xB4 && cpu.r[2]==42 && !cpu.fault);
    CHECK(!recomp_mips_dispatch(&cpu,0xA0) && cpu.fault && cpu.ps1_gpu.unsupported_syscalls==1);
    return 0;
}
''')
    assert result.stdout == 'Z'
    assert 'Unsupported PS1 BIOS A0(FF)' in result.stderr


def test_ps1_native_homebrew_executes_gpu_and_memory(build_native,tmp_path):
    from src.core.create_test_rom import create_ps1_test_rom
    from src.lifter.mips_lifter import lift_mips_rom_to_c
    path=tmp_path/"hello_ps1.exe"
    create_ps1_test_rom(str(path))
    source=lift_mips_rom_to_c(str(path),max_blocks=100)
    assert "ps1_gpu_render" in source
    executable=build_native(source,host_window=True)
    image=tmp_path/"ps1.ppm"
    result=subprocess.run([str(executable),"--headless","--frames","1","--framebuffer",str(image)],capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stdout+result.stderr
    data=image.read_bytes()
    header,pixels=data.split(b"\n255\n",1)
    assert header==b"P6\n320 240"
    assert pixels[:3]==bytes.fromhex("FF0000")
    assert pixels[319*3:320*3]==bytes.fromhex("00FF00")
    assert pixels[239*320*3:239*320*3+3]==bytes.fromhex("0000FF")
    source=source.split("static MipsCpuContext s_ctx;",1)[0]
    source+=r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu); uint32_t pc=0x80010000;
    for(unsigned i=0;i<100 && !cpu.fault;i++) pc=recomp_mips_dispatch(&cpu,pc);
    if(cpu.fault || mips_read32(&cpu,0x80001000)!=42 || mips_read32(&cpu,0x80201000)!=42) return 1;
    return 0;
}
'''
    executable=build_native(source,host_window=True)
    result=subprocess.run([str(executable)],capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stdout+result.stderr


def test_ps1_syscall_critical_sections_execute_in_generated_guest(build_native,tmp_path):
    from src.core.create_test_rom import create_ps1_test_rom
    from src.lifter.mips_lifter import lift_mips_rom_to_c
    path=tmp_path/"critical.exe"
    create_ps1_test_rom(str(path))
    header=bytearray(path.read_bytes()[:2048])
    words=[0x24040002,0x0000000C,0x40026000,0x3C088000,0xAD021200,
           0x24040001,0x0000000C,0xAD021204,0x40026000,0,0xAD021208,0x00000008,0]
    payload=struct.pack(f"<{len(words)}I",*words)
    struct.pack_into("<I",header,0x1C,len(payload))
    path.write_bytes(header+payload)
    source=lift_mips_rom_to_c(str(path),max_blocks=10).split("static MipsCpuContext s_ctx;",1)[0]
    source+=r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu); uint32_t pc=0x80010000;
    for(unsigned i=0;i<100 && pc && !cpu.fault;i++) pc=recomp_mips_dispatch(&cpu,pc);
    if(cpu.fault || pc || mips_read32(&cpu,0x80001200)!=0x401 || mips_read32(&cpu,0x80001204)!=1 || mips_read32(&cpu,0x80001208)!=0) return 1;
    if(cpu.ps1_gpu.bios_syscalls!=2) return 1;
    return 0;
}
'''
    executable=build_native(source,host_window=True)
    result=subprocess.run([str(executable)],capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stdout+result.stderr


def test_ps1_gpu_dma_downloaded_ram_code_executes(build_native,tmp_path):
    from src.core.create_test_rom import create_ps1_test_rom
    from src.lifter.mips_lifter import lift_mips_rom_to_c
    path=tmp_path/"dma_code.exe"
    create_ps1_test_rom(str(path))
    source=lift_mips_rom_to_c(str(path),max_blocks=10).split("static MipsCpuContext s_ctx;",1)[0]
    source+=r'''
int main(void) {
    static MipsCpuContext cpu; mips_init_context(&cpu);
    ps1_gpu_gp0(&cpu,0xA0000000); ps1_gpu_gp0(&cpu,0); ps1_gpu_gp0(&cpu,0x00010006);
    ps1_gpu_gp0(&cpu,0x2402002A); ps1_gpu_gp0(&cpu,0x00000008); ps1_gpu_gp0(&cpu,0);
    ps1_gpu_gp0(&cpu,0xC0000000); ps1_gpu_gp0(&cpu,0); ps1_gpu_gp0(&cpu,0x00010006);
    ps1_io_write32(&cpu,0x1F8010F0,8u<<8);
    ps1_io_write32(&cpu,0x1F8010A0,0x18000); ps1_io_write32(&cpu,0x1F8010A4,0x00010003); ps1_io_write32(&cpu,0x1F8010A8,0x01000200);
    uint32_t pc=0x80018000;
    for(unsigned i=0;i<10 && pc && !cpu.fault;i++)pc=recomp_mips_dispatch(&cpu,pc);
    if(cpu.fault || pc || cpu.r[2]!=42 || cpu.fallback_steps!=3) return 1;
    return 0;
}
'''
    executable=build_native(source,host_window=True)
    result=subprocess.run([str(executable)],capture_output=True,text=True,timeout=20)
    assert result.returncode==0,result.stdout+result.stderr
