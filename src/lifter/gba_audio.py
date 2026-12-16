"""Cycle-driven GBA timers, Direct Sound/PSG mixing, WAV and Windows output."""

GBA_AUDIO_TYPES = r'''
typedef struct {
    bool enabled;
    unsigned length, volume, envelope, sweep, frequency, phase, lfsr;
    uint64_t clock;
} GbaPsgChannel;
'''

GBA_AUDIO = r'''
#define GBA_AUDIO_RATE 32768
#define GBA_AUDIO_FRAMES 2048
static void gba_audio_flush(ArmCpuContext* ctx);
static void gba_fifo_write(ArmCpuContext* ctx, unsigned channel, uint8_t value) {
    if (ctx->fifo_count[channel] == 32) return;
    unsigned index = (ctx->fifo_head[channel] + ctx->fifo_count[channel]) & 31;
    ctx->sound_fifo[channel][index] = (int8_t)value; ctx->fifo_count[channel]++;
}
static void gba_fifo_clock(ArmCpuContext* ctx, unsigned timer) {
    unsigned control = gba_io16(ctx, 0x82);
    for (unsigned ch = 0; ch < 2; ch++) {
        if (((control >> (10 + ch * 4)) & 1) != timer) continue;
        if (ctx->fifo_count[ch]) {
            ctx->fifo_sample[ch] = ctx->sound_fifo[ch][ctx->fifo_head[ch]];
            ctx->fifo_head[ch] = (ctx->fifo_head[ch] + 1) & 31; ctx->fifo_count[ch]--;
        }
        if (ctx->fifo_count[ch] <= 16) gba_fifo_dma(ctx, ch);
    }
}
static void gba_audio_write(ArmCpuContext* ctx, unsigned off, uint8_t value) {
    if (off == 0x83) {
        for (unsigned ch = 0; ch < 2; ch++) if (value & (8u << (ch * 4))) {
            ctx->fifo_count[ch] = ctx->fifo_head[ch] = 0; ctx->fifo_sample[ch] = 0;
        }
        ctx->io[0x83] &= ~0x88u; /* FIFO reset bits are strobes. */
    }
    if (off == 0x84 && !(value & 0x80)) {
        memset(ctx->psg, 0, sizeof(ctx->psg));
        memset(ctx->io + 0x60, 0, 0x24);
        for (unsigned ch = 0; ch < 2; ch++) ctx->fifo_count[ch] = ctx->fifo_head[ch] = 0;
        ctx->fifo_sample[0] = ctx->fifo_sample[1] = 0;
    }
    if (!(ctx->io[0x84] & 0x80)) return;
    if (off == 0x63 || off == 0x69 || off == 0x79) {
        unsigned ch = off == 0x63 ? 0 : off == 0x69 ? 1 : 3;
        if (!(value & 0xF8)) ctx->psg[ch].enabled = false;
    }
    if (off == 0x70 && !(value & 0x80)) ctx->psg[2].enabled = false;
    unsigned ch;
    if (off == 0x65) ch = 0; else if (off == 0x6D) ch = 1;
    else if (off == 0x75) ch = 2; else if (off == 0x7D) ch = 3; else return;
    if (!(value & 0x80)) return;
    static const unsigned base[4] = {0x62, 0x68, 0x72, 0x78};
    GbaPsgChannel* p = &ctx->psg[ch]; unsigned b = base[ch];
    p->enabled = ch == 2 ? (ctx->io[0x70] & 0x80) != 0 : (ctx->io[b + 1] & 0xF8) != 0;
    p->length = (ch == 2 ? 256 : 64) - (ctx->io[b] & (ch == 2 ? 255 : 63));
    p->volume = ctx->io[b + 1] >> 4; p->envelope = ctx->io[b + 1] & 7;
    p->sweep = (ctx->io[0x60] >> 4) & 7; p->frequency = gba_io16(ctx, ch == 1 ? 0x6C : b + 2) & 2047;
    p->clock = 0; p->phase = 0; p->lfsr = 0x7FFF;
    ctx->io[off] &= ~0x80u;
}
static void gba_psg_sequencer(ArmCpuContext* ctx) {
    static const unsigned base[4] = {0x62, 0x68, 0x72, 0x78};
    unsigned step = ctx->audio_sequencer++ & 7;
    for (unsigned ch = 0; ch < 4; ch++) {
        GbaPsgChannel* p = &ctx->psg[ch]; unsigned b = base[ch];
        if (!p->enabled) continue;
        if (!(step & 1) && (ctx->io[ch == 1 ? 0x6D : b + 3] & 0x40) && p->length && !--p->length) p->enabled = false;
        if (step == 7 && ch != 2 && (ctx->io[b + 1] & 7)) {
            if (p->envelope && !--p->envelope) {
                p->envelope = ctx->io[b + 1] & 7;
                if (ctx->io[b + 1] & 8) { if (p->volume < 15) p->volume++; }
                else if (p->volume) p->volume--;
            }
        }
        if (ch == 0 && (step == 2 || step == 6) && (ctx->io[0x60] & 0x70)) {
            if (p->sweep && !--p->sweep) {
                unsigned sweep = ctx->io[0x60]; p->sweep = (sweep >> 4) & 7;
                if (sweep & 7) {
                    int delta = (int)(p->frequency >> (sweep & 7));
                    int f = (int)p->frequency + ((sweep & 8) ? -delta : delta);
                    if (f > 2047 || f < 0) p->enabled = false;
                    else { p->frequency = (unsigned)f; gba_put_io16(ctx, 0x64, (gba_io16(ctx, 0x64) & ~2047u) | (unsigned)f); }
                }
            }
        }
    }
}
static int gba_psg_sample(ArmCpuContext* ctx, unsigned ch) {
    static const unsigned base[4] = {0x62, 0x68, 0x72, 0x78};
    GbaPsgChannel* p = &ctx->psg[ch]; unsigned b = base[ch];
    if (!p->enabled) return 0;
    p->clock += 512;
    if (ch < 2) {
        static const unsigned duty[4] = {0x80, 0x81, 0x87, 0x7E};
        unsigned period = 16 * (2048 - (gba_io16(ctx, ch == 1 ? 0x6C : b + 2) & 2047));
        p->phase = (p->phase + (unsigned)(p->clock / period)) & 7; p->clock %= period;
        return (duty[ctx->io[b] >> 6] & (1u << p->phase)) ? (int)p->volume : -(int)p->volume;
    }
    if (ch == 2) {
        bool large = (ctx->io[0x70] & 0x20) != 0;
        unsigned period = 8 * (2048 - (gba_io16(ctx, 0x74) & 2047));
        p->phase = (p->phase + (unsigned)(p->clock / period)) & (large ? 63 : 31); p->clock %= period;
        unsigned bank = (ctx->io[0x70] >> 6) & 1;
        unsigned index = p->phase + bank * 32;
        unsigned packed = ctx->wave_ram[(index & 63) / 2];
        int sample = (int)((packed >> ((index & 1) ? 0 : 4)) & 15) - 8;
        unsigned volume = ctx->io[0x73];
        if (volume & 0x80) return sample * 3 / 4;
        unsigned level = (volume >> 5) & 3; return level ? sample / (1 << (level - 1)) : 0;
    }
    unsigned noise = ctx->io[0x7C], ratio = noise & 7;
    uint64_t period = (ratio ? ratio * 64u : 32u) * (1u << (noise >> 4));
    while (p->clock >= period) {
        unsigned bit = (p->lfsr ^ (p->lfsr >> 1)) & 1;
        p->lfsr = (p->lfsr >> 1) | (bit << 14);
        if (noise & 8) p->lfsr = (p->lfsr & ~64u) | (bit << 6);
        p->clock -= period;
    }
    return (p->lfsr & 1) ? -(int)p->volume : (int)p->volume;
}
static void gba_audio_sample(ArmCpuContext* ctx) {
    int left = 0, right = 0;
    if (ctx->io[0x84] & 0x80) {
        unsigned low = gba_io16(ctx, 0x80), high = gba_io16(ctx, 0x82);
        for (unsigned ch = 0; ch < 4; ch++) {
            int value = gba_psg_sample(ctx, ch);
            if (low & (0x100u << ch)) right += value;
            if (low & (0x1000u << ch)) left += value;
        }
        unsigned shift = (high & 3) == 0 ? 2 : (high & 3) == 1 ? 1 : 0;
        left = left * (int)(((low >> 4) & 7) + 1) * 32 / (1 << shift);
        right = right * (int)((low & 7) + 1) * 32 / (1 << shift);
        for (unsigned ch = 0; ch < 2; ch++) {
            int value = ctx->fifo_sample[ch] * ((high & (4u << ch)) ? 256 : 128);
            if (high & (0x100u << (ch * 4))) right += value;
            if (high & (0x200u << (ch * 4))) left += value;
        }
    }
    if (left > 32767) left = 32767;
    if (left < -32768) left = -32768;
    if (right > 32767) right = 32767;
    if (right < -32768) right = -32768;
    ctx->audio_samples++;
    if (left || right) ctx->audio_nonzero++;
    if (ctx->audio_file || ctx->audio_live) {
        ctx->audio_buffer[ctx->audio_used * 2] = (int16_t)left;
        ctx->audio_buffer[ctx->audio_used * 2 + 1] = (int16_t)right;
        if (++ctx->audio_used == GBA_AUDIO_FRAMES) gba_audio_flush(ctx);
    }
    if (!(ctx->audio_samples & 63)) gba_psg_sequencer(ctx);
}
static void gba_sync_hardware(ArmCpuContext* ctx) {
    if (ctx->hw_active) return;
    ctx->hw_active = true;
    while (ctx->hw_cycles < ctx->cycles) {
        uint64_t delta = ctx->cycles - ctx->hw_cycles;
        uint64_t sample_delta = 512 - (ctx->hw_cycles & 511);
        if (delta > sample_delta) delta = sample_delta;
        static const unsigned shifts[4] = {0, 6, 8, 10};
        for (unsigned ch = 0; ch < 4; ch++) {
            unsigned control = gba_io16(ctx, 0x102 + ch * 4);
            if ((control & 0x80) && (!(control & 4) || !ch)) {
                uint64_t until = ((uint64_t)(0x10000 - ctx->timer_value[ch]) << shifts[control & 3]) - ctx->timer_fraction[ch];
                if (delta > until) delta = until;
            }
        }
        ctx->hw_cycles += delta;
        unsigned previous_overflow = 0;
        for (unsigned ch = 0; ch < 4; ch++) {
            unsigned control = gba_io16(ctx, 0x102 + ch * 4), ticks = 0, overflow = 0;
            if (control & 0x80) {
                if ((control & 4) && ch) ticks = previous_overflow;
                else {
                    unsigned shift = shifts[control & 3];
                    uint64_t elapsed = ctx->timer_fraction[ch] + delta;
                    ticks = (unsigned)(elapsed >> shift); ctx->timer_fraction[ch] = elapsed & ((1u << shift) - 1);
                }
                unsigned value = ctx->timer_value[ch] + ticks;
                if (value >= 0x10000) {
                    value = ctx->timer_reload[ch] + (value - 0x10000); overflow = 1;
                    if (control & 0x40) gba_put_io16(ctx, 0x202, gba_io16(ctx, 0x202) | (8u << ch));
                    if (ch < 2) gba_fifo_clock(ctx, ch);
                }
                ctx->timer_value[ch] = (uint16_t)value;
            }
            previous_overflow = overflow;
        }
        if (!(ctx->hw_cycles & 511)) gba_audio_sample(ctx);
    }
    ctx->hw_active = false;
}
'''


