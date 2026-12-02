========================================================================================
APPENDIX LISTING 01: firmware/platformio.ini
========================================================================================

; PRONOVOX firmware - PlatformIO project for the ESP32-S3-DevKitC-1 (N16R8).
;
; Build and flash:
;   pio run                      # compile
;   pio run -t uploadfs          # copy firmware/data/ into LittleFS (passage, roster)
;   pio run -t upload            # flash the app
;   pio device monitor           # serial log at 115200 baud
;
; Prerequisite: src/model_params.h must exist. Generate it with ml/train_model.py.

[env:pronovox]
platform = espressif32
board = esp32-s3-devkitc-1
framework = arduino
monitor_speed = 115200
; N16R8 module: 16 MB flash, 8 MB octal PSRAM (holds the recording buffer)
board_build.arduino.memory_type = qio_opi
board_build.partitions = default_16MB.csv
board_build.filesystem = littlefs
build_flags =
    -DARDUINO_USB_CDC_ON_BOOT=1
    -DBOARD_HAS_PSRAM
    -Wno-unused-function


========================================================================================
APPENDIX LISTING 02: firmware/src/config.h
========================================================================================

/*
 * config.h - PRONOVOX device configuration.
 *
 * Pin map is taken from the circuit / wiring diagram (Figure 9 in the paper):
 *   INMP441 mic (I2S)      WS=GPIO4  SCK=GPIO5  SD=GPIO6
 *   MAX98357A amp (I2S)    BCLK=GPIO15  LRC=GPIO16  DIN=GPIO7
 *   Feather touch pad      TOUCH1 = GPIO1
 *   A7670E 4G modem        ESP TX=GPIO17 -> RXD, ESP RX=GPIO18 <- TXD, PWRKEY=GPIO8
 *   Left eye RGB (common cathode)   R=GPIO10  G=GPIO11  B=GPIO12
 *   Right eye RGB (common cathode)  R=GPIO13  G=GPIO14  B=GPIO21
 *   GPIO35-37 are used by the N16R8 octal PSRAM: do not use them.
 *
 * Items marked CHANGE_ME must be edited before deployment.
 */
#ifndef PRONOVOX_CONFIG_H
#define PRONOVOX_CONFIG_H

/* ---------- Device identity and storage paths (LittleFS) ---------- */
#define DEVICE_ID          "PV-001"            /* CHANGE_ME: unique per device */
#define PASSAGE_DIR        "/passage"          /* words.txt (passage text), prompt.wav (optional) */
#define LEXICON_DIR        "/lexicon"          /* professional reference per spelled word: <stem>.wav + <stem>.bin */
#define ROSTER_FILE        "/roster.txt"       /* one learner code per line, e.g. S01 */
#define QUEUE_DIR          "/q"                /* reports waiting to be delivered */

/* ---------- Pins ---------- */
#define PIN_MIC_WS         4
#define PIN_MIC_SCK        5
#define PIN_MIC_SD         6
#define PIN_AMP_BCLK       15
#define PIN_AMP_LRC        16
#define PIN_AMP_DIN        7
#define PIN_TOUCH          1
#define PIN_EYE_L_R        10
#define PIN_EYE_L_G        11
#define PIN_EYE_L_B        12
#define PIN_EYE_R_R        13
#define PIN_EYE_R_G        14
#define PIN_EYE_R_B        21
#define PIN_MODEM_TX       17                  /* ESP32 TX -> A7670E RXD */
#define PIN_MODEM_RX       18                  /* ESP32 RX <- A7670E TXD */
#define PIN_MODEM_PWRKEY   8
#define MODEM_BAUD         115200

/* ---------- Audio ---------- */
#define AUDIO_SR           16000
#define MIC_SHIFT          14                  /* INMP441 24-bit -> 16-bit with gain; calibrate */
#define AMP_ATTEN_SHIFT    1                   /* speaker volume: 0 = loud, 2 = quiet */
#define MAX_REC_SEC        30                  /* longest passage recording */
#define MAX_RERECORD_SEC   4                   /* one word re-read */
#define END_SILENCE_MS     2000                /* silence that ends a recording */
#define NO_SPEECH_TIMEOUT_MS 8000

/* ---------- Scoring (must match ml/pronovox_features.py) ---------- */
#define VAD_RMS_THR        300.0f              /* frame RMS threshold, int16 units */
#define PAUSE_MS           150                 /* pause that separates two words */
#define MIN_SEG_MS         80                  /* ignore blips shorter than this */
#define PAUSE_SAMPLES      (AUDIO_SR * PAUSE_MS / 1000)
#define MIN_SEG_SAMPLES    (AUDIO_SR * MIN_SEG_MS / 1000)
#define MAX_WORDS          100
#define MAX_RETRIES_PER_WORD 2
#define FRUSTRATION_WRA    89.0f               /* Phil-IRI frustration cut-off used in the paper */

/* ---------- Touch ---------- */
#define TOUCH_REL_DELTA    0.15f               /* fraction change from baseline that counts as touch */
#define HOLD_MS            1500                /* long press = confirm learner */

/* ---------- Network and delivery ---------- */
#define APN                "internet"          /* CHANGE_ME: your SIM's APN (e.g. Globe/Smart) */
#define MQTT_HOST          "broker.example.com" /* CHANGE_ME: your MQTT broker */
#define MQTT_PORT          1883                /* 8883 with TLS (see README: TLS section) */
#define MQTT_USER          ""                  /* CHANGE_ME if the broker needs login */
#define MQTT_PASS          ""
#define MQTT_TOPIC_FMT     "reader/%s/session"
#define COORDINATOR_PHONE  "+639000000000"     /* CHANGE_ME: coordinator mobile number */
#define RESULTS_BASE_URL   "https://pronovox.app/r"   /* CHANGE_ME: your server */
#define RETRY_WAIT_MS      30000               /* wait between delivery attempts (Figure 13) */

#endif /* PRONOVOX_CONFIG_H */


========================================================================================
APPENDIX LISTING 03: firmware/src/speech_features.h
========================================================================================

/*
 * speech_features.h - PRONOVOX speech features (runs on the ESP32-S3 device).
 *
 * This file is the device half of the speech-scoring pipeline. Every
 * function here has an exact Python twin in ml/pronovox_features.py.
 * If you change one, change the other, then re-run ml/tests/test_parity.py.
 *
 * Pure C, no Arduino dependencies, so it can be tested on a PC.
 */
#ifndef PRONOVOX_FEATURES_H
#define PRONOVOX_FEATURES_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#define FEAT_SR       16000   /* sample rate (Hz)                    */
#define FEAT_N        256     /* frame length: 16 ms                 */
#define FEAT_HOP      160     /* hop length: 10 ms                   */
#define FEAT_BINS     129     /* N/2 + 1 spectral bins               */
#define FEAT_NMEL     20      /* mel filters                         */
#define FEAT_NCEP     13      /* cepstral coefficients c1..c13       */
#define FEAT_PREEMPH  0.97f
#define FEAT_F0_MIN   75.0f   /* pitch search range (Hz)             */
#define FEAT_F0_MAX   400.0f

typedef struct {
    int start;   /* first sample of the segment */
    int end;     /* one past the last sample    */
} feat_seg_t;

/* Number of full frames that fit in n samples. */
int feat_nframes(int n);

/* MFCC (c1..c13) per frame. out holds max_frames*FEAT_NCEP floats.
 * Returns number of frames written. */
int feat_mfcc(const int16_t *pcm, int n, float *out, int max_frames);

/* Cepstral mean normalisation, in place (subtract per-coefficient mean). */
void feat_cmn(float *x, int frames);

/* Per-frame fundamental frequency in Hz (0 = unvoiced). */
int feat_pitch(const int16_t *pcm, int n, float *f0, int max_frames);

/* Mean F0 over voiced frames (0 if none). */
float feat_mean_f0(const float *f0, int frames);

/* Fraction of frames that are voiced. */
float feat_voiced_frac(const float *f0, int frames);

/* Length-normalised DTW distance between two MFCC sequences (frames x NCEP). */
float feat_dtw(const float *a, int na, const float *b, int nb);

/* First/last speech frame boundaries (samples). start=end=0 if no speech. */
void feat_trim(const int16_t *pcm, int n, float rms_thr, int *start, int *end);

