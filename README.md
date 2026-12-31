# SoundJam

A standalone Linux instrument brain for an Intel NUC with a 5-inch 800x480 touch panel.
It boots straight into a touch UI, plays a **Simmons Titan 50** (USB MIDI + USB audio)
through open-source drum kits, doubles as a **keyboard sound module** for any USB MIDI
keyboard, and runs **guitar pedal / amp chains** from a USB guitar interface.

```
 Titan 50 / MIDI keyboard ──USB MIDI──┐                              ┌── Titan 50 USB audio
                                      ▼                              │   (or NUC 3.5 mm jack)
  ┌─ SoundJam ───────────────────────────────────────────────────────┐  │
  │  midi_router.py  ──► SoundJam_MIDI_Out ─┐                        │  │
  │  (remap, velocity,   (virtual port)   ▼                        │  │
  │   hi-hat, choke)           ┌─ one engine at a time ─┐  ┌─ fx ─┐│  │
  │  engine_manager.py ──────► │ sfizz | DrumGizmo |    │─►│Carla ││──┘
  │  (kill & swap, pw-link)    │ FluidSynth | Carla     │  │ rack ││
  │  main.py  (PySide6 touch UI, 800x480)               │  └──────┘│
  └────────────────────────────┴────────────────────────┴──────────┘
  guitar interface ──USB audio──► carla-rack pedal chain ─────────────┘
```

* **Drums**: SFZ kits (sfizz), DrumGizmo kits with disk streaming, GM soundfont kits,
  LV2/VST2/VST3/CLAP drum plugins (Carla, Windows VSTs through yabridge).
* **Keys**: GM piano/organ/strings/synth presets from the bundled soundfont (no downloads),
  SFZ instruments (Salamander piano, Rhodes…), LV2 synths (setBfree, ZynAddSubFX, amsynth, Helm…).
* **Guitar**: pedal/amp/cab/reverb chains built from Guitarix, Calf, Dragonfly LV2 plugins.
* **Master FX** on everything: an **Echo** slot (tape, digital, slapback, ping-pong; time / feedback / mix)
  into a **Reverb** slot (spring, room, plate, hall, cathedral, ambience; decay / size / mix), both editable
  from the FX page and hot-swapped while you play. A preset can still carry its own `"fx"` chain.
* **Touch calibration** wizard on first start (four targets, keep-or-revert safety timer), re-runnable from
  Settings; the result is written to a udev rule so it survives reboots.
* Presets that need a download show as "not downloaded" with the command to fetch them, instead of failing.
* Grid or **list view** of each library with move up / move down to organise sounds; the order is saved.
* Output is fixed on the NUC's 3.5 mm jack (changeable in `settings.json` or Settings if you ever need the Titan's USB audio).
* **Mellotron** tapes (free Plogue sforzatron / Taijiguy M400 library) and **Omnichord** voices
  (synthesised with sfizz oscillators, or your own samples via `soundjam sfz <folder>`).
* **Boot splash** with the SoundJam logo and a loading bar (Plymouth at boot, in-app while audio starts),
  plus a **startup song**: `app/assets/startup.m4a` (or `.mp3`/`.wav`/`.flac`/`.ogg`, or
  `~/.config/soundjam/startup.*`) plays through the Titan while the splash loads and stops a moment after
  the first preset is ready (m4a/aac clips are converted to flac by setup.sh / ffmpeg).
* One sampler process at a time (4 GB RAM): switching kills the old engine cleanly first.
  Presets that share the same engine file (e.g. two GM programs) hot-swap without a reload.
* Live drum visualiser (pad hits + velocity + hi-hat pedal), piano visualiser, chain view.
* MIDI monitor with tap-to-remap pads, saved straight into `kits.json`.
* Survives USB re-plugs: MIDI inputs are re-opened, audio links re-patched, crashed engines restarted.

![SoundJam splash](docs/screenshots/splash.png)
![Drums](docs/screenshots/drums.png) ![Keys](docs/screenshots/keys.png)
![Master FX](docs/screenshots/fx.png) ![Monitor](docs/screenshots/monitor.png)

## Hardware notes (drivers)

