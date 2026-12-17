"""
Listens to what the PC is playing (WASAPI loopback) and describes it.

Speech-to-text is NOT run on the open soundscape: with hundreds of sound mods
layering wind, water, insects and dwemer machinery, Whisper would invent
speech out of noise. Instead:

  - The game itself reports which sounds it plays (the MWSE mod's sound log).
    That says *what* is playing.
  - This module measures the texture of the mix: loudness, brightness,
    left/right weighting, how busy it is with sharp onsets. That says what it
    *sounds like*.
  - Whisper runs only when the game reports a voiced line, and then on the
    voice file itself when it is a loose file on disk, or on a short loopback
    window around that moment otherwise.
"""

import logging
import threading
import time
from collections import deque
from pathlib import Path
from typing import Optional

import numpy as np

from .config import Config

log = logging.getLogger("witness.hearing")

WHISPER_RATE = 16000
FEATURE_PERIOD = 2.0


def audio_features(x: np.ndarray, sr: int) -> dict:
    """x: float32 samples in -1..1, shape (n,) or (n, channels)."""
    x = np.asarray(x, dtype=np.float32)
    if x.ndim == 1:
        x = x[:, None]
    mono = x.mean(axis=1)
    n = len(mono)
    eps = 1e-10
    if n == 0:
        return {"rms_db": -120.0, "peak_db": -120.0, "centroid_hz": 0.0, "low": 0.0, "mid": 0.0,
                "high": 0.0, "balance": 0.0, "onsets_per_s": 0.0, "seconds": 0.0}

    rms = float(np.sqrt(np.mean(mono ** 2)))
    peak = float(np.max(np.abs(mono)))

    if x.shape[1] >= 2:
        el = float(np.mean(x[:, 0] ** 2))
        er = float(np.mean(x[:, 1] ** 2))
        balance = (er - el) / (er + el + eps)
    else:
        balance = 0.0

    # Average magnitude spectrum over 2048-sample frames.
    size = 2048
    frames = n // size
    if frames == 0:
        spec = np.abs(np.fft.rfft(mono * np.hanning(n), n=size))
    else:
        chunks = mono[: frames * size].reshape(frames, size) * np.hanning(size)
        spec = np.abs(np.fft.rfft(chunks, axis=1)).mean(axis=0)
    freqs = np.fft.rfftfreq(size, 1.0 / sr)
    power = spec ** 2
    total = float(power.sum()) + eps
    centroid = float((freqs * spec).sum() / (spec.sum() + eps))
    low = float(power[freqs < 250].sum() / total)
    high = float(power[freqs >= 4000].sum() / total)
    mid = max(0.0, 1.0 - low - high)

    # Sharp onsets: 50 ms frames whose energy jumps 8 dB over the previous one.
    hop = max(int(sr * 0.05), 1)
    m = n // hop
    onsets = 0
    if m > 1:
        e = (mono[: m * hop].reshape(m, hop) ** 2).mean(axis=1)
        db = 10 * np.log10(e + eps)
        jumps = (db[1:] - db[:-1] > 8.0) & (db[1:] > -50.0)
        onsets = int(jumps.sum())
    seconds = n / sr

    return {
        "rms_db": 20 * np.log10(rms + eps),
        "peak_db": 20 * np.log10(peak + eps),
        "centroid_hz": centroid,
        "low": low,
        "mid": mid,
        "high": high,
        "balance": float(balance),
        "onsets_per_s": onsets / seconds if seconds > 0 else 0.0,
        "seconds": seconds,
    }


def describe_features(f: dict) -> str:
    db = f["rms_db"]
    if db < -60:
        return "near silence"
    loud = "quiet" if db < -38 else "moderate" if db < -22 else "loud"
    c = f["centroid_hz"]
    tone = "dark, rumbling" if c < 700 else "warm" if c < 2000 else "bright" if c < 4000 else "hissy, bright"
    parts = [f"{loud} ({db:.0f} dBFS)", tone]
    if f["low"] > 0.6:
        parts.append("bass-heavy")
    if f["high"] > 0.35:
        parts.append("lots of high-frequency content")
    b = f["balance"]
    if b > 0.25:
        parts.append("weighted to the right")
    elif b < -0.25:
        parts.append("weighted to the left")
    o = f["onsets_per_s"]
    if o >= 3:
        parts.append(f"busy with sharp sounds ({o:.1f}/s)")
    elif o < 0.3:
        parts.append("steady, few sharp onsets")
    return ", ".join(parts)