/* Split speech into words/phrases separated by pauses >= min_pause samples.
 * Segments shorter than min_len samples are dropped. Returns count. */
int feat_segments(const int16_t *pcm, int n, float rms_thr, int min_pause,
                  int min_len, feat_seg_t *segs, int max_segs);

#ifdef __cplusplus
}
#endif

#endif /* PRONOVOX_FEATURES_H */


========================================================================================
APPENDIX LISTING 04: firmware/src/features.c
========================================================================================

/*
 * features.c - PRONOVOX speech features (pure C, no Arduino dependencies).
 *
 * Mirrors ml/pronovox_features.py line by line.
 * Pipeline per clip:  pre-emphasis -> Hann window -> power spectrum (DFT)
 *                     -> 20 mel filters -> log -> DCT -> 13 MFCCs -> CMN
 */
#include "speech_features.h"

#include <math.h>
#include <string.h>

#define DTW_MAX_FRAMES 1024

static float s_win[FEAT_N];
static float s_cos[FEAT_N];
static float s_sin[FEAT_N];
static float s_mel[FEAT_NMEL][FEAT_BINS];
static float s_dct[FEAT_NCEP][FEAT_NMEL];
static int   s_ready = 0;

static void init_tables(void)
{
    if (s_ready) return;
    const double pi = 3.14159265358979323846;

    for (int n = 0; n < FEAT_N; n++) {
        s_win[n] = (float)(0.5 - 0.5 * cos(2.0 * pi * n / (FEAT_N - 1)));
        s_cos[n] = (float)cos(2.0 * pi * n / FEAT_N);
        s_sin[n] = (float)sin(2.0 * pi * n / FEAT_N);
    }

    /* Triangular mel filters, equally spaced on the mel scale 0..8 kHz. */
    const double mel_hi = 2595.0 * log10(1.0 + 8000.0 / 700.0);
    double f[FEAT_NMEL + 2];
    for (int j = 0; j < FEAT_NMEL + 2; j++) {
        double mel = mel_hi * j / (FEAT_NMEL + 1);
        f[j] = 700.0 * (pow(10.0, mel / 2595.0) - 1.0);
    }
    for (int m = 0; m < FEAT_NMEL; m++) {
        const double a = f[m], b = f[m + 1], c = f[m + 2];
        for (int k = 0; k < FEAT_BINS; k++) {
            const double hz = (double)k * FEAT_SR / FEAT_N;
            double w = 0.0;
            if (hz > a && hz <= b)      w = (hz - a) / (b - a);
            else if (hz > b && hz < c)  w = (c - hz) / (c - b);
            s_mel[m][k] = (float)w;
        }
    }

    /* DCT-II rows for coefficients i = 1..NCEP. */
    for (int i = 1; i <= FEAT_NCEP; i++)
        for (int m = 0; m < FEAT_NMEL; m++)
            s_dct[i - 1][m] = (float)cos(pi * i * (m + 0.5) / FEAT_NMEL);

    s_ready = 1;
}

int feat_nframes(int n)
{
    return (n < FEAT_N) ? 0 : 1 + (n - FEAT_N) / FEAT_HOP;
}

int feat_mfcc(const int16_t *pcm, int n, float *out, int max_frames)
{
    init_tables();
    int T = feat_nframes(n);
    if (T > max_frames) T = max_frames;

    float fr[FEAT_N];
    float P[FEAT_BINS];

    for (int t = 0; t < T; t++) {
        const int base = t * FEAT_HOP;

        /* Pre-emphasis + Hann window. */
        for (int j = 0; j < FEAT_N; j++) {
            const int idx = base + j;
            const float xp = (idx > 0) ? (float)pcm[idx - 1] : 0.0f;
            fr[j] = ((float)pcm[idx] - FEAT_PREEMPH * xp) * s_win[j];
        }

        /* Power spectrum via explicit DFT. ix tracks (k*j) mod N without a multiply. */
        for (int k = 0; k < FEAT_BINS; k++) {
            float re = 0.0f, im = 0.0f;
            int ix = 0;
            for (int j = 0; j < FEAT_N; j++) {
                re += fr[j] * s_cos[ix];
                im -= fr[j] * s_sin[ix];
                ix += k;
                if (ix >= FEAT_N) ix -= FEAT_N;
            }
            P[k] = re * re + im * im;
        }

        /* Mel energies -> log. */
        float logE[FEAT_NMEL];
        for (int m = 0; m < FEAT_NMEL; m++) {
            float e = 0.0f;
            for (int k = 0; k < FEAT_BINS; k++) e += s_mel[m][k] * P[k];
            logE[m] = logf(e > 1e-10f ? e : 1e-10f);
        }

        /* DCT -> cepstra c1..c13. */
        for (int i = 0; i < FEAT_NCEP; i++) {
            float c = 0.0f;
            for (int m = 0; m < FEAT_NMEL; m++) c += logE[m] * s_dct[i][m];
            out[t * FEAT_NCEP + i] = c;
        }
    }
    return T;
}

void feat_cmn(float *x, int frames)
{
    if (frames <= 0) return;
    for (int i = 0; i < FEAT_NCEP; i++) {
        double s = 0.0;
        for (int t = 0; t < frames; t++) s += x[t * FEAT_NCEP + i];
        const float mu = (float)(s / frames);
        for (int t = 0; t < frames; t++) x[t * FEAT_NCEP + i] -= mu;
    }
}

int feat_pitch(const int16_t *pcm, int n, float *f0, int max_frames)
{
    int T = feat_nframes(n);
    if (T > max_frames) T = max_frames;
    const int lmin = (int)(FEAT_SR / FEAT_F0_MAX);   /* 40  samples */
    const int lmax = (int)(FEAT_SR / FEAT_F0_MIN);   /* 213 samples */

    for (int t = 0; t < T; t++) {
        const int16_t *x = pcm + t * FEAT_HOP;
        double r0 = 0.0;
        for (int j = 0; j < FEAT_N; j++) r0 += (double)x[j] * x[j];
        f0[t] = 0.0f;
        if (r0 / FEAT_N < 1e4) continue;   /* silence gate: rms < 100 */

        double best = 0.0;
        int bestL = 0;
        for (int L = lmin; L <= lmax; L++) {
            double r = 0.0, e1 = 0.0, e2 = 0.0;
            for (int j = 0; j < FEAT_N - L; j++) {
                const double a = x[j], b = x[j + L];
                r += a * b;
                e1 += a * a;
                e2 += b * b;
            }
            const double ncc = r / sqrt(e1 * e2 + 1e-12);
            if (ncc > best) { best = ncc; bestL = L; }
        }
        if (best > 0.5 && bestL > 0) f0[t] = (float)FEAT_SR / bestL;
    }
    return T;
}

float feat_mean_f0(const float *f0, int frames)
{
    double s = 0.0;
    int c = 0;
    for (int t = 0; t < frames; t++) {
        if (f0[t] > 0.0f) { s += f0[t]; c++; }
    }
    return c ? (float)(s / c) : 0.0f;
}

float feat_voiced_frac(const float *f0, int frames)
{
    int c = 0;
    for (int t = 0; t < frames; t++) if (f0[t] > 0.0f) c++;
    return frames > 0 ? (float)c / frames : 0.0f;
}

float feat_dtw(const float *a, int na, const float *b, int nb)
{
    if (na <= 0 || nb <= 0 || nb > DTW_MAX_FRAMES - 1) return 1e9f;

    static float prev[DTW_MAX_FRAMES];
    static float cur[DTW_MAX_FRAMES];
    const float INF = 1e30f;

    for (int j = 0; j <= nb; j++) prev[j] = INF;
    prev[0] = 0.0f;

    for (int i = 1; i <= na; i++) {
        cur[0] = INF;
        for (int j = 1; j <= nb; j++) {
            float d = 0.0f;
            for (int c = 0; c < FEAT_NCEP; c++) {
                const float diff = a[(i - 1) * FEAT_NCEP + c] - b[(j - 1) * FEAT_NCEP + c];
                d += diff * diff;
            }
            d = sqrtf(d);
            float best = prev[j];
            if (cur[j - 1] < best) best = cur[j - 1];
            if (prev[j - 1] < best) best = prev[j - 1];
            cur[j] = d + best;
        }
        memcpy(prev, cur, (size_t)(nb + 1) * sizeof(float));
    }
    return prev[nb] / (float)(na + nb);
}

