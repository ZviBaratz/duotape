--[[
A stand-in for OBS's obslua module, to test duotape-control.lua under luajit (OBS runs its scripts in LuaJIT).

It models only what the control script uses: obs_data objects, JSON files that hold one flat object, the front
end's recording state and events, the output sources' device settings, and timers. Each test builds a fresh one
with new(), which returns the module the script sees as `obslua` and a `world` table the test drives and inspects.
new_ffi() stands in for LuaJIT's ffi module inside OBS's process, which offers OBS's frontend library.
--]]

local stub = {}

-- OBS's values (obs-frontend-api.h); the script only compares an event with these.
local RECORDING_STARTED_EVENT = 5
local RECORDING_STOPPED_EVENT = 7
local FINISHED_LOADING_EVENT = 26
-- The audio channels OBS's default scene collection fills: desktop audio and the microphone.
local CONFIGURED_AUDIO_CHANNELS = { [1] = true, [3] = true }
local SIMPLE_ESCAPES = { ['"'] = '"', ["\\"] = "\\", ["/"] = "/", b = "\b", f = "\f", n = "\n", r = "\r", t = "\t" }
local ESCAPED_CHARACTERS = { ['"'] = '\\"', ["\\"] = "\\\\", ["\n"] = "\\n", ["\r"] = "\\r", ["\t"] = "\\t" }

-- Encode a code point below U+10000 as UTF-8, as OBS's JSON reader does with a \u escape.
local function utf8_character(code_point)
  if code_point < 0x80 then
    return string.char(code_point)
  elseif code_point < 0x800 then
    return string.char(0xC0 + math.floor(code_point / 0x40), 0x80 + code_point % 0x40)
  end
  return string.char(
    0xE0 + math.floor(code_point / 0x1000),
    0x80 + math.floor(code_point / 0x40) % 0x40,
    0x80 + code_point % 0x40
  )
end