def resample(x: np.ndarray, sr: int, target: int = WHISPER_RATE) -> np.ndarray:
    if x.ndim == 2:
        x = x.mean(axis=1)
    if sr == target or len(x) == 0:
        return x.astype(np.float32)
    n = int(round(len(x) * target / sr))
    src = np.linspace(0.0, 1.0, num=len(x), endpoint=False)
    dst = np.linspace(0.0, 1.0, num=n, endpoint=False)
    return np.interp(dst, src, x).astype(np.float32)


class Ear:
    """Loopback capture into a time-stamped ring buffer, plus a feature history."""

    def __init__(self, config: Config):
        self.config = config
        self.rate: Optional[int] = None
        self.channels: Optional[int] = None
        self.device_name: Optional[str] = None
        self.error: Optional[str] = None
        self._chunks: deque = deque()          # (t_end, float32 array (n, ch))
        self._buffered = 0
        self.history: deque = deque(maxlen=int(1800 / FEATURE_PERIOD))  # (t, features)
        self._lock = threading.Lock()
        self._stop = threading.Event()

    # Buffer handling is separate from capture so it can be tested.
    def push(self, samples: np.ndarray, t_end: Optional[float] = None) -> None:
        t_end = time.time() if t_end is None else t_end
        with self._lock:
            self._chunks.append((t_end, samples))
            self._buffered += len(samples)
            limit = int(self.config.audio_buffer_seconds * (self.rate or 48000))
            while self._buffered > limit and len(self._chunks) > 1:
                _, old = self._chunks.popleft()
                self._buffered -= len(old)

    def window(self, start: float, end: float) -> np.ndarray:
        """Samples between two wall-clock times (approximate to a chunk)."""
        rate = self.rate or 48000
        with self._lock:
            chunks = list(self._chunks)
        picked = []
        for t_end, data in chunks:
            t_start = t_end - len(data) / rate
            if t_end < start or t_start > end:
                continue
            a = max(0, int((start - t_start) * rate))
            b = min(len(data), int((end - t_start) * rate))
            if b > a:
                picked.append(data[a:b])
        if not picked:
            return np.zeros((0, self.channels or 2), dtype=np.float32)
        return np.concatenate(picked)

    def last(self, seconds: float) -> np.ndarray:
        now = time.time()
        return self.window(now - seconds, now)

    def describe(self, seconds: float) -> str:
        now = time.time()
        with self._lock:
            hist = [(t, f) for t, f in self.history if now - t <= seconds]
        if not hist:
            x = self.last(seconds)
            if len(x) == 0 or not self.rate:
                return "No audio captured."
            return describe_features(audio_features(x, self.rate))
        dbs = [f["rms_db"] for _, f in hist]
        overall = audio_features(self.last(seconds), self.rate) if self.rate else hist[-1][1]
        text = describe_features(overall)
        if max(dbs) - min(dbs) > 12:
            loudest = max(hist, key=lambda h: h[1]["rms_db"])
            text += f"; loudness swung between {min(dbs):.0f} and {max(dbs):.0f} dBFS, peaking {now - loudest[0]:.0f}s ago"
        return text

    def _feature_loop(self) -> None:
        while not self._stop.wait(FEATURE_PERIOD):
            if not self.rate:
                continue
            x = self.last(FEATURE_PERIOD)
            if len(x):
                f = audio_features(x, self.rate)
                with self._lock:
                    self.history.append((time.time(), f))

    def run(self) -> None:
        try:
            import pyaudiowpatch as pyaudio
        except ImportError:
            self.error = "PyAudioWPatch is not installed (pip install PyAudioWPatch); hearing is off"
            log.error(self.error)
            return
        p = pyaudio.PyAudio()
        try:
            wasapi = p.get_host_api_info_by_type(pyaudio.paWASAPI)
            speakers = p.get_device_info_by_index(wasapi["defaultOutputDevice"])
            device = speakers
            if not speakers.get("isLoopbackDevice"):
                device = None
                for lb in p.get_loopback_device_info_generator():
                    if speakers["name"] in lb["name"]:
                        device = lb
                        break
            if device is None:
                self.error = f"no loopback device found for {speakers['name']}"
                log.error(self.error)
                return
            self.rate = int(device["defaultSampleRate"])
            self.channels = int(device["maxInputChannels"]) or 2
            self.device_name = device["name"]
            ch = self.channels

            def callback(in_data, frame_count, time_info, status):
                data = np.frombuffer(in_data, dtype=np.int16).astype(np.float32) / 32768.0
                self.push(data.reshape(-1, ch))
                return (None, pyaudio.paContinue)

            stream = p.open(format=pyaudio.paInt16, channels=ch, rate=self.rate, input=True,
                            input_device_index=device["index"], frames_per_buffer=1024,
                            stream_callback=callback)
            log.info("listening on %s (%d Hz, %d ch)", self.device_name, self.rate, ch)
            threading.Thread(target=self._feature_loop, name="witness-ear-features", daemon=True).start()
            while not self._stop.wait(1.0):
                if not stream.is_active():
                    self.error = "loopback stream stopped (did the output device change?)"
                    break
            stream.close()
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            log.exception("audio capture failed")
        finally:
            p.terminate()

    def start(self) -> threading.Thread:
        th = threading.Thread(target=self.run, name="witness-ear", daemon=True)
        th.start()
        return th

    def stop(self) -> None:
        self._stop.set()


