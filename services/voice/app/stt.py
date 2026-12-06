"""Hungarian speech-to-text with faster-whisper (CTranslate2).

The model is loaded on first use and kept; with `stt_idle_unload_seconds` it is dropped again after a quiet
period, which hands GPU memory back to Ollama when Whisper runs on the shared GPU.
"""

import gc
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from voice_settings import VoiceSettings

logger = logging.getLogger("uvicorn")

ModelFactory = Callable[[str, str, str, int], Any]
# decoder(path, max_seconds) -> what the model transcribes (16 kHz mono float32 samples for faster-whisper)
Decoder = Callable[[Path, float], Any]

SAMPLE_RATE = 16000
# Wall-clock budget for decoding one upload. A recording within the length limit decodes in well under a second.
DECODE_TIMEOUT_SECONDS = 30.0


class AudioTooLong(ValueError):
    pass


class AudioUnreadable(ValueError):
    pass


@dataclass(frozen=True)
class TranscriptWord:
    start: float
    end: float
    word: str


@dataclass(frozen=True)
class TranscriptSegment:
    start: float
    end: float
    text: str
    words: tuple[TranscriptWord, ...] = ()


@dataclass(frozen=True)
class Transcript:
    text: str
    duration: float
    elapsed: float
    device: str
    language: str = "hu"
    segments: tuple[TranscriptSegment, ...] = ()
    acoustics: dict | None = None


def decode_bounded(audio_path: Path, max_seconds: float, timeout: float = DECODE_TIMEOUT_SECONDS) -> Any:
    """Decode the first audio stream to 16 kHz mono, refusing it once it runs past ``max_seconds``.

    faster-whisper would decode the whole file into memory before its duration is known: a long, highly compressed
    recording within the byte cap could take gigabytes and hold the model lock. Here decoding stops as soon as the
    limit is passed (so memory stays within ``max_seconds`` of samples) or the time budget is spent, before the model
    lock is taken. The container's own duration header is not trusted.
    """
    import av
    import numpy as np

    limit = int((max_seconds + 1) * SAMPLE_RATE)  # a second of slack for codec padding
    deadline = time.monotonic() + timeout
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    chunks: list[Any] = []
    total = 0

    def keep(frames) -> None:
        nonlocal total
        for frame in frames:
            samples = frame.to_ndarray().reshape(-1)
            total += samples.shape[0]
            if total > limit:
                raise AudioTooLong(f">{max_seconds:.0f}s")
            chunks.append(samples)

    try:
        with av.open(str(audio_path), mode="r", options={"protocol_whitelist": "file"}) as container:
            if not container.streams.audio:
                raise AudioUnreadable("no audio stream")
            stream = container.streams.audio[0]
            for frame in container.decode(stream):
                keep(resampler.resample(frame))
                if time.monotonic() > deadline:
                    raise AudioUnreadable("decoding took too long")
            keep(resampler.resample(None))
    except (AudioTooLong, AudioUnreadable):
        raise
    except (av.FFmpegError, ValueError, OSError, IndexError) as exc:
        raise AudioUnreadable(str(exc)) from exc
    if not total:
        raise AudioUnreadable("no audio samples")
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def _whisper_model(model_name: str, device: str, compute_type: str, cpu_threads: int) -> Any:
    from faster_whisper import WhisperModel

    return WhisperModel(model_name, device=device, compute_type=compute_type, cpu_threads=cpu_threads)


def _cuda_available() -> bool:
    try:
        import ctranslate2

        return ctranslate2.get_cuda_device_count() > 0
    except Exception:  # noqa: BLE001 - no CUDA runtime at all means no GPU
        return False


