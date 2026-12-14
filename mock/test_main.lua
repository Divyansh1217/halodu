dofile("lua_frame_stub.lua")

local function crc16(data)
  local crc = 0xFFFF
  for i = 1, #data do
    local b = string.byte(data, i)
    crc = crc ~ (b * 256)
    for _ = 1, 8 do
      if (crc & 0x8000) ~= 0 then
        crc = ((crc << 1) ~ 0x1021) & 0xFFFF
      else
        crc = (crc << 1) & 0xFFFF
      end
    end
  end
  return crc
end

local function mk(kind, seq, payload)
  payload = payload or ""
  local header = string.char(
    1,
    kind,
    seq % 256,
    math.floor(seq / 256) % 256,
    #payload % 256,
    math.floor(#payload / 256) % 256
  )
  local body = header .. payload
  local crc = crc16(body)
  return body .. string.char(crc % 256, math.floor(crc / 256) % 256)
end

run_main()

assert(frame.received ~= nil, "receive callback was not registered")
assert(frame.button_cb.single ~= nil, "button single callback missing")
assert(frame.button_cb.double ~= nil, "button double callback missing")
assert(frame.tap_cb ~= nil, "tap callback missing")

frame.received(mk(0x01, 1, ""))
assert(#frame.sent >= 1, "no frame emitted for HELLO")
assert(string.byte(frame.sent[1], 2) == 0x02, "HELLO did not produce HELLO_ACK")

frame.received(mk(0x10, 2, ""))
assert(#frame.sent >= 2, "no frame emitted for START_MIC")
assert(string.byte(frame.sent[2], 2) == 0x03, "START_MIC did not produce ACK")

frame.button_cb.single()
assert(string.byte(frame.sent[3], 2) == 0x40, "button single did not produce EVENT_BUTTON")

frame.tap_cb("double")
assert(string.byte(frame.sent[4], 2) == 0x41, "double tap did not produce EVENT_TAP")

frame.received(mk(0x10, 3, ""):sub(1, -2) .. string.char(0, 0))
assert(string.byte(frame.sent[5], 2) == 0x04, "bad CRC did not produce ERROR")

for i, f in ipairs(frame.sent) do
  assert(#f <= 511, "frame " .. i .. " exceeds BLE MTU")
end

print("ALL LUA TESTS PASSED")