static int frame_is_speech(const int16_t *x, float thr)
{
    double s = 0.0;
    for (int j = 0; j < FEAT_N; j++) s += (double)x[j] * x[j];
    return sqrt(s / FEAT_N) > thr;
}

void feat_trim(const int16_t *pcm, int n, float rms_thr, int *start, int *end)
{
    const int T = feat_nframes(n);
    int first = -1, last = -1;
    for (int t = 0; t < T; t++) {
        if (frame_is_speech(pcm + t * FEAT_HOP, rms_thr)) {
            if (first < 0) first = t;
            last = t;
        }
    }
    if (first < 0) { *start = 0; *end = 0; return; }
    *start = first * FEAT_HOP;
    int e = last * FEAT_HOP + FEAT_N;
    if (e > n) e = n;
    *end = e;
}

static void push_seg(int s_frame, int l_frame, int n, int min_len,
                     feat_seg_t *segs, int *count, int max_segs)
{
    const int start = s_frame * FEAT_HOP;
    int end = l_frame * FEAT_HOP + FEAT_N;
    if (end > n) end = n;
    if (end - start >= min_len && *count < max_segs) {
        segs[*count].start = start;
        segs[*count].end = end;
        (*count)++;
    }
}

int feat_segments(const int16_t *pcm, int n, float rms_thr, int min_pause,
                  int min_len, feat_seg_t *segs, int max_segs)
{
    const int T = feat_nframes(n);
    const int need = (min_pause + FEAT_HOP - 1) / FEAT_HOP;   /* pause in frames */
    int count = 0, open = 0, seg_s = 0, last = 0, gap = 0;

    for (int t = 0; t < T; t++) {
        if (frame_is_speech(pcm + t * FEAT_HOP, rms_thr)) {
            if (!open) { open = 1; seg_s = t; }
            last = t;
            gap = 0;
        } else if (open) {
            gap++;
            if (gap >= need) {
                push_seg(seg_s, last, n, min_len, segs, &count, max_segs);
                open = 0;
                gap = 0;
            }
        }
    }
    if (open) push_seg(seg_s, last, n, min_len, segs, &count, max_segs);
    return count;
}


========================================================================================
APPENDIX LISTING 05: firmware/src/audio.h
========================================================================================

/*
 * audio.h - microphone (INMP441) capture and speaker (MAX98357A) playback.
 */
#ifndef PRONOVOX_AUDIO_H
#define PRONOVOX_AUDIO_H

#include <stdint.h>

struct RecResult {
    int n;                    /* samples recorded (includes trailing silence) */
    bool heard;               /* true if speech was detected */
    uint32_t t_speech_start;  /* millis() at first speech block */
    uint32_t t_speech_end;    /* millis() at last speech block */
};

/* Start the two I2S channels: mic on I2S0 (RX), amplifier on I2S1 (TX). */
bool audio_begin();

/* Load a 16 kHz mono 16-bit WAV from LittleFS into PSRAM.
 * Returns sample count, or -1. Free the buffer with free(). */
int audio_load_wav(const char *path, int16_t **out);

/* Play PCM through the amplifier. Blocks until finished. */
void audio_play(const int16_t *pcm, int n);

/* Record until: speech then END_SILENCE_MS of quiet, OR max_n samples,
 * OR no speech within no_speech_timeout_ms, OR stop_now() returns true.
 * stop_now may be nullptr. */
RecResult audio_record(int16_t *buf, int max_n, bool (*stop_now)(),
                       uint32_t no_speech_timeout_ms);

#endif /* PRONOVOX_AUDIO_H */


========================================================================================
APPENDIX LISTING 06: firmware/src/audio.cpp
========================================================================================

/*
 * audio.cpp - INMP441 microphone and MAX98357A amplifier over I2S.
 * Uses the ESP-IDF "std" I2S driver, which is available in Arduino-ESP32 3.x.
 */
#include "audio.h"
#include "config.h"

#include <Arduino.h>
#include <LittleFS.h>
#include <driver/i2s_std.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

static i2s_chan_handle_t s_mic = nullptr;   /* RX, I2S0 */
static i2s_chan_handle_t s_amp = nullptr;   /* TX, I2S1 */

bool audio_begin()
{
    /* ---- Microphone: INMP441, L/R pin tied to GND -> data on LEFT slot ---- */
    i2s_chan_config_t rx_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    if (i2s_new_channel(&rx_cfg, nullptr, &s_mic) != ESP_OK) return false;

    i2s_std_config_t mic_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SR),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT,
                                                        I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = (gpio_num_t)PIN_MIC_SCK,
            .ws   = (gpio_num_t)PIN_MIC_WS,
            .dout = I2S_GPIO_UNUSED,
            .din  = (gpio_num_t)PIN_MIC_SD,
        },
    };
    mic_cfg.slot_cfg.slot_mask = I2S_STD_SLOT_LEFT;
    if (i2s_channel_init_std_mode(s_mic, &mic_cfg) != ESP_OK) return false;
    if (i2s_channel_enable(s_mic) != ESP_OK) return false;

    /* ---- Amplifier: MAX98357A, stereo frames with the same sample in both slots ---- */
    i2s_chan_config_t tx_cfg = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
    if (i2s_new_channel(&tx_cfg, &s_amp, nullptr) != ESP_OK) return false;

    i2s_std_config_t amp_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SR),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,
                                                        I2S_SLOT_MODE_STEREO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = (gpio_num_t)PIN_AMP_BCLK,
            .ws   = (gpio_num_t)PIN_AMP_LRC,
            .dout = (gpio_num_t)PIN_AMP_DIN,
            .din  = I2S_GPIO_UNUSED,
        },
    };
    if (i2s_channel_init_std_mode(s_amp, &amp_cfg) != ESP_OK) return false;
    if (i2s_channel_enable(s_amp) != ESP_OK) return false;
    return true;
}

/* Read n mono int16 samples from the microphone (blocking). */
static int mic_read(int16_t *out, int n)
{
    static int32_t raw[512];
    int got = 0;
    while (got < n) {
        const int chunk = (n - got) < 512 ? (n - got) : 512;
        size_t bytes = 0;
        if (i2s_channel_read(s_mic, raw, (size_t)chunk * 4, &bytes, portMAX_DELAY) != ESP_OK) break;
        const int ns = (int)(bytes / 4);
        for (int i = 0; i < ns; i++) {
            int32_t v = raw[i] >> MIC_SHIFT;          /* 24-bit left-justified -> 16-bit */
            if (v > 32767) v = 32767;
            if (v < -32768) v = -32768;
            out[got++] = (int16_t)v;
        }
        if (ns == 0) break;
    }
    return got;
}

int audio_load_wav(const char *path, int16_t **out)
{
    *out = nullptr;
    File f = LittleFS.open(path, "r");
    if (!f) return -1;

    char riff[12];
    if (f.read((uint8_t *)riff, 12) != 12 || memcmp(riff, "RIFF", 4) != 0 ||
        memcmp(riff + 8, "WAVE", 4) != 0) {
        f.close();
        return -1;
    }

    bool fmt_ok = false;
    while (f.available() >= 8) {
        char id[4];
        uint32_t size = 0;
        if (f.read((uint8_t *)id, 4) != 4) break;
        if (f.read((uint8_t *)&size, 4) != 4) break;

        if (memcmp(id, "fmt ", 4) == 0) {
            uint16_t fmt[8];                     /* audioFormat, channels, rate, ..., bits */
            if (size < 16 || f.read((uint8_t *)fmt, 16) != 16) break;
            const uint16_t channels = fmt[1];
            const uint32_t rate = (uint32_t)fmt[2] | ((uint32_t)fmt[3] << 16);
            const uint16_t bits = fmt[7];
            fmt_ok = (channels == 1 && rate == AUDIO_SR && bits == 16);
            f.seek(f.position() + (size - 16));  /* skip any extra fmt bytes */
        } else if (memcmp(id, "data", 4) == 0) {
            if (!fmt_ok) break;
            const int n = (int)(size / 2);
            int16_t *buf = (int16_t *)ps_malloc((size_t)n * 2 + 2);
            if (!buf) break;
            const size_t got = f.read((uint8_t *)buf, (size_t)n * 2);
            f.close();
            if (got != (size_t)n * 2) { free(buf); return -1; }
            *out = buf;
            return n;
        } else {
            f.seek(f.position() + size + (size & 1));  /* skip unknown chunk */
        }
    }
    f.close();
    return -1;
}

