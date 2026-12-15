"""Minimal numpy implementation of the CLAP audio feature extractor.

Matches transformers.ClapFeatureExtractor used in Spike 3 for:
  sampling_rate=48000, feature_size=64, hop_length=480, max_length_s=10,
  padding="repeatpad", truncation="rand_trunc", fft_window_size=1024,
  frequency_min=50, frequency_max=14000, nb_frequency_bins=513, n_fft=1024

The mel filter bank / STFT / dB conversion are adapted from Hugging Face
transformers `audio_utils.py` (Apache-2.0) so that the M2 pipeline does not
need to install PyTorch (transformers 5.x gates ClapFeatureExtractor on torch).
"""

import numpy as np

SAMPLING_RATE = 48000
FEATURE_SIZE = 64
HOP_LENGTH = 480
MAX_LENGTH_S = 10
FFT_WINDOW_SIZE = 1024
NB_FREQUENCY_BINS = (FFT_WINDOW_SIZE >> 1) + 1  # 513
FREQUENCY_MIN = 50
FREQUENCY_MAX = 14000
MAX_SAMPLES = MAX_LENGTH_S * SAMPLING_RATE  # 480000
NUM_FRAMES = 1001


def _hertz_to_mel(freq, mel_scale="slaney"):
    if mel_scale == "htk":
        return 2595.0 * np.log10(1.0 + (freq / 700.0))
    if mel_scale == "kaldi":
        return 1127.0 * np.log(1.0 + (freq / 700.0))
    min_log_hertz = 1000.0
    min_log_mel = 15.0
    logstep = 27.0 / np.log(6.4)
    mels = 3.0 * freq / 200.0
    if isinstance(freq, np.ndarray):
        log_region = freq >= min_log_hertz
        mels = np.asarray(mels, dtype=np.float64).copy()
        mels[log_region] = min_log_mel + np.log(freq[log_region] / min_log_hertz) * logstep
    elif freq >= min_log_hertz:
        mels = min_log_mel + np.log(freq / min_log_hertz) * logstep
    return mels


def _mel_to_hertz(mels, mel_scale="slaney"):
    if mel_scale == "htk":
        return 700.0 * (np.power(10, mels / 2595.0) - 1.0)
    if mel_scale == "kaldi":
        return 700.0 * (np.exp(mels / 1127.0) - 1.0)
    min_log_hertz = 1000.0
    min_log_mel = 15.0
    logstep = np.log(6.4) / 27.0
    freq = 200.0 * mels / 3.0
    if isinstance(mels, np.ndarray):
        freq = np.asarray(freq, dtype=np.float64).copy()
        log_region = mels >= min_log_mel
        freq[log_region] = min_log_hertz * np.exp(logstep * (mels[log_region] - min_log_mel))
    elif mels >= min_log_mel:
        freq = min_log_hertz * np.exp(logstep * (mels - min_log_mel))
    return freq


def _create_triangular_filter_bank(fft_freqs, filter_freqs):
    filter_diff = np.diff(filter_freqs)
    slopes = np.expand_dims(filter_freqs, 0) - np.expand_dims(fft_freqs, 1)
    down_slopes = -slopes[:, :-2] / filter_diff[:-1]
    up_slopes = slopes[:, 2:] / filter_diff[1:]
    return np.maximum(np.zeros(1), np.minimum(down_slopes, up_slopes))


def mel_filter_bank(
    num_frequency_bins=NB_FREQUENCY_BINS,
    num_mel_filters=FEATURE_SIZE,
    min_frequency=FREQUENCY_MIN,
    max_frequency=FREQUENCY_MAX,
    sampling_rate=SAMPLING_RATE,
    norm="slaney",
    mel_scale="slaney",
):
    mel_min = _hertz_to_mel(min_frequency, mel_scale=mel_scale)
    mel_max = _hertz_to_mel(max_frequency, mel_scale=mel_scale)
    mel_freqs = np.linspace(mel_min, mel_max, num_mel_filters + 2)
    filter_freqs = _mel_to_hertz(mel_freqs, mel_scale=mel_scale)
    fft_freqs = np.linspace(0, sampling_rate // 2, num_frequency_bins)
    mel_filters = _create_triangular_filter_bank(fft_freqs, filter_freqs).astype(np.float64, copy=False)
    if norm == "slaney":
        enorm = 2.0 / (filter_freqs[2 : num_mel_filters + 2] - filter_freqs[:num_mel_filters])
        mel_filters *= np.expand_dims(enorm, 0)
    return mel_filters


def _hann_window(window_length, periodic=True):
    length = window_length + 1 if periodic else window_length
    window = np.hanning(length)
    return window[:-1] if periodic else window


class ClapFeatureExtractor:
    """Returns (1001, 64) float32 log-mel features for a 10 s 48 kHz mono clip."""

    def __init__(self):
        # (513, 64) filter bank; transpose on use
        self.mel_filters = mel_filter_bank().astype(np.float64, copy=False)
        self.window = _hann_window(FFT_WINDOW_SIZE, periodic=True).astype(np.float64)
        self._pad = FFT_WINDOW_SIZE // 2

    def _fix_length(self, waveform):
        waveform = np.asarray(waveform, dtype=np.float32)
        if waveform.ndim != 1:
            waveform = waveform.reshape(-1)
        n = waveform.shape[0]
        if n == 0:
            raise ValueError("empty waveform")
        if n > MAX_SAMPLES:
            # Deterministic middle crop (rand_trunc equivalent for fixed clips)
            start = (n - MAX_SAMPLES) // 2
            waveform = waveform[start : start + MAX_SAMPLES]
        elif n < MAX_SAMPLES:
            # padding="repeatpad" then zero pad (matches ClapFeatureExtractor._get_input_mel)
            n_repeat = int(MAX_SAMPLES / n)
            if n_repeat > 0:
                waveform = np.tile(waveform, n_repeat)
            pad = MAX_SAMPLES - waveform.shape[0]
            if pad > 0:
                waveform = np.pad(waveform, (0, pad), mode="constant", constant_values=0)
        return waveform

    def extract(self, waveform):
        waveform = self._fix_length(waveform)
        padded = np.pad(waveform.astype(np.float64), (self._pad, self._pad), mode="reflect")
        frames = np.lib.stride_tricks.as_strided(
            padded,
            shape=(NUM_FRAMES, FFT_WINDOW_SIZE),
            strides=(padded.strides[0] * HOP_LENGTH, padded.strides[0]),
            writeable=False,
        )
        spec = np.abs(np.fft.rfft(frames * self.window, axis=1), dtype=np.float64) ** 2.0  # (1001, 513)
        mel = np.maximum(1e-10, spec @ self.mel_filters)  # (1001, 64)
        log_mel = 10.0 * np.log10(np.clip(mel, 1e-10, None))
        return log_mel.astype(np.float32)


_DEFAULT_FEATURE_EXTRACTOR = None


def get_feature_extractor():
    global _DEFAULT_FEATURE_EXTRACTOR
    if _DEFAULT_FEATURE_EXTRACTOR is None:
        _DEFAULT_FEATURE_EXTRACTOR = ClapFeatureExtractor()
    return _DEFAULT_FEATURE_EXTRACTOR
