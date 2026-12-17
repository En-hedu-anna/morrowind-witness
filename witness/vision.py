"""
Watches the game window.

Samples the Morrowind window a couple of times a second and keeps:
  - the latest frame
  - a ring of keyframes: a new one whenever the picture changes enough
    (new cell, menu, combat, turning around) or after keyframe_max_gap seconds

It only captures while the game is actually visible on screen. When you
alt-tab to talk to Claude, the screen region would show the chat window
instead, so the harness keeps the last frame it saw of the game and reports
how old it is.
"""

import io
import logging
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from PIL import Image

from .config import Config

log = logging.getLogger("witness.vision")

SIG_SIZE = (32, 18)


@dataclass
class Window:
    left: int
    top: int
    width: int
    height: int
    minimized: bool = False
    visible: bool = True     # not covered by another window


@dataclass
class Frame:
    t: float
    image: Image.Image
    reason: str              # "change", "periodic", "latest"
    score: float = 0.0
    black: bool = False
    _jpeg: Optional[bytes] = field(default=None, repr=False)

    def jpeg(self, width: Optional[int] = None, quality: int = 80) -> bytes:
        if width is None and self._jpeg is not None:
            return self._jpeg
        img = self.image
        if width is not None and img.width > width:
            img = img.resize((width, round(img.height * width / img.width)), Image.LANCZOS)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=quality)
        data = buf.getvalue()
        if width is None:
            self._jpeg = data
        return data


def signature(img: Image.Image) -> np.ndarray:
    """A tiny grayscale thumbnail: enough to tell scenes apart, cheap to compare."""
    return np.asarray(img.convert("L").resize(SIG_SIZE, Image.BILINEAR), dtype=np.float32)


def scene_difference(a: np.ndarray, b: np.ndarray) -> float:
    """0 (identical) .. 1 (completely different)."""
    return float(np.mean(np.abs(a - b)) / 255.0)


def is_black(sig: np.ndarray, level: float) -> bool:
    # Max, not mean: a dark interior still has HUD bars and torchlight.
    return float(sig.max()) < level


def scale_to_width(img: Image.Image, width: int) -> Image.Image:
    if img.width <= width:
        return img
    return img.resize((width, round(img.height * width / img.width)), Image.LANCZOS)


# --- Windows plumbing -------------------------------------------------------

_dpi_set = False


def _set_dpi_aware() -> None:
    global _dpi_set
    if _dpi_set or sys.platform != "win32":
        return
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    _dpi_set = True


def find_window(title: str) -> Optional[Window]:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    _set_dpi_aware()
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = wintypes.HWND
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    hwnd = user32.FindWindowW(None, title)
    if not hwnd:
        return None
    if user32.IsIconic(hwnd):
        return Window(0, 0, 0, 0, minimized=True, visible=False)
    rect = wintypes.RECT()
    user32.GetClientRect(hwnd, ctypes.byref(rect))
    origin = wintypes.POINT(0, 0)
    user32.ClientToScreen(hwnd, ctypes.byref(origin))
    w, h = rect.right - rect.left, rect.bottom - rect.top
    if w <= 0 or h <= 0:
        return Window(origin.x, origin.y, 0, 0, visible=False)

    # Is the game on top at its centre and near each corner?
    visible = True
    for fx, fy in ((0.5, 0.5), (0.1, 0.1), (0.9, 0.1), (0.1, 0.9), (0.9, 0.9)):
        pt = wintypes.POINT(int(origin.x + w * fx), int(origin.y + h * fy))
        at = user32.WindowFromPoint(pt)
        root = user32.GetAncestor(at, 2) if at else None  # GA_ROOT
        if root != hwnd and at != hwnd:
            visible = False
            break
    return Window(origin.x, origin.y, w, h, visible=visible)


class Eye:
    def __init__(self, config: Config):
        self.config = config
        self.latest: Optional[Frame] = None
        self.keyframes: deque[Frame] = deque(maxlen=config.keyframe_buffer)
        self.window: Optional[Window] = None
        self.window_checked: float = 0.0
        self.black_since: Optional[float] = None
        self.last_capture_error: Optional[str] = None
        self._last_key_sig: Optional[np.ndarray] = None
        self._last_key_t: float = 0.0
        self._last_key_black = False
        self._lock = threading.Lock()
        self._stop = threading.Event()

    # Pure decision logic, separate from capture so it can be tested.
    def consider(self, img: Image.Image, t: float) -> Frame:
        cfg = self.config
        img = scale_to_width(img, cfg.frame_width)
        sig = signature(img)
        black = is_black(sig, cfg.black_level)
        if black:
            if self.black_since is None:
                self.black_since = t
        else:
            self.black_since = None

        if self._last_key_sig is None:
            score, reason = 1.0, "change"
        else:
            score = scene_difference(sig, self._last_key_sig)
            if score >= cfg.scene_threshold:
                reason = "change"
            elif t - self._last_key_t >= cfg.keyframe_max_gap:
                reason = "periodic"
            else:
                reason = ""

        frame = Frame(t=t, image=img, reason=reason or "latest", score=score, black=black)
        with self._lock:
            self.latest = frame
            if reason and not (black and self._last_key_black):
                self.keyframes.append(frame)
                self._last_key_sig = sig
                self._last_key_t = t
                self._last_key_black = black
        return frame

    def recent(self, count: int, within: Optional[float] = None, now: Optional[float] = None) -> list[Frame]:
        now = time.time() if now is None else now
        with self._lock:
            frames = [f for f in self.keyframes if within is None or now - f.t <= within]
        return frames[-count:] if count > 0 else []

    def run(self) -> None:
        try:
            import mss
        except ImportError:
            self.last_capture_error = "mss is not installed (pip install mss)"
            log.error(self.last_capture_error)
            return
        _set_dpi_aware()
        with mss.mss() as sct:
            while not self._stop.is_set():
                started = time.time()
                try:
                    self.window = find_window(self.config.window_title)
                    self.window_checked = started
                    w = self.window
                    if w and w.visible and not w.minimized and w.width > 0:
                        shot = sct.grab({"left": w.left, "top": w.top, "width": w.width, "height": w.height})
                        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                        self.consider(img, started)
                        self.last_capture_error = None
                except Exception as exc:  # keep watching whatever happens
                    self.last_capture_error = f"{type(exc).__name__}: {exc}"
                    log.warning("capture failed: %s", self.last_capture_error)
                elapsed = time.time() - started
                self._stop.wait(max(self.config.frame_interval - elapsed, 0.05))

    def start(self) -> threading.Thread:
        th = threading.Thread(target=self.run, name="witness-eye", daemon=True)
        th.start()
        return th

    def stop(self) -> None:
        self._stop.set()