def stereo_output(prefix, context, sync):
    """Shared PCM16 stereo WAV writer and optional Windows waveOut backend."""
    source = r'''
static void gba_wav_header(uint8_t* header, uint32_t bytes) {
    memset(header, 0, 44); memcpy(header, "RIFF", 4); memcpy(header + 8, "WAVEfmt ", 8); memcpy(header + 36, "data", 4);
    uint32_t fields[5] = {bytes + 36, 16, GBA_AUDIO_RATE, GBA_AUDIO_RATE * 4, bytes};
    static const unsigned offsets[5] = {4, 16, 24, 28, 40};
    for (unsigned n = 0; n < 5; n++) for (unsigned i = 0; i < 4; i++) header[offsets[n] + i] = (uint8_t)(fields[n] >> (i * 8));
    header[20] = 1; header[22] = 2; header[32] = 4; header[34] = 16;
}
#ifdef _WIN32
#include <mmsystem.h>
static HMODULE gba_winmm;
static HWAVEOUT gba_wave;
static WAVEHDR gba_wave_headers[8];
static int16_t gba_wave_buffers[8][GBA_AUDIO_FRAMES * 2];
static MMRESULT (WINAPI *gba_wave_open)(LPHWAVEOUT, UINT, LPCWAVEFORMATEX, DWORD_PTR, DWORD_PTR, DWORD);
static MMRESULT (WINAPI *gba_wave_prepare)(HWAVEOUT, LPWAVEHDR, UINT);
static MMRESULT (WINAPI *gba_wave_unprepare)(HWAVEOUT, LPWAVEHDR, UINT);
static MMRESULT (WINAPI *gba_wave_write)(HWAVEOUT, LPWAVEHDR, UINT);
static MMRESULT (WINAPI *gba_wave_reset)(HWAVEOUT);
static MMRESULT (WINAPI *gba_wave_close)(HWAVEOUT);
static bool gba_host_audio_open(void) {
    gba_winmm = LoadLibraryA("winmm.dll");
    if (!gba_winmm) return false;
    /* memcpy avoids incompatible function-pointer casts on strict compilers. */
#define GBA_WAVE_PROC(var, name) do { FARPROC proc = GetProcAddress(gba_winmm, name); memcpy(&var, &proc, sizeof(var)); } while (0)
    GBA_WAVE_PROC(gba_wave_open, "waveOutOpen"); GBA_WAVE_PROC(gba_wave_prepare, "waveOutPrepareHeader");
    GBA_WAVE_PROC(gba_wave_unprepare, "waveOutUnprepareHeader"); GBA_WAVE_PROC(gba_wave_write, "waveOutWrite");
    GBA_WAVE_PROC(gba_wave_reset, "waveOutReset"); GBA_WAVE_PROC(gba_wave_close, "waveOutClose");
#undef GBA_WAVE_PROC
    if (!gba_wave_open || !gba_wave_prepare || !gba_wave_unprepare || !gba_wave_write || !gba_wave_reset || !gba_wave_close) {
        FreeLibrary(gba_winmm); gba_winmm = NULL; return false;
    }
    WAVEFORMATEX format = {0}; format.wFormatTag = WAVE_FORMAT_PCM; format.nChannels = 2;
    format.nSamplesPerSec = GBA_AUDIO_RATE; format.nAvgBytesPerSec = GBA_AUDIO_RATE * 4;
    format.nBlockAlign = 4; format.wBitsPerSample = 16;
    if (gba_wave_open(&gba_wave, WAVE_MAPPER, &format, 0, 0, CALLBACK_NULL) != MMSYSERR_NOERROR) {
        FreeLibrary(gba_winmm); gba_winmm = NULL; gba_wave = NULL; return false;
    }
    return true;
}
static void gba_host_audio_write(const int16_t* samples, unsigned frames) {
    for (unsigned i = 0; i < 8; i++) {
        WAVEHDR* h = &gba_wave_headers[i];
        if ((h->dwFlags & WHDR_PREPARED) && !(h->dwFlags & WHDR_DONE)) continue;
        if (h->dwFlags & WHDR_PREPARED) gba_wave_unprepare(gba_wave, h, sizeof(*h));
        memcpy(gba_wave_buffers[i], samples, frames * 4); memset(h, 0, sizeof(*h));
        h->lpData = (LPSTR)gba_wave_buffers[i]; h->dwBufferLength = frames * 4;
        if (gba_wave_prepare(gba_wave, h, sizeof(*h)) == MMSYSERR_NOERROR) gba_wave_write(gba_wave, h, sizeof(*h));
        return;
    }
}
static void gba_host_audio_close(void) {
    if (!gba_wave) return;
    ULONGLONG deadline = GetTickCount64() + 600;
    for (;;) {
        bool pending = false;
        for (unsigned i = 0; i < 8; i++) if ((gba_wave_headers[i].dwFlags & WHDR_PREPARED) && !(gba_wave_headers[i].dwFlags & WHDR_DONE)) pending = true;
        if (!pending || GetTickCount64() >= deadline) break;
        Sleep(5);
    }
    gba_wave_reset(gba_wave);
    for (unsigned i = 0; i < 8; i++) if (gba_wave_headers[i].dwFlags & WHDR_PREPARED)
        gba_wave_unprepare(gba_wave, &gba_wave_headers[i], sizeof(WAVEHDR));
    gba_wave_close(gba_wave); gba_wave = NULL;
    FreeLibrary(gba_winmm); gba_winmm = NULL; memset(gba_wave_headers, 0, sizeof(gba_wave_headers));
}
#endif
static void gba_audio_flush(ArmCpuContext* ctx) {
    if (!ctx->audio_used) return;
    if (ctx->audio_file) {
        uint8_t bytes[GBA_AUDIO_FRAMES * 4];
        for (unsigned i = 0; i < ctx->audio_used * 2; i++) {
            bytes[i * 2] = (uint8_t)ctx->audio_buffer[i]; bytes[i * 2 + 1] = (uint8_t)((uint16_t)ctx->audio_buffer[i] >> 8);
        }
        if (fwrite(bytes, 4, ctx->audio_used, ctx->audio_file) != ctx->audio_used) ctx->audio_error = true;
        ctx->audio_bytes += ctx->audio_used * 4;
    }
#ifdef _WIN32
    if (ctx->audio_live) gba_host_audio_write(ctx->audio_buffer, ctx->audio_used);
#endif
    ctx->audio_used = 0;
}
static bool gba_audio_open(ArmCpuContext* ctx, const char* path, bool live) {
    if (path) {
        ctx->audio_file = fopen(path, "wb");
        if (!ctx->audio_file) { perror("Audio output"); return false; }
        uint8_t header[44]; gba_wav_header(header, 0);
        if (fwrite(header, 1, sizeof(header), ctx->audio_file) != sizeof(header)) {
            fclose(ctx->audio_file); ctx->audio_file = NULL; return false;
        }
    }
#ifdef _WIN32
    if (live) {
        ctx->audio_live = gba_host_audio_open();
        if (!ctx->audio_live) fprintf(stderr, "GBA audio device unavailable; continuing execution\n");
    }
#else
    (void)live;
#endif
    return true;
}
static bool gba_audio_close(ArmCpuContext* ctx) {
    /* SYNC */ gba_audio_flush(ctx);
#ifdef _WIN32
    if (ctx->audio_live) gba_host_audio_close();
#endif
    ctx->audio_live = false;
    if (ctx->audio_file) {
        uint8_t header[44]; gba_wav_header(header, ctx->audio_bytes);
        if (fseek(ctx->audio_file, 0, SEEK_SET) || fwrite(header, 1, sizeof(header), ctx->audio_file) != sizeof(header)) ctx->audio_error = true;
        if (fclose(ctx->audio_file)) ctx->audio_error = true;
        ctx->audio_file = NULL;
    }
    return !ctx->audio_error;
}
'''
    return (source.replace('ArmCpuContext', context).replace('gba_', prefix + '_')
            .replace('GBA', prefix.upper()).replace('/* SYNC */', sync))


GBA_AUDIO += stereo_output('gba', 'ArmCpuContext', 'gba_sync_hardware(ctx);')