| Device | Linux driver | Download needed? |
|---|---|---|
| Titan 50 USB MIDI + audio | kernel `snd-usb-audio` (class compliant) | no |
| USB guitar interface ("no driver needed" on Windows) | kernel `snd-usb-audio` | no |
| XIITA 5" HDMI + USB touch panel | kernel `hid-multitouch` / `usbhid` | no |

"No driver needed" on the box means *USB class compliant*, which is exactly what the
Linux kernel supports out of the box. Run `soundjam hw` over SSH to see what was detected.
If touches are mirrored or rotated, uncomment one line in
`/etc/udev/rules.d/99-soundjam-touch.rules`. If the panel shows no picture at boot
(bad EDID), re-run `sudo ./setup.sh --skip-apt --video-mode 800x480@60`.

## Install (Debian 12 / Ubuntu Server 22.04+)

```bash
sudo apt install git
git clone <this repo> SoundJam && cd SoundJam
sudo ./setup.sh                      # add --x11 for Openbox instead of Cage
sudo reboot
```

`setup.sh` installs PipeWire (+JACK shim, WirePlumber), the engines, Carla and the LV2
plugin collections, PySide6, Cage, real-time limits, the CPU governor service, earlyoom,
kernel tuning (`threadirqs`, USB autosuspend off, quiet 1-second boot), generates the
effect/guitar chains from the installed plugins, and enables `soundjam-kiosk.service`.
Everything is idempotent; re-run it after a `git pull` (or use `soundjam update`).

Out of the box, **GM Studio Kit** and all **Keys** presets work with no downloads
(FluidR3 GM soundfont). Free sample libraries:

```bash
soundjam kits --drums        # Salamander Drumkit (SFZ, 350 MB)
soundjam kits --drumgizmo    # DRSKit 2.1 (DrumGizmo, 2.5 GB)
soundjam kits --piano        # Salamander Grand Piano (SFZ, 1.3 GB)
soundjam kits --rhodes       # jRhodes3c (SFZ, 200 MB)
soundjam kits --mellotron    # Plogue sforzatron Mellotron tapes (SFZ+FLAC, 140 MB)
```

Any folder of samples becomes an instrument: `soundjam sfz ~/instruments/my-omnichord` reads the
pitch from file names (C3.wav, F#4.flac, rr1/rr2 round robins, pp/mf/ff layers) and writes an SFZ;
`soundjam ds2sfz <folder>` converts Decent Sampler / Pianobook libraries.

More SFZ instruments: <https://sfzinstruments.github.io> (clone into `~/instruments`,
add a preset with `"engine": "sfizz"`). More DrumGizmo kits: <https://drumgizmo.org/wiki/doku.php?id=kits>.

## Using it

* Top bar: **Drums / Keys / Guitar** library switch, status, RAM, CPU, latency.
* Tap a preset: it loads (spinner), turns green when playing. Errors show in a red banner
  with the engine's actual error line.
* Bottom bar: volume − / slider / +, **FX** (echo + reverb), **Monitor**, **⚙ Settings**,
  **⏻** (shutdown / reboot with confirmation). **Restart Audio** (panic: restarts PipeWire and
  reloads the preset) and **Calibrate touch** live in Settings.
* Monitor: last MIDI events (note, velocity, remapped output), **Map a pad** (hit a pad, use
  − / + to pick what it should play, **Save**), engine log, test note.
* Settings: audio output, MIDI input (all devices merged by default), latency 64 / 128 / 256
  samples, auto-load last preset, cursor, visualiser; Carla presets get **Save plugin state**.

Maintenance over SSH: `soundjam status | logs | restart | hw | chains | kits | test | edit`.
Press Ctrl+Alt+F2 on an attached keyboard for a console (Cage allows VT switching).

## Presets: `~/.config/soundjam/kits.json`

Three lists: `kits` (Drums), `keys` (Keys), `guitar` (Guitar). After editing, tap
Settings → **Reload kits.json**.

```jsonc
{
  "name": "Salamander Kit",
  "engine": "sfizz",                         // sfizz | drumgizmo | fluidsynth | carla | carla-rack | custom
  "path": "~/drumkits/salamander*/*.sfz",    // wildcards allowed, first match wins
  "fx": "hall-reverb",                       // optional effects chain after the engine
  "midi_map": {
    "notes": {"38": 40},                     // input note -> output note
    "force_channel": 10,                     // 1-16
    "transpose": 0,                          // semitones (keys)
    "program": 4, "bank": 0,                 // sound selection sent after loading (GM)
    "velocity": {"curve": "soft"},           // linear | soft | hard | fixed, gain, min, max
    "hihat": {"cc": 4, "mode": "cc"},        // cc: forward pedal CC; notes: pick closed/half/open note
    "choke": {"mode": "noteoff"}             // passthrough | noteoff | note | drop
  }
}
```

