"""Windows 11 WASAPI Loopback capture, pure-NumPy 16 kHz resampler, stateful Silero VAD
+ adaptive energy hybrid chunker with ~10 Hz audio telemetry, and ffmpeg media streamer.
"""

from __future__ import annotations

import logging
import math
import os
import queue
import subprocess
import threading
import time
import wave
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from backend import ensure_faster_whisper_av_guard, resolve_binary

logger = logging.getLogger(__name__)

TARGET_SAMPLE_RATE = 16000
VALID_VAD_AGGRESSIVENESS = ("fast", "balanced", "accurate")
_SUBPROCESS_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
# PortAudio C (`Pa_Initialize` / `Pa_Terminate`) uses process-global non-thread-safe state;
# every PyAudio lifecycle call MUST hold `_PORTAUDIO_LOCK`.
_PORTAUDIO_LOCK = threading.RLock()
_DEVICE_CACHE_TTL_S = 3.0
_DEVICE_CACHE: tuple[float, tuple[list[AudioDevice], str | None, bool, str]] | None = None


@dataclass(frozen=True)
class AudioDevice:
    """Metadata describing an audio capture device (WASAPI loopback or input)."""

    id: str
    index: int
    name: str
    is_loopback: bool
    is_default: bool
    sample_rate: int
    channels: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "index": self.index,
            "name": self.name,
            "is_loopback": self.is_loopback,
            "is_default": self.is_default,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
        }


@dataclass(frozen=True)
class AudioMeterFrame:
    """Real-time audio level telemetry emitted at ~10 Hz for UI equalizer & silence hints."""

    rms: float
    peak: float
    speaking: bool
    silent_seconds: float
    noise_floor: float = 0.0
    speech_prob: float = 0.0

    def to_event(self, *, event_type: str = "meter") -> dict[str, Any]:
        clamped_rms = max(0.0, min(1.0, float(self.rms)))
        clamped_peak = max(0.0, min(1.0, float(self.peak)))
        db = round(20.0 * math.log10(max(clamped_rms, 1e-5)), 1)
        return {
            "type": event_type,
            "rms": round(clamped_rms, 4),
            "peak": round(clamped_peak, 4),
            "db": db,
            "speaking": bool(self.speaking),
            "voiced": bool(self.speaking),
            "silent_seconds": round(max(0.0, float(self.silent_seconds)), 2),
        }


@dataclass(frozen=True)
class AudioSegment:
    """A VAD-segmented 16 kHz mono float32 speech chunk."""

    audio: np.ndarray
    start_ms: int
    end_ms: int
    is_final: bool
    rms: float = 0.0
    forced_split: bool = False


class SileroStreamingVAD:
    """Stateful 512-sample (32 ms) streaming wrapper around bundled ``silero_vad_v6.onnx``.

    Carries LSTM ``(h, c)`` and 64-sample context seamlessly across frames (~0.075 ms/frame),
    reliably distinguishing human English speech from background music (e.g. 3Blue1Brown BGM).
    """

    def __init__(self) -> None:
        ensure_faster_whisper_av_guard()
        from faster_whisper.vad import get_vad_model  # type: ignore[import-not-found]

        self._session = get_vad_model().session
        self._num_samples = 512
        self._context_size = 64
        self.reset()

    def reset(self) -> None:
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._ctx = np.zeros((1, self._context_size), dtype=np.float32)
        self._pending = np.empty(0, dtype=np.float32)
        self._last_prob = 0.0

    def score_frame(self, frame_16k: np.ndarray) -> float:
        """Feed arbitrary-length 16 kHz mono float32 audio and return mean speech probability."""
        if frame_16k.size == 0:
            return self._last_prob
        buf = (
            np.concatenate([self._pending, np.asarray(frame_16k, dtype=np.float32)])
            if self._pending.size > 0
            else np.asarray(frame_16k, dtype=np.float32).copy()
        )
        n_blocks = buf.size // self._num_samples
        if n_blocks == 0:
            self._pending = buf
            return self._last_prob

        probs: list[float] = []
        offset = 0
        for _ in range(n_blocks):
            chunk = buf[offset : offset + self._num_samples].reshape(1, self._num_samples)
            offset += self._num_samples
            inp = np.concatenate([self._ctx, chunk], axis=1)
            self._ctx = chunk[:, -self._context_size :]
            out, self._h, self._c = self._session.run(
                None, {"input": inp, "h": self._h, "c": self._c}
            )
            probs.append(float(out.reshape(-1)[0]))

        self._pending = buf[offset:].copy() if offset < buf.size else np.empty(0, dtype=np.float32)
        self._last_prob = float(sum(probs) / len(probs))
        return self._last_prob


