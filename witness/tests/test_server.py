import json
import time

import pytest
from PIL import Image

pytest.importorskip("mcp")

from witness.config import Config
from witness.server import Witness, build_server
from witness.vision import Window


@pytest.fixture
def witness(tmp_path):
    wd = tmp_path / "Data Files" / "MWSE" / "witness"
    wd.mkdir(parents=True)
    w = Witness(Config(morrowind_dir=tmp_path, audio=False, transcribe_voices=False))
    return w, wd


def _state(wd, **extra):
    s = {"inGame": True, "wall": time.time(), "time": "16 Last Seed, 21:30",
         "player": {"name": "Nerevar", "health": [50, 60], "heading": 90},
         "cell": {"name": "Balmora", "region": "West Gash Region"}}
    s.update(extra)
    (wd / "state.json").write_text(json.dumps(s))


def test_status_reports_game_and_harness(witness):
    w, wd = witness
    _state(wd)
    w.eye.window = Window(0, 0, 1920, 1080)
    text = w.status_text()
    assert "Balmora — West Gash Region" in text and "Facing: east" in text
    assert "MWSE mod reporting live." in text and "Game window visible." in text
    assert "Audio capture is off." in text


def test_black_screen_hang_diagnosis(witness):
    w, wd = witness
    w.eye.window = Window(0, 0, 1920, 1080)
    w.eye.consider(Image.new("RGB", (64, 36)), time.time() - 30)
    w.eye.consider(Image.new("RGB", (64, 36)), time.time())
    text = w.status_text()
    assert "startup black-screen hang" in text

    _state(wd)  # once the game reports a live player, black means dark, not hung
    assert "dark interior" in w.status_text()


def test_tools_return_text_and_images(witness):
    w, wd = witness
    _state(wd)
    (wd / "events.jsonl").write_text(json.dumps({"kind": "cell", "cell": "Balmora", "wall": time.time()}) + "\n")
    w.events.poll()
    w.eye.consider(Image.new("RGB", (320, 180), (90, 60, 40)), time.time())

    from mcp.server.fastmcp import Image as McpImage
    items = w.look_items()
    assert "Balmora" in items[0] and isinstance(items[1], McpImage)
    scenes = w.recent_scene_items(4, 10)
    assert "Balmora" in scenes[1] and isinstance(scenes[2], McpImage)
    assert "Entered Balmora." in w.what_happened_text(5)
    assert "Audio capture is off." in w.listen_text(10, False)


def test_server_registers_tools(witness):
    import asyncio
    w, _ = witness
    mcp = build_server(w)
    names = sorted(t.name for t in asyncio.run(mcp.list_tools()))
    assert names == ["listen", "look", "recent_scenes", "status", "what_happened"]
