--[[
  Witness: reports what is happening in Morrowind to an outside observer.

  Install: copy this folder so the file ends up at
      <Morrowind>\Data Files\MWSE\mods\witness\main.lua

  It writes two files under <Morrowind>\Data Files\MWSE\witness\ :
      state.json    snapshot of the player and surroundings, rewritten twice a second
      events.jsonl  one JSON object per line for things that happen
                    (truncated each time the game starts)

  It only listens. It changes nothing in the game, so it should sit quietly
  alongside any other mods. Every engine access is wrapped in pcall: if some
  field doesn't exist in your MWSE build, that field is simply left out.
]]

local DIR_REL = "Data Files\\MWSE\\witness"
-- Resolve to absolute paths at load time so that later CWD changes
-- (e.g. during save-game load) don't break repeated io.open calls.
local DIR = lfs.currentdir() .. "\\" .. DIR_REL
local STATE_PATH = DIR .. "\\state.json"
local EVENTS_PATH = DIR .. "\\events.jsonl"

local STATE_INTERVAL = 0.5   -- real seconds between state snapshots
local NEARBY_RANGE = 3000    -- game units
local NEARBY_MAX = 12
local SOUND_REPEAT = 4.0     -- drop repeats of the same sound id within this many seconds
local INFO_REPEAT = 2.0      -- drop repeats of the same dialogue line within this many seconds
local DEATH_RANGE_M = 60     -- only report deaths within this many metres
local UNITS_PER_METRE = 72   -- roughly; Morrowind is ~22 units per foot
local BOOK_MAX_CHARS = 4000

local MONTHS = {
    "Morning Star", "Sun's Dawn", "First Seed", "Rain's Hand", "Second Seed", "Midyear",
    "Sun's Height", "Last Seed", "Hearthfire", "Frostfall", "Sun's Dusk", "Evening Star",
}
local DIALOGUE_TYPES = { [0] = "topic", [1] = "voice", [2] = "greeting", [3] = "persuasion", [4] = "journal" }

local logFile = nil
local seq = 0
local lastSeen = {}
local busy = false  -- guards against re-entering infoGetText while we read info text ourselves

-- helpers -------------------------------------------------------------------

local function safe(f, ...)
    local ok, v = pcall(f, ...)
    if ok then return v end
    return nil
end

local function round(x, places)
    if type(x) ~= "number" then return nil end
    local m = 10 ^ (places or 0)
    return math.floor(x * m + 0.5) / m
end

local function clock()
    local c = safe(function() return mwse.realTimers.clock end)
    if type(c) == "number" then return c end
    return os.clock()
end

local function repeated(key, window)
    local now = clock()
    local last = lastSeen[key]
    if last and now - last < window then return true end
    lastSeen[key] = now
    return false
end

-- Accepts a reference or a mobile actor and returns the reference.
local function asRef(x)
    if x == nil then return nil end
    local r = safe(function() return x.reference end)
    return r or x
end

local function nameOf(x)
    local ref = asRef(x)
    if ref == nil then return nil end
    return safe(function()
        local obj = ref.object or ref.baseObject
        if obj and obj.name and obj.name ~= "" then return obj.name end
        return ref.id
    end)
end

local function cellName(cell)
    if cell == nil then return nil end
    return safe(function()
        local n = cell.displayName
        if n == nil or n == "" then n = cell.name end
        if n == nil or n == "" then n = cell.id end
        return n
    end)
end

local function gameTime()
    return safe(function()
        local hour = tes3.getGlobal("GameHour")
        local day = tes3.getGlobal("Day")
        local month = tes3.getGlobal("Month")
        local h = math.floor(hour)
        local m = math.floor((hour - h) * 60)
        return string.format("%d %s, %02d:%02d", day, MONTHS[month + 1] or "?", h, m)
    end)
end

-- Player's forward and right vectors on the ground plane.
local function basis()
    local p = tes3.player
    local f = safe(function() return p.forwardDirection end)
    local r = safe(function() return p.rightDirection end)
    if f and r then return f.x, f.y, r.x, r.y end
    local z = p.orientation.z
    return math.sin(z), math.cos(z), math.cos(z), -math.sin(z)
end

