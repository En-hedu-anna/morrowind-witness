# Witness

Lets Claude see and hear Morrowind while you play, through Claude Desktop.

Claude doesn't take in a continuous stream; it exists in turns. Witness
records while you play, and when you talk to Claude it can look at what
happened: the current view, keyframes from the last few minutes, what the
game engine reports (where you are, who's around, what was said, what
sounds played), and what the soundscape sounds like.

Three parts:

1. **An MWSE Lua mod** (`mwse/witness/main.lua`) that only listens. Twice a
   second it writes a snapshot of the player and surroundings, and it logs
   events: cells entered, dialogue lines (as text, straight from the engine),
   journal updates, books read, combat, damage, spells, deaths, weather, and
   every sound the game plays, with source, distance and direction.
2. **Watchers** (Python, Windows): screen capture of the Morrowind window
   with scene-change keyframes, and WASAPI loopback audio.
3. **A local MCP server** that Claude Desktop launches, exposing five tools:

| Tool | What Claude gets |
|---|---|
| `status` | location, time, weather, vitals, stance, crosshair target, nearby actors with distance and direction; plus harness health |
| `what_happened(minutes)` | event digest: dialogue, journal, books, combat, cells, voiced-line transcripts, a summary of sounds played |
| `look` | the latest frame |
| `recent_scenes(count, minutes)` | keyframes saved whenever the view changed noticeably, or every 20 s |
| `listen(seconds, transcribe)` | loudness, tone, left/right weighting, busyness of the mix, plus what the game reports playing |

## Why hearing works the way it does

With hundreds of sound mods, the mix is dense, and Whisper invents speech
from noise. So speech-to-text never runs on the open soundscape:

- **What** is playing comes from the game: the mod logs each sound's id or
  file path (often descriptive with sound mods: `Fx/envrn/dwemer_steam`),
  who made it, and where it is relative to you.
- **What it sounds like** comes from the loopback signal: loudness,
  spectral brightness, bass/treble balance, stereo weighting, sharp onsets.
- **Voiced lines** are transcribed only when the game reports a voiceover.
  If the voice file is a loose file on disk, Whisper reads the clean file
  directly. If it's inside a BSA (vanilla voices are), it transcribes a short
  loopback window around that moment instead.

Music is irrelevant (you play with it off); combat is detected from the
engine anyway.

## Install (Windows)

### 1. The MWSE mod

Copy `mwse/witness/` into your Morrowind install so you end up with:

```
<Morrowind>\Data Files\MWSE\mods\witness\main.lua
```

If you use Mod Organizer 2, put it in a mod of its own, with the same
`MWSE\mods\witness\main.lua` layout under that mod's root.

Start the game once and check `<Morrowind>\MWSE.log` for
`[witness] reporting to Data Files\MWSE\witness`. Lines like
`[witness] event X not available` are harmless: that event gets skipped.

> With MO2, the mod writes through MO2's virtual filesystem, and new files
> usually land in MO2's `overwrite` folder (`overwrite\MWSE\witness`), not in
> `Data Files`. Set `WITNESS_DIR` (below) to wherever `state.json` and
> `events.jsonl` actually appear.

### 2. Python

Python 3.11–3.13, in a virtual environment:

```bat
cd C:\path\to\morrowind-witness
py -3.12 -m venv .venv
.venv\Scripts\pip install -r witness\requirements.txt
```

`faster-whisper` downloads its model (`base.en`, ~150 MB) the first time a
voiced line needs transcribing. It runs on the CPU by default to leave the
GPU to the game.

### 3. Claude Desktop

Edit `%APPDATA%\Claude\claude_desktop_config.json` (Settings → Developer →
Edit Config) and add:

```json
{
  "mcpServers": {
    "morrowind": {
      "command": "C:\\path\\to\\morrowind-witness\\.venv\\Scripts\\python.exe",
      "args": ["-m", "witness"],
      "env": {
        "PYTHONPATH": "C:\\path\\to\\morrowind-witness",
        "MORROWIND_DIR": "C:\\Games\\Morrowind"
      }
    }
  }
}
```

Restart Claude Desktop. The tools appear under the tools menu in the chat
input. The watchers run for as long as Claude Desktop is open.

### 4. Display mode

Run the game **windowed or borderless**, not exclusive fullscreen (MGE XE
has the setting). Exclusive fullscreen usually captures as black.

Witness captures only while the game window is actually on screen. When you
alt-tab to talk to Claude, the chat covers the game, so Claude sees the last
frame from before you switched, labelled with its age. With two monitors,
put Claude on the other one and the game stays visible the whole time.

## The startup black screen

If Morrowind hangs on a black screen at launch, `status` says so: the screen
has been black for 15+ seconds and the mod isn't reporting a player. Once a
player is loaded, a black frame is reported as loading, night, or a dark
interior instead.

## Settings

Environment variables, set in the `env` block above:

| Variable | Default | |
|---|---|---|
| `MORROWIND_DIR` | (required) | folder containing `Data Files` |
| `WITNESS_DIR` | `<MORROWIND_DIR>\Data Files\MWSE\witness` | where the mod's files appear (MO2: the overwrite folder) |
| `WITNESS_WINDOW_TITLE` | `Morrowind` | exact game window title |
| `WITNESS_FRAME_INTERVAL` | `0.5` | seconds between screen samples |
| `WITNESS_SCENE_THRESHOLD` | `0.10` | 0–1; lower keeps more keyframes |
| `WITNESS_KEYFRAME_MAX_GAP` | `20` | seconds; keyframe at least this often |
| `WITNESS_FRAME_WIDTH` | `1280` | frames are scaled down to this width |
| `WITNESS_AUDIO` | `1` | `0` turns audio capture off |
| `WITNESS_TRANSCRIBE_VOICES` | `1` | `0` turns voiced-line transcription off |
| `WITNESS_WHISPER_MODEL` | `base.en` | any faster-whisper model name |
| `WITNESS_WHISPER_DEVICE` | `cpu` | `cuda` if you have GPU headroom |

## What's verified and what isn't

- The Lua mod has run in a real, heavily modded MWSE install. Two fixes came
  out of that first run: the output paths are resolved to absolute paths at
  startup, and the state timer is restarted after a save loads.
- It also runs in the test suite under LuaJIT against a **mock** of the MWSE
  API, end to end through the Python reader. Every engine access is wrapped,
  so a field that doesn't exist in some MWSE build is dropped instead of
  breaking the mod; anything missing from `status` points to one of those.
- Screen capture and loopback audio are Windows-only and untested here;
  their decision logic (keyframes, black-screen detection, audio features,
  buffering) is tested on its own.
- The MCP server was started over stdio and called with a real MCP client.

Tests: `python -m pytest witness/tests` (needs `pytest` and `lupa` for the
Lua test).

## Costs

`status`, `what_happened` and `listen` are text: cheap. Each image costs
about 1–1.5k tokens of context (a 1280×720 frame is ~1.2k);
`recent_scenes` sends several at 960 px wide. Long sessions are best served
by text first, images when the look of a place matters.
