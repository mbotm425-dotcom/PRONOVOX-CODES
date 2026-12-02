========================================================================================
APPENDIX LISTING 16: ml/requirements.txt
========================================================================================

numpy>=1.26
scikit-learn>=1.4


========================================================================================
APPENDIX LISTING 17: ml/pronovox_features.py
========================================================================================

"""
pronovox_features.py - Python twin of firmware/src/features.c.

Training and evaluation use these functions so that the features the model
learns from are exactly the features the ESP32-S3 computes at run time.
Run ml/tests/test_parity.py after changing anything here or in features.c.
"""
from __future__ import annotations

import math
import re
import struct
import wave
from dataclasses import dataclass

import numpy as np

# ---- constants: keep identical to firmware/src/features.h and config.h ----
SR = 16000
N = 256
HOP = 160
BINS = N // 2 + 1
NMEL = 20
NCEP = 13
PRE = 0.97
F0_MIN = 75.0
F0_MAX = 400.0
F0_ENERGY_GATE = 1e4          # mean-square gate (rms > 100)
F0_NCC_THR = 0.5
DTW_MAX_FRAMES = 1024

VAD_RMS_THR = 300.0           # config.h: VAD_RMS_THR
PAUSE_MS = 150                # config.h: PAUSE_MS
MIN_SEG_MS = 80               # config.h: MIN_SEG_MS
PAUSE_SAMPLES = SR * PAUSE_MS // 1000
MIN_SEG_SAMPLES = SR * MIN_SEG_MS // 1000

WIN = 0.5 - 0.5 * np.cos(2.0 * np.pi * np.arange(N) / (N - 1))


def _mel_filterbank() -> np.ndarray:
    mel_hi = 2595.0 * math.log10(1.0 + 8000.0 / 700.0)
    mel_pts = np.arange(NMEL + 2) * mel_hi / (NMEL + 1)
    f = 700.0 * (10.0 ** (mel_pts / 2595.0) - 1.0)
    hz = np.arange(BINS) * SR / N
    W = np.zeros((NMEL, BINS))
    for m in range(NMEL):
        a, b, c = f[m], f[m + 1], f[m + 2]
        up = (hz > a) & (hz <= b)
        down = (hz > b) & (hz < c)
        W[m, up] = (hz[up] - a) / (b - a)
        W[m, down] = (c - hz[down]) / (c - b)
    return W


def _dct_matrix() -> np.ndarray:
    return np.array([[math.cos(math.pi * i * (m + 0.5) / NMEL) for m in range(NMEL)]
                     for i in range(1, NCEP + 1)])


MEL = _mel_filterbank()
DCT = _dct_matrix()


def nframes(n: int) -> int:
    return 0 if n < N else 1 + (n - N) // HOP


def mfcc(pcm) -> np.ndarray:
    """(T, 13) MFCC c1..c13, before CMN."""
    x = np.asarray(pcm, dtype=np.float64)
    T = nframes(len(x))
    if T == 0:
        return np.zeros((0, NCEP))
    y = np.empty_like(x)
    y[0] = x[0]
    y[1:] = x[1:] - PRE * x[:-1]
    idx = HOP * np.arange(T)[:, None] + np.arange(N)[None, :]
    frames = y[idx] * WIN
    P = np.abs(np.fft.rfft(frames, n=N, axis=1)) ** 2
    E = P @ MEL.T
    L = np.log(np.maximum(E, 1e-10))
    return L @ DCT.T


def cmn(C: np.ndarray) -> np.ndarray:
    if len(C) == 0:
        return C
    return C - C.mean(axis=0)


def pitch(pcm) -> np.ndarray:
    """Per-frame F0 in Hz (0 = unvoiced), normalised autocorrelation."""
    x = np.asarray(pcm, dtype=np.float64)
    T = nframes(len(x))
    f0 = np.zeros(T)
    lmin = int(SR / F0_MAX)
    lmax = int(SR / F0_MIN)
    for t in range(T):
        fr = x[t * HOP: t * HOP + N]
        if np.dot(fr, fr) / N < F0_ENERGY_GATE:
            continue
        best, best_l = 0.0, 0
        for L in range(lmin, lmax + 1):
            a = fr[: N - L]
            b = fr[L:]
            r = float(np.dot(a, b))
            ncc = r / math.sqrt(float(np.dot(a, a)) * float(np.dot(b, b)) + 1e-12)
            if ncc > best:
                best, best_l = ncc, L
        if best > F0_NCC_THR and best_l > 0:
            f0[t] = SR / best_l
    return f0


