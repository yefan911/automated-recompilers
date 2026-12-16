"""SNES S-DSP dry stereo path. Approximate envelopes; no echo or Gaussian filter."""

DSP_TYPES = r'''
#define SNES_AUDIO_RATE 32000
#define SNES_AUDIO_FRAMES 2048
typedef struct {
    uint16_t addr;
    unsigned header, index, phase, stage, wait;
    int level, last, previous, pcm[16];
} SnesVoice;
typedef struct {
    SnesVoice voice[8];
    unsigned key_on, noise, noise_wait;
    uint64_t samples, nonzero;
    int16_t audio_buffer[SNES_AUDIO_FRAMES * 2];
    unsigned audio_used, audio_bytes;
    FILE* audio_file;
    bool audio_live, audio_error;
} SnesAudio;
'''

DSP = r'''
static inline void snes_dsp_write(SnesCpuContext* c, unsigned reg, uint8_t value) {
    if (reg >= 128) return;
    if (reg == 0x4C) c->sound.key_on = value;
    if (reg == 0x7C) value = 0; /* ENDX clears on any write */
    c->spc_dsp[reg] = value;
}
static inline int snes_dsp_clip(int x) {
    return x < -32768 ? -32768 : x > 32767 ? 32767 : x;
}
static inline uint16_t snes_dsp_source(SnesCpuContext* c, unsigned id, unsigned offset) {
    unsigned dir = (c->spc_dsp[0x5D] << 8) + c->spc_dsp[id*16+4]*4 + offset;
    return (uint16_t)(c->spc_ram[dir & 65535] | (c->spc_ram[(dir+1) & 65535] << 8));
}
/* BRR: 16 high-nibble-first samples per 9-byte block. The predictor uses
   signed 15-bit history. Saturate before wrapping back to 15 bits. */
static inline void snes_brr_decode(SnesCpuContext* c, SnesVoice* v, unsigned id) {
    if (v->header & 1) {
        c->spc_dsp[0x7C] |= (uint8_t)(1u << id);
        if (!(v->header & 2)) { v->stage = 0; v->level = 0; return; }
        v->addr = snes_dsp_source(c, id, 2);
    }
    v->header = c->spc_ram[v->addr++];
    unsigned shift = v->header >> 4, filter = (v->header >> 2) & 3;
    for (unsigned i = 0; i < 16; i++) {
        int n = (c->spc_ram[(v->addr + i/2) & 65535] >> ((i & 1) ? 0 : 4)) & 15;
        if (n & 8) n -= 16;
        int x = shift <= 12 ? (n * (1 << shift)) >> 1 : (n < 0 ? -2048 : 0);
        int a = v->last, b = v->previous;
        if (filter == 1) x += a + ((-a) >> 4);
        if (filter == 2) x += 2*a + ((-3*a) >> 5) - b + (b >> 4);
        if (filter == 3) x += 2*a + ((-13*a) >> 6) - b + ((3*b) >> 4);
        v->previous = a;
        v->last = (int16_t)(snes_dsp_clip(x) * 2) >> 1;
        v->pcm[i] = v->last * 2;
    }
    v->addr = (uint16_t)(v->addr + 8); v->index -= 16;
}
static const unsigned snes_dsp_period[32] = {
    0,2048,1536,1280,1024,768,640,512,384,320,256,192,160,128,96,80,
    64,48,40,32,24,20,16,12,10,8,6,5,4,3,2,1
};
static inline void snes_envelope(SnesVoice* v, const uint8_t* r) {
    unsigned rate, mode;
    if (v->stage == 4) {
        v->level -= 8;
        if (v->level <= 0) v->level = v->stage = 0;
        return;
    }
    if (!(r[5] & 128)) {
        if (!(r[7] & 128)) { v->level = r[7] * 16; return; }
        rate = r[7] & 31; mode = (r[7] >> 5) & 3;
    } else if (v->stage == 1) {
        rate = (r[5] & 15)*2 + 1; mode = 4;
    } else {
        rate = v->stage == 2 ? 16 + ((r[5] >> 3) & 14) : r[6] & 31; mode = 1;
    }
    if (!rate) return;
    if (v->wait) { v->wait--; return; }
    v->wait = snes_dsp_period[rate]-1;
    switch (mode) {
        case 0: v->level -= 32; break;
        case 1: v->level -= (v->level + 255) >> 8; break;
        case 2: v->level += 32; break;
        case 3: v->level += v->level < 0x600 ? 32 : 8; break;
        default: v->level += rate == 31 ? 1024 : 32; break;
    }
    if (v->level < 0) v->level = 0;
    if (v->level >= 0x7FF) { v->level = 0x7FF; if (mode == 4) v->stage = 2; }
    if (v->stage == 2 && (v->level >> 8) <= (r[6] >> 5)) v->stage = 3;
}
static void snes_dsp_sample(SnesCpuContext* c) {
    SnesAudio* s = &c->sound; uint8_t* dsp = c->spc_dsp;
    int mix[2] = {0,0}, previous = 0;
    unsigned rate = dsp[0x6C] & 31;
    if (rate && ++s->noise_wait >= snes_dsp_period[rate]) {
        s->noise_wait = 0;
        if (!s->noise) s->noise = 0x4000;
        s->noise = (s->noise >> 1) | (((s->noise ^ (s->noise >> 1)) & 1) << 14);
    }
    for (unsigned i = 0; i < 8; i++) {
        SnesVoice* v = &s->voice[i]; uint8_t* r = dsp + 16*i;
        unsigned mask = 1u << i;
        if (dsp[0x6C] & 128) v->stage = 0;
        else if (s->key_on & mask) {
            memset(v, 0, sizeof(*v)); v->stage = 1; v->index = 16;
            v->addr = snes_dsp_source(c, i, 0); dsp[0x7C] &= (uint8_t)~mask;
        } else if (v->stage && (dsp[0x5C] & mask)) v->stage = 4;
        if (v->stage && v->index >= 16) snes_brr_decode(c, v, i);
        if (!v->stage) { r[8] = r[9] = 0; previous = 0; continue; }
        snes_envelope(v, r);
        int sample = (dsp[0x3D] & mask) ? (int16_t)(s->noise * 2) : v->pcm[v->index];
        sample = (sample * v->level >> 11) & ~1;
        r[8] = (uint8_t)(v->level >> 4); r[9] = (uint8_t)(sample >> 8);
        for (unsigned ch = 0; ch < 2; ch++) mix[ch] = snes_dsp_clip(mix[ch] + ((sample * (int8_t)r[ch]) >> 7));
        int pitch = r[2] | ((r[3] & 63) << 8);
        if (i && (dsp[0x2D] & mask)) pitch += (pitch * previous) >> 15;
        v->phase += pitch > 0x3FFF ? 0x3FFF : pitch;
        v->index += v->phase >> 12; v->phase &= 4095; previous = sample;
    }
    s->key_on = 0;
    for (unsigned ch = 0; ch < 2; ch++) {
        int gain = (dsp[0x6C] & 0xC0) ? 0 : (int8_t)dsp[0x0C+16*ch];
        mix[ch] = snes_dsp_clip((mix[ch] * gain) >> 7);
        s->audio_buffer[2*s->audio_used+ch] = (int16_t)mix[ch];
    }
    s->samples++; if (mix[0] || mix[1]) s->nonzero++;
    if (++s->audio_used == SNES_AUDIO_FRAMES) {
        if (c->flush_audio) c->flush_audio(s);
        s->audio_used = 0;
    }
}
static inline void snes_dsp_sync(SnesCpuContext* c) {
    uint64_t target = c->cycles * SNES_AUDIO_RATE / (SNES_PAL ? 21281370u : 21477272u);
    while (c->sound.samples < target) snes_dsp_sample(c);
}
'''
