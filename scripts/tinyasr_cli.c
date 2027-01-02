/*
 * Wobi TinyASR CLI Bridge (C11)
 *
 * Links against dkaraush/tinyasr (`cargo build --release --features c-api`)
 * and reads a 16 kHz mono signed 16-bit PCM WAV file produced by FFmpeg.
 * Emits one JSON object per committed word on stdout:
 *   {"text": "...", "start": 1.23, "end": 1.56}
 *
 * Usage:
 *   tinyasr-cli --model <model.tzf> --vad <silero_vad.onnx> --lang <en> --wav <chunk.wav>
 */

#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "tinyasr.h"

static uint16_t read_u16_le(const uint8_t *p) {
    return (uint16_t)(p[0] | ((uint16_t)p[1] << 8));
}

static uint32_t read_u32_le(const uint8_t *p) {
    return (uint32_t)(p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24));
}

static float *load_wav_mono_16k_f32(const char *path, size_t *out_samples) {
    *out_samples = 0;
    FILE *fp = fopen(path, "rb");
    if (!fp) {
        fprintf(stderr, "Failed to open WAV: %s\n", path);
        return NULL;
    }

    uint8_t header[12];
    if (fread(header, 1, 12, fp) != 12 || memcmp(header, "RIFF", 4) != 0 || memcmp(header + 8, "WAVE", 4) != 0) {
        fprintf(stderr, "Invalid RIFF/WAVE header in %s\n", path);
        fclose(fp);
        return NULL;
    }

    uint16_t audio_fmt = 0;
    uint16_t channels = 0;
    uint32_t sample_rate = 0;
    uint16_t bits_per_sample = 0;
    uint32_t data_size = 0;
    long data_offset = -1;

    while (!feof(fp)) {
        uint8_t chunk_hdr[8];
        if (fread(chunk_hdr, 1, 8, fp) != 8) {
            break;
        }
        uint32_t chunk_size = read_u32_le(chunk_hdr + 4);
        if (memcmp(chunk_hdr, "fmt ", 4) == 0 && chunk_size >= 16) {
            uint8_t fmt[16];
            if (fread(fmt, 1, 16, fp) != 16) {
                fclose(fp);
                return NULL;
            }
            audio_fmt = read_u16_le(fmt);
            channels = read_u16_le(fmt + 2);
            sample_rate = read_u32_le(fmt + 4);
            bits_per_sample = read_u16_le(fmt + 14);
            if (chunk_size > 16) {
                fseek(fp, (long)(chunk_size - 16), SEEK_CUR);
            }
        } else if (memcmp(chunk_hdr, "data", 4) == 0) {
            data_offset = ftell(fp);
            data_size = chunk_size;
            break;
        } else {
            fseek(fp, (long)chunk_size, SEEK_CUR);
        }
        if (chunk_size & 1U) {
            fseek(fp, 1, SEEK_CUR);
        }
    }

    if (audio_fmt != 1 || channels != 1 || sample_rate != 16000 || bits_per_sample != 16 || data_offset < 0) {
        fprintf(stderr, "WAV must be PCM s16le mono 16kHz (fmt=%u ch=%u sr=%u bits=%u)\n",
                audio_fmt, channels, sample_rate, bits_per_sample);
        fclose(fp);
        return NULL;
    }

    size_t n_samples = (size_t)(data_size / 2U);
    int16_t *pcm16 = (int16_t *)malloc(n_samples * sizeof(int16_t));
    float *pcm_f32 = (float *)malloc(n_samples * sizeof(float));
    if (!pcm16 || !pcm_f32) {
        free(pcm16);
        free(pcm_f32);
        fclose(fp);
        return NULL;
    }

    fseek(fp, data_offset, SEEK_SET);
    size_t got = fread(pcm16, sizeof(int16_t), n_samples, fp);
    fclose(fp);

    for (size_t i = 0; i < got; ++i) {
        pcm_f32[i] = (float)pcm16[i] / 32768.0f;
    }
    free(pcm16);
    *out_samples = got;
    return pcm_f32;
}

static void drain_events(void *session) {
    char *json_out = NULL;
    while ((json_out = tinyasr_file_next(session)) != NULL) {
        if (json_out[0] != '\0') {
            fputs(json_out, stdout);
            fputc('\n', stdout);
        }
        tinyasr_str_free(json_out);
    }
}

int main(int argc, char **argv) {
    const char *model_path = NULL;
    const char *vad_path = NULL;
    const char *lang = "en";
    const char *wav_path = NULL;

    for (int i = 1; i + 1 < argc; i += 2) {
        if (strcmp(argv[i], "--model") == 0) model_path = argv[i + 1];
        else if (strcmp(argv[i], "--vad") == 0) vad_path = argv[i + 1];
        else if (strcmp(argv[i], "--lang") == 0) lang = argv[i + 1];
        else if (strcmp(argv[i], "--wav") == 0) wav_path = argv[i + 1];
    }

    if (!model_path || !vad_path || !wav_path) {
        fprintf(stderr, "Usage: %s --model <model.tzf> --vad <silero_vad.onnx> --lang <code> --wav <chunk.wav>\n", argv[0]);
        return 2;
    }

    size_t n_samples = 0;
    float *pcm = load_wav_mono_16k_f32(wav_path, &n_samples);
    if (!pcm) {
        return 3;
    }

    char err[512] = {0};
    tinyasr_models *models = tinyasr_load_file(model_path, vad_path, err, sizeof(err));
    if (!models) {
        fprintf(stderr, "tinyasr_load_file failed: %s\n", err);
        free(pcm);
        return 4;
    }

    tinyasr_file *session = tinyasr_file_new(models, lang, 0, err, sizeof(err));
    if (!session) {
        fprintf(stderr, "tinyasr_file_new failed: %s\n", err);
        tinyasr_models_free(models);
        free(pcm);
        return 5;
    }

    const size_t block = 16000 * 10; /* 10s chunks */
    for (size_t off = 0; off < n_samples; off += block) {
        size_t take = (off + block <= n_samples) ? block : (n_samples - off);
        tinyasr_file_push(session, pcm + off, take);
        drain_events(session);
    }

    tinyasr_file_finish(session);
    drain_events(session);

    tinyasr_file_free(session);
    tinyasr_models_free(models);
    free(pcm);
    fflush(stdout);
    return 0;
}