Engine specifics:

| engine | path | notes |
|---|---|---|
| `sfizz` | `.sfz` | `"sfizz": {"preload_size": 8192, "num_voices": 64}` |
| `drumgizmo` | drumkit `.xml` | midimap auto-detected next to it (`"midimap"` to override); disk streaming on, `"drumgizmo": {"limit": "768M"}` caps RAM; multi-channel kits are summed to stereo (L/R pairs detected by name) |
| `fluidsynth` | `.sf2` | `"fluidsynth": {"gain": 0.8, "polyphony": 64}`; drums need `force_channel: 10` |
| `carla` | LV2 URI, `.so` (VST2), `.vst3`, `.clap` | `"plugin_format"` if the guess is wrong; `"arch": "win64"` with KXStudio's Wine bridges; plugin state saved as `~/.config/soundjam/carla/<id>/SoundJam_Sampler.carxs` (Settings → Save plugin state, or edit the state with the plugin UI: Settings → Show plugin UI on X11) |
| `carla` + `"carla_state"` | same | initial plugin state written as `<id>/SoundJam_Sampler.carxs` before the first start: `{"juce_params": {"mode": 2}}` (JUCE plugins, parameters by id), `{"chunk_xml": ...}` (raw state XML) or `{"params": {"0": 2.0}}` (Carla parameter index). Written only when no saved state exists; Settings → Reset plugin state deletes it |
| `carla-rack` | chain name or `.carxp` | a whole plugin chain; add `"audio_in": "guitar"` to feed it from the interface |
| `custom` | – | `"command": ["drumkv1_jack", "~/kits/x.drumkv1"]` — any JACK program |

Windows VSTs: install yabridge, `yabridgectl add ~/.wine/drive_c/...`, then point a `carla`
preset at `~/.vst3/yabridge/Plugin.vst3` (or the `.so` for VST2).

### Omni-84: the sampled Omnichord (vendor plugin)

Dehli Musikk's **Omni-84** (free / pay what you want, <https://store.dehlimusikk.no/l/omni-84>) is the
real Suzuki Omnichord OM-84, sampled: 84 chords, SonicStrings strum plate, keyboard, bass and the
rhythm box, with its "Space" spring/tape convolution. It ships as a native Linux VST3 plus a 135 MB
sample pack and a per-user `install.sh`. SoundJam runs it headless through Carla:

1. Copy the downloaded `Omni-84-2.2.0/` folder (or zip) into `vendor/` of the source tree before
   `setup.sh` (it is installed automatically), or later: `soundjam kits --omni84 [/path/to/folder]`
   (also searches `~/Downloads`, `/media/*`, `/mnt/*`). See `vendor/README.md`.
2. Presets appear in **Keys**: *Omni-84 Chords*, *Chords (Looped)*, *SonicStrings*, *AutoStrum*,
   *Keyboard*, *Bass*; and in **Drums**: *Omni-84 Rhythm Box* (Titan pads mapped to its kick / snare /
   hi-hat / clave keys).

How the plugin's own "choose a preset" screen is avoided: each preset carries
`"carla_state": {"juce_params": {"mode": N}}`; SoundJam writes that as the plugin's start-up state
(`~/.config/soundjam/carla/<preset>/SoundJam_Sampler.carxs`) before Carla loads it, and the plugin
restores the mode without a window. Mode numbers follow the plugin's own order: 0 Bass, 1 Chords
(Looped), 2 Chords, 3 Drums, 4 Keyboard, 5 SonicStrings (AutoStrum), 6 SonicStrings.

