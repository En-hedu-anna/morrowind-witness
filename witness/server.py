"""
The MCP server Claude Desktop talks to.

Claude Desktop launches this as a local process. It starts the watchers
(screen, audio, game log) in background threads and exposes five tools:

  look            the current view of the game
  recent_scenes   keyframes from the last few minutes
  status          where you are, how you're doing, what's around you,
                  and whether the harness itself is healthy
  what_happened   a digest of game events: dialogue, combat, journal,
                  books, cells, and the sounds the game played
  listen          what the game sounds like right now, optionally with a
                  transcript of the last few seconds
"""

import logging
import sys
import threading
import time
from typing import Optional

from .config import Config
from .gamelog import EventLog, ago, describe_state, digest, read_state
from .hearing import Ear, Transcriber, VoiceListener, describe_features, resample
from .vision import Eye

log = logging.getLogger("witness")

INSTRUCTIONS = """\
You are watching and listening to someone play The Elder Scrolls III: Morrowind \
(MWSE, heavily modded) through a harness on their PC. You can't see continuously: \
the harness records while they play, and you look when you call a tool. \
`status` and `what_happened` are cheap text and come straight from the game engine; \
prefer them for facts (names, places, dialogue, quests). Use `look` and \
`recent_scenes` for what the world looks like; they cost more context. \
`listen` describes the soundscape. If the player has alt-tabbed to talk to you, \
the latest frame is from just before they left the game, and its age says so."""

BLACK_SCREEN_HANG_SECONDS = 15.0
STALE_STATE_SECONDS = 5.0


class Witness:
    def __init__(self, config: Config):
        self.config = config
        wd = config.witness_dir
        self.state_path = wd / "state.json" if wd else None
        self.events = EventLog(wd / "events.jsonl" if wd else None)
        self.eye = Eye(config)
        self.ear = Ear(config) if config.audio else None
        self.transcriber = Transcriber(config)
        self.voices = (VoiceListener(config, self.ear, self.transcriber, self.events.add)
                       if config.transcribe_voices else None)
        if self.voices:
            self.events.subscribe(self.voices.on_event)
        self._stop = threading.Event()

    def start(self) -> None:
        self.eye.start()
        if self.ear:
            self.ear.start()
        if self.voices:
            self.voices.start()
        threading.Thread(target=self._poll_events, name="witness-events", daemon=True).start()

    def _poll_events(self) -> None:
        while not self._stop.wait(0.2):
            try:
                self.events.poll()
            except Exception:
                log.exception("event poll failed")

    # --- harness health -----------------------------------------------------

    def health(self, now: Optional[float] = None) -> list[str]:
        now = time.time() if now is None else now
        lines = []
        state, state_age = read_state(self.state_path)
        mod_live = state is not None and state_age is not None and state_age < STALE_STATE_SECONDS

        if self.config.witness_dir is None:
            lines.append("Neither MORROWIND_DIR nor WITNESS_DIR is set, so the harness can't read the game's reports.")
        elif state is None:
            lines.append("No report from the MWSE mod yet (is the game running, and is the witness mod installed?).")
        elif not mod_live:
            lines.append(f"The MWSE mod last reported {ago(state_age)}; the game may be closed, frozen or still starting.")
        else:
            lines.append("MWSE mod reporting live.")

        w = self.eye.window
        if self.eye.last_capture_error and w is None:
            lines.append(f"Screen capture problem: {self.eye.last_capture_error}")
        elif w is None:
            lines.append("No Morrowind window found.")
        elif w.minimized:
            lines.append("The Morrowind window is minimized.")
        elif not w.visible:
            lines.append("The game window is covered by another window (probably this chat); showing the last frame seen.")
        else:
            lines.append("Game window visible.")

        f = self.eye.latest
        if f is not None:
            lines.append(f"Latest frame captured {ago(now - f.t)}.")
        if self.eye.black_since is not None:
            black_for = now - self.eye.black_since
            in_game = bool(state and state.get("inGame"))
            if black_for >= BLACK_SCREEN_HANG_SECONDS and not (mod_live and in_game):
                lines.append(
                    f"The screen has been black for {black_for:.0f}s and the game isn't reporting a player: "
                    "this looks like Morrowind's startup black-screen hang. Restarting the game should fix it."
                )
            else:
                lines.append(f"The screen is black or nearly black ({black_for:.0f}s): loading, night, or a dark interior.")

        if self.ear is None:
            lines.append("Audio capture is off.")
        elif self.ear.error:
            lines.append(f"Audio: {self.ear.error}")
        elif self.ear.rate:
            lines.append(f"Audio capturing from {self.ear.device_name}.")
        else:
            lines.append("Audio starting up.")
        if self.transcriber.error:
            lines.append(self.transcriber.error)
        return lines

    # --- tools --------------------------------------------------------------

    def status_text(self) -> str:
        state, age = read_state(self.state_path)
        parts = []
        if state is not None:
            when = f" (reported {ago(age)})" if age is not None and age > 2 else ""
            parts.append(describe_state(state) + when)
        parts.append("Harness:\n" + "\n".join(f"  {line}" for line in self.health()))
        return "\n\n".join(parts)

    def what_happened_text(self, minutes: float) -> str:
        minutes = max(0.1, min(float(minutes), 120.0))
        now = time.time()
        events = self.events.since(now - minutes * 60)
        head = f"Game events in the last {minutes:g} minutes (newest last):"
        return head + "\n" + digest(events, now)

    def listen_text(self, seconds: float, transcribe: bool) -> str:
        seconds = max(1.0, min(float(seconds), 60.0))
        now = time.time()
        lines = []
        if self.ear is None:
            lines.append("Audio capture is off.")
        elif not self.ear.rate:
            lines.append(f"No audio yet. {self.ear.error or ''}".strip())
        else:
            lines.append(f"Last {seconds:g}s sounds: {self.ear.describe(seconds)}")
            if transcribe:
                audio = resample(self.ear.last(seconds), self.ear.rate)
                text = self.transcriber.transcribe(audio) if len(audio) else ""
                if self.transcriber.error:
                    lines.append(self.transcriber.error)
                else:
                    lines.append(f'Speech in that window: "{text}"' if text else "No clear speech in that window.")
        events = [e for e in self.events.since(now - max(seconds, 20.0)) if e.get("kind") in ("sound", "heard")]
        if events:
            lines.append("What the game reports playing (last ~20s):\n" + digest(events, now))
        return "\n\n".join(lines)

    def look_items(self) -> list:
        from mcp.server.fastmcp import Image

        f = self.eye.latest
        if f is None:
            return ["No frame captured yet.\n" + "\n".join(self.health())]
        now = time.time()
        note = f"Latest view, captured {ago(now - f.t)}"
        if f.black:
            note += " (screen is black)"
        state, _ = read_state(self.state_path)
        if state and state.get("inGame"):
            c = state.get("cell", {})
            note += f" · {c.get('name', '?')} · {state.get('time', '')}"
        return [note, Image(data=f.jpeg(), format="jpeg")]

    def recent_scene_items(self, count: int, minutes: float) -> list:
        from mcp.server.fastmcp import Image

        count = max(1, min(int(count), 8))
        now = time.time()
        frames = self.eye.recent(count, within=minutes * 60, now=now)
        if not frames:
            return [f"No keyframes in the last {minutes:g} minutes."]
        width = 960 if len(frames) > 2 else None
        items: list = [f"{len(frames)} keyframes from the last {minutes:g} minutes, oldest first:"]
        events = self.events.since(now - minutes * 60)
        for f in frames:
            cell = None
            for e in events:
                if e.get("kind") == "cell" and e.get("seen", 0) <= f.t:
                    cell = e.get("cell")
            why = "scene changed" if f.reason == "change" else "periodic"
            where = f" · {cell}" if cell else ""
            items.append(f"{ago(now - f.t)} ({why}){where}")
            items.append(Image(data=f.jpeg(width=width), format="jpeg"))
        return items


