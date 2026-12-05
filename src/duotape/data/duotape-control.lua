--[[
duotape control script for OBS Studio.

The duotape supervisor controls OBS through three files in $XDG_RUNTIME_DIR/duotape/obs/ (owner-only, never a
network port):

  command.json  written by duotape: {"seq": N, "action": "start" | "stop", "desktop_device": ..., "mic_device": ...}
  state.json    written here:       {"loaded", "seq_handled", "recording", "started_by_duotape", "last_recording",
                                     "error", "written_at", "window_prepared_for_close"}
  heartbeat     written by duotape every 2 s: epoch seconds

Fail-closed: if a recording this script started is still running while the heartbeat is older than 15 s (the
supervisor died), the script stops the recording, so OBS never keeps recording the room unobserved. After a
suspend (a gap between two ticks), the supervisor gets the same 15 s to beat again before that rule applies.

state.json is rewritten every 2 s, so a stale "written_at" tells duotape that OBS itself is gone.

A manual OBS session is left alone: the script acts only on new commands.

In duotape's own OBS unit (marked by DUOTAPE_OBS_UNIT=1 in its environment) and nowhere else, the script also prepares
OBS's hidden window for close once OBS has loaded. OBS started minimized to its tray ignores a close request while its
window has never been shown (obsproject/obs-studio#13494, OBS 32.1 on Wayland). The script asks OBS for that window's
handle, through OBS's documented obs_frontend_get_main_window_handle(), which obslua does not wrap, so it is called
through LuaJIT's FFI. Qt then gives the window its platform window without showing it, and SIGINT closes OBS like
its close button. state.json's "window_prepared_for_close" says whether that call returned a handle. If anything in it
fails, OBS is left as it was, and duotape shows the window from OBS's tray menu before it closes OBS.
--]]

obs = obslua

local POLL_INTERVAL_MS = 250
local HEARTBEAT_STALE_S = 15
local STATE_REFRESH_S = 2
local DESKTOP_AUDIO_CHANNEL = 1
local MIC_AUX_CHANNEL = 3
-- Set in duotape's OBS unit only (obs_backend.py, OBS_UNIT_MARKER_VARIABLE and OBS_UNIT_MARKER_VALUE).
local OBS_UNIT_MARKER_VARIABLE = "DUOTAPE_OBS_UNIT"
local OBS_UNIT_MARKER_VALUE = "1"
-- OBS's frontend call, declared as in obs-frontend-api.h; it gives the main window its platform window.
local MAIN_WINDOW_HANDLE_DECLARATION = "void *obs_frontend_get_main_window_handle(void);"

local control_dir = nil
local last_handled_seq = 0
local started_by_duotape = false
local last_error = ""
local last_state_written_at = 0
local last_tick_at = 0
local heartbeat_grace_until = 0
local window_prepared_for_close = false

local function control_file(name)
  return control_dir .. "/" .. name
end

local function write_state()
  if control_dir == nil then
    return
  end
  local state = obs.obs_data_create()
  obs.obs_data_set_bool(state, "loaded", true)
  obs.obs_data_set_int(state, "seq_handled", last_handled_seq)
  obs.obs_data_set_bool(state, "recording", obs.obs_frontend_recording_active())
  obs.obs_data_set_bool(state, "started_by_duotape", started_by_duotape)
  obs.obs_data_set_string(state, "last_recording", obs.obs_frontend_get_last_recording() or "")
  obs.obs_data_set_string(state, "error", last_error)
  obs.obs_data_set_int(state, "written_at", os.time())
  obs.obs_data_set_bool(state, "window_prepared_for_close", window_prepared_for_close)
  local temporary_path = control_file("state.json.tmp")
  obs.obs_data_save_json(state, temporary_path)
  obs.obs_data_release(state)
  os.rename(temporary_path, control_file("state.json"))
  last_state_written_at = os.time()
end

local function set_audio_device(channel, device_id)
  if device_id == nil or device_id == "" then
    return
  end
  local source = obs.obs_get_output_source(channel)
  if source == nil then
    return
  end
  local settings = obs.obs_data_create()
  obs.obs_data_set_string(settings, "device_id", device_id)
  obs.obs_source_update(source, settings)
  obs.obs_data_release(settings)
  obs.obs_source_release(source)
end

local function read_command()
  local command = obs.obs_data_create_from_json_file(control_file("command.json"))
  if command == nil then
    return nil
  end
  local parsed = {
    seq = obs.obs_data_get_int(command, "seq"),
    action = obs.obs_data_get_string(command, "action"),
    desktop_device = obs.obs_data_get_string(command, "desktop_device"),
    mic_device = obs.obs_data_get_string(command, "mic_device"),
  }
  obs.obs_data_release(command)
  return parsed
end

local function heartbeat_age_s()
  local heartbeat_file = io.open(control_file("heartbeat"), "r")
  if heartbeat_file == nil then
    return math.huge
  end
  local last_beat = heartbeat_file:read("*n")
  heartbeat_file:close()
  if last_beat == nil then
    return math.huge
  end
  return os.time() - last_beat
end

local function handle_new_command()
  local command = read_command()
  if command == nil or command.seq <= last_handled_seq then
    return
  end
  last_handled_seq = command.seq
  last_error = ""
  if command.action == "start" then
    if obs.obs_frontend_recording_active() then
      last_error = "OBS was already recording"
    else
      set_audio_device(DESKTOP_AUDIO_CHANNEL, command.desktop_device)
      set_audio_device(MIC_AUX_CHANNEL, command.mic_device)
      started_by_duotape = true
      obs.obs_frontend_recording_start()
    end
  elseif command.action == "stop" then
    if obs.obs_frontend_recording_active() then
      obs.obs_frontend_recording_stop()
    end
  else
    last_error = "unknown action: " .. command.action
  end
  write_state()
end

local function stop_if_supervisor_lost()
  local is_recording_for_duotape = started_by_duotape and obs.obs_frontend_recording_active()
  local is_in_grace = os.time() < heartbeat_grace_until
  if is_recording_for_duotape and not is_in_grace and heartbeat_age_s() > HEARTBEAT_STALE_S then
    last_error = "supervisor heartbeat lost"
    obs.obs_frontend_recording_stop()
    write_state()
  end
end

local function tick()
  local now = os.time()
  -- A long gap between ticks means the machine was suspended; the supervisor needs a moment to beat again.
  if last_tick_at > 0 and now - last_tick_at > HEARTBEAT_STALE_S then
    heartbeat_grace_until = now + HEARTBEAT_STALE_S
  end
  last_tick_at = now
  handle_new_command()
  stop_if_supervisor_lost()
  if now - last_state_written_at >= STATE_REFRESH_S then
    write_state()
  end
end

local function is_in_duotapes_obs_unit()
  return os.getenv(OBS_UNIT_MARKER_VARIABLE) == OBS_UNIT_MARKER_VALUE
end

-- Ask OBS for its main window's handle, which gives the never-shown window its platform window, so that SIGINT closes
-- OBS while the window stays hidden. Return whether OBS returned a handle. Any error (no FFI, no such function in this
-- OBS) is caught, and OBS is left as it was. Call it on OBS's UI thread only: never from the timer, which runs on the
-- graphics thread.
local function prepare_hidden_window_for_close()
  local is_called, main_window_handle = pcall(function()
    local ffi = require("ffi")
    ffi.cdef(MAIN_WINDOW_HANDLE_DECLARATION)
    return ffi.C.obs_frontend_get_main_window_handle()
  end)
  -- A NULL pointer compares equal to nil.
  return is_called and main_window_handle ~= nil
end

local function on_frontend_event(event)
  if event == obs.OBS_FRONTEND_EVENT_RECORDING_STOPPED then
    started_by_duotape = false
    write_state()
  elseif event == obs.OBS_FRONTEND_EVENT_RECORDING_STARTED then
    write_state()
  elseif event == obs.OBS_FRONTEND_EVENT_FINISHED_LOADING and is_in_duotapes_obs_unit() then
    -- OBS sends this on its UI thread, once its main window is built.
    window_prepared_for_close = prepare_hidden_window_for_close()
    write_state()
  end
end

function script_description()
  return "duotape control: lets the duotape recorder start and stop recordings through private files "
    .. "in $XDG_RUNTIME_DIR/duotape/obs (no network port)."
end

function script_load(_settings)
  local runtime_dir = os.getenv("XDG_RUNTIME_DIR")
  if runtime_dir == nil or runtime_dir == "" then
    return
  end
  control_dir = runtime_dir .. "/duotape/obs"
  -- Commands written before this OBS started belong to an earlier session; never act on them.
  local stale_command = read_command()
  if stale_command ~= nil then
    last_handled_seq = stale_command.seq
  end
  obs.obs_frontend_add_event_callback(on_frontend_event)
  obs.timer_add(tick, POLL_INTERVAL_MS)
  write_state()
end

function script_unload()
  obs.timer_remove(tick)
end