Key layout (MIDI note numbers; the plugin's docs call note 36 "C1"):

| mode | keys |
|---|---|
| Chords / Chords (Looped) | 36-47 major, 48-59 minor, 60-71 7th, 72-83 minor 7th, 84-95 major 7th, 96-107 diminished, 108-119 augmented (root = key) |
| SonicStrings | 60 one-note strum voices across the keyboard; sustain pedal holds |
| AutoStrum | chord keys as above select the chord; **A (33) strums up, B (35) strums down**; mod wheel = strum speed. The preset is transposed down an octave so a 61-key board's lowest A/B strum |
| Keyboard | 32 keyboard voices; the original is monophonic |
| Bass | 24-42; transposed down an octave in the preset so it sits under your left hand |
| Drums (Rhythm Box) | 36-42 kick, 43-48 snare, 49-54 hi-hat, 55-57 clave |

If a preset ever comes up silent: Settings → *Show plugin UI* (X11 session) lets you pick the mode in
the plugin's window, *Save plugin state* keeps it, *Reset plugin state* goes back to the generated one.
Everything else (echo/reverb master FX, chord display, list view) works as with any other keys sound.

### Your own sample libraries: `soundjam import`

Pianobook, Kontakt-only and Logic (EXS24) libraries are just folders of WAV files with the
instrument encoded in the names. `soundjam import <folder>` turns a whole folder of them into
presets without Kontakt or Logic:

```
soundjam import "/mnt/usb/Audio Plugins"      # copies into ~/drumkits + ~/instruments, writes SFZ, adds presets
scripts/import-library.py DIR --list          # dry run
scripts/import-library.py DIR --out /tmp/x --no-kits   # SFZ only, samples stay put
```

| library layout | what it becomes |
|---|---|
| `.dspreset` (Decent Sampler) | converted with `ds2sfz` |
| `.sfz` | used as is |
| drum kit: `Kick f RR1.wav`, `CassetteDrums_Snare_L3_RR2.wav`, `Overhead Mic/Hat (OH)/RR2/Hat mf RR2.wav` | GM-mapped kit (kick 36, snare 38, cross-stick 37, hats 42/44/46 with pedal choke, toms 50-41, crashes 49/57, ride 51/53/59, splash 55); dynamics become velocity layers, RR alternate, mic folders are layered, hi-hat openness levels follow the pedal CC4 |
| pitched: `Steinway_C#4_Dyn2_RR1.wav`, `A#2-mf.wav`, `TB_Op1_Antartide_C3_FRK.wav` | multisample with velocity layers / round robins; `*Release*` files become release samples; several instruments in one folder are split (Arctic Pad: Digitone Fjord / Op1 Antartide); names with pad/drone/texture loop |
| anything else | one sample per key from C2 |

Duplicate sample folders (`__Samples NO NR`) and duplicate library copies are skipped. On the NUC
put the folders into `vendor/libraries/` before `setup.sh`, or plug in the USB stick and run
`soundjam import`. Presets that are listed but not imported yet show "↓ not downloaded: soundjam
import ...".

### Guitar: TONE3000 NAM amps, and Decent Sampler

**TONE3000** (free, <https://www.tone3000.com>) is a Neural Amp Modeler player with thousands of
captured amps and nine factory rigs; its Linux build installs through `vendor/` (`soundjam kits
--tone3000`). The guitar preset *TONE3000 NAM Rig* runs it as an LV2 plugin fed from the guitar
interface, with the master echo/reverb after it. First time: Settings → *Show plugin UI*, pick a rig,
*Save plugin state*; from then on it loads that rig headless. (Its rig files are JUCE binary
`.t3kpreset` blobs; once one saved state exists on the NUC the other factory rigs can be generated
as presets from it.)

**Decent Sampler** (free, VST3/CLAP, plays every Pianobook `.dspreset` library and the Decent
Sampler edition of Omni-84) installs the same way (`soundjam kits --decentsampler`). The keys preset
*Decent Sampler* needs its window once to open a library (*Show plugin UI*, then *Save plugin
state*). For headless use prefer `soundjam import`, which converts `.dspreset` libraries to SFZ.

### Chains (effects + guitar rigs)

`scripts/make-chains.py` (run by setup, or `soundjam chains`) writes Carla rack projects to
`~/.config/soundjam/chains/` from whatever LV2 plugins are installed:
`hall-reverb`, `plate-reverb`, `chorus-delay`, `compressor`, `studio-glue`,
`guitar-clean`, `guitar-clean-chorus`, `guitar-crunch`, `guitar-lead`, `guitar-tremolo`, `bass-di`.
Use them as `"fx": "<name>"` on any preset or as `"path"` of a `carla-rack` guitar preset.

To design your own rig: on any Linux desktop run `carla-rack`, add/tweak plugins, save as
`my-rig.carxp`, copy it to `~/chains/` on the NUC and reference it. Headless `carla-rack -n`
loads it at boot with all parameters.

## Latency

Default 128 samples @ 48 kHz (2.7 ms per period); 64 (1.3 ms) is selectable in Settings
and restarts the engine. SoundJam pins the PipeWire quantum (`clock.force-quantum`), sets
`PIPEWIRE_LATENCY` for every engine, keeps devices from suspending, uses 3×128 USB periods,
`threadirqs`, the performance governor and real-time limits. If you hear crackles at 64,
go back to 128 or raise `api.alsa.headroom` in `~/.config/wireplumber/main.lua.d/51-soundjam.lua`.

## Architecture

| file | role |
|---|---|
| `app/main.py` | PySide6 kiosk UI, scales from an 800x480 design; `--windowed`, `--demo`, `--size WxH`, `--screenshot` |
| `app/midi_router.py` | python-rtmidi; virtual `SoundJam_MIDI_Out`; merges all hardware inputs; per-preset remap, velocity curve, hi-hat CC4 logic, chokes, transpose, program change; monitor ring buffer |
| `app/engine_manager.py` | spawns engine (+fx), waits for its PipeWire ports by PID, `pw-link` patching (MIDI, audio in, engine→fx→sink), SIGTERM→SIGKILL kill & swap, crash auto-restart (3/min), hot-plug relink, hot-swap of same-engine presets |
| `app/pipewire.py` | `pw-dump` graph model, `pw-link`, `wpctl` volume/default sink, `pw-metadata` quantum, stack restart |
| `app/visualizer.py` | 3D-ish drum kit / piano keys with chord names / chain blocks |
| `app/fxchain.py` | master FX builder: echo + reverb slots -> Carla rack project with parameters by LV2 symbol |
| `app/calibration.py` | touch calibration math + wizard (libinput matrix via the `soundjam-touchcal` root helper) |
| `app/theory.py` | note names and chord recognition |
| `app/config.py` | settings + kits.json loading, chain lookup |
| `kiosk/` | `soundjam-kiosk` launcher (Cage or Openbox), `run-app.sh`, X11 files |
| `systemd/` | `soundjam-kiosk.service` (system unit with `PAMName=login` on tty1 – a user unit cannot own the seat), CPU governor unit |
| `config/` | PipeWire/WirePlumber drop-ins, limits, sysctl, udev touch template, earlyoom, polkit |
| `scripts/` | `make-chains.py`, `get-kits.sh`, `hw-check.sh`, `run-tests.sh`, `soundjam` helper |
| `tests/` | unit tests, performance checks and an end-to-end simulation (`tests/sim/`: fake `pw-dump`/`pw-link`/`wpctl` + fake engines) |

Run the UI on any desktop without hardware: `SOUNDJAM_DEMO=1 python3 app/main.py --windowed`.
Run it against the simulator: `SOUNDJAM_SIM_STATE=/tmp/s.json SOUNDJAM_SIM_TOOLS=tests/sim/pwsim.py SOUNDJAM_SIM_ENGINES=tests/sim/fake_engine.py python3 app/main.py --windowed`.

## Troubleshooting

| symptom | check |
|---|---|
| preset fails with "not installed" | `soundjam hw` lists missing engines; `sudo apt install <name>` |
| "Titan 50 USB audio not found - using …" | the Titan was off at boot; it is re-linked automatically when it appears |
| no sound but everything green | volume slider / mute; `Out:` button points at the right device; `soundjam hw` |
| crackles | latency 128/256; `api.alsa.headroom`; USB 3 port instead of a hub |
| plugin UI pops over the kiosk | only happens with Settings → Show plugin UI; restart the preset to hide it |
| DrumGizmo kit too loud / clipping | the multi-channel sum is hot: lower the volume slider or set `"audio_out": {"left": ["AmbL","OHL","Snare_top"], "right": ["AmbR","OHR","Snare_top"]}` to pick channels |
| want a shell | Ctrl+Alt+F2 (keyboard) or SSH; `soundjam logs` |