void audio_play(const int16_t *pcm, int n)
{
    static int16_t stereo[512];                  /* 256 frames of L,R pairs */
    int i = 0;
    while (i < n) {
        const int m = (n - i) < 256 ? (n - i) : 256;
        for (int j = 0; j < m; j++) {
            const int16_t s = (int16_t)(pcm[i + j] >> AMP_ATTEN_SHIFT);
            stereo[2 * j] = s;
            stereo[2 * j + 1] = s;
        }
        size_t written = 0;
        i2s_channel_write(s_amp, stereo, (size_t)m * 4, &written, portMAX_DELAY);
        i += m;
    }
}

RecResult audio_record(int16_t *buf, int max_n, bool (*stop_now)(),
                       uint32_t no_speech_timeout_ms)
{
    RecResult r = {0, false, 0, 0};
    const int BLOCK = AUDIO_SR / 50;             /* 20 ms blocks */
    const uint32_t t0 = millis();
    uint32_t silence_ms = 0;
    bool started = false;

    while (r.n < max_n) {
        const int want = (max_n - r.n) < BLOCK ? (max_n - r.n) : BLOCK;
        const int got = mic_read(buf + r.n, want);
        if (got <= 0) break;

        double ss = 0.0;
        for (int i = 0; i < got; i++) ss += (double)buf[r.n + i] * buf[r.n + i];
        const bool speech = sqrt(ss / got) > VAD_RMS_THR;
        r.n += got;

        const uint32_t now = millis();
        if (speech) {
            if (!started) { started = true; r.heard = true; r.t_speech_start = now; }
            r.t_speech_end = now;
            silence_ms = 0;
        } else {
            silence_ms += (uint32_t)got * 1000 / AUDIO_SR;
        }

        if (started && silence_ms >= END_SILENCE_MS) break;
        if (!started && (now - t0) >= no_speech_timeout_ms) break;
        if (stop_now && stop_now()) break;
    }
    return r;
}


========================================================================================
APPENDIX LISTING 07: firmware/src/modem.h
========================================================================================

/*
 * modem.h - A7670E 4G LTE Cat-1 module driven over UART with AT commands.
 */
#ifndef PRONOVOX_MODEM_H
#define PRONOVOX_MODEM_H

/* Start UART1, pulse PWRKEY if the module is off, turn echo off. */
bool modem_power_on();

/* True if the SIM is ready and the module is registered (LTE or 2G/3G). */
bool modem_sim_and_net_ok();

/* Clock from the network, "yy/MM/dd,hh:mm:ss+zz" (zz in quarter hours). */
bool modem_clock(char *out, int out_len);

/* Open the IP bearer (APN + PDP attach + NETOPEN). */
bool modem_attach_data();

/* Publish one QoS-1 message to the MQTT broker over TCP (TLS: see README). */
bool modem_mqtt_publish(const char *topic, const char *payload);

/* Send a text SMS in GSM 7-bit mode. */
bool modem_send_sms(const char *number, const char *text);

#endif /* PRONOVOX_MODEM_H */


========================================================================================
APPENDIX LISTING 08: firmware/src/modem.cpp
========================================================================================

/*
 * modem.cpp - A7670E AT command driver.
 *
 * AT sequences follow the SIMCom A76xx family (CMQTT for MQTT, CMGS for SMS).
 * VERIFY every command against the A7670 AT Command Manual for your firmware
 * revision before field use. Each step logs its reply on the USB serial port
 * (set MODEM_DEBUG to 1 to see raw replies).
 */
#include "modem.h"
#include "config.h"

#include <Arduino.h>
#include <stdio.h>
#include <string.h>

#define MODEM_DEBUG 0

/* Wait until `token` appears in the reply (true), or ERROR / timeout (false). */
static bool waitFor(const char *token, uint32_t timeout_ms, String *got = nullptr)
{
    String buf;
    const uint32_t t0 = millis();
    while (millis() - t0 < timeout_ms) {
        while (Serial1.available()) buf += (char)Serial1.read();
        if (token && buf.indexOf(token) >= 0) {
            if (got) *got = buf;
            return true;
        }
        if (buf.indexOf("ERROR") >= 0) {
            if (got) *got = buf;
            return false;
        }
        delay(5);
    }
    if (got) *got = buf;
#if MODEM_DEBUG
    Serial.printf("[modem] timeout waiting for %s, got: %s\n", token ? token : "-", buf.c_str());
#endif
    return false;
}

static bool at(const char *cmd, const char *expect = "OK", uint32_t timeout_ms = 2000,
               String *got = nullptr)
{
    while (Serial1.available()) Serial1.read();
    Serial1.print(cmd);
    Serial1.print("\r\n");
#if MODEM_DEBUG
    Serial.printf("[modem] >> %s\n", cmd);
#endif
    return waitFor(expect, timeout_ms, got);
}

/* For commands that answer with '>' and then accept raw bytes (CMQTTTOPIC, CMQTTPAYLOAD). */
static bool sendAfterPrompt(const char *cmd, const char *data)
{
    while (Serial1.available()) Serial1.read();
    Serial1.print(cmd);
    Serial1.print("\r\n");
    if (!waitFor(">", 5000)) return false;
    Serial1.print(data);
    return waitFor("OK", 5000);
}

static bool regState(const String &r)
{
    /* +CREG/+CEREG: <n>,<stat>  stat 1 = home, 5 = roaming */
    return r.indexOf(",1") >= 0 || r.indexOf(",5") >= 0;
}

bool modem_power_on()
{
    Serial1.begin(MODEM_BAUD, SERIAL_8N1, PIN_MODEM_RX, PIN_MODEM_TX);
    pinMode(PIN_MODEM_PWRKEY, OUTPUT);
    digitalWrite(PIN_MODEM_PWRKEY, HIGH);

    bool alive = at("AT", "OK", 800);
    if (!alive) {
        /* Module is off: pulse PWRKEY low to power it on. */
        digitalWrite(PIN_MODEM_PWRKEY, LOW);
        delay(1200);
        digitalWrite(PIN_MODEM_PWRKEY, HIGH);
        for (int i = 0; i < 20 && !alive; i++) {
            delay(500);
            alive = at("AT", "OK", 800);
        }
    }
    if (alive) {
        at("ATE0");          /* echo off */
        at("AT+CMEE=2");     /* verbose error codes */
    }
    return alive;
}

bool modem_sim_and_net_ok()
{
    String r;
    if (!at("AT+CPIN?", "OK", 3000, &r) || r.indexOf("READY") < 0) return false;
    at("AT+CEREG?", "OK", 3000, &r);         /* LTE registration */
    if (regState(r)) return true;
    at("AT+CREG?", "OK", 3000, &r);          /* 2G/3G registration, used by SMS */
    return regState(r);
}

bool modem_clock(char *out, int out_len)
{
    String r;
    if (!at("AT+CCLK?", "OK", 2000, &r)) return false;
    const int a = r.indexOf('"');
    const int b = r.indexOf('"', a + 1);
    if (a < 0 || b <= a) return false;
    String v = r.substring(a + 1, b);
    snprintf(out, out_len, "%s", v.c_str());
    return true;
}

bool modem_attach_data()
{
    char cmd[96];
    snprintf(cmd, sizeof cmd, "AT+CGDCONT=1,\"IP\",\"%s\"", APN);
    at(cmd, "OK", 3000);                       /* ERROR here is harmless if already set */
    at("AT+CGATT=1", "OK", 10000);

    String r;
    if (at("AT+NETOPEN", "+NETOPEN: 0", 15000, &r)) return true;
    /* Already open from an earlier call counts as success. */
    return r.indexOf("already") >= 0 || r.indexOf("+NETOPEN: 1") >= 0;
}

