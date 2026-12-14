frame = {
  sent = {},
  received = nil,
  button_cb = {},
  tap_cb = nil,
  standby_calls = 0,
  bluetooth = {
    send = function(data) table.insert(frame.sent, data) end,
    receive_callback = function(cb) frame.received = cb end,
    receive_buffer_size = function(n) return n end,
    max_length = function() return 511 end,
    is_connected = function() return true end
  },
  button = {
    single = function(cb) frame.button_cb.single = cb end,
    double = function(cb) frame.button_cb.double = cb end
  },
  imu = { tap_callback = function(cb) frame.tap_cb = cb end },
  standby = function(sec)
    frame.standby_calls = frame.standby_calls + 1
    if frame.standby_calls >= 2 then error("interrupted") end
  end
}

function run_main()
  local ok, err = pcall(dofile, "main.lua")
  if not ok and not tostring(err):find("interrupted$") then error(err) end
end
