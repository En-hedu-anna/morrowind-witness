"""
Runs the MWSE mod under LuaJIT against a small mock of the MWSE API, then
reads its output with the Python side. This checks the Lua for syntax and
logic errors and the file format end to end. It cannot check that the mock
matches real MWSE; that needs the game.
"""

import json
from pathlib import Path

import pytest

lupa = pytest.importorskip("lupa")
try:
    from lupa import luajit21 as lua_mod
except ImportError:  # pragma: no cover
    lua_mod = lupa

from witness.gamelog import EventLog, describe_state, digest, read_state

MOD = Path(__file__).resolve().parents[1] / "mwse" / "witness" / "main.lua"

MOCK = r"""
handlers = {}
timers = {}
event = { register = function(id, f, opts)
    handlers[id] = handlers[id] or {}
    table.insert(handlers[id], f)
end }
function fire(id, e)
    for _, f in ipairs(handlers[id] or {}) do f(e) end
end
timer = { real = 1, start = function(t) table.insert(timers, t) end }
mwse = { log = function() end, realTimers = { clock = 0 }, version = 2 }
lfs = { mkdir = function() end, currentdir = function() return "." end }
json = { encode = py_encode }

local cell = { name = "Balmora", displayName = "Balmora", isInterior = false,
               region = { name = "West Gash Region" }, gridX = -3, gridY = -2 }
local guardObj = { name = "Hlaalu Guard", objectType = 1 }
guard = { object = guardObj, position = { x = 0, y = 720, z = 0 }, isDead = false }
local mudcrabObj = { name = "Mudcrab", objectType = 2 }
crab = { object = mudcrabObj, position = { x = -360, y = 0, z = 0 } }
guard.mobile = { reference = guard, inCombat = false, health = { current = 100, base = 100 } }
crab.mobile = { reference = crab, inCombat = true, health = { current = 5, base = 20 } }

function cell:iterateReferences(t)
    local list = {}
    if t == 1 then list = { guard } elseif t == 2 then list = { crab } end
    local i = 0
    return function() i = i + 1; return list[i] end
end

tes3 = {
    event = setmetatable({}, { __index = function(_, k) return k end }),
    objectType = { npc = 1, creature = 2, door = 3 },
    weather = { clear = 0, rain = 4 },
    getGlobal = function(n) return ({ GameHour = 21.5, Day = 16, Month = 7 })[n] end,
    getActiveCells = function() return { cell } end,
    getCurrentWeather = function() return { index = 4 } end,
    getPlayerTarget = function() return guard end,
    getPlayerGold = function() return 1203 end,
    menuMode = function() return false end,
}
tes3ui = {
    getMenuOnTop = function() return nil end,
    findMenu = function(n) if dialogOpen then return {} end return nil end,
    getServiceActor = function() return guard.mobile end,
}

function enterGame()
    tes3.player = { object = { name = "Nerevar", race = { name = "Dark Elf" }, class = { name = "Battlemage" }, level = 3 },
                    position = { x = 0, y = 0, z = 0 }, orientation = { z = 0 },
                    forwardDirection = { x = 0, y = 1 }, rightDirection = { x = 1, y = 0 }, cell = cell }
    tes3.mobilePlayer = { health = { current = 50, base = 60 }, magicka = { current = 10, base = 80 },
                          fatigue = { current = 200, base = 250 }, inCombat = true, weaponDrawn = true,
                          readiedWeapon = { object = { name = "Steel Longsword" } } }
end
"""


def _to_py(obj, lua):
    if lua_mod.lua_type(obj) == "table":
        items = dict(obj.items())
        if items and all(isinstance(k, int) for k in items) and sorted(items) == list(range(1, len(items) + 1)):
            return [_to_py(items[i], lua) for i in range(1, len(items) + 1)]
        return {str(k): _to_py(v, lua) for k, v in items.items()}
    if isinstance(obj, bytes):
        return obj.decode("cp1252")
    return obj