bool modem_mqtt_publish(const char *topic, const char *payload)
{
    char cmd[200];

    at("AT+CMQTTSTART", "OK", 10000);          /* may already be started */
    at("AT+CMQTTDISC=0,60", "OK", 3000);       /* drop any stale session */
    at("AT+CMQTTREL=0", "OK", 2000);
    snprintf(cmd, sizeof cmd, "AT+CMQTTACCQ=0,\"%s\"", DEVICE_ID);
    at(cmd, "OK", 5000);

    if (MQTT_USER[0]) {
        snprintf(cmd, sizeof cmd, "AT+CMQTTCONNECT=0,\"tcp://%s:%d\",60,1,\"%s\",\"%s\"",
                 MQTT_HOST, MQTT_PORT, MQTT_USER, MQTT_PASS);
    } else {
        snprintf(cmd, sizeof cmd, "AT+CMQTTCONNECT=0,\"tcp://%s:%d\",60,1",
                 MQTT_HOST, MQTT_PORT);
    }
    bool ok = at(cmd, "+CMQTTCONNECT: 0,0", 20000);

    if (ok) {
        snprintf(cmd, sizeof cmd, "AT+CMQTTTOPIC=0,%d", (int)strlen(topic));
        ok = sendAfterPrompt(cmd, topic);
    }
    if (ok) {
        snprintf(cmd, sizeof cmd, "AT+CMQTTPAYLOAD=0,%d", (int)strlen(payload));
        ok = sendAfterPrompt(cmd, payload);
    }
    if (ok) {
        /* qos=1, timeout=60 s, retain=0, dup=0 */
        ok = at("AT+CMQTTPUB=0,1,60,0,0", "+CMQTTPUB: 0,0", 30000);
    }

    at("AT+CMQTTDISC=0,60", "OK", 5000);
    at("AT+CMQTTREL=0", "OK", 3000);
    at("AT+CMQTTSTOP", "OK", 5000);
    return ok;
}

bool modem_send_sms(const char *number, const char *text)
{
    at("AT+CMGF=1", "OK", 2000);               /* text mode */
    at("AT+CSCS=\"GSM\"", "OK", 2000);         /* GSM 7-bit alphabet */

    char cmd[64];
    snprintf(cmd, sizeof cmd, "AT+CMGS=\"%s\"", number);
    while (Serial1.available()) Serial1.read();
    Serial1.print(cmd);
    Serial1.print("\r\n");
    if (!waitFor(">", 5000)) return false;

    Serial1.print(text);
    Serial1.write((uint8_t)0x1A);              /* Ctrl+Z sends the message */
    return waitFor("+CMGS:", 60000);
}


========================================================================================
APPENDIX LISTING 09: firmware/src/store.h
========================================================================================

/*
 * store.h - LittleFS storage: roster, passage, and the report delivery queue.
 */
#ifndef PRONOVOX_STORE_H
#define PRONOVOX_STORE_H

#include "config.h"

#define MAX_ROSTER      50
#define MAX_WORD_LEN    32
#define MAX_QUEUE_ITEMS 100              /* reports waiting for MQTT; oldest are sent first */

/* File stem of a word's reference: lower case, apostrophe replaced by "_".
 * for -> "for", don't -> "don_t". Must match ml/pronovox_features.py lexicon_stem(). */
void lexicon_stem(const char *word, char *out, int out_len);

/* Load learner codes from ROSTER_FILE. Returns count. */
int roster_load(char names[MAX_ROSTER][16]);

/* Load passage: line 1 = passage id, following lines = words. Returns false if missing. */
bool passage_load(char pid[24], char words[MAX_WORDS][MAX_WORD_LEN], int *nw);

/* Queue a report until it is delivered (status PENDING). */
bool queue_save(const char *session_id, const char *json);

/* Remove a delivered report from the queue (status SENT). */
bool queue_delete(const char *session_id);

/* List session ids still waiting. Returns count. */
int queue_list(char ids[MAX_QUEUE_ITEMS][48], int max_ids);

/* Read a queued report into out. */
bool queue_read(const char *session_id, char *out, int out_len);

#endif /* PRONOVOX_STORE_H */


========================================================================================
APPENDIX LISTING 10: firmware/src/store.cpp
========================================================================================

/*
 * store.cpp - LittleFS helpers. Reports are kept on flash until the server
 * acknowledges them, so a dead network does not lose a session.
 */
#include "store.h"

#include <Arduino.h>
#include <LittleFS.h>
#include <ctype.h>
#include <string.h>

void lexicon_stem(const char *word, char *out, int out_len)
{
    int i = 0;
    for (; word[i] && i < out_len - 1; i++) {
        const char c = word[i];
        out[i] = (c == '\'') ? '_' : (char)tolower((unsigned char)c);
    }
    out[i] = 0;
}

int roster_load(char names[MAX_ROSTER][16])
{
    File f = LittleFS.open(ROSTER_FILE, "r");
    if (!f) return 0;
    int n = 0;
    while (f.available() && n < MAX_ROSTER) {
        String line = f.readStringUntil('\n');
        line.trim();
        if (line.length() == 0 || line.length() >= 16) continue;
        strncpy(names[n], line.c_str(), 15);
        names[n][15] = 0;
        n++;
    }
    f.close();
    return n;
}

bool passage_load(char pid[24], char words[MAX_WORDS][MAX_WORD_LEN], int *nw)
{
    *nw = 0;
    File f = LittleFS.open(PASSAGE_DIR "/words.txt", "r");
    if (!f) return false;

    String id = f.readStringUntil('\n');
    if (id.length() >= 3 && (unsigned char)id[0] == 0xEF &&
        (unsigned char)id[1] == 0xBB && (unsigned char)id[2] == 0xBF) {
        id = id.substring(3);                   /* UTF-8 byte-order mark from Notepad */
    }
    id.trim();
    strncpy(pid, id.c_str(), 23);
    pid[23] = 0;

    String rest = f.readString();
    f.close();

    /* Reject accented letters (for example n-tilde): each byte would split the word. */
    const int len = (int)rest.length();
    for (int k = 0; k < len; k++) {
        if ((unsigned char)rest[k] >= 128) {
            Serial.println("ERROR: passage has non-ASCII letters (for example n-tilde). "
                           "Respell those words in words.txt.");
            *nw = 0;
            return false;
        }
    }

    /* Tokenise like ml/pronovox_features.py passage_words(): letters, ', - ; lowercase. */
    String cur;
    for (int k = 0; k <= len; k++) {
        const char c = (k < len) ? rest[k] : ' ';
        if (isalpha((unsigned char)c) || c == '\'' || c == '-') {
            if ((int)cur.length() < MAX_WORD_LEN - 1) cur += (char)tolower((unsigned char)c);
        } else if (cur.length() > 0) {
            if (*nw < MAX_WORDS) {
                strncpy(words[*nw], cur.c_str(), MAX_WORD_LEN - 1);
                words[*nw][MAX_WORD_LEN - 1] = 0;
                (*nw)++;
            }
            cur = "";
        }
    }
    return *nw > 0;
}

static void queue_path(const char *session_id, char *out, int n)
{
    snprintf(out, n, QUEUE_DIR "/%s.json", session_id);
}

bool queue_save(const char *session_id, const char *json)
{
    if (!LittleFS.exists(QUEUE_DIR)) LittleFS.mkdir(QUEUE_DIR);
    char path[96];
    queue_path(session_id, path, sizeof path);
    File f = LittleFS.open(path, "w");
    if (!f) return false;
    const size_t written = f.print(json);
    f.close();
    return written > 0;
}

bool queue_delete(const char *session_id)
{
    char path[96];
    queue_path(session_id, path, sizeof path);
    return LittleFS.remove(path);
}

int queue_list(char ids[MAX_QUEUE_ITEMS][48], int max_ids)
{
    File dir = LittleFS.open(QUEUE_DIR);
    if (!dir || !dir.isDirectory()) return 0;
    int n = 0;
    File f = dir.openNextFile();
    while (f && n < max_ids && n < MAX_QUEUE_ITEMS) {
        String name = String(f.name());
        const int slash = name.lastIndexOf('/');
        if (slash >= 0) name = name.substring(slash + 1);
        if (name.endsWith(".json")) {
            name = name.substring(0, name.length() - 5);
            strncpy(ids[n], name.c_str(), 47);
            ids[n][47] = 0;
            n++;
        }
        f = dir.openNextFile();
    }
    return n;
}