def mean_f0(f0: np.ndarray) -> float:
    v = f0[f0 > 0]
    return float(v.mean()) if v.size else 0.0


def voiced_frac(f0: np.ndarray) -> float:
    return float((f0 > 0).mean()) if f0.size else 0.0


def rms_frames(pcm) -> np.ndarray:
    x = np.asarray(pcm, dtype=np.float64)
    T = nframes(len(x))
    if T == 0:
        return np.zeros(0)
    idx = HOP * np.arange(T)[:, None] + np.arange(N)[None, :]
    return np.sqrt(np.mean(x[idx] ** 2, axis=1))


def dtw(a: np.ndarray, b: np.ndarray) -> float:
    na, nb = len(a), len(b)
    if na == 0 or nb == 0 or nb > DTW_MAX_FRAMES - 1:
        return 1e9
    D = np.sqrt(((a[:, None, :] - b[None, :, :]) ** 2).sum(axis=-1))
    INF = 1e30
    prev = np.full(nb + 1, INF)
    prev[0] = 0.0
    for i in range(1, na + 1):
        cur = np.full(nb + 1, INF)
        for j in range(1, nb + 1):
            cur[j] = D[i - 1, j - 1] + min(prev[j], cur[j - 1], prev[j - 1])
        prev = cur
    return float(prev[nb] / (na + nb))


def trim(pcm, thr: float = VAD_RMS_THR) -> tuple[int, int]:
    """First/last speech frame boundaries in samples. (0, 0) if no speech."""
    r = rms_frames(pcm)
    idx = np.flatnonzero(r > thr)
    if idx.size == 0:
        return 0, 0
    start = int(idx[0] * HOP)
    end = min(int(idx[-1] * HOP + N), len(pcm))
    return start, end


def segments(pcm, thr: float = VAD_RMS_THR, min_pause: int = PAUSE_SAMPLES,
             min_len: int = MIN_SEG_SAMPLES) -> list[tuple[int, int]]:
    """Speech segments separated by pauses >= min_pause samples."""
    n = len(pcm)
    r = rms_frames(pcm)
    T = len(r)
    need = (min_pause + HOP - 1) // HOP
    out: list[tuple[int, int]] = []

    def push(s_frame: int, l_frame: int) -> None:
        start = s_frame * HOP
        end = min(l_frame * HOP + N, n)
        if end - start >= min_len:
            out.append((start, end))

    is_open, seg_s, last, gap = False, 0, 0, 0
    for t in range(T):
        if r[t] > thr:
            if not is_open:
                is_open, seg_s = True, t
            last, gap = t, 0
        elif is_open:
            gap += 1
            if gap >= need:
                push(seg_s, last)
                is_open, gap = False, 0
    if is_open:
        push(seg_s, last)
    return out


@dataclass
class Template:
    frames: int
    f0: float
    mfcc: np.ndarray  # (frames, 13), CMN applied


def build_template(pcm) -> Template:
    """Reference template from a tutor's model recording of one word."""
    s, e = trim(pcm)
    seg = np.asarray(pcm)[s:e]
    C = cmn(mfcc(seg))
    f0 = pitch(seg)
    return Template(frames=len(C), f0=mean_f0(f0), mfcc=C)


def word_features(pcm, tpl: Template) -> np.ndarray | None:
    """Feature vector [dtw, log duration ratio, log F0 ratio, voiced fraction].

    Returns None when the clip has no usable speech (device scores it 0).
    """
    s, e = trim(pcm)
    seg = np.asarray(pcm)[s:e]
    T = nframes(len(seg))
    if T < 2 or tpl.frames < 2:
        return None
    C = cmn(mfcc(seg))
    d = dtw(C, tpl.mfcc)
    f0 = pitch(seg)
    mf0 = mean_f0(f0)
    vf = voiced_frac(f0)
    lr = math.log(mf0 / tpl.f0) if (mf0 > 0 and tpl.f0 > 0) else 0.0
    dur = math.log((T + 1.0) / (tpl.frames + 1.0))
    return np.array([d, dur, lr, vf])


