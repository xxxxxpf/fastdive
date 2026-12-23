"""Client-side Voice Activity Detection (Silero ONNX + zero-dependency fallback) & Dual-Threshold State Machine.

Implements plan.md §3.5:
- 300ms circular Pre-roll buffer (never clips Chinese initial syllables)
- 0 PCM bytes uploaded during silence (multi-user GPU ASR scalability)
- Dual-threshold endpointing:
    * 130ms soft pause -> emits 'speech_pause' (triggers gateway speculative pre-inference)
    * Resume before 250ms -> emits 'speech_resume' (cancels speculative draft)
    * 250ms hard silence -> emits 'speech_end' (0ms release of speculative DSL)
- Supports both hands-free voice mode and Push-to-Talk (PTT) mode seamlessly.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from pathlib import Path

import numpy as np

RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = 320  # 20ms @ 16kHz
FRAME_BYTES = FRAME_SAMPLES * 2  # 640B s16le mono
SILERO_WINDOW_SAMPLES = 512  # 32ms window expected by Silero VAD v5 @ 16kHz

VAD_PROB_THRESHOLD_BY_PROFILE: dict[str, float] = {
    "off": 0.32,
    "quiet": 0.42,
    "standard": 0.55,
    "office": 0.72,
}


def local_vad_threshold_for_profile(profile: str) -> float:
    return VAD_PROB_THRESHOLD_BY_PROFILE.get((profile or "standard").strip().lower(), 0.55)


@dataclass(frozen=True)
class VadEvent:
    """Event emitted by DualThresholdVAD for each 20ms PCM chunk."""

    kind: str  # "silence" | "speech_start" | "speech_audio" | "speech_pause" | "speech_resume" | "speech_end"
    pcm: bytes = b""
    prob: float = 0.0


class _SileroOnnxScorer:
    """Optional Silero VAD v5 ONNX Runtime scorer (<0.5ms per 32ms chunk on CPU)."""

    def __init__(self, model_path: Path) -> None:
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1
        opts.inter_op_num_threads = 1
        self._sess = ort.InferenceSession(str(model_path), sess_options=opts, providers=["CPUExecutionProvider"])
        self._input_names = {i.name for i in self._sess.get_inputs()}
        self.reset()

    def reset(self) -> None:
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._context = np.zeros((1, 64), dtype=np.float32)
        self._buf = np.zeros((0,), dtype=np.float32)
        self._last_prob = 0.0

    def score_pcm(self, pcm: bytes) -> float:
        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if samples.size == 0:
            return 0.0
        self._buf = np.concatenate((self._buf, samples))
        while self._buf.size >= SILERO_WINDOW_SAMPLES:
            chunk = self._buf[:SILERO_WINDOW_SAMPLES]
            self._buf = self._buf[SILERO_WINDOW_SAMPLES:]
            x = np.concatenate((self._context, chunk[None, :]), axis=1)
            self._context = x[:, -64:]
            if "state" in self._input_names:
                out, self._state = self._sess.run(
                    None,
                    {
                        "input": x,
                        "state": self._state,
                        "sr": np.array(RATE, dtype=np.int64),
                    },
                )
            else:
                # Silero v4 fallback input layout (h, c)
                h = self._state[:1]
                c = self._state[1:]
                out, h, c = self._sess.run(
                    None,
                    {
                        "input": chunk[None, :],
                        "sr": np.array(RATE, dtype=np.int64),
                        "h": h,
                        "c": c,
                    },
                )
                self._state = np.concatenate((h, c), axis=0)
            self._last_prob = float(out.reshape(-1)[0])
        return self._last_prob


class _EnergySpectralScorer:
    """Zero-dependency calibrated speech probability scorer (fallback when Silero ONNX is absent).

    Combines adaptive noise-floor SNR with speech-band (300-3400 Hz) energy ratio and
    zero-crossing bounds to distinguish human speech from keyboard clicks and steady fan hum.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self._noise_floor: float = 90.0

    def score_pcm(self, pcm: bytes) -> float:
        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
        if x.size == 0:
            return 0.0
        rms = float(np.sqrt(np.mean(x * x)))
        # Slowly track background floor when signal is quiet
        if rms < self._noise_floor * 1.4:
            self._noise_floor = 0.96 * self._noise_floor + 0.04 * max(40.0, rms)
        if rms < 65.0:
            return 0.0

        # Speech band (300..3400Hz) ratio via cheap 320-pt rFFT
        spec = np.abs(np.fft.rfft(x))
        # Bin width = 16000 / 320 = 50 Hz -> 300Hz = bin 6, 3400Hz = bin 68
        total_e = float(np.sum(spec[1:] ** 2)) + 1e-6
        speech_e = float(np.sum(spec[6:69] ** 2))
        band_ratio = speech_e / total_e

        snr = rms / max(45.0, self._noise_floor)
        # Map SNR (1.5..6.0) * band_ratio into smooth [0, 1] probability
        raw = (snr - 1.35) * 0.42 * (0.4 + 0.8 * band_ratio)
        return max(0.0, min(1.0, 1.0 / (1.0 + math.exp(-4.0 * (raw - 0.5)))))