bool queue_read(const char *session_id, char *out, int out_len)
{
    char path[96];
    queue_path(session_id, path, sizeof path);
    File f = LittleFS.open(path, "r");
    if (!f) return false;
    const size_t n = f.readBytes(out, out_len - 1);
    f.close();
    out[n] = 0;
    return n > 0;
}


========================================================================================
APPENDIX LISTING 11: firmware/src/scorer.h
========================================================================================

/*
 * scorer.h - on-device pronunciation scoring.
 *
 * For each target word the device compares the learner's segment with the
 * tutor's model recording of that word (template matching with DTW) and
 * adds prosody features (speed, pitch, voicing). A logistic-regression model
 * trained by ml/train_model.py turns those four numbers into P(correct).
 */
#ifndef PRONOVOX_SCORER_H
#define PRONOVOX_SCORER_H

#include <stdint.h>

struct TplHeader {              /* binary layout written by ml/pronovox_features.py */
    uint32_t frames;
    uint32_t ncep;
    float    f0;                /* mean F0 of the model recording (Hz, 0 = unvoiced) */
    float    reserved;
};

struct Template {
    int   frames = 0;
    float f0 = 0.0f;
    float *mfcc = nullptr;      /* frames x 13, CMN applied; PSRAM */
};

/* Load /passage/t_<i>.bin into PSRAM. */
bool tpl_load(const char *path, Template &t);

/* Release template memory. */
void tpl_free(Template &t);

/* P(word was pronounced correctly), 0..1. pcm is one word segment (16 kHz). */
float score_word(const int16_t *pcm, int n, const Template &t);

/* Same as score_word, and copies the 4 features [dtw, log duration ratio,
 * log F0 ratio, voiced fraction] into x_out (4 floats) when x_out != nullptr.
 * Used by ml/tests to check device features against Python. */
float score_word_ex(const int16_t *pcm, int n, const Template &t, float *x_out);

#endif /* PRONOVOX_SCORER_H */


========================================================================================
APPENDIX LISTING 12: firmware/src/scorer.cpp
========================================================================================

/*
 * scorer.cpp - on-device word scoring (runs on the ESP32-S3).
 *
 * Per word:
 *   1. trim silence, MFCC (13), cepstral mean normalisation
 *   2. DTW distance to the tutor's model recording (template)
 *   3. speed (log duration ratio), pitch (log F0 ratio), voicing fraction
 *   4. standardise with the training mean/std, apply logistic regression
 * The weights come from model_params.h, generated by ml/train_model.py.
 */
#include "scorer.h"
#include "config.h"
#include "speech_features.h"
#include "model_params.h"

#include <Arduino.h>
#include <LittleFS.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

bool tpl_load(const char *path, Template &t)
{
    tpl_free(t);
    File f = LittleFS.open(path, "r");
    if (!f) return false;

    TplHeader h;
    if ((size_t)f.read((uint8_t *)&h, sizeof h) != sizeof h ||
        h.ncep != (uint32_t)FEAT_NCEP || h.frames < 2) {
        f.close();
        return false;
    }

    const size_t bytes = (size_t)h.frames * FEAT_NCEP * sizeof(float);
    float *buf = (float *)ps_malloc(bytes);
    if (!buf) { f.close(); return false; }
    if ((size_t)f.read((uint8_t *)buf, bytes) != bytes) {
        free(buf);
        f.close();
        return false;
    }
    f.close();

    t.frames = (int)h.frames;
    t.f0 = h.f0;
    t.mfcc = buf;
    return true;
}

void tpl_free(Template &t)
{
    if (t.mfcc) free(t.mfcc);
    t.mfcc = nullptr;
    t.frames = 0;
    t.f0 = 0.0f;
}

float score_word_ex(const int16_t *pcm, int n, const Template &t, float *x_out)
{
    float x[MODEL_NFEAT] = {0.0f, 0.0f, 0.0f, 0.0f};

    int s = 0, e = 0;
    feat_trim(pcm, n, VAD_RMS_THR, &s, &e);
    const int m = e - s;
    const int T = feat_nframes(m);

    if (T < 2 || t.frames < 2 || !t.mfcc) {
        if (x_out) memcpy(x_out, x, sizeof x);
        return 0.0f;                              /* no usable speech */
    }

    const int16_t *seg = pcm + s;
    float *mf = (float *)ps_malloc(sizeof(float) * (size_t)T * FEAT_NCEP);
    float *f0 = (float *)ps_malloc(sizeof(float) * (size_t)T);
    if (!mf || !f0) {
        free(mf);
        free(f0);
        if (x_out) memcpy(x_out, x, sizeof x);
        return 0.0f;
    }

    feat_mfcc(seg, m, mf, T);
    feat_cmn(mf, T);
    feat_pitch(seg, m, f0, T);

    const float mf0 = feat_mean_f0(f0, T);
    x[0] = feat_dtw(mf, T, t.mfcc, t.frames);                       /* DTW distance */
    x[1] = logf(((float)T + 1.0f) / ((float)t.frames + 1.0f));      /* speed ratio */
    x[2] = (mf0 > 0.0f && t.f0 > 0.0f) ? logf(mf0 / t.f0) : 0.0f;   /* pitch ratio */
    x[3] = feat_voiced_frac(f0, T);                                  /* voicing */

    free(mf);
    free(f0);

    if (x[0] >= 1e8f) {                           /* DTW could not be computed */
        if (x_out) memcpy(x_out, x, sizeof x);
        return 0.0f;
    }

    float z = MODEL_B;
    for (int i = 0; i < MODEL_NFEAT; i++) {
        z += MODEL_W[i] * ((x[i] - MODEL_MEAN[i]) / MODEL_STD[i]);
    }
    if (x_out) memcpy(x_out, x, sizeof x);
    return 1.0f / (1.0f + expf(-z));
}

float score_word(const int16_t *pcm, int n, const Template &t)
{
    return score_word_ex(pcm, n, t, nullptr);
}


========================================================================================
APPENDIX LISTING 13: firmware/src/main.cpp
========================================================================================

/*
 * main.cpp - PRONOVOX device firmware (ESP32-S3 + A7670E 4G modem).
 *
 * Session flow (reading-assessment flowchart, Figure 8 of the paper):
 *   1. Learner selection: short tap = next learner, long hold = confirm.
 *   2. Passage prompt is played through the speaker.
 *   3. The learner reads; audio is recorded until a pause of END_SILENCE_MS.
 *   4. The recording is split into words (pauses >= PAUSE_MS) and each word
 *      is scored on the device (scorer.cpp).
 *   5. Corrective feedback: green eyes when correct. For each incorrect word:
 *      red eyes, the tutor's model word is played, the learner re-reads.
 *   6. Metrics: word reading accuracy (Eq. 1) and WCPM, plus timing.
 *   7. Report is saved to flash (PENDING), then sent over MQTT (4G). If MQTT
 *      fails, it is sent as an SMS summary (Figure 13). If that fails too, it
 *      stays queued and is retried at the next session or power-on.
 */
#include <Arduino.h>
#include <LittleFS.h>
#include <math.h>
#include <stdio.h>
#include <string.h>

#include "config.h"
#include "speech_features.h"
#include "audio.h"
#include "modem.h"
#include "store.h"
#include "scorer.h"
#include "model_params.h"

/* ---------------- Eyes: two RGB LEDs, common cathode ---------------- */

enum EyeColor { EYES_OFF, EYES_GREEN, EYES_RED, EYES_WHITE };

static void eyes(EyeColor c)
{
    static const uint8_t pins[2][3] = {
        {PIN_EYE_L_R, PIN_EYE_L_G, PIN_EYE_L_B},
        {PIN_EYE_R_R, PIN_EYE_R_G, PIN_EYE_R_B},
    };
    int rgb[3] = {0, 0, 0};
    if (c == EYES_RED) rgb[0] = 1;
    else if (c == EYES_GREEN) rgb[1] = 1;
    else if (c == EYES_WHITE) rgb[0] = rgb[1] = rgb[2] = 1;

    for (int side = 0; side < 2; side++)
        for (int k = 0; k < 3; k++)
            digitalWrite(pins[side][k], rgb[k] ? HIGH : LOW);
}

static void blink_green(int times)
{
    for (int i = 0; i < times; i++) {
        eyes(EYES_GREEN); delay(120);
        eyes(EYES_OFF);   delay(120);
    }
}