-- Distance in metres and bearing in degrees (0 = ahead, +90 = right, -90 = left).
local function whereIs(ref)
    return safe(function()
        local p = tes3.player
        local a, b = ref.position, p.position
        local dx, dy, dz = a.x - b.x, a.y - b.y, a.z - b.z
        local dist = math.sqrt(dx * dx + dy * dy + dz * dz)
        local fx, fy, rx, ry = basis()
        local ahead = dx * fx + dy * fy
        local right = dx * rx + dy * ry
        return { m = round(dist / UNITS_PER_METRE, 1), bearing = round(math.deg(math.atan2(right, ahead))) }
    end)
end

local function weatherName(w)
    if w == nil then return nil end
    return safe(function()
        local idx = w.index
        for name, i in pairs(tes3.weather) do
            if i == idx then return name end
        end
        return tostring(idx)
    end)
end

local function objectTypeName(ref)
    return safe(function()
        local t = ref.object.objectType
        for name, v in pairs(tes3.objectType) do
            if v == t then return name end
        end
        return tostring(t)
    end)
end

-- writing -------------------------------------------------------------------

local function emit(kind, data)
    if not logFile then return end
    seq = seq + 1
    data = data or {}
    data.kind = kind
    data.seq = seq
    data.wall = os.time()
    data.game = gameTime()
    local ok, line = pcall(json.encode, data)
    if ok and line then
        logFile:write(line, "\n")
        logFile:flush()
    end
end

local function put(t, key, f)
    local v = safe(f)
    if v ~= nil then t[key] = v end
end

local function stat(s)
    return { round(s.current), round(s.base) }
end