def _decode_pcm_bytes(
    raw_bytes: bytes,
    *,
    sample_width: int = 2,
    is_float: bool = False,
) -> np.ndarray:
    """Decode interleaved PCM bytes safely, trimming any partial trailing frame bytes."""
    if not raw_bytes:
        return np.empty(0, dtype=np.float32)
    if is_float:
        elem_size = 4
    elif sample_width in (1, 2, 4):
        elem_size = sample_width
    else:
        raise ValueError(f"Unsupported PCM sample_width={sample_width}")

    aligned = (len(raw_bytes) // elem_size) * elem_size
    if aligned == 0:
        return np.empty(0, dtype=np.float32)
    buf = raw_bytes if aligned == len(raw_bytes) else raw_bytes[:aligned]

    if is_float:
        return np.frombuffer(buf, dtype=np.float32).astype(np.float32, copy=False)
    if sample_width == 2:
        return np.frombuffer(buf, dtype=np.int16).astype(np.float32) / 32768.0
    if sample_width == 4:
        return np.frombuffer(buf, dtype=np.int32).astype(np.float32) / 2147483648.0
    return (np.frombuffer(buf, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0


def pcm_to_mono_16k_float32(
    raw_bytes: bytes,
    sample_rate: int,
    channels: int,
    *,
    sample_width: int = 2,
    is_float: bool = False,
) -> np.ndarray:
    """Convert raw interleaved PCM bytes to 16 kHz mono float32 in [-1.0, 1.0].

    Pure NumPy implementation (zero scipy dependency) with Hann-windowed low-pass
    anti-aliasing when downsampling from arbitrary rates (44.1 kHz, 48 kHz, 96 kHz, etc.).
    """
    if not raw_bytes or sample_rate <= 0 or channels <= 0:
        return np.empty(0, dtype=np.float32)

    samples = _decode_pcm_bytes(raw_bytes, sample_width=sample_width, is_float=is_float)

    usable = (samples.size // channels) * channels
    if usable == 0:
        return np.empty(0, dtype=np.float32)
    samples = samples[:usable]
    mono = samples.reshape(-1, channels).mean(axis=1, dtype=np.float32) if channels > 1 else samples

    return resample_mono_float32(mono, sample_rate, TARGET_SAMPLE_RATE)


def resample_mono_float32(
    mono: np.ndarray,
    src_rate: int,
    dst_rate: int = TARGET_SAMPLE_RATE,
) -> np.ndarray:
    """Resample 1-D float32 audio cleanly in pure NumPy without scipy."""
    if mono.size == 0 or src_rate <= 0 or dst_rate <= 0:
        return np.empty(0, dtype=np.float32)
    arr = np.asarray(mono, dtype=np.float32)
    if src_rate == dst_rate:
        return np.clip(arr, -1.0, 1.0).astype(np.float32, copy=False)

    # Anti-aliasing Hann low-pass prefilter when downsampling.
    ratio = src_rate / float(dst_rate)
    if ratio >= 1.5 and arr.size >= 4:
        taps = max(3, int(round(ratio)) | 1)
        if taps < arr.size:
            kernel = np.hanning(taps + 2)[1:-1].astype(np.float32)
            kernel_sum = float(kernel.sum())
            if kernel_sum > 0:
                kernel /= kernel_sum
                arr = np.convolve(arr, kernel, mode="same").astype(np.float32, copy=False)

    out_len = max(1, int(round(arr.size * (dst_rate / float(src_rate)))))
    if arr.size == 1:
        return np.full(out_len, float(arr[0]), dtype=np.float32)

    src_x = np.linspace(0.0, 1.0, num=arr.size, endpoint=False, dtype=np.float64)
    dst_x = np.linspace(0.0, 1.0, num=out_len, endpoint=False, dtype=np.float64)
    resampled = np.interp(dst_x, src_x, arr).astype(np.float32)
    return np.clip(resampled, -1.0, 1.0)


class _StatefulResampler:
    """Click-free streaming PCM -> 16 kHz mono resampler carrying FIR edge samples."""

    def __init__(self, src_rate: int, channels: int, dst_rate: int = TARGET_SAMPLE_RATE) -> None:
        self.src_rate = max(8000, int(src_rate))
        self.channels = max(1, int(channels))
        self.dst_rate = dst_rate
        ratio = self.src_rate / float(self.dst_rate)
        self._taps = max(3, int(round(ratio)) | 1) if ratio >= 1.5 else 0
        if self._taps >= 3:
            k = np.hanning(self._taps + 2)[1:-1].astype(np.float32)
            self._kernel: np.ndarray | None = k / float(k.sum())
        else:
            self._kernel = None
        self._tail = np.empty(0, dtype=np.float32)

    def push(
        self, raw_bytes: bytes, *, sample_width: int = 2, is_float: bool = False
    ) -> np.ndarray:
        if not raw_bytes:
            return np.empty(0, dtype=np.float32)
        samples = _decode_pcm_bytes(raw_bytes, sample_width=sample_width, is_float=is_float)

        usable = (samples.size // self.channels) * self.channels
        if usable == 0:
            return np.empty(0, dtype=np.float32)
        mono = (
            samples[:usable].reshape(-1, self.channels).mean(axis=1, dtype=np.float32)
            if self.channels > 1
            else samples[:usable].copy()
        )
        if self.src_rate == self.dst_rate:
            return np.clip(mono, -1.0, 1.0).astype(np.float32, copy=False)

        if self._kernel is not None and mono.size >= self._taps:
            pad_len = self._taps - 1
            if self._tail.size == pad_len:
                extended = np.concatenate([self._tail, mono])
                filtered = np.convolve(extended, self._kernel, mode="valid").astype(
                    np.float32, copy=False
                )
            else:
                filtered = np.convolve(mono, self._kernel, mode="same").astype(
                    np.float32, copy=False
                )
            self._tail = mono[-pad_len:].copy()
            mono = filtered

        # Fast exact 3:1 integer decimation for 48 kHz -> 16 kHz (all Win11 WASAPI devices!).
        if self.src_rate == 48000 and self.dst_rate == 16000:
            return np.clip(mono[::3], -1.0, 1.0).astype(np.float32, copy=False)

        out_len = max(1, int(round(mono.size * (self.dst_rate / float(self.src_rate)))))
        src_x = np.linspace(0.0, 1.0, num=mono.size, endpoint=False, dtype=np.float64)
        dst_x = np.linspace(0.0, 1.0, num=out_len, endpoint=False, dtype=np.float64)
        return np.clip(np.interp(dst_x, src_x, mono).astype(np.float32), -1.0, 1.0)


class AdaptiveVADChunker:
    """Hybrid Silero ONNX + adaptive energy VAD chunker for sub-second streaming captions.

    - When ``use_silero=True``, runs stateful ``silero_vad_v6.onnx`` (~0.075 ms/frame) so
      soft video background music (e.g. 3Blue1Brown BGM) is cleanly separated from voice
      and natural 200-400 ms breath pauses trigger clean clause boundaries.
    - Streams ~10 Hz ``AudioMeterFrame`` telemetry (RMS, peak, dB, speaking, silence duration).
    - Preserves 0.30s pre-roll so utterance onsets are never clipped.
    - Emits sub-second rolling speech buffers (`is_final=False`) for LocalAgreement-2.
    """

    def __init__(
        self,
        sample_rate: int = TARGET_SAMPLE_RATE,
        *,
        min_speech_s: float = 0.55,
        max_chunk_s: float = 2.4,
        silence_s: float = 0.42,
        soft_pause_s: float = 0.20,
        overlap_s: float = 0.25,
        preroll_s: float = 0.25,
        interim_interval_s: float = 0.55,
        min_rms_threshold: float = 0.010,
        emit_interim: bool = True,
        use_silero: bool = False,
        silero_enter_prob: float = 0.45,
        silero_exit_prob: float = 0.30,
        vad_aggressiveness: str = "balanced",
        on_meter: Callable[[AudioMeterFrame], None] | None = None,
        meter_interval_s: float = 0.10,
    ) -> None:
        self.sample_rate = sample_rate
        self.min_speech_samples = max(1, int(min_speech_s * sample_rate))
        self.max_chunk_samples = max(self.min_speech_samples + 1600, int(max_chunk_s * sample_rate))
        self.silence_samples_limit = max(1, int(silence_s * sample_rate))
        self.soft_pause_samples_limit = max(1600, int(soft_pause_s * sample_rate))
        self.overlap_samples = max(0, int(overlap_s * sample_rate))
        self.preroll_samples = max(0, int(preroll_s * sample_rate))
        self.interim_interval_samples = max(1600, int(interim_interval_s * sample_rate))
        self.min_rms_threshold = min_rms_threshold
        self.emit_interim = emit_interim
        self.silero_enter_prob = silero_enter_prob
        self.silero_exit_prob = silero_exit_prob
        self.on_meter = on_meter
        self.meter_interval_samples = max(800, int(meter_interval_s * sample_rate))

        self._silero: SileroStreamingVAD | None = None
        if use_silero and sample_rate == TARGET_SAMPLE_RATE:
            try:
                self._silero = SileroStreamingVAD()
            except Exception as exc:
                logger.warning(
                    "Silero streaming VAD unavailable; falling back to energy VAD: %s", exc
                )
                self._silero = None

        self._noise_floor = min_rms_threshold * 0.45
        self._preroll: deque[np.ndarray] = deque()
        self._preroll_len = 0
        self._speech_chunks: list[np.ndarray] = []
        self._speech_len = 0
        self._in_speech = False
        self._speech_start_sample = 0
        self._silence_samples = 0
        self._continuous_silence_samples = 0
        self._samples_since_interim = 0
        self._samples_since_meter = 0
        self._meter_peak_accum = 0.0
        self._meter_sq_sum = 0.0
        self._meter_count = 0
        self._total_samples = 0
        if vad_aggressiveness != "balanced":
            self.set_aggressiveness(vad_aggressiveness)

    @property
    def using_silero(self) -> bool:
        return self._silero is not None

    def set_aggressiveness(self, mode: str) -> None:
        cleaned = (mode or "balanced").strip().lower()
        if cleaned == "fast":
            self.silence_samples_limit = max(1, int(0.32 * self.sample_rate))
            self.soft_pause_samples_limit = max(1600, int(0.16 * self.sample_rate))
            self.interim_interval_samples = max(1600, int(0.45 * self.sample_rate))
        elif cleaned == "accurate":
            self.silence_samples_limit = max(1, int(0.58 * self.sample_rate))
            self.soft_pause_samples_limit = max(1600, int(0.28 * self.sample_rate))
            self.interim_interval_samples = max(1600, int(0.75 * self.sample_rate))
        else:
            self.silence_samples_limit = max(1, int(0.42 * self.sample_rate))
            self.soft_pause_samples_limit = max(1600, int(0.20 * self.sample_rate))
            self.interim_interval_samples = max(1600, int(0.55 * self.sample_rate))

    def reset(self) -> None:
        """Reset internal streaming buffers and timeline clock."""
        if self._silero is not None:
            self._silero.reset()
        self._preroll.clear()
        self._preroll_len = 0
        self._speech_chunks.clear()
        self._speech_len = 0
        self._in_speech = False
        self._speech_start_sample = 0
        self._silence_samples = 0
        self._continuous_silence_samples = 0
        self._samples_since_interim = 0
        self._samples_since_meter = 0
        self._meter_peak_accum = 0.0
        self._meter_sq_sum = 0.0
        self._meter_count = 0
        self._total_samples = 0

    def set_max_chunk_seconds(self, chunk_seconds: float) -> None:
        clamped = max(1.5, min(6.5, float(chunk_seconds)))
        self.max_chunk_samples = max(
            self.min_speech_samples + 1600, int(clamped * self.sample_rate)
        )

    @property
    def current_threshold(self) -> float:
        return max(self.min_rms_threshold, min(0.055, self._noise_floor * 2.4))

    def _append_preroll(self, frame: np.ndarray) -> None:
        if self.preroll_samples <= 0:
            return
        self._preroll.append(frame)
        self._preroll_len += frame.size
        while self._preroll_len > self.preroll_samples and len(self._preroll) > 1:
            removed = self._preroll.popleft()
            self._preroll_len -= removed.size

    def _collect_speech_array(self) -> np.ndarray:
        if not self._speech_chunks:
            return np.empty(0, dtype=np.float32)
        if len(self._speech_chunks) == 1:
            return self._speech_chunks[0].copy()
        return np.concatenate(self._speech_chunks)

    def _samples_to_ms(self, sample_count: int) -> int:
        return max(0, int(round((sample_count / float(self.sample_rate)) * 1000.0)))

    def _finalize_segment(
        self, *, keep_overlap: bool, forced_split: bool = False
    ) -> AudioSegment | None:
        if self._speech_len == 0:
            return None
        audio = self._collect_speech_array()
        start_sample = self._speech_start_sample
        end_sample = start_sample + audio.size
        seg_rms = float(math.sqrt(float(np.mean(audio * audio)) + 1e-12))

        if keep_overlap and self.overlap_samples > 0 and audio.size > self.overlap_samples:
            tail = audio[-self.overlap_samples :].copy()
            self._speech_chunks = [tail]
            self._speech_len = tail.size
            self._speech_start_sample = max(0, end_sample - tail.size)
            self._silence_samples = 0
            self._samples_since_interim = 0
            self._in_speech = True
        else:
            self._speech_chunks.clear()
            self._speech_len = 0
            self._in_speech = False
            self._silence_samples = 0
            self._samples_since_interim = 0

        return AudioSegment(
            audio=audio,
            start_ms=self._samples_to_ms(start_sample),
            end_ms=self._samples_to_ms(end_sample),
            is_final=True,
            rms=seg_rms,
            forced_split=forced_split,
        )

    def _emit_meter(self, frame: np.ndarray, *, speaking: bool, speech_prob: float) -> None:
        if self.on_meter is None:
            return
        frame_peak = float(np.max(np.abs(frame))) if frame.size else 0.0
        self._meter_peak_accum = max(self._meter_peak_accum, frame_peak)
        self._meter_sq_sum += float(np.sum(frame * frame))
        self._meter_count += frame.size
        self._samples_since_meter += frame.size
        if self._samples_since_meter < self.meter_interval_samples:
            return

        rms = math.sqrt((self._meter_sq_sum / max(1, self._meter_count)) + 1e-12)
        meter = AudioMeterFrame(
            rms=min(1.0, rms),
            peak=min(1.0, self._meter_peak_accum),
            speaking=speaking,
            silent_seconds=self._continuous_silence_samples / float(self.sample_rate),
            noise_floor=self._noise_floor,
            speech_prob=speech_prob,
        )
        self._samples_since_meter = 0
        self._meter_peak_accum = 0.0
        self._meter_sq_sum = 0.0
        self._meter_count = 0
        try:
            self.on_meter(meter)
        except Exception as exc:
            logger.debug("on_meter callback error: %s", exc)

    def feed(self, samples: np.ndarray) -> list[AudioSegment]:
        """Feed 16 kHz mono float32 audio and return 0+ interim/final segments."""
        if samples.size == 0:
            return []
        arr = np.asarray(samples, dtype=np.float32)
        emitted: list[AudioSegment] = []

        # Process in 64 ms (1024-sample) sub-frames when using Silero (exact 2x512 blocks),
        # or 100 ms sub-frames in pure energy mode.
        step = 1024 if self._silero is not None else max(160, int(self.sample_rate * 0.1))
        for offset in range(0, arr.size, step):
            frame = arr[offset : offset + step]
            if frame.size == 0:
                continue
            emitted.extend(self._process_frame(frame))
        return emitted

    def _process_frame(self, frame: np.ndarray) -> list[AudioSegment]:
        emitted: list[AudioSegment] = []
        frame_start = self._total_samples
        self._total_samples += frame.size

        rms = float(math.sqrt(float(np.mean(frame * frame)) + 1e-12))
        speech_prob = 0.0

        if self._silero is not None:
            speech_prob = self._silero.score_frame(frame)
            if self._in_speech:
                is_voiced = speech_prob >= self.silero_exit_prob and rms >= 0.003
            else:
                is_voiced = speech_prob >= self.silero_enter_prob and rms >= 0.005
        else:
            threshold = self.current_threshold
            is_voiced = rms >= threshold

        if is_voiced:
            self._continuous_silence_samples = 0
        else:
            self._continuous_silence_samples += frame.size
            clamped_rms = min(rms, 0.022)
            self._noise_floor = 0.92 * self._noise_floor + 0.08 * clamped_rms

        self._emit_meter(
            frame,
            speaking=is_voiced or (self._in_speech and self._silence_samples == 0),
            speech_prob=speech_prob,
        )

        if not self._in_speech:
            if is_voiced:
                self._in_speech = True
                self._silence_samples = 0
                self._samples_since_interim = frame.size
                preroll_chunks = list(self._preroll)
                preroll_len = sum(c.size for c in preroll_chunks)
                self._preroll.clear()
                self._preroll_len = 0
                self._speech_chunks = [*preroll_chunks, frame]
                self._speech_len = preroll_len + frame.size
                self._speech_start_sample = max(0, frame_start - preroll_len)
            else:
                self._append_preroll(frame)
            return emitted

        # Currently inside active speech.
        self._speech_chunks.append(frame)
        self._speech_len += frame.size
        self._samples_since_interim += frame.size

        if is_voiced:
            self._silence_samples = 0
        else:
            self._silence_samples += frame.size

        # 1) Hard ceiling: force-finalize with overlap so captions remain snappy.
        if self._speech_len >= self.max_chunk_samples:
            seg = self._finalize_segment(keep_overlap=True, forced_split=True)
            if seg is not None:
                emitted.append(seg)
            return emitted

        # 2) Soft clause micro-pause: break cleanly on natural breath pauses once >= 1.35s
        #    (or >= 55% of max_chunk_s) so live subtitles stay tightly locked to speech!
        soft_floor = min(
            int(self.sample_rate * 1.50),
            max(int(self.sample_rate * 1.05), int(self.max_chunk_samples * 0.55)),
        )
        if (
            self._speech_len >= soft_floor
            and self._silence_samples >= self.soft_pause_samples_limit
        ):
            seg = self._finalize_segment(keep_overlap=False, forced_split=False)
            if seg is not None:
                emitted.append(seg)
            return emitted

        # 3) Natural pause boundary: commit clean final segment.
        if self._silence_samples >= self.silence_samples_limit:
            min_required = int(self.sample_rate * 0.45)
            if self._speech_len >= max(min_required, self.silence_samples_limit + 1600):
                seg = self._finalize_segment(keep_overlap=False, forced_split=False)
                if seg is not None:
                    emitted.append(seg)
            else:
                # Discard brief click/cough shorter than minimum duration.
                self._speech_chunks.clear()
                self._speech_len = 0
                self._in_speech = False
                self._silence_samples = 0
                self._samples_since_interim = 0
            return emitted

        # 4) Interim rolling buffer update while speaker continues talking.
        if (
            self.emit_interim
            and self._speech_len >= self.min_speech_samples
            and self._samples_since_interim >= self.interim_interval_samples
        ):
            self._samples_since_interim = 0
            audio = self._collect_speech_array()
            seg_rms = float(math.sqrt(float(np.mean(audio * audio)) + 1e-12))
            emitted.append(
                AudioSegment(
                    audio=audio,
                    start_ms=self._samples_to_ms(self._speech_start_sample),
                    end_ms=self._samples_to_ms(self._speech_start_sample + audio.size),
                    is_final=False,
                    rms=seg_rms,
                    forced_split=False,
                )
            )
        return emitted

    def flush(self) -> AudioSegment | None:
        """Flush any buffered speech at stop/EOF as a final segment."""
        if not self._in_speech or self._speech_len < int(self.sample_rate * 0.25):
            self._speech_chunks.clear()
            self._speech_len = 0
            self._in_speech = False
            self._silence_samples = 0
            return None
        return self._finalize_segment(keep_overlap=False, forced_split=False)


def _import_pyaudiowpatch() -> Any | None:
    try:
        import pyaudiowpatch as pyaudio  # type: ignore[import-not-found]
    except Exception:
        return None
    return pyaudio


def _enumerate_devices_with_pa(
    pa: Any, pyaudio: Any
) -> tuple[list[AudioDevice], str | None, bool, str]:
    """Enumerate WASAPI loopback & input devices using an already-initialized PyAudio instance."""
    try:
        wasapi_info = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
    except OSError as exc:
        return [], None, False, f"未检测到 WASAPI 音频接口：{exc}"

    default_loopback_index: int | None = None
    try:
        default_lb = pa.get_default_wasapi_loopback()
        if isinstance(default_lb, dict) and "index" in default_lb:
            default_loopback_index = int(default_lb["index"])
    except Exception as exc:
        logger.debug("get_default_wasapi_loopback unavailable: %s", exc)

    loopbacks: list[AudioDevice] = []
    seen_indices: set[int] = set()

    if hasattr(pa, "get_loopback_device_info_generator"):
        for info in pa.get_loopback_device_info_generator():
            idx = int(info["index"])
            seen_indices.add(idx)
            is_def = idx == default_loopback_index
            raw_name = str(info.get("name", f"Loopback {idx}")).strip()
            label = raw_name if "[Loopback]" in raw_name else f"{raw_name} [Loopback]"
            loopbacks.append(
                AudioDevice(
                    id=f"wasapi-loopback-{idx}",
                    index=idx,
                    name=label,
                    is_loopback=True,
                    is_default=is_def,
                    sample_rate=max(8000, int(round(float(info.get("defaultSampleRate", 48000))))),
                    channels=max(1, int(info.get("maxInputChannels", 2))),
                )
            )

    if loopbacks and not any(d.is_default for d in loopbacks):
        first = loopbacks[0]
        loopbacks[0] = AudioDevice(
            id=first.id,
            index=first.index,
            name=first.name,
            is_loopback=True,
            is_default=True,
            sample_rate=first.sample_rate,
            channels=first.channels,
        )

    loopbacks.sort(key=lambda d: (not d.is_default, d.index))

    inputs: list[AudioDevice] = []
    wasapi_api_index = int(wasapi_info.get("index", -1))
    for idx in range(pa.get_device_count()):
        if idx in seen_indices:
            continue
        info = pa.get_device_info_by_index(idx)
        if int(info.get("hostApi", -1)) != wasapi_api_index:
            continue
        if int(info.get("maxInputChannels", 0)) <= 0 or info.get("isLoopbackDevice", False):
            continue
        inputs.append(
            AudioDevice(
                id=f"wasapi-input-{idx}",
                index=idx,
                name=str(info.get("name", f"Input {idx}")).strip(),
                is_loopback=False,
                is_default=False,
                sample_rate=max(8000, int(round(float(info.get("defaultSampleRate", 48000))))),
                channels=max(1, min(2, int(info.get("maxInputChannels", 1)))),
            )
        )

    devices = [*loopbacks, *inputs]
    default_id = next((d.id for d in devices if d.is_default), devices[0].id if devices else None)
    warning = "" if loopbacks else "未检测到可用的系统音频回环设备，请检查默认扬声器。"
    return devices, default_id, True, warning


def list_audio_devices(
    *, force_refresh: bool = False
) -> tuple[list[AudioDevice], str | None, bool, str]:
    """Thread-safe enumeration of Windows 11 WASAPI Loopback devices (and secondary input mics)."""
    global _DEVICE_CACHE
    pyaudio = _import_pyaudiowpatch()
    if pyaudio is None:
        return [], None, False, "未安装 pyaudiowpatch，无法直接捕获 Windows 系统音频。"

    with _PORTAUDIO_LOCK:
        now = time.monotonic()
        if not force_refresh and _DEVICE_CACHE is not None:
            cached_ts, cached_val = _DEVICE_CACHE
            if (now - cached_ts) < _DEVICE_CACHE_TTL_S:
                devs, def_id, ok, warn = cached_val
                return list(devs), def_id, ok, warn

        pa = None
        try:
            pa = pyaudio.PyAudio()
            result = _enumerate_devices_with_pa(pa, pyaudio)
            _DEVICE_CACHE = (time.monotonic(), result)
            devs, def_id, ok, warn = result
            return list(devs), def_id, ok, warn
        except Exception as exc:
            logger.warning("Failed to enumerate WASAPI devices: %s", exc)
            return [], None, False, f"枚举音频设备失败：{exc}"
        finally:
            if pa is not None:
                try:
                    pa.terminate()
                except Exception:
                    pass


class WasapiLoopbackCapture:
    """Non-blocking Windows 11 WASAPI Loopback (or input mic) capture stream with click-free FIR resampling."""

    def __init__(
        self,
        *,
        device_id: str | None = None,
        on_pcm: Callable[[np.ndarray], None],
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self.device_id = device_id
        self.on_pcm = on_pcm
        self.on_error = on_error
        self._stop_event = threading.Event()
        self._raw_queue: queue.Queue[bytes] = queue.Queue(maxsize=96)
        self._thread: threading.Thread | None = None
        self._pa: Any | None = None
        self._stream: Any | None = None
        self._sample_rate = 48000
        self._channels = 2
        self._sample_width = 2
        self._is_float = False
        self._resampler: _StatefulResampler | None = None
        self.resolved_device: AudioDevice | None = None

    def _select_device_info(self, pa: Any, pyaudio: Any) -> dict[str, Any]:
        devices, default_id, _, _ = _enumerate_devices_with_pa(pa, pyaudio)
        target_id = self.device_id or default_id
        selected = next((d for d in devices if d.id == target_id), None)
        if selected is not None:
            self.resolved_device = selected
            return dict(pa.get_device_info_by_index(selected.index))

        lb = dict(pa.get_default_wasapi_loopback())
        idx = int(lb["index"])
        self.resolved_device = AudioDevice(
            id=f"wasapi-loopback-{idx}",
            index=idx,
            name=str(lb.get("name", "Default Loopback")),
            is_loopback=True,
            is_default=True,
            sample_rate=max(8000, int(round(float(lb.get("defaultSampleRate", 48000))))),
            channels=max(1, int(lb.get("maxInputChannels", 2))),
        )
        return lb

    def start(self) -> AudioDevice:
        """Open WASAPI stream and start pushing 16 kHz mono float32 chunks to ``on_pcm``."""
        pyaudio = _import_pyaudiowpatch()
        if pyaudio is None:
            raise RuntimeError("未安装 pyaudiowpatch，无法捕获系统音频。")

        self._stop_event.clear()
        with _PORTAUDIO_LOCK:
            pa = pyaudio.PyAudio()
            try:
                dev_info = self._select_device_info(pa, pyaudio)
                self._sample_rate = max(
                    8000, int(round(float(dev_info.get("defaultSampleRate", 48000))))
                )
                self._channels = max(1, int(dev_info.get("maxInputChannels", 2)))
                self._resampler = _StatefulResampler(self._sample_rate, self._channels)
                frames_per_buffer = max(512, int(self._sample_rate * 0.08))

                def _audio_cb(
                    in_data: bytes, _frame_count: int, _time_info: Any, _status: int
                ) -> tuple[None, int]:
                    if not self._stop_event.is_set() and in_data:
                        try:
                            self._raw_queue.put_nowait(in_data)
                        except queue.Full:
                            try:
                                self._raw_queue.get_nowait()
                                self._raw_queue.put_nowait(in_data)
                            except queue.Empty:
                                pass
                    return (None, pyaudio.paContinue)

                stream = None
                for fmt, width, is_float in (
                    (pyaudio.paFloat32, 4, True),
                    (pyaudio.paInt16, 2, False),
                ):
                    try:
                        stream = pa.open(
                            format=fmt,
                            channels=self._channels,
                            rate=self._sample_rate,
                            input=True,
                            input_device_index=int(dev_info["index"]),
                            frames_per_buffer=frames_per_buffer,
                            stream_callback=_audio_cb,
                        )
                        self._sample_width = width
                        self._is_float = is_float
                        break
                    except OSError:
                        continue

                if stream is None:
                    raise RuntimeError(f"无法打开音频设备：{dev_info.get('name', 'unknown')}")

                self._pa = pa
                self._stream = stream
                stream.start_stream()

                self._thread = threading.Thread(
                    target=self._consume_loop,
                    name="wasapi-pcm-consumer",
                    daemon=True,
                )
                self._thread.start()
                assert self.resolved_device is not None
                return self.resolved_device
            except Exception:
                try:
                    pa.terminate()
                except Exception:
                    pass
                raise

    def _consume_loop(self) -> None:
        silence_100ms = np.zeros(int(TARGET_SAMPLE_RATE * 0.1), dtype=np.float32)
        while not self._stop_event.is_set():
            try:
                raw = self._raw_queue.get(timeout=0.1)
            except queue.Empty:
                try:
                    self.on_pcm(silence_100ms)
                except Exception as exc:
                    logger.debug("on_pcm heartbeat error: %s", exc)
                continue

            try:
                if self._resampler is not None:
                    mono_16k = self._resampler.push(
                        raw, sample_width=self._sample_width, is_float=self._is_float
                    )
                else:
                    mono_16k = pcm_to_mono_16k_float32(
                        raw,
                        self._sample_rate,
                        self._channels,
                        sample_width=self._sample_width,
                        is_float=self._is_float,
                    )
                if mono_16k.size > 0:
                    self.on_pcm(mono_16k)
            except Exception as exc:
                logger.warning("Audio conversion error: %s", exc)
                if self.on_error is not None:
                    self.on_error(f"音频处理异常：{exc}")

    def stop(self) -> None:
        """Stop WASAPI capture cleanly and release PortAudio resources."""
        self._stop_event.set()
        with _PORTAUDIO_LOCK:
            stream = self._stream
            self._stream = None
            if stream is not None:
                try:
                    stream.stop_stream()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        with _PORTAUDIO_LOCK:
            pa = self._pa
            self._pa = None
            if pa is not None:
                try:
                    pa.terminate()
                except Exception:
                    pass


class MediaFileAudioSource:
    """Pipes any local video/audio file via ffmpeg into the exact same 16 kHz PCM callback."""

    def __init__(
        self,
        media_path: Path,
        *,
        on_pcm: Callable[[np.ndarray], None],
        on_eof: Callable[[], None] | None = None,
        on_error: Callable[[str], None] | None = None,
        playback_rate: float | None = None,
        pacing: str | None = None,
        max_duration_s: float | None = None,
        ffmpeg_bin: str | None = None,
    ) -> None:
        self.media_path = Path(media_path)
        self.on_pcm = on_pcm
        self.on_eof = on_eof
        self.on_error = on_error
        if playback_rate is not None:
            self.playback_rate = max(0.0, float(playback_rate))
        elif pacing and pacing.strip().lower() == "fast":
            self.playback_rate = 2.5
        else:
            self.playback_rate = 1.0
        self.max_duration_s = (
            max(0.5, float(max_duration_s)) if max_duration_s is not None else None
        )
        self.ffmpeg_bin = ffmpeg_bin or resolve_binary("ffmpeg") or "ffmpeg"
        self._stop_event = threading.Event()
        self._proc: subprocess.Popen[bytes] | None = None
        self._proc_lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _can_use_native_wav(self) -> bool:
        if self.media_path.suffix.lower() != ".wav":
            return False
        try:
            with wave.open(str(self.media_path), "rb") as wf:
                return wf.getcomptype() == "NONE" and wf.getsampwidth() in (1, 2, 4)
        except Exception:
            return False

    def start(self) -> None:
        if not self.media_path.is_file():
            raise FileNotFoundError(f"找不到演示媒体文件：{self.media_path}")

        self._stop_event.clear()

        # Native stdlib wave streaming for PCM .wav files — works even without ffmpeg.exe!
        if self._can_use_native_wav():
            self._thread = threading.Thread(
                target=self._pump_wav_loop,
                name="media-wav-pcm-source",
                daemon=True,
            )
            self._thread.start()
            return

        if not resolve_binary(self.ffmpeg_bin) and not Path(self.ffmpeg_bin).is_file():
            raise RuntimeError(
                "未找到 ffmpeg，无法解码本地演示视频（请安装 ffmpeg 或使用 WAV 音频）。"
            )

        cmd = [
            self.ffmpeg_bin,
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(self.media_path),
        ]
        if self.max_duration_s is not None:
            cmd.extend(["-t", f"{self.max_duration_s:.3f}"])
        cmd.extend(
            [
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(TARGET_SAMPLE_RATE),
                "-f",
                "f32le",
                "pipe:1",
            ]
        )
        with self._proc_lock:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=_SUBPROCESS_NO_WINDOW,
            )
        self._thread = threading.Thread(
            target=self._pump_loop,
            name="media-file-pcm-source",
            daemon=True,
        )
        self._thread.start()

    def _pump_wav_loop(self) -> None:
        """Stream a PCM .wav file natively via stdlib ``wave`` without needing ffmpeg."""
        start_wall = time.monotonic()
        emitted_samples = 0
        max_out_samples = (
            int(round(self.max_duration_s * TARGET_SAMPLE_RATE))
            if self.max_duration_s is not None
            else None
        )
        try:
            with wave.open(str(self.media_path), "rb") as wf:
                src_rate = max(8000, int(wf.getframerate()))
                channels = max(1, int(wf.getnchannels()))
                sampwidth = int(wf.getsampwidth())
                frames_per_chunk = max(160, int(round(src_rate * 0.1)))
                resampler = _StatefulResampler(src_rate, channels)

                while not self._stop_event.is_set():
                    raw = wf.readframes(frames_per_chunk)
                    if not raw:
                        break
                    samples = resampler.push(raw, sample_width=sampwidth, is_float=False)
                    if samples.size == 0:
                        continue
                    if max_out_samples is not None:
                        remaining = max_out_samples - emitted_samples
                        if remaining <= 0:
                            break
                        if samples.size > remaining:
                            samples = samples[:remaining]
                    self.on_pcm(samples)
                    emitted_samples += samples.size

                    if self.playback_rate > 0:
                        target_elapsed = (
                            emitted_samples / float(TARGET_SAMPLE_RATE)
                        ) / self.playback_rate
                        sleep_for = target_elapsed - (time.monotonic() - start_wall)
                        if sleep_for > 0.005:
                            self._stop_event.wait(timeout=min(sleep_for, 0.25))

            if not self._stop_event.is_set() and self.on_eof is not None:
                self.on_eof()
        except Exception as exc:
            if not self._stop_event.is_set() and self.on_error is not None:
                self.on_error(f"WAV 音频读取异常：{exc}")

    def _pump_loop(self) -> None:
        with self._proc_lock:
            proc = self._proc
        if proc is None or proc.stdout is None:
            return
        chunk_samples = int(TARGET_SAMPLE_RATE * 0.1)  # 100 ms
        chunk_bytes = chunk_samples * 4
        start_wall = time.monotonic()
        emitted_samples = 0
        remainder = b""
        stderr_tail: deque[bytes] = deque()
        stderr_bytes = 0
        stderr_max_bytes = 16_384

        def _drain_stderr() -> None:
            nonlocal stderr_bytes
            err_pipe = proc.stderr
            if err_pipe is None:
                return
            try:
                while True:
                    chunk = err_pipe.read(4096)
                    if not chunk:
                        break
                    stderr_tail.append(chunk)
                    stderr_bytes += len(chunk)
                    while stderr_bytes > stderr_max_bytes and len(stderr_tail) > 1:
                        stderr_bytes -= len(stderr_tail.popleft())
            except Exception:
                pass

        stderr_thread: threading.Thread | None = None
        if proc.stderr is not None:
            stderr_thread = threading.Thread(
                target=_drain_stderr,
                name="media-ffmpeg-stderr",
                daemon=True,
            )
            stderr_thread.start()

        try:
            while not self._stop_event.is_set():
                raw = proc.stdout.read(chunk_bytes)
                if not raw:
                    break
                buf = remainder + raw if remainder else raw
                usable = (len(buf) // 4) * 4
                remainder = buf[usable:]
                if usable == 0:
                    continue
                samples = np.frombuffer(buf[:usable], dtype=np.float32).copy()
                self.on_pcm(samples)
                emitted_samples += samples.size

                if self.playback_rate > 0:
                    target_elapsed = (
                        emitted_samples / float(TARGET_SAMPLE_RATE)
                    ) / self.playback_rate
                    sleep_for = target_elapsed - (time.monotonic() - start_wall)
                    if sleep_for > 0.005:
                        self._stop_event.wait(timeout=min(sleep_for, 0.25))

            if not self._stop_event.is_set():
                ret = proc.wait(timeout=5)
                if stderr_thread is not None:
                    stderr_thread.join(timeout=1.0)
                if ret != 0 and emitted_samples == 0:
                    err_text = b"".join(stderr_tail).decode("utf-8", errors="replace").strip()
                    if self.on_error is not None:
                        self.on_error(f"ffmpeg 解码失败：{err_text or f'exit {ret}'}")
                    return
                if self.on_eof is not None:
                    self.on_eof()
        except Exception as exc:
            if not self._stop_event.is_set() and self.on_error is not None:
                self.on_error(f"演示音频流读取异常：{exc}")
        finally:
            self._terminate_proc()
            if stderr_thread is not None and stderr_thread.is_alive():
                stderr_thread.join(timeout=1.0)

    def _terminate_proc(self) -> None:
        with self._proc_lock:
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
        except Exception:
            pass
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop_event.set()
        self._terminate_proc()
        if self._thread is not None and self._thread.is_alive():
            if threading.current_thread() is not self._thread:
                self._thread.join(timeout=2.0)
        self._thread = None


__all__ = [
    "TARGET_SAMPLE_RATE",
    "VALID_VAD_AGGRESSIVENESS",
    "AdaptiveVADChunker",
    "AudioDevice",
    "AudioMeterFrame",
    "AudioSegment",
    "MediaFileAudioSource",
    "SileroStreamingVAD",
    "WasapiLoopbackCapture",
    "list_audio_devices",
    "pcm_to_mono_16k_float32",
    "resample_mono_float32",
]