class Transcriber:
    """faster-whisper, loaded on first use."""

    def __init__(self, config: Config):
        self.config = config
        self._model = None
        self.error: Optional[str] = None
        self._lock = threading.Lock()

    def _load(self):
        if self._model is None and self.error is None:
            try:
                from faster_whisper import WhisperModel
                self._model = WhisperModel(self.config.whisper_model, device=self.config.whisper_device,
                                           compute_type=self.config.whisper_compute_type)
            except Exception as exc:
                self.error = f"speech-to-text unavailable: {type(exc).__name__}: {exc}"
                log.error(self.error)
        return self._model

    def transcribe(self, audio) -> str:
        """audio: a file path, or float32 mono samples at 16 kHz."""
        with self._lock:
            model = self._load()
            if model is None:
                return ""
            segments, _ = model.transcribe(
                str(audio) if isinstance(audio, Path) else audio,
                language="en",
                vad_filter=True,
                condition_on_previous_text=False,
            )
            kept = [s.text.strip() for s in segments
                    if s.no_speech_prob < 0.6 and s.avg_logprob > -1.0]
        return " ".join(t for t in kept if t)


def voice_file(config: Config, sound_path: Optional[str]) -> Optional[Path]:
    """The voice file on disk, if it is a loose file (not inside a BSA)."""
    if not sound_path or config.morrowind_dir is None:
        return None
    rel = sound_path.replace("\\", "/").lstrip("/")
    for base in (config.sound_dir, config.morrowind_dir / "Data Files"):
        if base is None:
            continue
        p = base / rel
        if p.is_file():
            return p
    return None


class VoiceListener:
    """When the game reports a voiced line, transcribe it in the background."""

    LOOPBACK_BEFORE = 1.0
    LOOPBACK_AFTER = 7.0

    def __init__(self, config: Config, ear: Optional[Ear], transcriber: Transcriber, sink):
        self.config = config
        self.ear = ear
        self.transcriber = transcriber
        self.sink = sink                     # callable(event dict)
        self._queue: deque = deque(maxlen=20)
        self._wake = threading.Event()
        self._stop = threading.Event()

    def on_event(self, ev: dict) -> None:
        if ev.get("kind") == "sound" and ev.get("voice"):
            self._queue.append(ev)
            self._wake.set()

    def _handle(self, ev: dict) -> None:
        path = voice_file(self.config, ev.get("id") or ev.get("file"))
        source = "voice file"
        audio = path
        if path is None:
            if self.ear is None or not self.ear.rate:
                return
            seen = ev.get("seen", time.time())
            wait = seen + self.LOOPBACK_AFTER - time.time()
            if wait > 0 and self._stop.wait(wait):
                return
            x = self.ear.window(seen - self.LOOPBACK_BEFORE, seen + self.LOOPBACK_AFTER)
            if len(x) == 0:
                return
            audio = resample(x, self.ear.rate)
            source = "loopback"
        text = self.transcriber.transcribe(audio)
        if text:
            self.sink({"kind": "heard", "text": text, "from": ev.get("from"), "source": source,
                       "seen": ev.get("seen"), "game": ev.get("game")})

    def run(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(1.0)
            self._wake.clear()
            while self._queue and not self._stop.is_set():
                ev = self._queue.popleft()
                try:
                    self._handle(ev)
                except Exception:
                    log.exception("voice transcription failed")

    def start(self) -> threading.Thread:
        th = threading.Thread(target=self.run, name="witness-voices", daemon=True)
        th.start()
        return th

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
