"""PS1 dry voice mixer. Pitch and ADSR timing are approximate; no reverb or XA."""

SPU_TYPES = r'''
#define PS1_AUDIO_RATE 44100
#define PS1_AUDIO_FRAMES 2048
typedef struct {
    unsigned addr, phase, index, flags, stage, wait;
    int last, previous, pcm[28];
} Ps1Voice;
typedef struct {
    Ps1Voice voices[24];
    unsigned clock, audio_used, audio_bytes;
    uint64_t samples, nonzero;
    int16_t audio_buffer[PS1_AUDIO_FRAMES * 2];
    FILE* audio_file;
    bool audio_live, audio_error;
} Ps1Audio;
'''

SPU = r'''
static inline int ps1_clip(int value) {
    return value < -32768 ? -32768 : value > 32767 ? 32767 : value;
}
static inline void ps1_spu_key(Ps1Gpu* g, unsigned reg, unsigned bits) {
    unsigned base = (reg & 1) * 16;
    for (unsigned i = 0; i < 16 && base+i < 24; i++) {
        if (!(bits & (1u << i))) continue;
        Ps1Voice* voice = &g->sound.voices[base+i];
        uint16_t* r = g->spu_regs + (base+i)*8;
        if (reg >= 0x18C/2) {
            if (voice->stage) { voice->stage = 4; voice->wait = 0; }
        } else {
            memset(voice, 0, sizeof(*voice));
            voice->stage = 1; voice->index = 28;
            voice->addr = (r[3] & 0xFFFEu) * 4; r[6] = 0;
            g->spu_regs[0x19C/2 + base/16] &= (uint16_t)~(1u << i);
        }
    }
}
/* 16-byte ADPCM blocks: header, loop flags, then 28 low-nibble-first deltas. */
static inline void ps1_spu_decode(Ps1Gpu* g, Ps1Voice* v, unsigned id) {
    static const int filters[5][2] = {{0,0},{60,0},{115,-52},{98,-55},{122,-60}};
    uint16_t* r = g->spu_regs + id*8;
    if (v->flags & 1) {
        g->spu_regs[0x19C/2 + id/16] |= (uint16_t)(1u << (id%16));
        if (!(v->flags & 2)) { v->stage = 0; r[6] = 0; return; }
        v->addr = (r[7] & 0xFFFEu) * 4;
    }
    const uint16_t* block = g->spu_ram + v->addr;
    unsigned shift = block[0] & 15, filter = (block[0] >> 4) & 7;
    if (shift > 12) shift = 9;
    if (filter > 4) filter = 0;
    v->flags = block[0] >> 8;
    if (v->flags & 4) r[7] = (uint16_t)(v->addr >> 2);
    for (unsigned i = 0; i < 28; i++) {
        int nibble = (block[1+i/4] >> ((i%4)*4)) & 15;
        int delta = (nibble >= 8 ? nibble-16 : nibble) * (4096 >> shift);
        int predicted = (v->last * filters[filter][0] + v->previous * filters[filter][1] + 32) >> 6;
        v->previous = v->last; v->pcm[i] = v->last = ps1_clip(delta + predicted);
    }
    v->addr = (v->addr+8) & 0x3FFFF; v->index -= 28;
}
static inline int ps1_spu_envelope(Ps1Voice* v, uint16_t* r) {
    int level = r[6] & 0x7FFF;
    if (v->wait) { v->wait--; return level; }
    unsigned rate;
    bool down, exponential;
    switch (v->stage) {
        case 1: rate = (r[4] >> 8) & 127; down = false; exponential = (r[4] & 0x8000) != 0; break;
        case 2: rate = (r[4] >> 2) & 60; down = exponential = true; break;
        case 3: rate = (r[5] >> 6) & 127; down = (r[5] & 0x4000) != 0; exponential = (r[5] & 0x8000) != 0; break;
        default: rate = (r[5] & 31) * 4; down = true; exponential = (r[5] & 32) != 0; break;
    }
    unsigned shift = rate >> 2;
    int step = 7 - (int)(rate & 3);
    if (down) step = -1-step;
    if (shift < 11) step *= 1 << (11-shift);
    unsigned period = shift > 11 ? 1u << (shift-11) : 1;
    if (exponential && down) step = (step * level) >> 15;
    if (exponential && !down && level > 0x6000) period *= 4;
    v->wait = period-1; level = ps1_clip(level + step);
    if (level < 0) level = 0;
    if (v->stage == 1 && level == 32767) v->stage = 2;
    else if (v->stage == 2 && level <= ((r[4]&15)+1)*2048) v->stage = 3;
    else if (v->stage == 4 && !level) v->stage = 0;
    r[6] = (uint16_t)level; return level;
}
static inline int ps1_spu_gain(unsigned value) {
    return (int)(value & 0x3FFF) - (int)(value & 0x4000);
}
static inline void ps1_spu_sample(Ps1Gpu* g) {
    Ps1Audio* audio = &g->sound;
    int mix[2] = {0,0};
    if (g->spu_regs[0x1AA/2] & 0x8000) for (unsigned i = 0; i < 24; i++) {
        Ps1Voice* v = &audio->voices[i];
        if (!v->stage) continue;
        uint16_t* r = g->spu_regs + 8*i;
        if (v->index >= 28) ps1_spu_decode(g, v, i);
        if (!v->stage) continue;
        int sample = v->pcm[v->index] * ps1_spu_envelope(v, r) >> 15;
        for (unsigned ch = 0; ch < 2; ch++) mix[ch] += sample * ps1_spu_gain(r[ch]) >> 14;
        v->phase += r[2] > 0x3FFF ? 0x3FFF : r[2];
        v->index += v->phase >> 12; v->phase &= 4095;
    }
    for (unsigned ch = 0; ch < 2; ch++) {
        int gain = (g->spu_regs[0x1AA/2] & 0x4000) ? ps1_spu_gain(g->spu_regs[0x180/2+ch]) : 0;
        mix[ch] = ps1_clip((int)(((int64_t)mix[ch] * gain) >> 14));
        audio->audio_buffer[audio->audio_used*2+ch] = (int16_t)mix[ch];
    }
    audio->samples++; if (mix[0] || mix[1]) audio->nonzero++;
    if (++audio->audio_used == PS1_AUDIO_FRAMES) {
        if (g->flush_audio) g->flush_audio(audio);
        audio->audio_used = 0;
    }
}
'''
