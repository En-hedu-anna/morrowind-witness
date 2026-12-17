"""
Reads what the MWSE mod writes (state.json and events.jsonl) and turns it into
text a language model can read.
"""

import json
import re
import threading
import time
from collections import Counter, deque
from pathlib import Path
from typing import Callable, Iterable, Optional


def _decode(raw: bytes) -> str:
    # Morrowind's own text is Windows-1252; the mod passes it through unchanged.
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


class EventLog:
    """Follows events.jsonl as the game appends to it."""

    def __init__(self, path: Optional[Path], maxlen: int = 5000):
        self.path = path
        self.events: deque = deque(maxlen=maxlen)
        self._pos = 0
        self._partial = b""
        self._primed = False
        self._lock = threading.Lock()
        self._listeners: list[Callable[[dict], None]] = []

    def subscribe(self, callback: Callable[[dict], None]) -> None:
        self._listeners.append(callback)

    def add(self, event: dict) -> None:
        """Insert an event produced on this side (e.g. a transcription)."""
        event.setdefault("seen", time.time())
        with self._lock:
            self.events.append(event)

    def poll(self) -> list[dict]:
        if self.path is None:
            return []
        try:
            size = self.path.stat().st_size
        except OSError:
            return []
        if size < self._pos:
            # The game truncates the file at startup: a new session.
            self._pos = 0
            self._partial = b""
        if size == self._pos:
            self._primed = True
            return []
        try:
            with open(self.path, "rb") as f:
                f.seek(self._pos)
                data = f.read()
                self._pos = f.tell()
        except OSError:
            return []

        data = self._partial + data
        lines = data.split(b"\n")
        self._partial = lines.pop()
        now = time.time()
        backlog = not self._primed
        new = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(_decode(line))
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            # Events already in the file when we started get their game-side
            # timestamp; live ones get the moment we saw them (finer than 1s).
            ev["seen"] = float(ev.get("wall", now)) if backlog else now
            ev["backlog"] = backlog or None
            new.append(ev)
        self._primed = True
        with self._lock:
            self.events.extend(new)
        if not backlog:
            for ev in new:
                for cb in self._listeners:
                    try:
                        cb(ev)
                    except Exception:
                        pass
        return new

    def since(self, t: float) -> list[dict]:
        with self._lock:
            picked = [e for e in self.events if e.get("seen", 0) >= t]
        # Transcriptions arrive late but carry the time the line was spoken.
        return sorted(picked, key=lambda e: e.get("seen", 0))

    def latest(self, kind: str) -> Optional[dict]:
        with self._lock:
            for e in reversed(self.events):
                if e.get("kind") == kind:
                    return e
        return None


def read_state(path: Optional[Path], attempts: int = 3) -> tuple[Optional[dict], Optional[float]]:
    """Return (state, age in seconds). The file is rewritten twice a second, so
    a read can land mid-write; retry briefly."""
    if path is None:
        return None, None
    for i in range(attempts):
        try:
            raw = path.read_bytes()
            age = time.time() - path.stat().st_mtime
        except OSError:
            return None, None
        try:
            return json.loads(_decode(raw)), max(age, 0.0)
        except ValueError:
            time.sleep(0.03)
    return None, None


# --- formatting ---------------------------------------------------------------

