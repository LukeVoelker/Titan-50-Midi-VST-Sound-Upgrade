-- ~/.config/wireplumber/main.lua.d/51-soundjam.lua   (WirePlumber 0.4.x - Debian 12 / Ubuntu 22.04-24.04)
--
-- 1. Never suspend audio devices: a suspended sink needs ~100 ms to wake up,
--    which would swallow the first hit after a pause.
-- 2. Smaller ALSA headroom on the USB devices for lower latency. If you hear
--    crackles raise api.alsa.headroom (e.g. 256) or remove the line.
alsa_monitor.rules = alsa_monitor.rules or {}

table.insert(alsa_monitor.rules, {
  matches = {
    { { "node.name", "matches", "alsa_output.*" } },
    { { "node.name", "matches", "alsa_input.*" } },
  },
  apply_properties = {
    ["session.suspend-timeout-seconds"] = 0,
    ["node.pause-on-idle"] = false,
  },
})

table.insert(alsa_monitor.rules, {
  matches = {
    { { "node.name", "matches", "alsa_output.usb-*" } },
  },
  apply_properties = {
    ["api.alsa.headroom"] = 128,
    ["api.alsa.period-size"] = 128,
    ["api.alsa.period-num"] = 4,
  },
})

-- the capture side keeps the device's whole ring buffer (four periods overran on a late wake-up = chopping)
table.insert(alsa_monitor.rules, {
  matches = {
    { { "node.name", "matches", "alsa_input.usb-*" } },
  },
  apply_properties = {
    ["api.alsa.headroom"] = 128,
    ["api.alsa.period-size"] = 128,
  },
})

-- 3. USB outputs never become the default output: the jacks built into the USB
--    input interfaces sit inside the box; the NUC's own card (about 1000) wins.
table.insert(alsa_monitor.rules, {
  matches = {
    { { "node.name", "matches", "alsa_output.usb-*" } },
  },
  apply_properties = {
    ["priority.session"] = 500,
  },
})
