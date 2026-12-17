import json
import time

import numpy as np
from PIL import Image

from witness.config import Config
from witness.gamelog import EventLog, clean_text, compass, digest, read_state
from witness.hearing import Ear, audio_features, describe_features, resample, voice_file
from witness.vision import Eye


# --- game log -------------------------------------------------------------

def _write(path, *events, mode="ab"):
    with open(path, mode) as f:
        for e in events:
            f.write((json.dumps(e) + "\n").encode())


def test_event_log_follows_partial_lines_and_truncation(tmp_path):
    p = tmp_path / "events.jsonl"
    _write(p, {"kind": "session_start", "seq": 1, "wall": 100})
    log = EventLog(p)
    first = log.poll()
    assert first[0]["seen"] == 100 and first[0]["backlog"]   # backlog keeps game-side time

    seen = []
    log.subscribe(seen.append)
    with open(p, "ab") as f:
        f.write(b'{"kind": "cell", "cell": "Seyda Neen", "seq": 2')   # half-written line
    assert log.poll() == []
    with open(p, "ab") as f:
        f.write(b', "wall": 101}\n')
    live = log.poll()
    assert live[0]["cell"] == "Seyda Neen" and live[0]["seen"] > 1e9 and not live[0].get("backlog")
    assert seen == live                                           # listeners get live events only

    # Game restarted: file truncated and rewritten.
    _write(p, {"kind": "session_start", "seq": 1, "wall": 200}, mode="wb")
    assert [e["kind"] for e in log.poll()] == ["session_start"]


def test_event_log_decodes_windows_1252(tmp_path):
    p = tmp_path / "events.jsonl"
    p.write_bytes(b'{"kind": "dialogue", "speaker": "Fargoth", "text": "Th\xe9 ring!"}\n')
    ev = EventLog(p).poll()[0]
    assert ev["text"] == "Thé ring!"


def test_read_state_age_and_missing(tmp_path):
    assert read_state(tmp_path / "nope.json") == (None, None)
    p = tmp_path / "state.json"
    p.write_text('{"inGame": false}')
    state, age = read_state(p)
    assert state == {"inGame": False} and 0 <= age < 5


def test_clean_text_and_compass():
    assert clean_text("Speak to @Caius Cosades# in   Balmora.") == "Speak to Caius Cosades in Balmora."
    assert clean_text('<DIV ALIGN="CENTER">The Lusty<BR>Argonian Maid</DIV>') == "The Lusty\nArgonian Maid"
    assert compass(0) == "north" and compass(90) == "east" and compass(350) == "north"


def test_digest_orders_and_collapses():
    now = 1000.0
    events = [
        {"kind": "cell", "cell": "Seyda Neen", "seen": 900},
        {"kind": "sound", "id": "Fx\\envrn\\bird3.wav", "m": 30, "bearing": 100, "seen": 901},
        {"kind": "sound", "id": "Fx\\envrn\\bird3.wav", "m": 8, "bearing": -10, "seen": 905},
        {"kind": "sound", "id": "FootBareLeft", "from": "player", "seen": 905},
        {"kind": "journal", "quest": "A1_1_FindSpymaster", "index": 1, "text": "I should find @Caius#.", "seen": 950},
        {"kind": "heard", "text": "What do you want?", "from": "Fargoth", "source": "voice file", "seen": 990},
    ]
    out = digest(events, now)
    assert "1m40s ago: Entered Seyda Neen." in out
    assert 'Journal updated: A1_1_FindSpymaster (stage 1): "I should find Caius."' in out
    assert 'Heard (Fargoth, voice file): "What do you want?"' in out
    assert "envrn/bird3 ×2 (close, 8m, ahead)" in out
    assert "FootBareLeft" not in out


# --- vision ---------------------------------------------------------------

def _img(value, size=(320, 180)):
    return Image.new("RGB", size, (value, value, value))


def test_eye_keyframes_on_change_and_periodically():
    eye = Eye(Config(keyframe_max_gap=20.0, frame_width=160))
    eye.consider(_img(100), 0.0)
    eye.consider(_img(102), 1.0)           # tiny change: not a keyframe
    eye.consider(_img(200), 2.0)           # big change
    eye.consider(_img(201), 30.0)          # nothing changed, but 28s passed
    reasons = [f.reason for f in eye.keyframes]
    assert reasons == ["change", "change", "periodic"]
    assert eye.latest.t == 30.0 and eye.latest.image.width == 160
    assert eye.latest.jpeg()[:2] == b"\xff\xd8"
    assert [f.t for f in eye.recent(2, within=40, now=31.0)] == [2.0, 30.0]


def test_eye_black_screen_tracking():
    eye = Eye(Config())
    eye.consider(_img(0), 10.0)
    eye.consider(_img(0), 40.0)
    assert eye.black_since == 10.0
    assert len(eye.keyframes) == 1          # repeated black frames aren't stored again
    dark_with_hud = _img(3)
    dark_with_hud.paste((180, 40, 40), (10, 160, 80, 175))   # a health bar
    eye.consider(dark_with_hud, 41.0)
    assert eye.black_since is None


# --- hearing --------------------------------------------------------------

SR = 48000


def _tone(freq, seconds=2.0, amp=0.3, sr=SR):
    t = np.arange(int(sr * seconds)) / sr
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def test_audio_features_tone_and_balance():
    low = _tone(100)
    stereo = np.stack([low * 0.2, low], axis=1)          # louder on the right
    f = audio_features(stereo, SR)
    assert f["centroid_hz"] < 700 and f["low"] > 0.9 and f["balance"] > 0.5
    words = describe_features(f)
    assert "rumbling" in words and "right" in words

    hiss = np.random.default_rng(0).normal(0, 0.1, SR * 2).astype(np.float32)
    assert audio_features(hiss, SR)["centroid_hz"] > 4000
    assert describe_features(audio_features(np.zeros(SR, np.float32), SR)) == "near silence"


def test_audio_features_counts_onsets():
    x = np.zeros(SR * 2, np.float32)
    for k in range(8):                                    # 8 clicks in 2 s
        s = int(k * 0.25 * SR) + 1000
        x[s:s + 800] = 0.5
    assert 3.5 <= audio_features(x, SR)["onsets_per_s"] <= 4.5


def test_ear_window_and_resample():
    ear = Ear(Config(audio_buffer_seconds=2.0))
    ear.rate, ear.channels = 1000, 2
    for k in range(5):                                    # five 1 s chunks ending at t=1..5
        ear.push(np.full((1000, 2), k, np.float32), t_end=float(k + 1))
    assert ear._buffered <= 2000                         # trimmed to the buffer length
    w = ear.window(3.5, 4.5)
    assert len(w) == 1000 and set(np.unique(w)) == {3.0, 4.0}
    assert len(resample(w, 1000, 16000)) == 16000


def test_voice_file_lookup(tmp_path):
    cfg = Config(morrowind_dir=tmp_path)
    loose = tmp_path / "Data Files" / "Sound" / "Vo" / "d" / "m"
    loose.mkdir(parents=True)
    (loose / "Hlo_DM013.mp3").write_bytes(b"x")
    assert voice_file(cfg, "Vo\\d\\m\\Hlo_DM013.mp3") == loose / "Hlo_DM013.mp3"
    assert voice_file(cfg, "Vo\\d\\m\\in_bsa.mp3") is None
