--[[
Tests of duotape-control.lua, run under luajit against the obslua stub with a clock the tests move.

  luajit control_script_spec.lua CONTROL_SCRIPT BACKEND_COMMAND BACKEND_HEARTBEAT UNIT_MARKER_VARIABLE UNIT_MARKER_VALUE

XDG_RUNTIME_DIR must name a folder that holds duotape/obs/. BACKEND_COMMAND and BACKEND_HEARTBEAT are files that
duotape's Python backend wrote; the last test hands them to the script and leaves its state.json for the backend's
reader. UNIT_MARKER_VARIABLE and UNIT_MARKER_VALUE are the environment variable that duotape's OBS unit sets, and its
value. tests/test_control_script_lua.py runs this. It prints one line per test and exits 1 if any failed.
--]]

local spec_dir = arg[0]:match("^(.*)/[^/]*$") or "."
local stub = dofile(spec_dir .. "/obslua_stub.lua")
local control_script_path, backend_command_path, backend_heartbeat_path = arg[1], arg[2], arg[3]
local unit_marker_variable, unit_marker_value = arg[4], arg[5]
local control_dir = os.getenv("XDG_RUNTIME_DIR") .. "/duotape/obs"
-- LuaJIT's own ffi module, put back after each test: in luajit, OBS's frontend library is not there to call.
local real_ffi = require("ffi")
local real_ffi_preload = package.preload.ffi

local HEARTBEAT_STALE_S = 15
local STATE_REFRESH_S = 2
local SUSPEND_GAP_S = 600
local CONTROL_FILE_NAMES = { "command.json", "state.json", "state.json.tmp", "heartbeat" }

-- The script reads the time only through os.time().
local now_s = 1795000000
os.time = function()
  return now_s
end

-- The variables of the unit OBS runs in, over the spec's own environment; each test starts outside duotape's unit.
local unit_environment = {}
local real_getenv = os.getenv
os.getenv = function(name)
  if unit_environment[name] ~= nil then
    return unit_environment[name]
  end
  return real_getenv(name)
end

-- Run OBS as duotape's OBS unit does.
local function run_in_duotapes_obs_unit()
  unit_environment[unit_marker_variable] = unit_marker_value
end

-- Have OBS's process offer its frontend call, which returns this handle.
local function offer_main_window_handle(world, main_window_handle)
  package.loaded.ffi = stub.new_ffi(world, main_window_handle)
end

local NON_NULL_WINDOW_HANDLE = real_ffi.cast("void *", 1)
local NULL_WINDOW_HANDLE = real_ffi.new("void *")

local function control_file(name)
  return control_dir .. "/" .. name
end

local function write_control_file(name, text)
  local control_file_handle = assert(io.open(control_file(name), "w"))
  control_file_handle:write(text)
  control_file_handle:close()
end

local function read_text(path)
  local file_handle = assert(io.open(path, "r"))
  local text = file_handle:read("*a")
  file_handle:close()
  return text
end

local function read_state()
  local state_file = io.open(control_file("state.json"), "r")
  if state_file == nil then
    return nil
  end
  local text = state_file:read("*a")
  state_file:close()
  return stub.decode_flat_json_object(text)
end

local function send_command(seq, action, desktop_device, mic_device)
  local command_text = string.format(
    '{"seq": %d, "action": "%s", "desktop_device": "%s", "mic_device": "%s"}',
    seq,
    action,
    desktop_device or "",
    mic_device or ""
  )
  write_control_file("command.json", command_text)
end

local function beat()
  write_control_file("heartbeat", tostring(now_s))
end

local function expect_equal(actual, expected, what)
  if actual ~= expected then
    error(string.format("%s: expected %s, got %s", what, tostring(expected), tostring(actual)), 2)
  end
end

-- The stub of the test that runs, checked after it for leaked obs_data objects and sources.
local loaded_world = nil

-- Load a fresh copy of the script, as OBS does when it starts, with a stub of its own.
local function load_script()
  local obs, world = stub.new()
  obslua = obs
  dofile(control_script_path)
  script_load(nil)
  loaded_world = world
  return world
end

-- OBS leaks an obs_data object or a source the script does not release.
local function expect_nothing_leaked()
  expect_equal(loaded_world.live_data, 0, "obs_data objects not released")
  expect_equal(loaded_world.live_sources, 0, "sources not released")
end

-- Tick once a second for a while, as OBS's 250 ms timer would, beating only when asked to.
local function run_for(world, seconds, options)
  for _ = 1, seconds do
    now_s = now_s + 1
    if options and options.beating then
      beat()
    end
    world.tick()
  end
end