def build_server(witness: Witness):
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("morrowind-witness", instructions=INSTRUCTIONS)

    @mcp.tool()
    def look() -> list:
        """See the game: the most recent frame of the Morrowind window."""
        return witness.look_items()

    @mcp.tool()
    def recent_scenes(count: int = 4, minutes: float = 10.0) -> list:
        """Keyframes saved whenever the view changed noticeably (new area, menu, combat, turning
        around) or every 20s otherwise. Returns up to `count` (max 8) from the last `minutes`."""
        return witness.recent_scene_items(count, minutes)

    @mcp.tool()
    def status() -> str:
        """The player's situation from the game engine: location, time, weather, health, stance,
        what the crosshair is on, nearby people and creatures. Also reports harness health,
        including whether the game seems stuck on its startup black screen."""
        return witness.status_text()

    @mcp.tool()
    def what_happened(minutes: float = 5.0) -> str:
        """What the game reported over the last `minutes`: areas entered, dialogue lines, journal
        updates, books read, combat, damage, spells, deaths, weather, plus a summary of sounds played."""
        return witness.what_happened_text(minutes)

    @mcp.tool()
    def listen(seconds: float = 10.0, transcribe: bool = False) -> str:
        """What the game sounds like over the last `seconds` (max 60): loudness, tone, direction,
        how busy, plus which sounds the game says it played. Set `transcribe` to run speech-to-text
        on that window (slow, and unreliable over dense ambience; voiced lines are already
        transcribed automatically and appear in what_happened)."""
        return witness.listen_text(seconds, transcribe)

    return mcp


def main() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    config = Config.from_env()
    if config.morrowind_dir is None:
        log.warning("MORROWIND_DIR is not set; game reports will be unavailable")
    witness = Witness(config)
    witness.start()
    build_server(witness).run()  # stdio; stdout belongs to the protocol