def lexicon_stem(word: str) -> str:
    """File stem of a word's reference recording. Mirror of store.cpp lexicon_stem()."""
    return word.replace("'", "_")


def read_template_bin(path: str) -> Template:
    """Read a template written by write_template_bin (the same bytes the device loads)."""
    with open(path, "rb") as fh:
        frames, ncep, f0, _ = struct.unpack("<IIff", fh.read(16))
        if ncep != NCEP:
            raise ValueError(f"{path}: ncep {ncep}, expected {NCEP}")
        mfcc = np.frombuffer(fh.read(frames * ncep * 4), dtype="<f4").reshape(frames, ncep)
    return Template(frames=int(frames), f0=float(f0), mfcc=mfcc.astype(np.float64))


def write_template_bin(tpl: Template, path: str) -> None:
    """Binary format read by firmware/src/scorer.cpp (little-endian)."""
    if tpl.frames < 2:
        raise ValueError(f"template too short ({tpl.frames} frames): re-record the word")
    with open(path, "wb") as fh:
        fh.write(struct.pack("<IIff", tpl.frames, NCEP, tpl.f0, 0.0))
        fh.write(tpl.mfcc.astype("<f4").tobytes())


def read_wav16k(path: str) -> np.ndarray:
    """Read a 16 kHz, mono, 16-bit WAV. Raises if the format is different."""
    with wave.open(path, "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2 or w.getframerate() != SR:
            raise ValueError(f"{path}: need 16 kHz mono 16-bit WAV, got "
                             f"{w.getframerate()} Hz, {w.getnchannels()} ch, "
                             f"{8 * w.getsampwidth()}-bit")
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").copy()


WORD_RE = re.compile(r"[a-z'\-]+")


def check_passage_text(words_txt_path: str) -> None:
    """Raise ValueError if the passage contains letters the device cannot read.

    Accented letters (for example n-tilde) are rejected, because each byte would
    split the word on the device. The same rule is enforced in store.cpp.
    """
    with open(words_txt_path, encoding="utf-8-sig") as fh:   # utf-8-sig: ignore a Notepad BOM
        text = fh.read()
    bad = sorted({c for c in text if ord(c) > 127})
    if bad:
        raise ValueError("passage has non-ASCII letters " + ", ".join(repr(c) for c in bad)
                         + "; respell those words in words.txt")


def passage_words(words_txt_path: str) -> tuple[str, list[str]]:
    """Mirror of store.cpp passage_load(): line 1 = passage id, then words."""
    with open(words_txt_path, encoding="utf-8-sig") as fh:   # utf-8-sig: ignore a Notepad BOM
        lines = fh.read().splitlines()
    pid = lines[0].strip()
    words = [w[:31] for w in WORD_RE.findall(" ".join(lines[1:]).lower())]  # 31-char cap as in store.cpp
    return pid, words


========================================================================================
APPENDIX LISTING 18: ml/make_templates.py
========================================================================================

"""
make_templates.py - build the reference pronunciation for every passage word.

Each passage word is compared with a professional recording of the SAME SPELLED
WORD, found by name in the lexicon source folder:

    ml/lexicon_src/<stem>.wav     professional recording: 16 kHz, mono, 16-bit
    ml/lexicon_src/sources.csv    optional: word,speaker_id,speaker_role,recorded_on,notes

    <stem> is the word in lower case, with an apostrophe replaced by "_"
    (for -> for.wav, don't -> don_t.wav). A word that appears twice in the
    passage uses the same recording both times.

Written into the device data folder (uploaded to LittleFS):
    <out>/<stem>.wav      the model word the device plays after an error
    <out>/<stem>.bin      the template the device compares the learner against
    <out>/manifest.json   word -> stem, speaker and duration (for the records)

Usage:
    python ml/make_templates.py --passage firmware/data/passage \
        --lexicon ml/lexicon_src --out firmware/data/lexicon
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pronovox_features as pf  # noqa: E402


def load_sources(path: str) -> dict[str, dict]:
    if not os.path.exists(path):
        return {}
    with open(path, newline="", encoding="utf-8") as fh:
        return {row["word"].strip().lower(): row for row in csv.DictReader(fh)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--passage", required=True, help="folder with words.txt")
    ap.add_argument("--lexicon", required=True, help="folder with the professional recordings")
    ap.add_argument("--out", required=True, help="device data folder to write into")
    args = ap.parse_args(argv)

    try:
        pf.check_passage_text(os.path.join(args.passage, "words.txt"))
    except ValueError as exc:
        print(f"ERROR: {exc}")
        return 1
    pid, words = pf.passage_words(os.path.join(args.passage, "words.txt"))
    unique = list(dict.fromkeys(words))            # first-seen order, repeats removed
    print(f"passage {pid}: {len(words)} words, {len(unique)} distinct spellings")
    if not unique:
        print("no words found in words.txt")
        return 1

    sources = load_sources(os.path.join(args.lexicon, "sources.csv"))
    os.makedirs(args.out, exist_ok=True)

    problems, entries = [], {}
    for word in unique:
        stem = pf.lexicon_stem(word)
        src = os.path.join(args.lexicon, stem + ".wav")
        if not os.path.exists(src):
            problems.append(f"no professional recording for '{word}' (expected {stem}.wav)")
            continue
        try:
            pcm = pf.read_wav16k(src)
            tpl = pf.build_template(pcm)
            pf.write_template_bin(tpl, os.path.join(args.out, stem + ".bin"))
        except ValueError as exc:
            problems.append(f"'{word}': {exc}")
            continue
        shutil.copy2(src, os.path.join(args.out, stem + ".wav"))
        meta = sources.get(word, {})
        entries[word] = {
            "stem": stem,
            "speaker_id": meta.get("speaker_id", ""),
            "seconds": round(len(pcm) / pf.SR, 2),
            "frames": tpl.frames,
            "mean_f0_hz": round(tpl.f0, 1),
        }
        print(f"  {word:<16} {stem + '.wav':<18} {entries[word]['seconds']:5.2f} s  "
              f"frames={tpl.frames:4d}  F0={tpl.f0:6.1f} Hz  speaker={entries[word]['speaker_id'] or '-'}")

    if problems:
        print("\nproblems:")
        for item in problems:
            print("  -", item)
        return 1

    manifest = {"passage_id": pid, "words_in_order": words, "references": entries}
    with open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, ensure_ascii=False)
    print(f"\nwrote {len(entries)} reference pronunciations and manifest.json to {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


========================================================================================
APPENDIX LISTING 19: ml/metrics.py
========================================================================================

"""
metrics.py - evaluation metrics for the PRONOVOX study.

Equation numbers follow the paper's Methods section. Every function returns
a percentage (0-100) where the paper defines one.

Command line: summarise the server's session export for the objectives.
    python ml/metrics.py sessions.csv --deadline 60
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import statistics
import sys
from collections.abc import Sequence


def pct(part: float, whole: float) -> float:
    return 100.0 * part / whole if whole else 0.0


def wra(total_words: int, miscues: int) -> float:
    """Eq. 1  Word reading accuracy = (TWR - M) / TWR x 100."""
    return pct(total_words - miscues, total_words)


def functional_success_rate(successful: int, total: int) -> float:
    """Eq. 2  FSR = STA / TTA x 100."""
    return pct(successful, total)


def recording_success_rate(recorded: int, total_sessions: int) -> float:
    """Eq. 3  RSR = SRS / TS x 100."""
    return pct(recorded, total_sessions)


def data_integrity_rate(accurate: int, checked: int) -> float:
    """Eq. 4  DIR = ADR / TRC x 100."""
    return pct(accurate, checked)


def report_delivery_success_rate(delivered: int, total_sent: int) -> float:
    """Eq. 5  RDSR = SDR / TRS x 100.

    The paper labels the denominator TRS as 'Successfully Delivered Reports',
    which cannot be right (it would make the rate always 100%). Here the
    denominator is the total number of reports sent.
    """
    return pct(delivered, total_sent)


def on_time_delivery_rate(on_time: int, total_sent: int) -> float:
    """Eq. 6  OtDR = RDWSTL / TRS x 100 (TRS = total reports sent)."""
    return pct(on_time, total_sent)


def cost_breakdown(costs: dict[str, float]) -> tuple[float, dict[str, float]]:
    """Eq. 7  total development cost = sum of expenses.
    Eq. 8  share of each category in the total (percent)."""
    total = float(sum(costs.values()))
    return total, {k: pct(v, total) for k, v in costs.items()}


def wcpm(correct_words: int, reading_seconds: float) -> float:
    """Words correct per minute."""
    return 60.0 * correct_words / reading_seconds if reading_seconds > 0 else 0.0


def cohen_kappa(a: Sequence[int], b: Sequence[int]) -> float:
    from sklearn.metrics import cohen_kappa_score
    return float(cohen_kappa_score(a, b))


def icc_1_1(rows: Sequence[Sequence[float]]) -> float:
    """Intraclass correlation ICC(1,1) for n subjects with k repeated trials.

    rows[i] are the k scores of subject i (e.g. repeated scoring of the same
    reading sample). Used for scoring consistency across repeated trials.
    """
    n = len(rows)
    if n < 2:
        raise ValueError("need at least two subjects")
    k = len(rows[0])
    if any(len(r) != k for r in rows) or k < 2:
        raise ValueError("every subject needs the same number (>=2) of trials")
    grand = sum(sum(r) for r in rows) / (n * k)
    means = [sum(r) / k for r in rows]
    msb = k * sum((m - grand) ** 2 for m in means) / (n - 1)
    msw = sum((x - m) ** 2 for r, m in zip(rows, means) for x in r) / (n * (k - 1))
    denom = msb + (k - 1) * msw
    return (msb - msw) / denom if denom else 1.0


def coefficient_of_variation(values: Sequence[float]) -> float:
    """CV in percent, for numerical scoring consistency."""
    mean = statistics.fmean(values)
    return 100.0 * statistics.pstdev(values) / mean if mean else 0.0


def describe(values: Sequence[float]) -> dict[str, float]:
    """Mean, standard deviation and range, as used for latency and delay."""
    if not values:
        return {"n": 0}
    sd = statistics.stdev(values) if len(values) > 1 else 0.0
    return {"n": len(values), "mean": statistics.fmean(values), "sd": sd,
            "min": min(values), "max": max(values)}


# ---------- session export summary ----------

def _parse_ts(s: str) -> float | None:
    try:
        return dt.datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def summarise_sessions(rows: list[dict], deadline_s: float) -> dict:
    """Objectives from the server export.

    Expected columns: session_id, rec_ok (1/0), fb_latency_ms, ts, received_at
    (epoch seconds), channel ('mqtt' or 'sms'), delivered (1/0).
    """
    total = len(rows)
    recorded = sum(1 for r in rows if str(r.get("rec_ok")) in ("1", "True", "true"))
    delivered_rows = [r for r in rows if str(r.get("delivered")) in ("1", "True", "true")]
    delays, on_time = [], 0
    for r in delivered_rows:
        sent = _parse_ts(r.get("ts", ""))
        recv = float(r["received_at"]) if r.get("received_at") else None
        if sent is None or recv is None:
            continue
        d = recv - sent
        delays.append(d)
        if d <= deadline_s:
            on_time += 1
    fb = [float(r["fb_latency_ms"]) / 1000.0 for r in rows
          if r.get("fb_latency_ms") not in (None, "", "0")]
    return {
        "sessions": total,
        "recording_success_rate_pct": round(recording_success_rate(recorded, total), 2),
        "report_delivery_success_rate_pct": round(report_delivery_success_rate(len(delivered_rows), total), 2),
        "on_time_delivery_rate_pct": round(on_time_delivery_rate(on_time, len(delivered_rows)), 2),
        "transmission_delay_s": describe(delays),
        "feedback_latency_s": describe(fb),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("csv", help="session export from the server (/api/export.csv)")
    ap.add_argument("--deadline", type=float, default=60.0,
                    help="on-time limit for report delivery, seconds (default 60)")
    args = ap.parse_args(argv)
    with open(args.csv, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    summary = summarise_sessions(rows, args.deadline)
    import json
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())


========================================================================================
APPENDIX LISTING 20: ml/train_model.py
========================================================================================

"""
train_model.py - train the pronunciation classifier and export it to the device.

Inputs
    --lexicon DIR   the device reference folder written by make_templates.py
                    (manifest.json + <stem>.bin). Default: firmware/data/lexicon
    --labels CSV    one row per word attempt:
                        clip,word,label[,learner]
                    clip     WAV path, relative to --root (16 kHz, mono, 16-bit)
                    word     the passage word as spelled, e.g. "for"
                    label    1 = tutor judged correct, 0 = incorrect
                    learner  optional learner code, used for group-aware CV
    --root DIR      folder the clip paths are relative to

Each attempt is compared with the professional reference recording of the same
spelled word. Training uses the same .bin templates the device loads, so the
training features and the device features come from identical data.

Steps
    1. Build the 4 features per attempt (ml/pronovox_features.py).
    2. Cross-validate four classifiers; report Cohen's kappa and accuracy.
    3. Tune the decision threshold for the logistic regression (maximise kappa).
    4. Fit the logistic regression on all data; write firmware/src/model_params.h.
    5. Write ml/reports/training_report.json.

Usage
    python ml/train_model.py --labels ml/data/labels.csv --root ml/data
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
import pronovox_features as pf  # noqa: E402
from metrics import cohen_kappa  # noqa: E402
from sklearn.model_selection import cross_val_predict  # noqa: E402

FEATURE_NAMES = ["dtw_distance", "log_duration_ratio", "log_f0_ratio", "voiced_fraction"]


def load_references(lex_dir: str) -> tuple[dict[str, pf.Template], dict[str, dict]]:
    """Map each spelled word to its professional reference template."""
    manifest_path = os.path.join(lex_dir, "manifest.json")
    if not os.path.exists(manifest_path):
        raise SystemExit(f"{manifest_path} not found: run ml/make_templates.py first")
    with open(manifest_path, encoding="utf-8") as fh:
        manifest = json.load(fh)
    refs, entries = {}, manifest["references"]
    for word, info in entries.items():
        refs[word] = pf.read_template_bin(os.path.join(lex_dir, info["stem"] + ".bin"))
    return refs, entries


def load_dataset(labels_csv: str, root: str, refs: dict[str, pf.Template]):
    X, y, groups, skipped = [], [], [], 0
    with open(labels_csv, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            label = int(row["label"])
            if label not in (0, 1):
                raise SystemExit(f"label must be 0 or 1: {row}")
            word = row["word"].strip().lower()
            if word not in refs:
                raise SystemExit(f"'{word}' has no professional reference; add it to the lexicon "
                                 f"(ml/lexicon_src) and run make_templates.py again")
            pcm = pf.read_wav16k(os.path.join(root, row["clip"]))
            feats = pf.word_features(pcm, refs[word])
            if feats is None:
                skipped += 1           # no usable speech: the device also scores these 0
                continue
            X.append(feats)
            y.append(label)
            groups.append(row.get("learner") or f"clip{len(groups)}")
    if not y:
        raise SystemExit("no usable labelled clips")
    return np.vstack(X), np.array(y), np.array(groups), skipped


def make_cv(y: np.ndarray, groups: np.ndarray, n_splits: int = 5):
    from sklearn.model_selection import StratifiedGroupKFold, StratifiedKFold
    n_splits = min(n_splits, int(np.bincount(y).min()))
    if n_splits < 2:
        raise SystemExit("need at least 2 examples of each class")
    if len(set(groups)) >= n_splits and len(set(groups)) < len(groups):
        return StratifiedGroupKFold(n_splits=n_splits, shuffle=True, random_state=0), groups
    return StratifiedKFold(n_splits=n_splits, shuffle=True, random_state=0), None


def candidate_models():
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    from sklearn.svm import LinearSVC
    from sklearn.tree import DecisionTreeClassifier
    return {
        "logistic_regression": make_pipeline(StandardScaler(),
                                             LogisticRegression(max_iter=2000, class_weight="balanced")),
        "decision_tree": DecisionTreeClassifier(max_depth=4, class_weight="balanced", random_state=0),
        "random_forest": RandomForestClassifier(n_estimators=200, max_depth=6,
                                                class_weight="balanced", random_state=0),
        "linear_svm": make_pipeline(StandardScaler(), LinearSVC(class_weight="balanced", max_iter=5000)),
    }


def tune_threshold(proba: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    best_thr, best_k = 0.5, -1.0
    for thr in np.arange(0.30, 0.701, 0.02):
        k = cohen_kappa(y, (proba >= thr).astype(int))
        if k > best_k:
            best_thr, best_k = float(round(thr, 2)), k
    return best_thr, best_k


def write_header(path: str, scaler, clf, thr: float, meta: dict) -> None:
    def arr(name, values):
        body = ", ".join(f"{float(v):.9g}f" for v in values)
        return f"static const float {name}[MODEL_NFEAT] = {{{body}}};"

    lines = [
        "/* AUTO-GENERATED by ml/train_model.py - do not edit by hand.",
        f" * trained {meta['trained_at']} on {meta['n_clips']} word clips",
        f" * cross-validated kappa {meta['cv_kappa']:.3f}, accuracy {meta['cv_accuracy']:.3f}",
        " */",
        "#pragma once",
        "",
        f"#define MODEL_NFEAT {len(FEATURE_NAMES)}",
        f"#define MODEL_THRESHOLD {thr:.4f}f",
        arr("MODEL_MEAN", scaler.mean_),
        arr("MODEL_STD", scaler.scale_),
        arr("MODEL_W", clf.coef_[0]),
        f"static const float MODEL_B = {float(clf.intercept_[0]):.9g}f;",
        "",
    ]
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lexicon", default=os.path.join(ROOT, "firmware", "data", "lexicon"))
    ap.add_argument("--labels", required=True)
    ap.add_argument("--root", required=True)
    ap.add_argument("--header", default=os.path.join(ROOT, "firmware", "src", "model_params.h"))
    ap.add_argument("--report", default=os.path.join(ROOT, "ml", "reports"))
    args = ap.parse_args(argv)

    refs, entries = load_references(args.lexicon)
    print(f"reference pronunciations: {len(refs)} spelled words")

    X, y, groups, skipped = load_dataset(args.labels, args.root, refs)
    print(f"clips used: {len(y)}  (correct={int(y.sum())}, incorrect={int((1 - y).sum())}, "
          f"skipped no-speech={skipped})")

    cv, cv_groups = make_cv(y, groups)
    results, lr_oof = {}, None
    for name, model in candidate_models().items():
        pred = cross_val_predict(model, X, y, cv=cv, groups=cv_groups)
        k = cohen_kappa(y, pred)
        acc = float((pred == y).mean())
        results[name] = {"cohen_kappa": round(k, 4), "accuracy": round(acc, 4)}
        print(f"  {name:<20} kappa={k:.3f}  accuracy={acc:.3f}")
        if name == "logistic_regression":
            lr_oof = cross_val_predict(model, X, y, cv=cv, groups=cv_groups,
                                       method="predict_proba")[:, 1]

    thr, k_thr = tune_threshold(lr_oof, y)
    lr_acc = float(((lr_oof >= thr).astype(int) == y).mean())
    print(f"threshold for logistic regression: {thr:.2f} (kappa {k_thr:.3f}, accuracy {lr_acc:.3f})")

    final = candidate_models()["logistic_regression"].fit(X, y)
    scaler = final.named_steps["standardscaler"]
    clf = final.named_steps["logisticregression"]
    coefs = {n: float(c) for n, c in zip(FEATURE_NAMES, clf.coef_[0])}
    print("standardised coefficients:", {k: round(v, 3) for k, v in coefs.items()})
    if k_thr <= 0:
        print("WARNING: no better than chance. Check labels and recordings before deploying.")

    meta = {
        "trained_at": dt.datetime.now().isoformat(timespec="seconds"),
        "n_clips": int(len(y)),
        "cv_kappa": results["logistic_regression"]["cohen_kappa"],
        "cv_accuracy": results["logistic_regression"]["accuracy"],
    }
    write_header(args.header, scaler, clf, thr, meta)
    print(f"wrote {args.header}")

    os.makedirs(args.report, exist_ok=True)
    report = {
        "references": {w: e["speaker_id"] for w, e in entries.items()},
        "clips_used": int(len(y)),
        "skipped_no_speech": skipped,
        "label_balance": {"correct": int(y.sum()), "incorrect": int((1 - y).sum())},
        "cv": "StratifiedGroupKFold" if cv_groups is not None else "StratifiedKFold",
        "models": results,
        "exported_model": "logistic_regression",
        "threshold": thr,
        "threshold_kappa": round(k_thr, 4),
        "threshold_accuracy": round(lr_acc, 4),
        "standardised_coefficients": coefs,
        "features": FEATURE_NAMES,
        "trained_at": meta["trained_at"],
    }
    out = os.path.join(args.report, "training_report.json")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=2, ensure_ascii=False)
    print(f"report: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