def find_silero_onnx(custom_path: str = "") -> Path | None:
    """Locate silero_vad.onnx in custom path, package assets, or model/ directory."""
    candidates: list[Path] = []
    if custom_path:
        candidates.append(Path(custom_path).expanduser())
    root = Path(__file__).resolve().parent.parent
    candidates.extend(
        [
            root / "model" / "silero_vad.onnx",
            root / "litedive" / "assets" / "silero_vad.onnx",
            Path.home() / ".cache" / "litedive" / "silero_vad.onnx",
        ]
    )
    for p in candidates:
        if p.is_file():
            return p
    return None


class DualThresholdVAD:
    """Hands-free dual-threshold VAD + 300ms Pre-roll + PTT controller."""

    def __init__(
        self,
        *,
        threshold: float = 0.55,
        soft_pause_ms: int = 130,
        hard_end_ms: int = 250,
        preroll_ms: int = 300,
        ptt_postroll_ms: int = 180,
        min_speech_frames: int = 2,
        onnx_path: str = "",
    ) -> None:
        self.threshold = float(threshold)
        self.soft_pause_frames = max(2, round(soft_pause_ms / FRAME_MS))
        self.hard_end_frames = max(self.soft_pause_frames + 2, round(hard_end_ms / FRAME_MS))
        self.preroll_frames = max(1, round(preroll_ms / FRAME_MS))
        self.ptt_postroll_frames = max(0, round(ptt_postroll_ms / FRAME_MS))
        self.min_speech_frames = max(1, int(min_speech_frames))

        self.backend_name = "energy"
        model_file = find_silero_onnx(onnx_path)
        if model_file is not None:
            try:
                self._scorer: _SileroOnnxScorer | _EnergySpectralScorer = _SileroOnnxScorer(model_file)
                self.backend_name = f"silero-onnx({model_file.name})"
            except Exception:
                self._scorer = _EnergySpectralScorer()
        else:
            self._scorer = _EnergySpectralScorer()

        self._preroll: deque[bytes] = deque(maxlen=self.preroll_frames)
        self._speaking: bool = False
        self._soft_paused: bool = False
        self._onset_count: int = 0
        self._silence_count: int = 0
        self._ptt_was_active: bool = False
        self._ptt_tail_remaining: int = 0

    def set_profile(self, profile: str) -> float:
        self.threshold = local_vad_threshold_for_profile(profile)
        return self.threshold

    def reset(self) -> None:
        self._preroll.clear()
        self._speaking = False
        self._soft_paused = False
        self._onset_count = 0
        self._silence_count = 0
        self._ptt_was_active = False
        self._ptt_tail_remaining = 0
        self._scorer.reset()

    def feed_ptt(self, pcm: bytes, *, active: bool) -> list[VadEvent]:
        """Push-to-Talk mode: immediate start with 300ms pre-roll and 180ms post-roll tail.

        The post-roll tail compensates for Bluetooth SCO/HFP transport delay (~80-120ms) and
        releasing the PTT key slightly before the final syllable finishes.
        """
        events: list[VadEvent] = []
        if active:
            if not self._ptt_was_active and self._ptt_tail_remaining == 0:
                self._ptt_was_active = True
                self._speaking = True
                pre = b"".join(self._preroll) + pcm
                self._preroll.clear()
                events.append(VadEvent(kind="speech_start", pcm=pre, prob=1.0))
                return events
            # Re-pressed during post-roll tail or continuing active hold: keep streaming seamlessly
            self._ptt_was_active = True
            self._ptt_tail_remaining = 0
            events.append(VadEvent(kind="speech_audio", pcm=pcm, prob=1.0))
            return events

        if self._ptt_was_active:
            self._ptt_was_active = False
            if self.ptt_postroll_frames > 0:
                self._ptt_tail_remaining = self.ptt_postroll_frames - 1
                events.append(VadEvent(kind="speech_audio", pcm=pcm, prob=1.0))
                if self._ptt_tail_remaining == 0:
                    self._speaking = False
                    events.append(VadEvent(kind="speech_end", pcm=b"", prob=0.0))
                return events
            self._speaking = False
            events.append(VadEvent(kind="speech_end", pcm=b"", prob=0.0))
            self._preroll.append(pcm)
            return events

        if self._ptt_tail_remaining > 0:
            self._ptt_tail_remaining -= 1
            events.append(VadEvent(kind="speech_audio", pcm=pcm, prob=1.0))
            if self._ptt_tail_remaining == 0:
                self._speaking = False
                events.append(VadEvent(kind="speech_end", pcm=b"", prob=0.0))
            return events

        # Idle: keep rolling pre-roll only, zero upload
        self._preroll.append(pcm)
        return [VadEvent(kind="silence", pcm=b"", prob=0.0)]

    def feed(self, pcm: bytes) -> list[VadEvent]:
        """Hands-free VAD step for one 20ms PCM chunk."""
        if not pcm:
            return []
        prob = self._scorer.score_pcm(pcm)
        is_voice = prob >= self.threshold
        # Slightly lower release threshold (hysteresis) prevents mid-word flutter
        is_voice_hold = prob >= (self.threshold * 0.72)

        if not self._speaking:
            if is_voice:
                self._onset_count += 1
                self._preroll.append(pcm)
                if self._onset_count >= self.min_speech_frames:
                    self._speaking = True
                    self._soft_paused = False
                    self._silence_count = 0
                    pre = b"".join(self._preroll)
                    self._preroll.clear()
                    return [VadEvent(kind="speech_start", pcm=pre, prob=prob)]
                return [VadEvent(kind="silence", pcm=b"", prob=prob)]
            self._onset_count = 0
            self._preroll.append(pcm)
            return [VadEvent(kind="silence", pcm=b"", prob=prob)]

        # Currently inside active speech utterance
        if is_voice_hold:
            events: list[VadEvent] = []
            if self._soft_paused:
                self._soft_paused = False
                events.append(VadEvent(kind="speech_resume", pcm=b"", prob=prob))
            self._silence_count = 0
            events.append(VadEvent(kind="speech_audio", pcm=pcm, prob=prob))
            return events

        # Silence frame while speaking
        self._silence_count += 1
        events = [VadEvent(kind="speech_audio", pcm=pcm, prob=prob)]
        if not self._soft_paused and self._silence_count >= self.soft_pause_frames:
            self._soft_paused = True
            events.append(VadEvent(kind="speech_pause", pcm=b"", prob=prob))
        if self._silence_count >= self.hard_end_frames:
            self._speaking = False
            self._soft_paused = False
            self._onset_count = 0
            self._silence_count = 0
            events.append(VadEvent(kind="speech_end", pcm=b"", prob=prob))
        return events