@pytest.fixture
def game(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    lua = lua_mod.LuaRuntime(unpack_returned_tuples=True)
    lua.globals().py_encode = lambda t: json.dumps(_to_py(t, lua))
    lua.execute(MOCK)
    lua.execute(MOD.read_text())
    # On Linux the Windows-style path is a single file name with backslashes in it.
    base = tmp_path / ".\\Data Files\\MWSE\\witness"
    return lua, Path(str(base) + "\\events.jsonl"), Path(str(base) + "\\state.json")


def test_mod_reports_state_and_events(game):
    lua, events_path, state_path = game
    g = lua.globals()
    g.fire("initialized", lua.table())
    assert len(list(g.timers.values())) == 1

    # Main menu: no player yet.
    g.timers[1].callback()
    state, _ = read_state(state_path)
    assert state["inGame"] is False

    g.enterGame()
    g.fire("loaded", lua.table_from({"newGame": False, "filename": "quicksave"}))
    g.timers[1].callback()
    state, _ = read_state(state_path)
    assert state["inGame"] is True
    assert state["cell"]["name"] == "Balmora"
    assert state["player"]["health"] == [50, 60]
    assert state["player"]["heading"] == 0          # facing +y = north
    assert state["weather"] == "rain"
    nearby = {a["name"]: a for a in state["nearby"]}
    assert nearby["Hlaalu Guard"]["m"] == 10.0 and nearby["Hlaalu Guard"]["bearing"] == 0
    assert nearby["Mudcrab"]["bearing"] == -90 and nearby["Mudcrab"]["hostile"] is True
    assert state["target"]["name"] == "Hlaalu Guard"

    text = describe_state(state)
    assert "Nerevar" in text and "Balmora — West Gash Region" in text and "16 Last Seed, 21:30" in text
    assert "Mudcrab (close, 5m, to the left) [fighting]" in text

    # Dialogue: infoGetText fires while the dialogue menu is open.
    g.dialogOpen = True
    dialogue = lua.table_from({"id": "Topic", "type": 0})
    info = lua.eval("function(d) return { id = 'info1', findDialogue = function() return d end } end")(dialogue)
    ev = lua.eval("""function(info) return { info = info,
        loadOriginalText = function() return 'I am looking for @Caius Cosades#.' end } end""")(info)
    g.fire("infoGetText", ev)
    g.fire("infoGetText", ev)   # repeat within the window is dropped

    mp = g.tes3.mobilePlayer
    g.fire("combatStarted", lua.table_from({"actor": g.crab.mobile, "target": mp}))
    g.fire("damaged", lua.table_from({"mobile": mp, "attacker": g.crab.mobile, "damage": 4.25, "source": "attack"}))
    g.fire("cellChanged", lua.table_from({"cell": lua.table_from({"displayName": "Balmora, Council Club", "isInterior": True})}))
    for _ in range(3):
        g.fire("addSound", lua.table_from({"sound": lua.table_from({"id": "Silt Strider", "filename": "Cr\\strider.wav"}),
                                            "reference": g.guard}))
    g.fire("addTempSound", lua.table_from({"path": "Vo\\d\\m\\Hlo_DM013.mp3", "isVoiceover": True,
                                            "reference": g.guard}))

    log = EventLog(events_path)
    events = log.poll()
    kinds = [e["kind"] for e in events]
    assert kinds == ["session_start", "game_loaded", "dialogue", "combat_start", "hurt", "cell", "sound", "sound"]
    assert [e["seq"] for e in events] == list(range(1, 9))

    out = digest(events)
    assert 'Hlaalu Guard [Topic]: "I am looking for Caius Cosades."' in out
    assert "Mudcrab attacked." in out
    assert "Took 4.3 damage from Mudcrab." in out
    assert "Entered Balmora, Council Club" in out
    assert "Voiced lines played: 1 (from Hlaalu Guard)" in out
    assert "Silt Strider from Hlaalu Guard (10m, ahead)" in out


def test_mod_survives_missing_engine_features(game):
    lua, events_path, state_path = game
    g = lua.globals()
    g.fire("initialized", lua.table())
    g.enterGame()
    # Make several engine calls blow up; the snapshot must still be written.
    lua.execute("tes3.getCurrentWeather = function() error('nope') end")
    lua.execute("tes3.getActiveCells = function() error('nope') end")
    lua.execute("tes3.player.forwardDirection = nil")
    g.timers[1].callback()
    state, _ = read_state(state_path)
    assert state["inGame"] is True
    assert "weather" not in state
    assert not state["nearby"]  # {} or [] depending on the encoder
    assert state["player"]["heading"] == 0   # fell back to orientation.z