local function nearbyActors()
    local found = {}
    local cells = safe(function() return tes3.getActiveCells() end) or {}
    for _, cell in ipairs(cells) do
        for _, objType in ipairs({ tes3.objectType.npc, tes3.objectType.creature }) do
            local ok = pcall(function()
                for ref in cell:iterateReferences(objType) do
                    if not ref.disabled and not ref.deleted then
                        local w = whereIs(ref)
                        if w and w.m * UNITS_PER_METRE <= NEARBY_RANGE then
                            local a = { name = nameOf(ref), m = w.m, bearing = w.bearing }
                            put(a, "dead", function() return ref.isDead or nil end)
                            put(a, "hostile", function()
                                local mob = ref.mobile
                                if mob and mob.inCombat then return true end
                                return nil
                            end)
                            put(a, "health", function() return stat(ref.mobile.health) end)
                            table.insert(found, a)
                        end
                    end
                end
            end)
            if not ok then break end
        end
    end
    table.sort(found, function(x, y) return x.m < y.m end)
    local out = {}
    for i = 1, math.min(#found, NEARBY_MAX) do out[i] = found[i] end
    return out
end

local function buildState()
    local s = { wall = os.time(), seq = seq }
    if not tes3.player or not tes3.mobilePlayer then
        s.inGame = false
        return s
    end
    s.inGame = true
    s.time = gameTime()
    put(s, "menuMode", function() return tes3.menuMode() end)
    put(s, "menuOnTop", function()
        local m = tes3ui.getMenuOnTop()
        return m and m.name
    end)

    local mp = tes3.mobilePlayer
    local p = {}
    put(p, "name", function() return tes3.player.object.name end)
    put(p, "race", function() return tes3.player.object.race.name end)
    put(p, "class", function() return tes3.player.object.class.name end)
    put(p, "level", function() return tes3.player.object.level end)
    put(p, "health", function() return stat(mp.health) end)
    put(p, "magicka", function() return stat(mp.magicka) end)
    put(p, "fatigue", function() return stat(mp.fatigue) end)
    put(p, "encumbrance", function() return stat(mp.encumbrance) end)
    put(p, "gold", function() return tes3.getPlayerGold() end)
    put(p, "bounty", function() return mp.bounty end)
    put(p, "inCombat", function() return mp.inCombat end)
    put(p, "sneaking", function() return mp.isSneaking end)
    put(p, "weaponDrawn", function() return mp.weaponDrawn end)
    put(p, "weapon", function() return mp.readiedWeapon and mp.readiedWeapon.object.name end)
    put(p, "spell", function() return mp.currentSpell and mp.currentSpell.name end)
    put(p, "position", function()
        local pos = tes3.player.position
        return { round(pos.x), round(pos.y), round(pos.z) }
    end)
    put(p, "heading", function()
        local fx, fy = basis()
        return round((math.deg(math.atan2(fx, fy)) + 360) % 360)
    end)
    s.player = p

    local cell = tes3.player.cell
    local c = {}
    put(c, "name", function() return cellName(cell) end)
    put(c, "interior", function() return cell.isInterior end)
    put(c, "region", function() return cell.region and cell.region.name end)
    put(c, "grid", function()
        if cell.isInterior then return nil end
        return { cell.gridX, cell.gridY }
    end)
    s.cell = c

    put(s, "weather", function() return weatherName(tes3.getCurrentWeather()) end)
    put(s, "target", function()
        local t = tes3.getPlayerTarget()
        if t == nil then return nil end
        local w = whereIs(t) or {}
        return { name = nameOf(t), type = objectTypeName(t), m = w.m }
    end)
    put(s, "nearby", nearbyActors)
    return s
end

local stateTicks = 0
local function writeState()
    stateTicks = stateTicks + 1
    if stateTicks <= 5 or stateTicks % 200 == 0 then
        mwse.log("[witness] state tick %d (seq=%d)", stateTicks, seq)
    end
    local allOk, anyErr = pcall(function()
        local ok, s = pcall(buildState)
        if not ok then s = { wall = os.time(), seq = seq, error = tostring(s) } end
        local enc_ok, text = pcall(json.encode, s)
        if not enc_ok then
            mwse.log("[witness] json.encode failed at tick %d: %s", stateTicks, tostring(text))
            return
        end
        local f, openErr = io.open(STATE_PATH, "w")
        if not f then
            mwse.log("[witness] io.open failed at tick %d: %s", stateTicks, tostring(openErr))
            return
        end
        local wok, werr = pcall(function()
            f:write(text)
            f:close()
        end)
        if not wok then
            mwse.log("[witness] write/close failed at tick %d: %s", stateTicks, tostring(werr))
            pcall(function() f:close() end)
        end
    end)
    if not allOk then
        mwse.log("[witness] writeState THREW at tick %d: %s", stateTicks, tostring(anyErr))
    end
end

-- dialogue and books ----------------------------------------------------------

local function logInfo(info, text)
    if info == nil then return end
    local dlg = safe(function() return info:findDialogue() end)
    local dtype = dlg and DIALOGUE_TYPES[dlg.type]
    if dtype == "journal" then return end  -- journal entries arrive through the journal event
    local id = safe(function() return info.id end) or tostring(info)
    if repeated("info:" .. id, INFO_REPEAT) then return end
    if text == nil then
        busy = true
        text = safe(function() return info.text end)
        busy = false
    end
    if text == nil or text == "" then return end
    local inDialogue = safe(function() return tes3ui.findMenu("MenuDialog") ~= nil end)
    local speaker = inDialogue and nameOf(safe(function() return tes3ui.getServiceActor() end)) or nil
    emit(dtype == "voice" and "voice_text" or "dialogue", {
        speaker = speaker,
        topic = dlg and dlg.id or nil,
        type = dtype,
        text = text,
    })
end

local function onInfoGetText(e)
    if busy then return end
    local text = e.text
    if text == nil then
        busy = true
        text = safe(function() return e:loadOriginalText() end)
        busy = false
    end
    logInfo(e.info, text)
end

local function onInfoResponse(e)
    if busy then return end
    logInfo(e.info, nil)
end

local function onBookGetText(e)
    if busy then return end
    local text = e.text
    if text == nil then
        busy = true
        text = safe(function() return e:loadOriginalText() end)
        busy = false
    end
    local title = safe(function() return e.book.name end)
    if repeated("book:" .. tostring(title), 10) then return end
    if text and #text > BOOK_MAX_CHARS then text = text:sub(1, BOOK_MAX_CHARS) .. " [...]" end
    emit("book", { title = title, text = text })
end

local function onJournal(e)
    local data = {}
    put(data, "quest", function() return e.topic.id end)
    put(data, "index", function() return e.index end)
    put(data, "new", function() return e.new end)
    busy = true
    put(data, "text", function() return e.info and e.info.text end)
    busy = false
    emit("journal", data)
end

-- sounds --------------------------------------------------------------------

local function onSound(e, temp)
    local id
    if temp then
        id = e.path
    else
        id = safe(function() return e.sound.id end)
    end
    if id == nil then return end
    local voice = e.isVoiceover and true or nil
    if not voice and repeated("sound:" .. id, SOUND_REPEAT) then return end

    local data = { id = id, voice = voice }
    if not temp then
        put(data, "file", function() return e.sound.filename end)
    end
    local ref = e.reference
    if ref and tes3.player then
        if ref == tes3.player then
            data.from = "player"
        else
            data.from = nameOf(ref)
            local w = whereIs(ref)
            if w then
                data.m = w.m
                data.bearing = w.bearing
            end
        end
    end
    emit("sound", data)
end

-- registration --------------------------------------------------------------

local function onInitialized()
    pcall(function() lfs.mkdir(DIR) end)
    logFile = io.open(EVENTS_PATH, "w")
    if not logFile then
        mwse.log("[witness] could not open %s for writing", EVENTS_PATH)
        return
    end
    emit("session_start", { mwse = safe(function() return mwse.version end) })
    timer.start({ type = timer.real, duration = STATE_INTERVAL, iterations = -1, callback = writeState })
    mwse.log("[witness] reporting to %s (absolute, timer started)", DIR)
end

local function reg(name, f, options)
    local id = tes3.event[name]
    if id == nil then
        mwse.log("[witness] event %s not available in this MWSE build; skipping", name)
        return
    end
    local ok, err = pcall(event.register, id, f, options)
    if not ok then mwse.log("[witness] could not register %s: %s", name, tostring(err)) end
end

reg("initialized", onInitialized)

reg("loaded", function(e)
    emit("game_loaded", { newGame = e.newGame or nil, save = e.filename })
    -- MWSE clears timers on save load; re-create the state snapshot timer
    stateTicks = 0
    timer.start({ type = timer.real, duration = STATE_INTERVAL, iterations = -1, callback = writeState })
    mwse.log("[witness] state timer restarted after load (seq=%d)", seq)
end)

reg("cellChanged", function(e)
    emit("cell", {
        cell = cellName(e.cell),
        from = cellName(e.previousCell),
        interior = safe(function() return e.cell.isInterior end),
        region = safe(function() return e.cell.region and e.cell.region.name end),
    })
end)

reg("combatStarted", function(e)
    local mp = tes3.mobilePlayer
    if mp == nil then return end
    if e.target == mp then
        emit("combat_start", { enemy = nameOf(e.actor) })
    elseif e.actor == mp then
        emit("combat_start", { enemy = nameOf(e.target), playerStarted = true })
    end
end)

reg("combatStopped", function(e)
    if e.actor == tes3.mobilePlayer then emit("combat_end", {}) end
end)

reg("damaged", function(e)
    local mp = tes3.mobilePlayer
    if mp == nil then return end
    if e.mobile == mp then
        emit("hurt", {
            by = nameOf(e.attackerReference or e.attacker),
            amount = round(e.damage, 1),
            source = e.source and tostring(e.source) or nil,
        })
    elseif e.attacker == mp then
        emit("hit", {
            target = nameOf(e.reference or e.mobile),
            amount = round(e.damage, 1),
            killed = e.killingBlow or nil,
        })
    end
end)

reg("death", function(e)
    local ref = asRef(e.reference or e.mobile)
    if ref == nil or tes3.player == nil then return end
    local w = whereIs(ref)
    if w and w.m <= DEATH_RANGE_M then
        emit("death", { who = nameOf(ref), m = w.m, bearing = w.bearing })
    end
end)

reg("levelUp", function(e)
    emit("level_up", { level = e.level })
end)

reg("spellCasted", function(e)
    if e.caster == tes3.player then
        emit("cast", { spell = safe(function() return e.source.name end) })
    end
end)

reg("activate", function(e)
    if e.activator ~= tes3.player then return end
    emit("activate", { target = nameOf(e.target), type = objectTypeName(e.target) })
end)

reg("uiActivated", function(e)
    if not e.newlyCreated then return end
    emit("dialogue_open", { with = nameOf(safe(function() return tes3ui.getServiceActor() end)) })
end, { filter = "MenuDialog" })

reg("menuEnter", function(e)
    emit("menu", { name = safe(function() return e.menu.name end) })
end)

reg("menuExit", function()
    emit("menu_closed", {})
end)

reg("weatherTransitionFinished", function(e)
    emit("weather", { to = weatherName(e.to) })
end)

reg("weatherChangedImmediate", function(e)
    emit("weather", { to = weatherName(e.to) })
end)

-- Low priority so any mod that rewrites dialogue or book text has already done so.
reg("infoGetText", onInfoGetText, { priority = -100 })
reg("infoResponse", onInfoResponse, { priority = -100 })
reg("bookGetText", onBookGetText, { priority = -100 })
reg("journal", onJournal)

reg("addSound", function(e) onSound(e, false) end, { priority = -100 })
reg("addTempSound", function(e) onSound(e, true) end, { priority = -100 })