class Transcriber:
    def __init__(
        self,
        settings: VoiceSettings,
        model_factory: ModelFactory = _whisper_model,
        cuda_available: Callable[[], bool] = _cuda_available,
        decoder: Decoder = decode_bounded,
    ) -> None:
        self.settings = settings
        self._decode = decoder
        self._model_factory = model_factory
        self._cuda_available = cuda_available
        self._model: Any = None
        self._device = ""
        # One transcription at a time: a second parallel run would double RAM/VRAM for little gain.
        self._lock = threading.Lock()
        self._unload_timer: threading.Timer | None = None

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def device(self) -> str:
        return self._device

    def _compute_type(self, device: str) -> str:
        if self.settings.stt_compute_type != "auto":
            return self.settings.stt_compute_type
        return "int8_float16" if device == "cuda" else "int8"

    def _load(self) -> None:
        wanted = self.settings.stt_device
        if wanted == "auto":
            devices = ["cuda", "cpu"] if self._cuda_available() else ["cpu"]
        else:
            devices = [wanted]
        for index, device in enumerate(devices):
            try:
                started = time.perf_counter()
                self._model = self._model_factory(
                    self.settings.stt_model, device, self._compute_type(device), self.settings.stt_cpu_threads
                )
                self._device = device
                logger.info(
                    "Loaded STT model %s on %s (%s) in %.1fs",
                    self.settings.stt_model,
                    device,
                    self._compute_type(device),
                    time.perf_counter() - started,
                )
                return
            except Exception as exc:
                if index == len(devices) - 1:
                    raise
                logger.warning("Loading STT model on %s failed, falling back to CPU: %s", device, exc)

    def transcribe(
        self,
        audio_path: Path,
        language: str | None = "hu",
        beam_size: int | None = None,
        measure: bool = False,
        words: bool = False,
    ) -> Transcript:
        """``language`` None lets the model detect it; the detected language is returned either way.

        The upload is decoded (bounded by ``stt_max_seconds``) before the model lock is taken, so an overlong or
        undecodable recording is refused without reaching the model or blocking other transcriptions."""
        started = time.perf_counter()
        audio = self._decode(audio_path, self.settings.stt_max_seconds)
        with self._lock:
            if self._model is None:
                self._load()
            try:
                segments, info = self._model.transcribe(
                    audio,
                    language=language,
                    word_timestamps=measure or words,
                    task="transcribe",
                    beam_size=beam_size or self.settings.stt_beam_size,
                    vad_filter=True,
                    condition_on_previous_text=False,
                )
            except ValueError as exc:
                # PyAV's InvalidDataError (a ValueError) for files it cannot decode, empty uploads included.
                raise AudioUnreadable(str(exc)) from exc
            if info.duration > self.settings.stt_max_seconds:
                raise AudioTooLong(f"{info.duration:.0f}s")
            # Whisper produces timed segments lazily: the decoding happens here, once, for every response shape.
            decoded = list(segments)
            timed = tuple(
                TranscriptSegment(
                    float(segment.start),
                    float(segment.end),
                    segment.text.strip(),
                    tuple(
                        TranscriptWord(float(w.start), float(w.end), w.word.strip())
                        for w in (getattr(segment, "words", None) or [])
                    )
                    if words
                    else (),
                )
                for segment in decoded
            )
            text = " ".join(segment.text for segment in timed).strip()
            acoustics = None
            if measure:
                spoken = [word for segment in decoded for word in (segment.words or [])]
                acoustics = {"duration": round(info.duration, 2)}
                # Pace over the speech itself: leading waits and the trailing end-of-speech silence don't count.
                span = spoken[-1].end - spoken[0].start if spoken else 0
                if span > 0:
                    acoustics.update({
                        "words_per_minute": round(60 * len(spoken) / span),
                        "pause_count": sum(b.start - a.end >= 0.5 for a, b in zip(spoken, spoken[1:], strict=False)),
                        "mean_word_probability": round(sum(word.probability for word in spoken) / len(spoken), 3),
                    })
            elapsed = time.perf_counter() - started
        self._schedule_unload()
        detected = getattr(info, "language", None) or language or "hu"
        return Transcript(
            text=text,
            duration=float(info.duration),
            elapsed=elapsed,
            device=self._device,
            language=detected,
            segments=timed,
            acoustics=acoustics,
        )

    def _schedule_unload(self) -> None:
        if self.settings.stt_idle_unload_seconds <= 0:
            return
        if self._unload_timer is not None:
            self._unload_timer.cancel()
        self._unload_timer = threading.Timer(self.settings.stt_idle_unload_seconds, self.unload)
        self._unload_timer.daemon = True
        self._unload_timer.start()

    def unload(self) -> None:
        with self._lock:
            if self._model is None:
                return
            self._model = None
            gc.collect()
            logger.info("Unloaded idle STT model %s", self.settings.stt_model)