static void blink_red(int times)
{
    for (int i = 0; i < times; i++) {
        eyes(EYES_RED); delay(250);
        eyes(EYES_OFF); delay(250);
    }
}

/* ---------------- Touch feather (TOUCH1 copper pad) ---------------- */

static uint32_t s_touch_base = 1;

static void touch_calibrate()
{
    uint64_t acc = 0;
    for (int i = 0; i < 64; i++) {
        acc += touchRead(PIN_TOUCH);
        delay(10);
    }
    s_touch_base = (uint32_t)(acc / 64);
    if (s_touch_base == 0) s_touch_base = 1;
}

static bool touch_down()
{
    const float v = (float)touchRead(PIN_TOUCH);
    const float rel = fabsf(v - (float)s_touch_base) / (float)s_touch_base;
    return rel > TOUCH_REL_DELTA;
}

enum TouchEvt { TOUCH_NONE, TOUCH_TAP, TOUCH_HOLD };

static TouchEvt poll_touch()
{
    static bool down = false;
    static bool held = false;
    static uint32_t t_down = 0;

    const bool now = touch_down();
    if (now && !down) {
        down = true;
        held = false;
        t_down = millis();
        return TOUCH_NONE;
    }
    if (now && down && !held && (millis() - t_down) >= HOLD_MS) {
        held = true;
        Serial.printf("touch hold  (raw %lu, rest %lu)\n",
                      (unsigned long)touchRead(PIN_TOUCH), (unsigned long)s_touch_base);
        return TOUCH_HOLD;
    }
    if (!now && down) {
        down = false;
        if (!held && (millis() - t_down) >= 40) {
            Serial.printf("touch tap   (rest %lu)\n", (unsigned long)s_touch_base);
            return TOUCH_TAP;
        }
    }
    return TOUCH_NONE;
}

static bool stop_on_tap() { return poll_touch() == TOUCH_TAP; }

/* ---------------- Roster and selection ---------------- */

static char s_roster[MAX_ROSTER][16];
static int  s_nroster = 0;
static bool s_modem_ok = false;

static int select_learner()
{
    int idx = 0;
    blink_green(1);
    for (;;) {
        const TouchEvt e = poll_touch();
        if (e == TOUCH_TAP) {
            idx = (idx + 1) % s_nroster;
            blink_green(idx + 1);
        } else if (e == TOUCH_HOLD) {
            eyes(EYES_WHITE); delay(400); eyes(EYES_OFF);
            return idx;
        }
        delay(15);
    }
}

/* ---------------- Clock: "yy/MM/dd,hh:mm:ss+zz" -> ISO 8601 ---------------- */

static bool clock_parse(const char *raw, char *iso, int iso_n, char *hhmm, int hhmm_n)
{
    int y = 0, mo = 0, d = 0, h = 0, mi = 0, s = 0, tz = 0;
    if (sscanf(raw, "%d/%d/%d,%d:%d:%d%d", &y, &mo, &d, &h, &mi, &s, &tz) != 7) return false;
    const int tzm = tz * 15;                       /* zz counts quarter hours */
    const int a = tzm < 0 ? -tzm : tzm;
    snprintf(iso, iso_n, "20%02d-%02d-%02dT%02d:%02d:%02d%c%02d:%02d",
             y, mo, d, h, mi, s, tzm < 0 ? '-' : '+', a / 60, a % 60);
    snprintf(hhmm, hhmm_n, "%02d%02d", h, mi);
    return true;
}

/* ---------------- Delivery: MQTT first, SMS second, queue last ---------------- */

static bool deliver(const char *sid, const String &json, const char *learner,
                    float wra, float wcpm, int miscues, const char *hhmm)
{
    char topic[64];
    snprintf(topic, sizeof topic, MQTT_TOPIC_FMT, DEVICE_ID);

    if (!s_modem_ok) s_modem_ok = modem_power_on();      /* one retry of the modem */
    if (!s_modem_ok) {
        Serial.printf("modem offline: report %s stays queued\n", sid);
        return false;
    }

    /* Channel 1: MQTT over 4G (Figures 8 and 10). */
    for (int a = 1; a <= 3; a++) {
        if (modem_attach_data() && modem_mqtt_publish(topic, json.c_str())) {
            queue_delete(sid);
            Serial.printf("delivered %s over MQTT (attempt %d)\n", sid, a);
            return true;
        }
        Serial.printf("MQTT attempt %d failed\n", a);
        if (a < 3) delay(RETRY_WAIT_MS);
    }

    /* Channel 2: SMS summary with results link (Figure 13). */
    char sms[200];
    snprintf(sms, sizeof sms,
             "PRONOVOX: Learner %s done reading. To view more details, click this link: %s?l=%s&a=%d&w=%d&m=%d&t=%s",
             learner, RESULTS_BASE_URL, learner,
             (int)lroundf(wra), (int)lroundf(wcpm), miscues, hhmm);
    if (strlen(sms) > 160) {
        snprintf(sms, sizeof sms, "PRONOVOX %s: %s?l=%s&a=%d&w=%d&m=%d&t=%s",
                 learner, RESULTS_BASE_URL, learner,
                 (int)lroundf(wra), (int)lroundf(wcpm), miscues, hhmm);
    }
    for (int a = 1; a <= 3; a++) {
        if (modem_sim_and_net_ok() && modem_send_sms(COORDINATOR_PHONE, sms)) {
            /* The SMS is only a notification. The full report stays queued and is
             * sent over MQTT at the next opportunity (the server ignores duplicates). */
            Serial.printf("SMS sent for %s (attempt %d); report stays queued for MQTT\n", sid, a);
            return true;
        }
        Serial.printf("SMS attempt %d failed\n", a);
        if (a < 3) delay(RETRY_WAIT_MS);
    }

    Serial.printf("report %s kept in flash (PENDING)\n", sid);
    return false;
}

static void flush_pending()
{
    if (!s_modem_ok) return;
    static char ids[MAX_QUEUE_ITEMS][48];           /* static: keep the loop stack small */
    const int n = queue_list(ids, MAX_QUEUE_ITEMS);
    if (n == 0) return;
    if (!modem_attach_data()) return;

    static char body[3072];
    char topic[64];
    snprintf(topic, sizeof topic, MQTT_TOPIC_FMT, DEVICE_ID);
    int sent = 0;
    for (int i = 0; i < n; i++) {
        if (!queue_read(ids[i], body, sizeof body)) continue;
        if (!modem_mqtt_publish(topic, body)) {
            Serial.printf("MQTT still down: %d of %d queued reports sent\n", sent, n);
            break;                                  /* stop at the first failure */
        }
        queue_delete(ids[i]);
        sent++;
    }
    if (sent) Serial.printf("sent %d queued report(s)\n", sent);
}

/* ---------------- Corrective feedback for one word ---------------- */

static bool reread_word(const char *word, const Template &tp, int *retries)
{
    /* The model word is the professional recording of this spelled word. */
    char stem[40], wp[80];
    lexicon_stem(word, stem, sizeof stem);
    snprintf(wp, sizeof wp, LEXICON_DIR "/%s.wav", stem);
    int16_t *model = nullptr;
    const int mn = audio_load_wav(wp, &model);
    if (mn > 0) {
        eyes(EYES_RED);
        audio_play(model, mn);                    /* "model the word" */
        free(model);
    }

    const int cap = AUDIO_SR * MAX_RERECORD_SEC;
    bool ok = false;
    for (int a = 0; a < MAX_RETRIES_PER_WORD && !ok; a++) {
        (*retries)++;
        int16_t *buf = (int16_t *)ps_malloc((size_t)cap * 2);
        if (!buf) break;
        eyes(EYES_WHITE);
        const RecResult r2 = audio_record(buf, cap, nullptr, 3000);
        eyes(EYES_OFF);
        if (r2.heard && score_word(buf, r2.n, tp) >= MODEL_THRESHOLD) ok = true;
        free(buf);
        eyes(ok ? EYES_GREEN : EYES_RED);
        delay(500);
    }
    eyes(EYES_OFF);
    return ok;
}

/* ---------------- One reading session ---------------- */

static void release_templates(Template *tpl, int n)
{
    for (int i = 0; i < n; i++) tpl_free(tpl[i]);
}

