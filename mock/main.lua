-- Duvi Lua app for Brilliant Labs Halo.
-- Runs on Halo's stock Zephyr firmware using the existing Lua service.
-- Wire format is defined in duvi_eyewear_protocol_v1.md section 3.

local device = {
  version = 1,
  seq = 0,
  mode = "idle",   -- idle | mic | play | capture
  photo = nil
}

frame.bluetooth.receive_buffer_size(16384)

local function next_seq()
  device.seq = (device.seq + 1) % 65536
  return device.seq
end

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

-- Build a Duvi frame. The firmware adds the 0x01 data marker itself.
local function frame_bytes(kind, acked_seq, payload)
  payload = payload or ""
  local header = string.char(
    1,                       -- Duvi protocol version, NOT the Lua marker
    kind,
    acked_seq % 256,
    math.floor(acked_seq / 256) % 256,
    #payload % 256,
    math.floor(#payload / 256) % 256
  )
  local body = header .. payload
  local crc = crc16(body)
  return body .. string.char(crc % 256, math.floor(crc / 256) % 256)
end

local function reply(kind, acked_seq, payload)
  frame.bluetooth.send(frame_bytes(kind, acked_seq or 0, payload))
end

-- Host -> device: one 0x01-marked write = one callback with the payload only.
frame.bluetooth.receive_callback(function(data)
  if #data < 8 then return end
  local ver, kind = string.byte(data, 1), string.byte(data, 2)
  if ver ~= device.version then
    reply(0x04, 0, string.char(0x01) .. "unsupported version")
    return
  end
  local seq = string.byte(data, 3) + string.byte(data, 4) * 256
  local len = string.byte(data, 5) + string.byte(data, 6) * 256
  if #data < 6 + len + 2 then return end
  local body = data:sub(1, 6 + len)
  local want = string.byte(data, 7 + len) + string.byte(data, 8 + len) * 256
  if crc16(body) ~= want then
    reply(0x04, seq, string.char(0x02) .. "bad CRC")
    return
  end
  local payload = data:sub(7, 6 + len)

  if kind == 0x01 then            -- HELLO
    reply(0x02, seq, string.char(device.version) .. payload)
  elseif kind == 0x10 then        -- START_MIC
    device.mode = "mic"
    reply(0x03, seq, "")
  elseif kind == 0x11 then        -- STOP_MIC
    device.mode = "idle"
    reply(0x03, seq, "")
  elseif kind == 0x20 then        -- PLAY_START
    device.mode = "play"
    reply(0x03, seq, "")
  elseif kind == 0x22 or kind == 0x23 then  -- PLAY_STOP / PLAY_CLEAR
    device.mode = "idle"
    reply(0x03, seq, "")
  elseif kind == 0x30 then        -- CAPTURE
    device.mode = "capture"
    reply(0x03, seq, "")
  elseif kind == 0x50 then        -- PING
    reply(0x51, seq, payload)
  else
    reply(0x04, seq, string.char(0x04) .. "unknown type")
  end
end)

frame.button.single(function() reply(0x40, 0, "single") end)
frame.button.double(function() reply(0x40, 0, "double") end)
frame.imu.tap_callback(function(kind) reply(0x41, 0, kind) end)

-- Stay alive. standby() keeps the BLE link up and suspends the VM.
-- A Ctrl+C (0x03) from the host raises "interrupted"; re-raise it so
-- the REPL gets control instead of the script silently continuing.
while true do
  local ok, err = pcall(frame.standby, 15)
  if not ok and type(err) == "string" and err:find("interrupted$") then
    error(err, 0)
  end
end