def clean_text(text: Optional[str]) -> str:
    if not text:
        return ""
    t = re.sub(r"(?i)<\s*br\s*/?>|<\s*p\s*>", "\n", text)
    t = re.sub(r"<[^>]+>", " ", t)               # book markup
    t = t.replace("@", "").replace("#", "")       # dialogue hyperlink markers
    t = re.sub(r"[ \t\r\f\v]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t)
    return t.strip()


def ago(seconds: float) -> str:
    s = int(round(max(seconds, 0)))
    if s < 2:
        return "just now"
    if s < 60:
        return f"{s}s ago"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m{s:02d}s ago"
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m ago"


def bearing_words(bearing: Optional[float]) -> str:
    if bearing is None:
        return ""
    b = float(bearing)
    if -30 <= b <= 30:
        return "ahead"
    if 30 < b <= 150:
        return "to the right"
    if -150 <= b < -30:
        return "to the left"
    return "behind"


def distance_words(m: Optional[float]) -> str:
    if m is None:
        return ""
    if m < 3:
        return "right beside you"
    if m < 10:
        return f"close, {m:.0f}m"
    return f"{m:.0f}m"


def where_words(m: Optional[float], bearing: Optional[float]) -> str:
    parts = [p for p in (distance_words(m), bearing_words(bearing)) if p]
    return ", ".join(parts)


COMPASS = ["north", "north-east", "east", "south-east", "south", "south-west", "west", "north-west"]


def compass(heading: Optional[float]) -> str:
    if heading is None:
        return "?"
    return COMPASS[int(((float(heading) % 360) + 22.5) // 45) % 8]


def sound_label(ev: dict) -> str:
    raw = ev.get("id") or ev.get("file") or "?"
    raw = raw.replace("\\", "/")
    parts = [p for p in raw.split("/") if p]
    if len(parts) > 1:
        tail = "/".join(parts[-2:])
        return re.sub(r"\.(wav|mp3|ogg|flac)$", "", tail, flags=re.I)
    return re.sub(r"\.(wav|mp3|ogg|flac)$", "", raw, flags=re.I)


def describe_event(ev: dict) -> Optional[str]:
    k = ev.get("kind")
    g = lambda key, default="?": ev.get(key) or default  # noqa: E731
    if k == "session_start":
        return "Morrowind started."
    if k == "game_loaded":
        return "Started a new game." if ev.get("newGame") else f"Loaded save {g('save', '')}".strip() + "."
    if k == "cell":
        where = g("cell")
        region = f" ({ev['region']})" if ev.get("region") and ev.get("region") != where else ""
        frm = f" from {ev['from']}" if ev.get("from") else ""
        return f"Entered {where}{region}{frm}."
    if k == "combat_start":
        who = g("enemy", "someone")
        return f"Attacked {who}." if ev.get("playerStarted") else f"{who} attacked."
    if k == "combat_end":
        return "Combat ended."
    if k == "hurt":
        by = f" from {ev['by']}" if ev.get("by") else ""
        return f"Took {g('amount')} damage{by}."
    if k == "hit":
        tail = " (killing blow)" if ev.get("killed") else ""
        return f"Hit {g('target')} for {g('amount')}{tail}."
    if k == "death":
        return f"{g('who')} died ({where_words(ev.get('m'), ev.get('bearing'))})."
    if k == "level_up":
        return f"Reached level {g('level')}."
    if k == "cast":
        return f"Cast {g('spell')}."
    if k == "activate":
        typ = ev.get("type")
        return f"Used {g('target')}" + (f" ({typ})" if typ else "") + "."
    if k == "dialogue_open":
        return f"Started talking to {g('with', 'someone')}."
    if k == "dialogue":
        speaker = ev.get("speaker") or "Someone"
        topic = ev.get("topic")
        about = f" [{topic}]" if topic and ev.get("type") == "topic" else ""
        return f'{speaker}{about}: "{clean_text(ev.get("text"))}"'
    if k == "voice_text":
        return f'(spoken line) "{clean_text(ev.get("text"))}"'
    if k == "heard":
        who = f"{ev['from']}, " if ev.get("from") else ""
        return f'Heard ({who}{ev.get("source", "audio")}): "{ev.get("text", "")}"'
    if k == "journal":
        text = clean_text(ev.get("text"))
        body = f': "{text}"' if text else ""
        return f"Journal updated: {g('quest')} (stage {g('index')}){body}"
    if k == "book":
        text = clean_text(ev.get("text"))
        if len(text) > 1200:
            text = text[:1200] + " [...]"
        return f"Reading \"{g('title')}\":\n{text}"
    if k == "menu":
        name = ev.get("name")
        return f"Opened a menu ({name})." if name else "Opened a menu."
    if k == "menu_closed":
        return None  # too chatty to be worth a line
    if k == "weather":
        return f"Weather turned to {g('to')}."
    return None


def summarize_sounds(events: Iterable[dict], limit: int = 25) -> list[str]:
    counts: Counter = Counter()
    nearest: dict[str, dict] = {}
    for ev in events:
        if ev.get("kind") != "sound" or ev.get("voice"):
            continue
        if ev.get("from") == "player":
            continue  # footsteps, own swings: implied
        label = sound_label(ev)
        counts[label] += 1
        m = ev.get("m")
        prev = nearest.get(label)
        if prev is None or (m is not None and (prev.get("m") is None or m < prev["m"])):
            nearest[label] = ev
    lines = []
    for label, n in counts.most_common(limit):
        ev = nearest[label]
        src = f" from {ev['from']}" if ev.get("from") else ""
        where = where_words(ev.get("m"), ev.get("bearing"))
        where = f" ({where})" if where else ""
        times = f" ×{n}" if n > 1 else ""
        lines.append(f"{label}{times}{src}{where}")
    if len(counts) > limit:
        lines.append(f"...and {len(counts) - limit} other sounds")
    return lines


def digest(events: list[dict], now: Optional[float] = None) -> str:
    now = time.time() if now is None else now
    lines = []
    for ev in events:
        if ev.get("kind") == "sound":
            continue
        text = describe_event(ev)
        if text:
            game = f" [{ev['game']}]" if ev.get("game") else ""
            lines.append(f"- {ago(now - ev.get('seen', now))}{game}: {text}")
    sounds = summarize_sounds(events)
    voices = [e for e in events if e.get("kind") == "sound" and e.get("voice")]
    out = []
    out.append("\n".join(lines) if lines else "Nothing notable reported by the game.")
    if voices:
        names = ", ".join(sorted({e.get("from") or "?" for e in voices}))
        out.append(f"Voiced lines played: {len(voices)} (from {names}).")
    if sounds:
        out.append("Sounds the game played (repeats within 4s collapsed):\n" + "\n".join(f"  {s}" for s in sounds))
    return "\n\n".join(out)


def _stat(pair) -> str:
    try:
        return f"{pair[0]:g}/{pair[1]:g}"
    except (TypeError, IndexError, ValueError):
        return "?"


def describe_state(state: dict) -> str:
    if not state.get("inGame"):
        return "At the main menu or loading (no player yet)."
    p = state.get("player", {})
    c = state.get("cell", {})
    lines = []
    who = p.get("name", "The player")
    bits = " ".join(x for x in (p.get("race"), p.get("class")) if x)
    lvl = f", level {p['level']}" if p.get("level") is not None else ""
    lines.append(f"Player: {who} ({bits}{lvl})" if bits or lvl else f"Player: {who}")
    vitals = f"Health {_stat(p.get('health'))}, Magicka {_stat(p.get('magicka'))}, Fatigue {_stat(p.get('fatigue'))}"
    if p.get("encumbrance"):
        vitals += f", carrying {_stat(p.get('encumbrance'))}"
    if p.get("gold") is not None:
        vitals += f", {p['gold']} gold"
    if p.get("bounty"):
        vitals += f", bounty {p['bounty']}"
    lines.append(vitals)
    stance = []
    if p.get("inCombat"):
        stance.append("IN COMBAT")
    if p.get("weaponDrawn"):
        stance.append(f"weapon drawn ({p.get('weapon') or 'hand-to-hand'})")
    if p.get("sneaking"):
        stance.append("sneaking")
    if p.get("spell"):
        stance.append(f"spell readied: {p['spell']}")
    if stance:
        lines.append("Stance: " + ", ".join(stance))

    place = c.get("name", "?")
    if c.get("interior"):
        place += " (interior)"
    elif c.get("region"):
        place += f" — {c['region']}"
    when = state.get("time") or "?"
    weather = f", {state['weather']}" if state.get("weather") and not c.get("interior") else ""
    lines.append(f"Where: {place} · {when}{weather}")
    lines.append(f"Facing: {compass(p.get('heading'))}")
    if state.get("menuMode"):
        lines.append(f"A menu is open ({state.get('menuOnTop') or 'unknown'}); the game is paused.")
    t = state.get("target")
    if t and t.get("name"):
        dist = f", {t['m']:.0f}m" if isinstance(t.get("m"), (int, float)) else ""
        lines.append(f"Crosshair on: {t['name']} ({(t.get('type') or '?').lower()}{dist})")
    nearby = state.get("nearby") or []
    if nearby:
        parts = []
        for a in nearby:
            tags = []
            if a.get("dead"):
                tags.append("dead")
            if a.get("hostile"):
                tags.append("fighting")
            tag = f" [{', '.join(tags)}]" if tags else ""
            parts.append(f"{a.get('name', '?')} ({where_words(a.get('m'), a.get('bearing'))}){tag}")
        lines.append("Nearby: " + "; ".join(parts))
    if state.get("error"):
        lines.append(f"(mod error while reading state: {state['error']})")
    return "\n".join(lines)