static void run_session(const char *learner)
{
    char pid[24];
    static char words[MAX_WORDS][MAX_WORD_LEN];
    int nw = 0;
    if (!passage_load(pid, words, &nw)) {
        Serial.println("ERROR: /passage/words.txt missing");
        blink_red(3);
        return;
    }

    /* Reference pronunciation for each spelled word: /lexicon/<stem>.bin. */
    static Template tpl[MAX_WORDS];
    int missing = 0;
    for (int i = 0; i < nw; i++) {
        char stem[40], p[80];
        lexicon_stem(words[i], stem, sizeof stem);
        snprintf(p, sizeof p, LEXICON_DIR "/%s.bin", stem);
        if (!tpl_load(p, tpl[i])) {
            Serial.printf("ERROR: no reference pronunciation for '%s' (%s)\n", words[i], p);
            missing++;
        }
    }
    if (missing) {                      /* a configuration error: do not run a session */
        release_templates(tpl, nw);
        blink_red(3);
        return;
    }

    /* Passage prompt, if the tutor recorded one. */
    int16_t *prompt = nullptr;
    const int pn = audio_load_wav(PASSAGE_DIR "/prompt.wav", &prompt);
    if (pn > 0) {
        audio_play(prompt, pn);
        free(prompt);
    }

    /* Record the reading. */
    const int max_n = AUDIO_SR * MAX_REC_SEC;
    int16_t *rec = (int16_t *)ps_malloc((size_t)max_n * 2);
    if (!rec) {
        Serial.println("ERROR: PSRAM allocation failed");
        release_templates(tpl, nw);
        return;
    }
    eyes(EYES_WHITE);
    const RecResult rr = audio_record(rec, max_n, stop_on_tap, NO_SPEECH_TIMEOUT_MS);
    eyes(EYES_OFF);
    Serial.printf("recording: %d samples, speech %s, spoken for %.2f s\n", rr.n,
                  rr.heard ? "yes" : "no",
                  rr.heard ? (rr.t_speech_end - rr.t_speech_start) / 1000.0f : 0.0f);

    /* Split into words and score each one. */
    static feat_seg_t segs[MAX_WORDS];
    const int ns = rr.heard
        ? feat_segments(rec, rr.n, VAD_RMS_THR, PAUSE_SAMPLES, MIN_SEG_SAMPLES, segs, MAX_WORDS)
        : 0;
    Serial.printf("passage has %d words; %d speech segments found\n", nw, ns);

    static bool correct[MAX_WORDS];
    int ncorrect = 0;
    for (int i = 0; i < nw; i++) {
        const float p = (i < ns)
            ? score_word(rec + segs[i].start, segs[i].end - segs[i].start, tpl[i])
            : 0.0f;                                /* no segment = omitted word */
        correct[i] = (p >= MODEL_THRESHOLD);
        if (correct[i]) ncorrect++;
        Serial.printf("  %2d %-16s p=%.2f %s\n", i + 1, words[i], p,
                      (i < ns) ? (correct[i] ? "ok" : "MISS") : "omitted");
    }
    const uint32_t t_scored = millis();

    /* Metrics. */
    const int miscues = nw - ncorrect;
    const float wra = 100.0f * (float)(nw - miscues) / (float)nw;          /* Eq. 1 */
    const float read_s = rr.heard ? (rr.t_speech_end - rr.t_speech_start) / 1000.0f : 0.0f;
    float wcpm = read_s > 0.0f ? 60.0f * ncorrect / read_s : 0.0f;
    if (wcpm > 400.0f) wcpm = 400.0f;
    const bool frustration = wra <= FRUSTRATION_WRA;
    const uint32_t fb_latency = rr.heard ? (t_scored - rr.t_speech_end) : 0;

    /* Corrective feedback. */
    int retries = 0, resolved = 0;
    if (!rr.heard) {
        blink_red(2);                             /* nothing heard: no re-reads */
    } else {
        if (miscues == 0) { eyes(EYES_GREEN); delay(1200); }
        else              { eyes(EYES_RED);   delay(800); }
        eyes(EYES_OFF);
        for (int i = 0; i < nw; i++) {
            if (correct[i]) continue;
            if (reread_word(words[i], tpl[i], &retries)) resolved++;
        }
    }

    /* Report. */
    char clock_raw[40] = "";
    char iso[40] = "";
    char hhmm[8] = "0000";
    if (s_modem_ok && modem_clock(clock_raw, sizeof clock_raw)) {
        clock_parse(clock_raw, iso, sizeof iso, hhmm, sizeof hhmm);
    }
    char sid[64];
    snprintf(sid, sizeof sid, "%s-%s-%06lu", DEVICE_ID, hhmm,
             (unsigned long)(millis() % 1000000UL));

    String j;
    j.reserve(768 + nw * 16);
    j += "{\"v\":1";
    j += ",\"session_id\":\""; j += sid; j += "\"";
    j += ",\"device_id\":\""; j += DEVICE_ID; j += "\"";
    j += ",\"learner_id\":\""; j += learner; j += "\"";
    j += ",\"passage_id\":\""; j += pid; j += "\"";
    j += ",\"ts\":\""; j += iso; j += "\"";
    j += ",\"rec_ok\":"; j += rr.heard ? "true" : "false";
    j += ",\"total_words\":"; j += nw;
    j += ",\"correct_words\":"; j += ncorrect;
    j += ",\"miscues\":"; j += miscues;
    j += ",\"wra\":"; j += String(wra, 1);
    j += ",\"wcpm\":"; j += String(wcpm, 1);
    j += ",\"reading_seconds\":"; j += String(read_s, 2);
    j += ",\"frustration\":"; j += frustration ? "true" : "false";
    j += ",\"mispronounced\":[";
    bool first = true;
    for (int i = 0; i < nw; i++) {
        if (correct[i]) continue;
        if (!first) j += ",";
        j += "\""; j += words[i]; j += "\"";
        first = false;
    }
    j += "]";
    j += ",\"fb_latency_ms\":"; j += (unsigned long)fb_latency;
    j += ",\"retries\":"; j += retries;
    j += ",\"resolved\":"; j += resolved;
    j += "}";

    Serial.printf("session %s: WRA=%.1f%% WCPM=%.1f miscues=%d retries=%d\n",
                  sid, wra, wcpm, miscues, retries);

    /* Save first (PENDING), then deliver. */
    if (!queue_save(sid, j.c_str())) {
        Serial.println("WARNING: could not store the report in flash (full or damaged)");
    }
    deliver(sid, j, learner, wra, wcpm, miscues, hhmm);

    free(rec);
    release_templates(tpl, nw);
}

/* ---------------- Arduino entry points ---------------- */

void setup()
{
    Serial.begin(115200);
    delay(1500);
    Serial.printf("\nPRONOVOX %s starting\n", DEVICE_ID);

    static const uint8_t eye_pins[6] = {
        PIN_EYE_L_R, PIN_EYE_L_G, PIN_EYE_L_B, PIN_EYE_R_R, PIN_EYE_R_G, PIN_EYE_R_B,
    };
    for (int i = 0; i < 6; i++) pinMode(eye_pins[i], OUTPUT);
    eyes(EYES_OFF);

    if (!LittleFS.begin(true)) Serial.println("LittleFS mount FAILED");
    touch_calibrate();
    Serial.printf("touch baseline %lu\n", (unsigned long)s_touch_base);

    if (!audio_begin()) Serial.println("I2S init FAILED");

    s_nroster = roster_load(s_roster);
    if (s_nroster == 0) Serial.println("roster.txt missing or empty");

    s_modem_ok = modem_power_on();
    if (!s_modem_ok) Serial.println("modem not responding (sessions will queue)");
    else flush_pending();

    eyes(EYES_WHITE); delay(300); eyes(EYES_OFF);
    Serial.println("ready");
}

void loop()
{
    if (s_nroster == 0) {
        blink_red(1);
        delay(1000);
        return;
    }
    flush_pending();                              /* retry reports queued earlier */
    const int idx = select_learner();
    run_session(s_roster[idx]);
    eyes(EYES_OFF);
}


========================================================================================
APPENDIX LISTING 14: firmware/data/roster.txt
========================================================================================

S01
S02
S03


========================================================================================
APPENDIX LISTING 15: firmware/data/passage/words.txt
========================================================================================

P01-EXAMPLE
the cat sat on the mat