local function start_a_recording(world)
  beat()
  send_command(1, "start", "alsa_output.pci.monitor", "alsa_input.usb")
  world.tick()
end

local tests = {}

local function test(name, run)
  tests[#tests + 1] = { name = name, run = run }
end

test("a command left by an earlier session is ignored at load", function()
  beat()
  send_command(4, "start", "alsa_output.pci.monitor", "alsa_input.usb")
  local world = load_script()
  local state = read_state()
  expect_equal(state.loaded, true, "loaded")
  expect_equal(state.seq_handled, 4, "seq_handled")
  run_for(world, 3, { beating = true })
  expect_equal(world.start_requests, 0, "start requests")
end)

test("start points both audio channels at the devices and records", function()
  local world = load_script()
  start_a_recording(world)
  expect_equal(world.start_requests, 1, "start requests")
  expect_equal(world.device_by_channel[1], "alsa_output.pci.monitor", "desktop audio device")
  expect_equal(world.device_by_channel[3], "alsa_input.usb", "microphone device")
  local state = read_state()
  expect_equal(state.seq_handled, 1, "seq_handled")
  expect_equal(state.recording, true, "recording")
  expect_equal(state.started_by_duotape, true, "started_by_duotape")
  expect_equal(state.error, "", "error")
end)

test("start while OBS already records is refused and not taken over", function()
  local world = load_script()
  world.recording = true
  start_a_recording(world)
  expect_equal(world.start_requests, 0, "start requests")
  local state = read_state()
  expect_equal(state.error, "OBS was already recording", "error")
  expect_equal(state.started_by_duotape, false, "started_by_duotape")
end)

test("stop ends the recording and names its file", function()
  local world = load_script()
  start_a_recording(world)
  send_command(2, "stop")
  world.tick()
  expect_equal(world.stop_requests, 1, "stop requests")
  local state = read_state()
  expect_equal(state.recording, false, "recording")
  expect_equal(state.started_by_duotape, false, "started_by_duotape")
  expect_equal(state.last_recording, world.recording_path, "last_recording")
end)

test("fail-closed: a heartbeat older than 15 s stops duotape's recording", function()
  local world = load_script()
  start_a_recording(world)
  run_for(world, HEARTBEAT_STALE_S)
  expect_equal(world.stop_requests, 0, "stop requests at exactly 15 s")
  run_for(world, 1)
  expect_equal(world.stop_requests, 1, "stop requests after 16 s")
  expect_equal(read_state().error, "supervisor heartbeat lost", "error")
end)

test("fail-closed: a missing heartbeat stops duotape's recording", function()
  local world = load_script()
  start_a_recording(world)
  os.remove(control_file("heartbeat"))
  run_for(world, 1)
  expect_equal(world.stop_requests, 1, "stop requests")
end)

test("fail-closed: a heartbeat that is not a number stops duotape's recording", function()
  local world = load_script()
  start_a_recording(world)
  write_control_file("heartbeat", "")
  run_for(world, 1)
  expect_equal(world.stop_requests, 1, "stop requests")
end)

test("a beating supervisor keeps its recording", function()
  local world = load_script()
  start_a_recording(world)
  run_for(world, 60, { beating = true })
  expect_equal(world.stop_requests, 0, "stop requests")
  expect_equal(read_state().recording, true, "recording")
end)

test("a recording started in OBS by hand is never stopped by a stale heartbeat", function()
  local world = load_script()
  world.recording = true
  run_for(world, 60)
  expect_equal(world.stop_requests, 0, "stop requests")
end)

test("after a suspend, the supervisor gets 15 s to beat again", function()
  local world = load_script()
  start_a_recording(world)
  now_s = now_s + SUSPEND_GAP_S
  world.tick()
  run_for(world, HEARTBEAT_STALE_S - 1)
  expect_equal(world.stop_requests, 0, "stop requests during the grace")
  run_for(world, 1)
  expect_equal(world.stop_requests, 1, "stop requests once the grace is over")
end)

test("after a suspend, a supervisor that beats again keeps its recording", function()
  local world = load_script()
  start_a_recording(world)
  now_s = now_s + SUSPEND_GAP_S
  world.tick()
  run_for(world, 60, { beating = true })
  expect_equal(world.stop_requests, 0, "stop requests")
end)

test("state.json is rewritten every 2 s, so a stale one means OBS is gone", function()
  local world = load_script()
  local loaded_at = now_s
  run_for(world, STATE_REFRESH_S - 1)
  expect_equal(read_state().written_at, loaded_at, "written_at after 1 s")
  run_for(world, 1)
  expect_equal(read_state().written_at, loaded_at + STATE_REFRESH_S, "written_at after 2 s")
end)

test("an unknown action is reported as an error", function()
  local world = load_script()
  send_command(1, "pause")
  world.tick()
  expect_equal(read_state().error, "unknown action: pause", "error")
  expect_equal(world.start_requests + world.stop_requests, 0, "start and stop requests")
end)

test("a start that OBS refuses is not left marked as duotape's", function()
  local world = load_script()
  world.refuses_to_record = true
  start_a_recording(world)
  local state = read_state()
  expect_equal(state.recording, false, "recording")
  expect_equal(state.started_by_duotape, false, "started_by_duotape")
end)

test("in duotape's OBS unit, the hidden window is prepared for close once OBS has loaded", function()
  run_in_duotapes_obs_unit()
  local world = load_script()
  offer_main_window_handle(world, NON_NULL_WINDOW_HANDLE)
  -- The timer runs on OBS's graphics thread, so it must never reach the window: only FINISHED_LOADING may.
  run_for(world, 3, { beating = true })
  expect_equal(world.main_window_handle_requests, 0, "main window handle requests from the timer before loading")
  expect_equal(read_state().window_prepared_for_close, false, "window_prepared_for_close before OBS has loaded")
  world.finish_loading()
  expect_equal(world.main_window_handle_requests, 1, "main window handle requests")
  run_for(world, 3, { beating = true })
  expect_equal(world.main_window_handle_requests, 1, "main window handle requests from the timer after loading")
  expect_equal(read_state().window_prepared_for_close, true, "window_prepared_for_close")
end)

test("an OBS the user opened is left alone: its window is never prepared", function()
  local world = load_script()
  offer_main_window_handle(world, NON_NULL_WINDOW_HANDLE)
  world.finish_loading()
  expect_equal(world.main_window_handle_requests, 0, "main window handle requests")
  expect_equal(read_state().window_prepared_for_close, false, "window_prepared_for_close")
end)

test("a null window handle does not count as a prepared window", function()
  run_in_duotapes_obs_unit()
  local world = load_script()
  offer_main_window_handle(world, NULL_WINDOW_HANDLE)
  world.finish_loading()
  expect_equal(world.main_window_handle_requests, 1, "main window handle requests")
  expect_equal(read_state().window_prepared_for_close, false, "window_prepared_for_close")
end)

test("a frontend call that is not there leaves OBS working, its window not prepared", function()
  -- LuaJIT's own ffi module: the declaration is taken, and the missing symbol raises when it is looked up.
  run_in_duotapes_obs_unit()
  local world = load_script()
  world.finish_loading()
  expect_equal(read_state().window_prepared_for_close, false, "window_prepared_for_close")
  start_a_recording(world)
  expect_equal(world.start_requests, 1, "start requests")
end)

test("an OBS without LuaJIT's ffi module is left working, its window not prepared", function()
  run_in_duotapes_obs_unit()
  package.loaded.ffi = nil
  package.preload.ffi = function()
    error("module 'ffi' not found")
  end
  local world = load_script()
  world.finish_loading()
  expect_equal(read_state().window_prepared_for_close, false, "window_prepared_for_close")
  start_a_recording(world)
  expect_equal(world.start_requests, 1, "start requests")
end)

-- Last: its state.json is left for the Python side to read.
test("a command written by duotape's backend is carried out", function()
  run_in_duotapes_obs_unit()
  local world = load_script()
  offer_main_window_handle(world, NON_NULL_WINDOW_HANDLE)
  world.finish_loading()
  now_s = tonumber(read_text(backend_heartbeat_path)) + 1
  write_control_file("heartbeat", read_text(backend_heartbeat_path))
  write_control_file("command.json", read_text(backend_command_path))
  world.tick()
  expect_equal(world.device_by_channel[1], "alsa_output.pci-0000_00_1f.3.analog-stereo.monitor", "desktop audio device")
  expect_equal(world.device_by_channel[3], "alsa_input.usb-Röde_NT-USB-00.mono-fallback", "microphone device")
  expect_equal(read_state().recording, true, "recording")
end)

local failures = 0
for _, current_test in ipairs(tests) do
  for _, name in ipairs(CONTROL_FILE_NAMES) do
    os.remove(control_file(name))
  end
  loaded_world = nil
  unit_environment = {}
  package.loaded.ffi = real_ffi
  package.preload.ffi = real_ffi_preload
  local is_passed, message = pcall(function()
    current_test.run()
    expect_nothing_leaked()
  end)
  if is_passed then
    print("ok      " .. current_test.name)
  else
    failures = failures + 1
    print("FAILED  " .. current_test.name .. ": " .. tostring(message))
  end
end
os.exit(failures == 0 and 0 or 1)
