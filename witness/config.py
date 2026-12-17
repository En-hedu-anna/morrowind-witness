"""
Settings for the witness harness, read from environment variables so they can
be set in Claude Desktop's MCP server config.
"""

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    # Morrowind install folder (the one that contains Morrowind.exe and Data Files).
    morrowind_dir: Optional[Path] = None
    # Where the mod's state.json/events.jsonl appear, if not <morrowind_dir>/Data Files/MWSE/witness
    # (e.g. Mod Organizer 2's overwrite folder).
    witness_dir_override: Optional[Path] = None
    # Exact title of the game window.
    window_title: str = "Morrowind"

    # Vision
    frame_interval: float = 0.5       # seconds between screen samples
    scene_threshold: float = 0.10     # 0..1 visual difference that counts as a new scene
    keyframe_max_gap: float = 20.0    # keep a keyframe at least this often, even if nothing changed
    keyframe_buffer: int = 120        # how many keyframes to remember
    frame_width: int = 1280           # frames are scaled down to this width
    black_level: float = 6.0          # 0..255; a screen darker than this everywhere is "black"

    # Hearing
    audio: bool = True                # capture what the PC is playing (WASAPI loopback)
    audio_buffer_seconds: float = 90.0
    transcribe_voices: bool = True    # transcribe voiced lines when the game reports one
    whisper_model: str = "base.en"
    whisper_device: str = "cpu"       # keep the GPU for the game
    whisper_compute_type: str = "int8"

    @property
    def witness_dir(self) -> Optional[Path]:
        if self.witness_dir_override is not None:
            return self.witness_dir_override
        if self.morrowind_dir is None:
            return None
        return self.morrowind_dir / "Data Files" / "MWSE" / "witness"

    @property
    def sound_dir(self) -> Optional[Path]:
        if self.morrowind_dir is None:
            return None
        return self.morrowind_dir / "Data Files" / "Sound"

    @classmethod
    def from_env(cls) -> "Config":
        d = os.environ.get("MORROWIND_DIR")
        return cls(
            morrowind_dir=Path(d) if d else None,
            witness_dir_override=Path(os.environ["WITNESS_DIR"]) if os.environ.get("WITNESS_DIR") else None,
            window_title=os.environ.get("WITNESS_WINDOW_TITLE", cls.window_title),
            frame_interval=_env_float("WITNESS_FRAME_INTERVAL", cls.frame_interval),
            scene_threshold=_env_float("WITNESS_SCENE_THRESHOLD", cls.scene_threshold),
            keyframe_max_gap=_env_float("WITNESS_KEYFRAME_MAX_GAP", cls.keyframe_max_gap),
            frame_width=int(_env_float("WITNESS_FRAME_WIDTH", cls.frame_width)),
            audio=_env_bool("WITNESS_AUDIO", cls.audio),
            transcribe_voices=_env_bool("WITNESS_TRANSCRIBE_VOICES", cls.transcribe_voices),
            whisper_model=os.environ.get("WITNESS_WHISPER_MODEL", cls.whisper_model),
            whisper_device=os.environ.get("WITNESS_WHISPER_DEVICE", cls.whisper_device),
        )