-- Return the members of a JSON text that holds one flat object of strings, integers and booleans, or nil when the
-- text is anything else (OBS's reader returns NULL for a file it cannot parse).
function stub.decode_flat_json_object(text)
  local position = 1

  local function skip_whitespace()
    position = text:find("[^ \t\r\n]", position) or (#text + 1)
  end

  local function read_string()
    if text:sub(position, position) ~= '"' then
      return nil
    end
    position = position + 1
    local parts = {}
    while true do
      local character = text:sub(position, position)
      if character == "" then
        return nil
      elseif character == '"' then
        position = position + 1
        return table.concat(parts)
      elseif character == "\\" then
        local escape = text:sub(position + 1, position + 1)
        if escape == "u" then
          local code_point = tonumber(text:sub(position + 2, position + 5), 16)
          if code_point == nil then
            return nil
          end
          parts[#parts + 1] = utf8_character(code_point)
          position = position + 6
        elseif SIMPLE_ESCAPES[escape] ~= nil then
          parts[#parts + 1] = SIMPLE_ESCAPES[escape]
          position = position + 2
        else
          return nil
        end
      else
        parts[#parts + 1] = character
        position = position + 1
      end
    end
  end

  local function read_value()
    if text:sub(position, position) == '"' then
      return read_string()
    end
    local integer_text = text:match("^-?%d+", position)
    if integer_text ~= nil then
      position = position + #integer_text
      return tonumber(integer_text)
    end
    for literal, value in pairs({ ["true"] = true, ["false"] = false }) do
      if text:sub(position, position + #literal - 1) == literal then
        position = position + #literal
        return value
      end
    end
    return nil
  end

  skip_whitespace()
  if text:sub(position, position) ~= "{" then
    return nil
  end
  position = position + 1
  local members = {}
  skip_whitespace()
  if text:sub(position, position) == "}" then
    return members
  end
  while true do
    skip_whitespace()
    local key = read_string()
    if key == nil then
      return nil
    end
    skip_whitespace()
    if text:sub(position, position) ~= ":" then
      return nil
    end
    position = position + 1
    skip_whitespace()
    local value = read_value()
    if value == nil then
      return nil
    end
    members[key] = value
    skip_whitespace()
    local separator = text:sub(position, position)
    position = position + 1
    if separator == "}" then
      return members
    elseif separator ~= "," then
      return nil
    end
  end
end

local function encode_json_string(value)
  return '"' .. value:gsub('[%c"\\]', function(character)
    return ESCAPED_CHARACTERS[character] or string.format("\\u%04x", character:byte())
  end) .. '"'
end

-- Encode a flat object, its keys sorted so that a file's text depends only on its members.
local function encode_flat_json_object(members)
  local keys = {}
  for key in pairs(members) do
    keys[#keys + 1] = key
  end
  table.sort(keys)
  local encoded_members = {}
  for _, key in ipairs(keys) do
    local value = members[key]
    local encoded_value
    if type(value) == "string" then
      encoded_value = encode_json_string(value)
    elseif type(value) == "number" then
      encoded_value = string.format("%d", value)
    else
      encoded_value = tostring(value)
    end
    encoded_members[#encoded_members + 1] = encode_json_string(key) .. ": " .. encoded_value
  end
  return "{" .. table.concat(encoded_members, ", ") .. "}"
end

function stub.new()
  local obs = {
    OBS_FRONTEND_EVENT_RECORDING_STARTED = RECORDING_STARTED_EVENT,
    OBS_FRONTEND_EVENT_RECORDING_STOPPED = RECORDING_STOPPED_EVENT,
    OBS_FRONTEND_EVENT_FINISHED_LOADING = FINISHED_LOADING_EVENT,
  }
  local world = {
    recording = false,
    -- When true, OBS takes a start but does not record (a bad output path), and reports the recording stopped.
    refuses_to_record = false,
    recording_path = "/home/user/Videos/2026-11-30_10-00-00_duotape-obs.mp4",
    last_recording = nil,
    start_requests = 0,
    stop_requests = 0,
    device_by_channel = {},
    -- obs_data objects and sources created and not released yet: OBS leaks each one left over.
    live_data = 0,
    live_sources = 0,
    event_callbacks = {},
    queued_events = {},
    timers = {},
    -- Calls of obs_frontend_get_main_window_handle() through a stand-in ffi module (new_ffi()).
    main_window_handle_requests = 0,
  }

  local function new_data(members)
    world.live_data = world.live_data + 1
    return { members = members }
  end

  function obs.obs_data_create()
    return new_data({})
  end

  function obs.obs_data_release(_data)
    world.live_data = world.live_data - 1
  end

  function obs.obs_data_set_bool(data, name, value)
    data.members[name] = value
  end

  obs.obs_data_set_int = obs.obs_data_set_bool
  obs.obs_data_set_string = obs.obs_data_set_bool

  function obs.obs_data_get_int(data, name)
    local value = data.members[name]
    return type(value) == "number" and value or 0
  end

  function obs.obs_data_get_string(data, name)
    local value = data.members[name]
    return type(value) == "string" and value or ""
  end

  function obs.obs_data_create_from_json_file(path)
    local json_file = io.open(path, "r")
    if json_file == nil then
      return nil
    end
    local text = json_file:read("*a")
    json_file:close()
    local members = stub.decode_flat_json_object(text)
    if members == nil then
      return nil
    end
    return new_data(members)
  end

  function obs.obs_data_save_json(data, path)
    local json_file = assert(io.open(path, "w"))
    json_file:write(encode_flat_json_object(data.members))
    json_file:close()
    return true
  end

  -- OBS reports the start and the stop through events after the call returns; deliver_events() plays them.
  function obs.obs_frontend_recording_start()
    world.start_requests = world.start_requests + 1
    if world.refuses_to_record then
      world.queued_events[#world.queued_events + 1] = RECORDING_STOPPED_EVENT
      return
    end
    world.recording = true
    world.queued_events[#world.queued_events + 1] = RECORDING_STARTED_EVENT
  end

  function obs.obs_frontend_recording_stop()
    world.stop_requests = world.stop_requests + 1
    world.recording = false
    world.last_recording = world.recording_path
    world.queued_events[#world.queued_events + 1] = RECORDING_STOPPED_EVENT
  end

  function obs.obs_frontend_recording_active()
    return world.recording
  end

  function obs.obs_frontend_get_last_recording()
    return world.last_recording
  end

  function obs.obs_frontend_add_event_callback(callback)
    world.event_callbacks[#world.event_callbacks + 1] = callback
  end

  function obs.obs_get_output_source(channel)
    if not CONFIGURED_AUDIO_CHANNELS[channel] then
      return nil
    end
    world.live_sources = world.live_sources + 1
    return { channel = channel }
  end

  function obs.obs_source_update(source, settings)
    world.device_by_channel[source.channel] = settings.members.device_id
  end

  function obs.obs_source_release(_source)
    world.live_sources = world.live_sources - 1
  end

  function obs.timer_add(callback, _interval_ms)
    world.timers[#world.timers + 1] = callback
  end

  function obs.timer_remove(callback)
    for index, timer in ipairs(world.timers) do
      if timer == callback then
        table.remove(world.timers, index)
        return
      end
    end
  end

  -- Run every timer once, then deliver the events that run raised, as OBS's main loop would.
  function world.tick()
    for _, timer in ipairs(world.timers) do
      timer()
    end
    world.deliver_events()
  end

  function world.deliver_events()
    while #world.queued_events > 0 do
      local event = table.remove(world.queued_events, 1)
      for _, callback in ipairs(world.event_callbacks) do
        callback(event)
      end
    end
  end

  -- OBS has built its main window and loaded its scene collection, after every script's script_load.
  function world.finish_loading()
    world.queued_events[#world.queued_events + 1] = FINISHED_LOADING_EVENT
    world.deliver_events()
  end

  return obs, world
end

-- A stand-in for LuaJIT's ffi module in OBS's process: declarations are taken as given, and OBS's frontend call
-- returns main_window_handle (a cdata pointer, which may be NULL) and is counted in the world.
function stub.new_ffi(world, main_window_handle)
  local ffi = { C = {} }

  function ffi.cdef(_declarations) end

  function ffi.C.obs_frontend_get_main_window_handle()
    world.main_window_handle_requests = world.main_window_handle_requests + 1
    return main_window_handle
  end

  return ffi
end

return stub
