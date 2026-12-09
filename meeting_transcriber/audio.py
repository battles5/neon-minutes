"""Audio decoding without an ffmpeg binary: PyAV ships its own FFmpeg libraries."""

from pathlib import Path

import av
import numpy as np

SAMPLE_RATE = 16000


def load_audio(path: Path, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Decode the first audio stream of `path` to mono float32 at `sample_rate`."""
    chunks = []
    with av.open(str(path)) as container:
        stream = container.streams.audio[0]
        resampler = av.AudioResampler(format="flt", layout="mono", rate=sample_rate)
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                chunks.append(out.to_ndarray().reshape(-1))
        for out in resampler.resample(None):
            chunks.append(out.to_ndarray().reshape(-1))
    return np.concatenate(chunks).astype(np.float32, copy=False)


def sound_seconds(audio: np.ndarray, sample_rate: int = SAMPLE_RATE, threshold: float = 0.003) -> float:
    """Seconds louder than about -50 dBFS. Speech, even quiet, is well above it; a screen recording
    made without system audio or microphone is digital silence."""
    n = len(audio) // sample_rate
    if not n:
        return 0.0
    rms = np.sqrt((audio[: n * sample_rate].reshape(n, sample_rate) ** 2).mean(axis=1))
    return float((rms > threshold).sum())
