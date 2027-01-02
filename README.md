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
* **Guitar**: pedal/amp/cab chains built from Guitarix and Calf LV2 plugins (reverb from the FX page).
* **Master FX** on everything: an **Echo** slot (tape, digital, slapback, ping-pong; time / feedback / mix)
  into a **Reverb** slot (spring, room, plate, hall, cathedral, ambience; decay / size / mix), both editable
  from the FX page and hot-swapped while you play. A preset can still carry its own `"fx"` chain.
* **Touch calibration** wizard on first start (four targets, keep-or-revert safety timer), re-runnable from
  Settings; the result is written to a udev rule so it survives reboots.
* Presets that need a download show as "not downloaded" with the command to fetch them, instead of failing.
* **The SoundJam Library**: four folders on the device (`\\soundjam\SoundJam` from Windows, or a USB stick) -
  drop a sample library, a plugin or NAM captures in and the presets appear by themselves.
* **Settings → Update** pulls the newest version from GitHub, reinstalls and restarts; or `git push nuc main` from the PC.
* **Looper and demo recorder** with metronome and a timing score: record 1-64 bars (or a whole song) from the pads,
  keys, guitar, a USB mic or an interface, layer up to 10 takes one instrument after another, mix them (gain, pan,
  EQ, compressor, echo/reverb sends, two buses, a master), trim, export 24-bit WAV / FLAC with stems; a library of demos.
* **System check** page in Settings: what is broken, what still needs doing, what is fine - with the fix next to it.
* **Favourites**: star any preset; the Titan's kit buttons (MIDI program change) pick them in your order.
* **Tuner** tab, a blinking **MIDI socket** that goes solid when a device is connected, **Wi-Fi** from the panel
  (a Settings row with the network and signal, a chooser, the password on the screen) and signal bars at the top right.
* **Tuner** in the guitar pane and as a tab (SoundJam's own pitch tracker on a capture of the guitar interface).
* Grid or **list view** of each library with move up / move down to organise sounds; the order is saved.
* Output: Settings → *Audio output* - **NUC 3.5 mm jack** (the default), **auto** (the jack when something is plugged into it, else the screen's speakers over HDMI; the sense of the route that is playing decides, checked every few seconds; a jack without sense counts as plugged), **Screen speakers (HDMI)**, **Jack + screen speakers together** (a combined PipeWire output, `config/pipewire/30-soundjam-both.conf`, one block of extra delay on that output), or the Titan 50's USB audio. The System check lists the outputs with their jack sense.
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
![Guitar rig](docs/screenshots/guitar.png) ![Loop](docs/screenshots/loop.png)
![Record](docs/screenshots/record.png) ![Settings](docs/screenshots/settings.png)
![Background job](docs/screenshots/job.png)
![Favourites](docs/screenshots/live.png) ![Tuner](docs/screenshots/tuner.png)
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

## Install on the NUC, step by step

Target: **Ubuntu Server LTS, 24.04 or newer** on the Intel NUC (26.04 is what ubuntu.com offers today and what this was
installed with; Debian 12 has no Carla package, Ubuntu ships Carla 2.5.x with VST3 and a current PipeWire). The install wipes whatever is on the NUC now (PrimeOS, Windows, anything). You need: a monitor
or the XIITA panel on HDMI, a USB keyboard, an Ethernet cable to your router (Wi-Fi works too), a USB stick of 4 GB or
more for the installer, and either a second stick or the network for your sound libraries.

### 1. Make the installer stick (on Windows)
1. Download **Ubuntu Server** (the LTS the page offers) from <https://ubuntu.com/download/server> (one `.iso`, about 3 GB).
2. Download **Rufus** from <https://rufus.ie> (the portable `.exe`, nothing to install). Plug the stick in and start
   Rufus: *Device* = the stick, *Boot selection* → **SELECT** → the Ubuntu `.iso`, *Partition scheme* **MBR**,
   *Target system* **BIOS or UEFI** (boots whichever way the NUC's firmware is set), **START**. Choose
   "Write in ISO Image mode" if asked. Wait for READY, then eject the stick.

### 2. Install Ubuntu (about 10 minutes; keyboard only: arrows, Tab, Enter, Space ticks a box)
1. NUC off. Plug in the stick, the keyboard, the monitor and the Ethernet cable. Power on and tap **F10** until the
   boot menu appears; pick the USB stick (the entry starting with "UEFI:" if there are two). No menu? **F2** → *Boot*
   → enable *UEFI Boot* and *Boot USB Devices First*, save (F10), retry.
2. *Try or Install Ubuntu Server* → language **English** → keyboard **English (US)** → *Type of installation*:
   **Ubuntu Server** (not "minimized") → Done.
3. *Network*: Ethernet already shows an address, Done. Wi-Fi instead: choose the `wl…` device → *Edit Wifi* → pick the
   network, type its password, Done.
4. *Proxy*: leave empty. *Mirror*: leave it. *Storage*: **Use an entire disk**, Done, then **Continue** on the
   "destructive action" warning (this is the step that erases PrimeOS).
5. *Profile*: Your name `Luke` · Your server's name **`soundjam`** · username **`luke`** · a password you will remember.
   (Everything below assumes `luke` and `soundjam`; other names work, substitute them.)
6. *Ubuntu Pro*: Skip for now. *SSH*: tick **Install OpenSSH server**, leave "Import SSH identity" on No.
   *Featured snaps*: tick nothing, Done.
7. Wait for "Install complete!", choose **Reboot Now**, pull the stick out when asked, press Enter.
8. Handy for an appliance: F2 at power-on → *Power* → *After Power Failure* → **Power On**, so the NUC starts
   whenever it gets power.

### 3. Install SoundJam (20-30 minutes, mostly waiting)
Log in at `soundjam login:` with `luke` and your password, then type these lines one at a time (Enter after each;
`sudo` asks for the same password once):

```bash
sudo apt update && sudo apt install -y git
git clone https://github.com/LukeVoelker/Titan-50-Midi-VST-Sound-Upgrade.git SoundJam
cd SoundJam
sudo ./setup.sh
sudo reboot
```

* `git clone` asking for a GitHub username means the repository is private: make it public (GitHub → the
  repository → *Settings* → *General* → *Danger Zone* → *Change visibility*), or use the deploy key under *Updating*.
* `setup.sh` installs the packages, **builds the sfizz sampler from source** (3-10 minutes; neither Ubuntu nor
  Debian packages it), creates the SoundJam Library folder and its network share, enables SSH and prints a summary
  with the addresses. Running it again is always safe.
* If the library stick from step 4 is plugged in while `setup.sh` runs, its folders are copied in right away.

After the reboot connect the XIITA panel (HDMI + USB) and the Titan 50. SoundJam comes up on the panel with the
touch calibration screen; *GM Studio Kit* plays with nothing else installed.

### 4. Put your sounds and plugins on it
`vendor/` in this folder on the PC already holds everything in the right shape: `Drums/`, `Keys/`, `Guitar/` (the NAM
captures) and `Plugins/` (Omni-84, TONE3000, Decent Sampler), about 1.7 GB. Either:

* **USB stick**: copy those four folders onto a stick (straight into its root, or inside a folder called `SoundJam`).
  Plug it into the NUC and tap **Settings → Import from a USB stick** (or run `soundjam usb`). The copy takes a few minutes;
  the presets appear by themselves about a minute after it finishes.
* **From Windows Explorer**: type `\\soundjam\SoundJam` in the address bar (user `luke`, password `soundjam` unless
  you ran setup with `--smb-password`). You see the same four folders: drag the contents of `vendor\Drums` into
  `Drums`, and so on. Same result, no stick.

Adding anything later works the same way, see *The SoundJam Library* below.

### 5. Talk to it from the PC
PowerShell on Windows: `ssh luke@soundjam.local` (same password). Useful there: `soundjam status`, `soundjam logs`,
`soundjam hw` (what Linux sees on USB), `soundjam library --list`, `soundjam update`. If `soundjam.local` does not
resolve, use the address shown bottom right on the Settings page.

## Updating SoundJam

Settings → **Software update** and `soundjam update` in a console are the same program (`soundjam-update`: git pull,
setup.sh, restart). The console shows every line and works when the screen is stuck; the button shows the same
log in its dialog. Both end with the installer's summary; yellow lines there are warnings, not failures: the
System check page lists anything that actually needs doing. One update runs at a time: a second `soundjam update`
started meanwhile says so and leaves (a build in progress would otherwise start over). When the package list has
not changed and everything is still installed, the apt step is skipped, so an update that only changed scripts
takes seconds; `soundjam update --force` runs it all the same.

Changes made on the PC are committed to git and pushed to GitHub. Then, on the device, either:

* **Settings → Update now** on the touch screen (or `soundjam update` over SSH): pulls the newest version, re-runs
  `setup.sh`, restarts the screen. One to three minutes; the sound stops while it restarts. SoundJam checks GitHub
  on its own (shortly after boot, then hourly, and whenever Settings opens): the gear gets a green dot, the button
  reads *Update now (3)* and lists the changes before you confirm. Settings also shows the installed version
  (`build 44 · 56cb8ab · 2026-12-31`, the build number is the commit count). The log is `/var/log/soundjam-update.log`.
* **Push straight from the PC** on the same network, no GitHub involved. Once:
  `git remote add nuc ssh://luke@soundjam.local/home/luke/SoundJam`, then every time: `git push nuc main`.
  The NUC redeploys itself in the background (the checkout accepts pushes with `receive.denyCurrentBranch=updateInstead`
  and a `post-receive` hook, both written by setup.sh).

Private GitHub repository: on the NUC run
`ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519 && cat ~/.ssh/id_ed25519.pub`, add the printed line under GitHub →
repository → *Settings* → *Deploy keys*, then
`git -C ~/SoundJam remote set-url origin git@github.com:LukeVoelker/Titan-50-Midi-VST-Sound-Upgrade.git`.
Update works as above from then on.

## The SoundJam Library: drop a folder in, get a preset

`~/soundjam-library` on the device (shared as `\\soundjam\SoundJam`) holds four folders. The running app watches them
(`app/library.py`; setup and `soundjam library` sweep them too): whatever appears is imported about a minute after the
copy finishes, a message on the screen says what was added, and deleting a folder removes its presets again.

| folder | drop in | you get |
|---|---|---|
| `Drums/` | one folder (or `.zip`) per kit: Kontakt / Logic / Pianobook / plain WAV folders | a GM-mapped SFZ drum kit (kick 36, snare 38, hats with pedal choke…) played by sfizz |
| `Keys/` | one folder (or `.zip`) per instrument: pitched samples, a Decent Sampler library, an SFZ | instrument preset(s) with velocity layers, round robins, release samples |
| `Guitar/` | `.nam` captures (pedals, heads, cabinets) and impulse-response `.wav` files | available to TONE3000: open them from its window (Settings → *Open the plugin window now*), chain them, leave with *Back* |
| `Plugins/` | a Linux plugin folder or zip (vendor `install.sh`, or bare `.vst3` / `.clap` / `.lv2` / `.so`) | installed for SoundJam; presets that need it (Omni-84, TONE3000, Decent Sampler) light up |

Zips are unpacked first, including a zip inside a zip (Pianobook downloads often wrap the kit archive with a demo
video) and Decent Sampler `.dslibrary` containers. A Linux plugin dropped next to the kits (the MT Power Drum Kit
`.vst3`) is installed as a plugin, not read as a library; a kit unzipped loose at the top of `Drums/` (its `.sfz`
and sample folders side by side) is picked up as one kit. sforzando/ARIA banks (Virtuosity Drums: `Programs/`,
`Samples/`) give one preset per playable program (Basic Kit, Full Kit), not one per include file. A second copy of the same samples under another folder name is skipped, and a kit that comes as both an
"EX" and a "GM" mapping keeps the GM one (the Titan speaks GM). Kits that ship their own `.sfz` are used as they
are. Loose files in `Drums/` or `Keys/` are ignored (put them in a folder). Mac/Windows junk
(`__MACOSX`, `.DS_Store`, `Thumbs.db`) is skipped. `soundjam library --list` shows what was imported,
`soundjam library --force` imports everything again after you edited a library by hand.

Behind it, `scripts/import-library.py` (also usable by hand: `soundjam import <folder>`) reads the instrument from the
WAV names, so Kontakt-only and Logic-only libraries play without Kontakt or Logic:

| library layout | what it becomes |
|---|---|
| `.dspreset` (Decent Sampler) | converted with `ds2sfz` |
| `.sfz` | used as is |
| drum kit: `Kick f RR1.wav`, `CassetteDrums_Snare_L3_RR2.wav`, `Overhead Mic/Hat (OH)/RR2/Hat mf RR2.wav` | GM-mapped kit (kick 36, snare 38, cross-stick 37, hats 42/44/46 with pedal choke, toms 50-41, crashes 49/57, ride 51/53/59, splash 55); dynamics become velocity layers, RR alternate, mic folders are layered, hi-hat openness levels follow the pedal CC4 |
| pitched: `Steinway_C#4_Dyn2_RR1.wav`, `A#2-mf.wav`, `TB_Op1_Antartide_C3_FRK.wav` | multisample with velocity layers / round robins; `*Release*` files become release samples; several instruments in one folder are split (Arctic Pad: Digitone Fjord / Op1 Antartide); names with pad/drone/texture loop |
| anything else | one sample per key from C2 |

Duplicate sample folders (`__Samples NO NR`) and duplicate library copies are skipped.

### Free kits from the internet

One tap: Settings → **Download free kits and plugins** fetches whatever is still missing (and installs vendor plugins
found in the Library's Plugins folder), in the background, with speed and time left on the Settings row. The
command line does the same:
Out of the box **GM Studio Kit** and all GM **Keys** presets work (FluidR3 soundfont). Bigger free libraries:

```bash
soundjam kits --drums        # Salamander Drumkit (SFZ, 350 MB)
soundjam kits --drumgizmo    # DRSKit 2.1 (DrumGizmo, 2.5 GB)
soundjam kits --piano        # Salamander Grand Piano (SFZ, 1.3 GB)
soundjam kits --rhodes       # jRhodes3c (SFZ, 200 MB)
soundjam kits --mellotron    # Plogue sforzatron Mellotron tapes (SFZ+FLAC, 140 MB)
```

More SFZ instruments: <https://sfzinstruments.github.io> (drop the folder into `Keys/`). More DrumGizmo kits:
<https://drumgizmo.org/wiki/doku.php?id=kits>.

## Using it

* A drum kit plays from the **keyboard** too: Settings → *Keyboard plays drums* gives every octave the same simple
  layout (C kick, D snare, E closed hat, F open hat, G A B toms, black keys clap / rim / crash / ride / bell), or the
  General MIDI notes as sent. Drum controllers (the Titan) are never remapped by this.
* Top bar: **Drums / Keys / Guitar** library switch, **Tuner**, the MIDI socket (blinks while no device is connected,
  solid when one is; a tap names the devices), what is playing, RAM, CPU and the CPU temperature (green, yellow from
  72 °C, red from 85 °C, from whatever sensor the machine has), and the **Wi-Fi bars** at the far right (four bars by
  strength, a plug when wired; a tap opens the Wi-Fi chooser). The MIDI input is under Settings → MIDI input (and the
  MIDI monitor).
* Tap a preset: it loads (spinner), turns green when playing. Errors show in a red banner
  with the engine's actual error line.
* Bottom bar: volume − / slider / + and the pages as tabs: **Kits** (home), **FX** (echo + reverb), **Loop**,
  **Record**, **⚙ Settings**, and the power button (shutdown / reboot with confirmation). The lit tab is the page
  on screen; while a take runs, the Loop or Record tab shows ● or ▶ from any page.
* Settings is a list of rows, the value on the right, a tap changes it: audio output, MIDI input (all devices merged
  by default), block size per instrument (Drums / Keys / Guitar, 64 to 1024 samples; auto = a safe size for this CPU), master effects, load the last preset at start, kit picture, mouse pointer,
  plugin windows (see below), **Restart audio** (panic: restarts PipeWire
  and reloads the preset); on the right software update, **System check**, Library (rescan, network path), **Import
  from a USB stick**, **Download free kits and plugins** (everything a preset still misses: Salamander, DRSKit,
  Crocell, the Mellotron tapes, the pianos, plus TONE3000 / Decent Sampler / Omni-84 from the Library's Plugins
  folder; the row says what is missing and how big it is), touch calibration, **MIDI monitor**, reload the
  presets, memory and CPU, the version and IP address.
* Long jobs (download, USB import, update) run in the background: the dialog shows the log, a progress bar with
  speed and time left, **Stop**, and **Close** leaves the job running while you play. The Settings row keeps showing
  its progress, the ⚙ tab carries a white dot, and a toast tells you when it is done. Downloads fetch with several
  connections at once (aria2) and resume where they stopped; the job runs at low CPU and disk priority so the
  instrument keeps its timing.
* MIDI monitor (Settings): last MIDI events (note, velocity, remapped output), **Map a pad** (hit a pad, use
  − / + to pick what it should play, **Save**), engine log, test note.
* Each library tab remembers the sound you last played there: tap **Keys** and your last keys sound loads, tap
  **Drums** and the kit comes back.
* Every − / + button repeats while you hold it and speeds up (tempo, volume, click volume, nudge, pad mapping).

### FX page

Echo and reverb, each with a type and three knobs. The knobs work on the running effects at once; changing a
type reloads the chain without a gap in the sound. The small speaker next to **ECHO** and **REVERB** mutes that
effect (bypassed, its settings kept) and brings it back. Echo feedback up to 100 % repeats forever; 101-120 %
is the wash range, where the echo swamps the dry sound (the delay's loop cannot go above unity, so the wash gets
louder and denser rather than swelling by itself).

### A plugin's own window

Carla presets (TONE3000, Decent Sampler, the AVL drum kits, VST3 / CLAP plugins) have a window of their own.
Settings → **Open the plugin window now** shows it; with **Presets open their plugin window** switched on, every tap
of yours on such a preset opens it (automatic loads never do: start-up, a tab's last sound, MIDI program changes).
The window covers the whole touch screen. On the default Wayland kiosk (Cage) it closes by itself after the time you
pick (2, 5 or 15 minutes) and whatever you changed in it is saved; on the X11 kiosk SoundJam also keeps a bar above
it: **−** and **+** at the top switch to the neighbouring preset of the same library, **Back** at the bottom left
returns to SoundJam. Under Cage there are no plugin windows at all: the kiosk starts the app without an X display there, because
Cage 0.2.1 crashes (an assertion in its XWayland code) as soon as any X window is destroyed, which took the whole
screen down on the NUC more than once, even without a plugin window being asked for. For that reason
the X11 kiosk (openbox) is the default now: an install that never chose a screen system is moved to X11 by the next
update, once. Two safety nets: if the X11 programs are missing the launcher runs Cage anyway, and if the X11 kiosk
crashes six times in a row the crash handler switches back to Cage, restarts, and writes a record of what happened
(`/var/lib/soundjam/last-crash.txt`) that the crash report shows first. `sudo ./setup.sh --skip-apt --x11` or
`--cage` chooses by hand and is kept. After a crash the next start keeps plugin windows closed until you open one
yourself.

Maintenance over SSH: `soundjam status | logs | restart | hw | chains | kits | test | edit`.
Press Ctrl+Alt+F2 on an attached keyboard for a console (Cage allows VT switching).

## Favourites (your live set)

Every preset button has a star corner; tap it (or the ☆ button under the list) and the preset becomes a favourite.
**MIDI program change** picks them hands-free: program 1 is the first favourite, 2 the second, and so on, which is
what the Titan's kit buttons (and a keyboard's program buttons) send. The toast says which number a preset got.
(The separate ★ tab is gone; its place in the top bar is the **Tuner**.)

## Wi-Fi from the panel

Settings → **Wi-Fi** shows the network and its signal; a tap lists the networks in range (strongest first, the joined
one lit, Rescan, Forget), the password is typed on the screen (the keyboard has a `#+=` symbols layer) and the join
runs as a job with its outcome ("Connected to HomeNet", "Wrong password or out of range"). The same from a console:
`soundjam wifi` lists the networks, `soundjam wifi "Network name" "password"` joins one (kept across reboots). The
root helper is `kiosk/soundjam-wifi` (netplan + wpa_supplicant; `iw` for the scan).

## Tuner

Guitar page → **Tuner** in the side panel, or the **Tuner** tab: SoundJam records the guitar interface with
`pw-cat` (one channel, 20 ms blocks) and finds the pitch itself - a normalised autocorrelation on a 4096-sample
window, the earliest clear peak so the fundamental wins over its sub-octaves, ten readings a second - then shows
the note, the cents and the nearest string. It runs next to the playing rig, so you can tune without switching
anything. (The first version hosted the x42 Tuna plugin in jalv; jalv's console build only prints while a plugin
window is open, so it never worked on the kiosk.)

## Short names, everywhere

The lists and the top bar show every preset as one or two words (`config.short_title`: a curated list for the
built-in presets, else the name without brackets, prefixes and filler words, cut to two); the full name stays in
kits.json, in dialogs and in the logs. Two presets that would share a short name get one word of their full name
back. The capture presets are named after the gear itself ("SD-1", "Texas Flood", "Bright Thick").

## Looper, layers and the demo recorder

**Record page takes play back the moment they end.** An open-ended take (the Record page, unlike a loop layer of a
fixed length) is written to disk as it is recorded and, since 2027-01-02, mirrored in RAM at the same time (up to
twenty minutes a take); when it ends the engine plays it from that mirror at once, and every later take stacks on
top while the earlier ones play, the way layered voice memos work. Before this the finished take was saved and
listed but never loaded for playback until the piece was opened again. While a piece has layers its bars, tempo and signature are fixed (the layers were cut to them); the Settings
dialog greys those buttons out and says so in its header, and *New* starts a fresh piece. The metronome's sound is in the page's
*Settings* dialog under *Click*: the *Tone* button cycles woodblock, claves, cowbell, hi-hat, clap, triangle and
sticks (heard as you tap), and − / + set its volume; the count-in length and whether the click plays while
recording and while the loop plays are next to it. The click is a small FluidSynth of its own (16 voices, no
reverb or chorus, samples loaded on demand). Position reports from the recorder run 25 times a second.


Two tabs on the bottom bar, laid out like a pedal looper: one big button that says what it does next, a bar and the
time, and everything else behind **Settings** and **Mix**.

* **Loop**: a fixed number of bars that repeats. Record a take, it plays; switch to Keys and record on top; switch to
  Guitar, a mic, the Behringer - every take becomes a **layer** (up to 10), recorded as audio and played back in time.
* **Record**: a free-length take (with count-in, click and time signature), stopped with **■ Done**, trimmed afterwards
  by dragging the handles of the bar, then overdubbed as often as you like - a raw demo and multitrack recorder,
  not a DAW.

**From:** lists the instrument you hear and every USB audio input that is plugged in at that moment: an interface's
inputs in stereo pairs and singly, and USB microphones (a plug-and-play mic, a Blue Yeti), marked as such. The NUC's
own analog jack and the Titan's USB capture are left out on purpose. Pick
an input and it is heard through the speakers; the dialog shows a live level meter (yellow above −6 dB, red when
it clips) and − / + for the input gain, so the level is set before the take. Plug something in later and tap
**Rescan inputs**.

The flow on both pages: **● RECORD** (the count-in counts a bar, or the hi-hat / first hit / control pad starts the
take, as chosen under Settings → *A take starts with*) → the page shows the bar filling and the time → the take plays
→ **● RECORD MORE** puts the next layer on top, **▶ Play / ■ Stop**, **Undo** removes the newest layer. The name at the
top renames the piece, **From:** picks what is recorded (the instrument you hear, the Behringer, the mic), **New**
starts a fresh piece, **Demos** lists them all.

![Loop](docs/screenshots/loop.png) ![Record](docs/screenshots/record.png)

How the takes are recorded: the instrument you hear (drums, keys or guitar, including the master effects) is
captured from the audio graph; a mic or interface input is captured raw (**Record from** picks it; **Monitor** routes
a mic or line input to the speakers while you play). Everything is 48 kHz float WAV on the device, nothing is
compressed. Layers land sample-exact on each other: at start the recorder measures its own round trip through
PipeWire (a faint noise burst) and corrects every later take by it. The first take of a piece starts on your first
hit, the engine keeps two seconds of history so that hit's attack is kept.

* **Settings** (the page's own, not the ⚙ tab): **Tempo** − / + or **TAP** (whole BPM); **Time signature** 2/4 … 7/8;
  **Bars** as whole phrases of the signature (4/4 offers 1 2 4 8 16 32 64, 3/4 1 3 6 12 24 48, 5/4 1 5 10 20 40,
  7/8 1 7 14 28 56); **A take starts with** Count-in (**1 or 2 bars** of clicks) / Hi-hat / Any hit / Control pad
  (**Set pad** listens to the drums only; **No pad** clears it); **Click** while recording, while playing, its
  **tone** (woodblock, claves, cowbell, hi-hat, clap, triangle, sticks) and **volume**. A mic or line input chosen
  under **From:** is heard through the speakers by itself.
  With the hi-hat: the first hit (or pedal chick) is bar 1, beat 1, on the hit itself; on Keys and Guitar the hi-hat is
  swallowed, so the pedal is your foot switch there too. A loop take stops itself after the chosen bars and starts
  playing; a recording runs until **■ Done**.
* **Mix**: the layers - tap one for its dialog: gain, pan, 3-band EQ, compressor (gentle / medium / hard / limiter),
  echo and reverb sends, which bus it goes through, a 5 ms nudge either way, rename (touch keyboard), **re-record**
  (the next take replaces that layer and keeps its settings), delete. M / S on the row mute and solo.
  **Remove last** takes the newest layer away, **Clear all** starts a fresh piece with the same settings.
* **Buses** (in Mix): two group buses (rename them, e.g. "Drums" and "Vocals"), each with gain, compressor and sends;
  tap the tracks that belong to a bus. **FX** / **Master FX**: compressor, echo (tape / digital / slapback / ping-pong) and reverb
  (spring / room / plate / hall / cathedral / ambience) types with time, repeats, decay and how much of the whole mix
  goes into them, master gain; **Preview 15 s** plays the mix through them. The same mixer runs live and at export,
  so what you hear is what you get.
* **Demos**: every piece with a recorded layer is a folder under the Library's `Recordings`
  (`\\soundjam\SoundJam\Recordings`); an empty piece is dropped when you move on. Star the ones you like, rename,
  open, delete, **Export…** one piece or **Export all…**: to this device (the piece's `Export` folder on the share) or
  to a **USB stick** you pick from the list (mounted for you, `SoundJam/Recordings/<piece>` on it, unmounted when
  done), as a 24-bit WAV mix or FLAC, with one file per track if you like.
* **Control pad**: *Set pad*, then hit the pad (or key) that should start and stop the looper. Its hits are swallowed,
  never played. Start = count-in and record (or play, when layers exist), again = stop.
* **Metronome**: a woodblock click (accent on 1) while recording and, if you like, while the loop plays (a small
  FluidSynth of its own on the main output). Its timing follows the audio engine's clock, so click and layers never drift.
  The click synth starts when the Loop or Record page opens; a count-in asked for before it is up waits for it
  ("Starting the click…", a second or two at most) instead of sounding its first click late and its second on time.
* **Playback never waits for the input.** The layers are fed on the recorder's clock, not on the frames the record
  stream delivers: a record stream with nothing linked to it (the instrument restarting after a preset change, no
  source yet) used to freeze the playback - the looper and the Record page went silent - until the frames caught up.
  A stall in the record stream is filled with silence and counted (the shared report's *Looper now* shows the count,
  the input links and the click synth's state); a record stream that stays unlinked is retried and then said.
* **Timing score**: every hit is measured against the nearest eighth note. 100 = within 10 ms, 0 = 70 ms or more off,
  with the average early/late bias; live while you record and play along, the last take's score stays on screen.

![Settings](docs/screenshots/options.png) ![Mix](docs/screenshots/mix.png)
![Record from](docs/screenshots/source.png)
![Track mix](docs/screenshots/track.png) ![Buses](docs/screenshots/bus.png) ![Master](docs/screenshots/master.png)

Tempo, signature and bar count lock while a piece has layers; remove the layers (Undo) or tap **New** and they
are free again. Without numpy/scipy or
`pw-cat` on the device the looper falls back to MIDI-only loops (one instrument, replayed through the current preset);
the System check says so. RAM stays small on the 4 GB NUC: layers are memory-mapped from disk, the effects are shared
buses, the recorder streams to disk.

## Startup: splash, intro music, console login

What you see from power-on: first the **Intel NUC** logo, which the NUC's firmware draws before any software
runs (it cannot be replaced; the BIOS's Fast Boot option shortens it), then the SoundJam picture: GRUB shows it
instead of its boot menu (a theme with the picture and no menu text; Esc or Shift during that second still
reach the menu blind), Plymouth keeps it up with a loading bar while Ubuntu starts, and the app's own splash
takes over. Ubuntu's default would have shown the firmware logo again with an "ubuntu" word mark (its *bgrt*
theme); setup.sh registers the SoundJam theme above it and rebuilds the initramfs, which is where the early
splash comes from. The splash stays up until the kiosk launcher is about to start the compositor; the launcher quits
Plymouth with its last frame kept on the display and waits for it to let go before the compositor opens the
display. The compositor then shows a tiny splash program within a second while the app itself loads
(`app/presplash.py`, ended by the app once its window is up; `PRESPLASH=0` in `/etc/soundjam/kiosk.conf` turns it
off), and the pointer arrow the compositor used to draw in the middle of the screen is gone:
with *Hide the mouse pointer* on, the kiosk uses a cursor theme whose every cursor is a transparent pixel, so
nothing is drawn before the UI is up or over a plugin window either. All of that is installed by setup.sh unless
it ran with `--no-splash`. The intro music (`app/assets/startup.m4a`, or your own `~/.config/soundjam/startup.m4a`, converted
to FLAC by setup) starts the moment PipeWire answers, a few seconds before the UI appears, and stops when the first
preset is ready (`"startup_sound_stop_when_ready": false` in settings.json lets it play out; `"startup_sound": "off"`
silences it; `"startup_sound_volume": 0.2` is its level; it starts with the loading splash and fades out as the
splash fades (`"startup_sound_follows_splash": false`: it plays on until the first preset is ready). The console (Ctrl+Alt+F2, or tty1 after a crash) logs the SoundJam user in by itself and `sudo` asks
no password, unless the install was done with `--keep-passwords`; to switch that off later run once:
`cd ~/Soundjam && sudo ./setup.sh --skip-apt`. The System check page reports all three.

## System check

Settings → **System check**: everything the appliance needs, grouped into *Fix these*, *Still to do*, *Keep an eye on*;
a **Crashes** area shows the crash handler's last record (when, how often, what it did, the reason), the last crash
of the app (the error and where), screen restarts since boot and the last warnings, and **Crash report** opens the
whole story full screen, made to be photographed: app tracebacks in full,
screen and compositor restarts, instrument / effects / plugin-window trouble, audio and MIDI, the audio-layer engine,
the last update and the sfizz build, memory / disk / USB / heat, and the last warnings (`soundjam errors` prints
the same text; **Share** sends it with the logs to the developer (see below); **Save** writes it to the Library share;
**Clear** (two taps) puts old crashes out of sight, in the report and in the System check, until new ones happen)
and *Fine* - Python modules and tools, the sfizz build, PipeWire outputs and inputs (Titan, interfaces), MIDI inputs,
presets per library with the free kits that are still to download (**Download kits** fetches them), the Library
folders and copies still in progress, disk, RAM, temperature, services, network, clock, touch calibration, the looper's
audio layers. **Save report** writes `soundjam-system-check.txt` into the Library (readable from the PC share).

![System check](docs/screenshots/system-check.png)

## Crash reports to the developer, without photos

Settings → **Share reports with the developer** connects the instrument to your GitHub account once: the panel shows an
8-character code, you type it on your phone at github.com/login/device and confirm. The instrument then makes a
*private* repository `<you>/soundjam-reports` on your account (nothing else of yours is touched; **Disconnect** logs it
out again) and every report is one text file in it: the crash report, the System check, the settings, the raw log of
this boot and the tail of the previous one, the kernel log, with IP and MAC addresses and anything password-like
blanked. Reports go out **by themselves after a crash** (the previous run died, the crash handler's record, a traceback
or a bad exit in the log; at most one every 10 minutes; the crash handler sends one when the screen gives up) and on
demand: **Share** in the crash report, the Settings row (share now, share with a note typed on the screen, automatic
on/off, disconnect), or `soundjam share "what happened"` in a console (`soundjam connect`, `soundjam reports`). Offline,
a report waits in the outbox (`~/.config/soundjam/reports/`) and goes when the network is back. Tell the developer the
repository address once; they read the reports with `git clone https://github.com/<you>/soundjam-reports`. Needs the
`gh` tool, which setup.sh installs (from Ubuntu, or from GitHub's own package source).
**Share by link** works without any of that: the same scrubbed report goes to a public paste service (72 h to 30 days)
and the address appears on the screen and in the Settings row; tell the developer the address. The crash report's
Share button offers both when GitHub is not connected yet.

## No dropouts

Everything on the NUC that can cost a sample is handled (setup.sh, applied by every update; the System check's
*Audio* row lists what is still missing): the graph runs at one rate (48 kHz, a 44.1 kHz file is resampled rather
than switching the graph), USB audio gets 128 frames of headroom and four periods, devices never suspend, the
on-board sound card never powers down (`snd_hda_intel power_save=0`), the sound and USB interrupt threads run ahead
of every other interrupt (`rtirq`, `irqbalance` off, `threadirqs`), the CPU stays at full clock with deep sleep off,
Wi-Fi power saving is off (an adapter dozing between packets stalls the bus), FluidSynth renders on two cores with
128 voices, sfizz keeps 16384 frames of every sample in RAM, the recorder's streams carry 40 ms of slack, and the
kiosk runs at nice −5. PipeWire's dropout counters are watched: after six dropouts in ten minutes of steady playing
the latency steps up one size by itself (`latency_auto`; Settings → Latency puts it back). Boot-time dead weight is
off: snapd, the Secure Boot key service, the ext4 scrub, sysstat, multipath, ModemManager, unattended upgrades and
the apt timers (updates come from `soundjam update` only), fwupd, apport (systemd-coredump keeps the crash dumps),
and kdump, which held 320 MB of the 4 GB for a crash kernel. The kernel prints nothing on the screen any more
(`loglevel=1`, no systemd status lines): the touch panel's driver used to complain on the console during the splash
handover.

## Effects

**Master FX** (the FX tab, live on everything that plays): four slots in the order they run, **EQ → Compressor →
Echo → Reverb**. Each has a type (EQ: Flat / Warm / Bright / Scoop / Radio as starting points for its Low / Mid / High
knobs; Compressor: Glue / Punch / Squash / Limiter with Threshold and Make-up), a speaker icon that mutes just that
effect (a true bypass: the dry signal passes), and knobs that work live on the running rack; a type change reloads
the chain without a gap. Calf plugins first, x42 / Zam / LSP as fallbacks.

**The recorder and looper** have their own insert effects: **EQ, Compressor, Chorus, Flanger, Phaser**, in any
order, on a track (Layer → Effects), on a bus (Bus → Effects) and on the master (Master → Chain, before its
compressor). The chain dialog shows them as boxes left to right in the order they run; **+** adds one at the end,
a tap on a box shows its knobs, the footer mutes, moves (Earlier / Later) or removes it. Everything applies live
while playing; the exported mix carries it all. The DSP is SoundJam's own (numpy), block-exact across block
boundaries.

## The guitar interface: its own jack is never used, and a replug by itself

A guitar preset takes the guitar in through the USB interface and plays through the chosen output like everything
else. The outputs built into the USB input interfaces (the guitar interface's headphone jack, the Behringer's line
out, a USB microphone's headphone socket) sit inside the box with nothing plugged in, so SoundJam never sends sound
there: they are never picked by themselves, never used as a fallback when the chosen output is missing, never
offered in Settings → *Audio output*, and a WirePlumber rule (`config/wireplumber/51-soundjam.conf`) keeps them
from becoming PipeWire's default output, which the app also sets to the chosen output whenever a sound starts.
The one exception is a deliberate choice of the Titan 50's USB playback in *Audio output*. The System check lists
the outputs that are never played through.

The interface's clock and the NUC's sound card's run apart, which showed as a guitar delay that grew over minutes
until a dropout reset it. When the interface stops delivering (its stream in error or gone, USB errors in the
kernel log, its dropout counter racing) the app re-plugs it over USB by software, the way a cable pull does
(`kiosk/soundjam-usbreset`, at most three times in ten minutes), and links it again; Settings → *Replug the audio
interface* does it on demand.

## RAM, not disk

Layers of the looper and the recorder live in RAM (a minute of loop is 23 MB); a finished take keeps playing from
the buffer it was recorded into while the file is written. sfizz keeps 32768 frames of every sample in RAM; a
DrumGizmo kit under about 1.4 GB loads whole (no streaming at all), bigger ones stream with a 1.5 GB cache: one
engine runs at a time, and 4 GB is there to be used. The kernel is told to read ahead (`app/prewarm.py`,
posix_fadvise): at boot the app's and Qt's libraries, after start and after every preset change the last preset of
each library and the neighbours of the current one, plus the engines and plugin bundles, within a share of the
free memory, so kit switches and sample streams come from the page cache. A compressed swap in RAM (zram, 30 %,
zstd) stands ahead of the disk swap file. A **spinning disk** gets the bfq scheduler with the kiosk first in its
queue, 4 MB of read-ahead, small early write-backs (no hundred-MB flushes that stall every read), no nightly file
index or man-page scans, no rsyslog; a long take is written by its own thread from RAM, so a disk stall can never
drop a sample out of a recording. The recorder's
playback stream is kept 85 ms ahead of the capture clock (it used to queue a whole 340 ms pipe, which was the delay
between a hit and its layer, and the unknown the alignment had to guess when the calibration burst was not found).

## Plugin windows under Wayland (the TONE3000 rig)

Ubuntu's Cage 0.2.1 dies when an X11 window closes (a bug fixed upstream only together with a newer wlroots).
setup.sh builds Cage 0.2.1 from source with the two missing lines, installs it to `/usr/local/bin`, and brings
Xwayland back; then plugin presets may open their own window again (Settings → *Presets open their plugin window*,
the − / + / Back bar), TONE3000's rig included. If the build cannot be made, Xwayland stays aside and plugin windows
stay off under Cage; if the built Cage ever crashes on an X window, the crash handler puts the stock one back.

## Self-healing

The instrument puts things right by itself and keeps a record of it (Settings → System check → **Recovery** rows,
crash report section 9 *What healed itself*, `soundjam recovery`):

- **a frozen screen**: the app writes a heartbeat from its UI thread every 20 s and the kiosk's main process
  (`kiosk/supervise.py`) feeds systemd's watchdog while it is fresh; when the UI thread hangs for five minutes the
  kiosk is restarted (splash, then the UI, within a minute). The same process ends the app before the compositor on
  every stop, so updates and restarts end cleanly instead of counting as crashes;
- **no X on the Cage kiosk**: Carla-hosted presets (TONE3000 and friends) open an X11 window by themselves and Cage
  0.2.1 aborts when that window goes away (that was the "crash when I enter Drums or Keys"); setup.sh removes
  Xwayland from the Cage kiosk, so no X window can exist; plugin windows belong to the X11 kiosk (`--x11`);
- **console 1**: the launcher switches back to console 1 before starting the compositor (after an update typed on
  console 2, Cage waited ten seconds for the session and gave up);
- **crash loops** no longer end in a dead screen. After several crashes in ten minutes the crash handler works in
  rounds: round 1 restarts at once in **safe mode** (no last preset, no plugin windows, no master effects, no startup
  song: most loops are one preset or one plugin); round 2 **undoes an update younger than a day** (the previous version
  is kept in `/opt/soundjam.prev`; `soundjam-update --rollback` does it by hand) and restarts; from round 3 the login
  prompt with the log comes back on tty1, and the screen **tries again by itself** after 5 minutes (30 from round 6).
  Ten quiet minutes end the episode (the System check's *Leave now* ends safe mode at once);
- **instruments**: an engine that dies is started again with growing pauses (1.5 s three times, then 30 s, 2, 5, 10
  minutes) instead of giving up after three; the status says when the next try comes;
- **audio**: PipeWire not answering for about 20 s → the audio stack is restarted and the preset reloaded (once per
  10 minutes at most), the same as Settings → Restart audio;
- **MIDI**: a port scan that keeps failing slows to one try per 10 s and speeds up again when it works;
- **the screen**: a display connector that reports itself gone is re-detected and the touch panel replugged (Settings
  → Touch screen → *Re-init the screen and the touch panel now* does the same on demand), the touch panel is
  replugged at start when the app cannot see it;
- **programming errors** in the UI are logged with their traceback (the crash report finds them) and the app goes on;
  engines a crashed run left behind are ended at the next start; the journal is kept across reboots and capped.

## Presets: `~/.config/soundjam/kits.json`

Three lists: `kits` (Drums), `keys` (Keys), `guitar` (Guitar). After editing, tap
Settings → **Reload the presets**.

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
| `carla` | LV2 URI, `.so` (VST2), `.vst3`, `.clap` | `"plugin_format"` if the guess is wrong; `"arch": "win64"` with KXStudio's Wine bridges; plugin state saved as `~/.config/soundjam/carla/<id>/SoundJam_Sampler.carxs` (Settings → *Plugin settings* → Save, or change it in the plugin's own window: Settings → *Open the plugin window now*; leaving the window saves it) |
| `carla` + `"carla_state"` | same | initial plugin state written as `<id>/SoundJam_Sampler.carxs` before the first start: `{"juce_params": {"mode": 2}}` (JUCE plugins, parameters by id), `{"chunk_xml": ...}` (raw state XML) or `{"params": {"0": 2.0}}` (Carla parameter index). Written only when no saved state exists; Settings → *Plugin settings* → Reset deletes it |
| `carla-rack` | chain name or `.carxp` | a whole plugin chain; add `"audio_in": "guitar"` to feed it from the interface |
| `custom` | – | `"command": ["drumkv1_jack", "~/kits/x.drumkv1"]` — any JACK program |

Windows VSTs: install yabridge, `yabridgectl add ~/.wine/drive_c/...`, then point a `carla`
preset at `~/.vst3/yabridge/Plugin.vst3` (or the `.so` for VST2).

### Omni-84: the sampled Omnichord (vendor plugin)

Dehli Musikk's **Omni-84** (free / pay what you want, <https://store.dehlimusikk.no/l/omni-84>) is the
real Suzuki Omnichord OM-84, sampled: 84 chords, SonicStrings strum plate, keyboard, bass and the
rhythm box, with its "Space" spring/tape convolution. It ships as a native Linux VST3 plus a 135 MB
sample pack and a per-user `install.sh`. SoundJam runs it headless through Carla:

1. Drop the downloaded `Omni-84-2.2.0/` folder (or zip) into the Library's `Plugins/` folder (it is installed
   automatically), or into `vendor/Plugins/` of the source tree before `setup.sh`; by hand:
   `soundjam kits --omni84 [/path/to/folder]` (also searches `~/Downloads`, `/media/*`, `/mnt/*`). See `vendor/README.md`.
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

If a preset ever comes up silent: Settings → *Open the plugin window now* lets you pick the mode in
the plugin's window, *Save plugin state* keeps it, *Reset plugin state* goes back to the generated one.
Everything else (echo/reverb master FX, chord display, list view) works as with any other keys sound.

### Guitar: TONE3000 NAM amps, and Decent Sampler

**TONE3000** (free, <https://www.tone3000.com>) is a Neural Amp Modeler player: its Linux build installs through the
Library's `Plugins/` folder (`soundjam kits --tone3000` by hand). Inside it you **chain blocks**: pedal captures →
amp head → cabinet IR, each with its own EQ, plus a stereo split (the factory rigs *Dual Orange Merge*, *Stereo
Crunch Verb* are such chains). Your own `.nam` captures and IR `.wav` files live in the Library's `Guitar/` folder;
open them from the plugin window. The guitar preset *TONE3000 NAM Rig* runs it as an LV2 plugin fed from the guitar
interface, with the master echo/reverb after it. First time: Settings → *Open the plugin window now*, build or pick a rig, *Back* (the rig is saved);
from then on it loads that rig headless. Its presets are JUCE value-tree blobs (`T3KH` header, `ChainSnapshot` →
`ChainBlock` type nam/ir with the model embedded); once one saved plugin state exists on the NUC, presets per pedal
or rig can be generated from the `.nam` files in `Guitar/`.

**Decent Sampler** (free, VST3/CLAP, plays every Pianobook `.dspreset` library) installs the same way
(`soundjam kits --decentsampler`). The keys preset *Decent Sampler* needs its window once to open a library
(*Open the plugin window now*, then *Back*). The bare *Decent Sampler* entry is hidden from the Keys list (`"hidden": true`
in kits.json): without its window the plugin has nothing to play and may crash, and it is not needed for the
libraries. Drop the library into `Keys/` instead: `.dspreset` libraries are
converted to SFZ and play on sfizz.

### NAM captures make presets by themselves

Drop `.nam` files (captured pedals, amp heads, whole mic'd rigs) and impulse-response `.wav` files into the Library's
`Guitar/` folder, in any sub-folder, by USB stick or over the share. The library scan (`app/namlib.py`) reads each
file's metadata, groups the files by piece of gear (a pedal captured at ten knob settings is one preset playing
the middle setting) and writes the presets into the Guitar list; the panel's **Capture** button swaps any other
file of the same kind into a preset. What a preset is depends on the computer: on a small CPU (the first NUC) one
neural capture per preset and nothing else neural - a captured pedal goes into SoundJam's clean Guitarix amp and
cabinet, a captured head gets the Guitarix cabinet, a whole-rig capture plays alone, a tape machine or voice
recorder sits after the amp; a bigger CPU chains captures inside one TONE3000 rig (pedal capture into the best
clean rig capture, head plus a cabinet IR from the folder). The **Misch** board comes with it: *Misch Clean*
(compressor → Fender capture → cab → subtle chorus → slap delay), *Misch Drive* (a gentle Tube Screamer in front),
*Misch Funk* (envelope filter), *Misch Solo* (compressor → octave → drive → envelope filter → Fender → cab → delay)
and *Misch Lo-Fi* (the amp into a captured tape machine, then chorus and delay); reverb comes from the FX page.
The captures run inside the TONE3000 plugin: SoundJam builds the plugin's own state (`tone3000.py`): the bytes
its `setStateInformation` reads, `"T3KB"` + a `TONE3000State` value tree holding the parameters (`PARAMETERS`), the
input mode (left: one mono chain, half the work of stereo), the editor settings, the MIDI mappings and the rig
(`ChainSnapshot`, the same tree the `.t3kpreset` files carry) - read off the v0.0.14 binary, since an earlier guess
(the preset file's tree as the state) was ignored by the plugin and every generated preset played clean. The state
is kept as the plugin's LV2 property `<plugin URI>:StateString` (an atom String of base64), the way the plugin's
JUCE LV2 wrapper stores it. A rig saved from the plugin window becomes the template for the parameters, editor
settings and MIDI mappings of every generated preset. A single-capture preset is a carla-single preset with a
generated state; a preset with pedals around the capture is a rack project under `~/.config/soundjam/chains/nam/`.
The shared report carries the saved rigs and the engine's `[Restore]` lines.

### Chains (effects + guitar rigs)

`scripts/make-chains.py` (run by setup, or `soundjam chains`) writes Carla rack projects to
`~/.config/soundjam/chains/` from whatever LV2 plugins are installed:
`hall-reverb`, `plate-reverb`, `chorus-delay`, `compressor`, `studio-glue`,
`guitar-clean`, `guitar-clean-chorus`, `guitar-crunch`, `guitar-lead`, `guitar-tremolo`, `bass-di`.
Use them as `"fx": "<name>"` on any preset or as `"path"` of a `carla-rack` guitar preset.

To design your own rig: on any Linux desktop run `carla-rack`, add/tweak plugins, save as
`my-rig.carxp`, copy it to `~/chains/` on the NUC and reference it. Headless `carla-rack -n`
loads it at boot with all parameters.

## A small CPU: what a guitar rig can be

The NUC's processor is an Intel Celeron N2830: two cores from 2014, no AVX2. Neural amp captures (NAM, the
TONE3000 rig) are small neural networks computed for every sample; the plugin's fast path needs AVX2, so here each
capture costs most of a core. One capture plays. A second one (a pedal capture in front of the amp), a long cab IR,
a reverb block or oversampling pushes the plugin past real time, and the parts it computes in the background
(convolution tails run on their own thread) fall behind: the sound arrives later and later until it resets. That
is the growing guitar delay; the chopping of the Clean Amp chain at 2.7 ms blocks comes out of the same budget.

What SoundJam does about it: every instrument has its own block size (Settings → *Drums / Keys / Guitar block
size*, 64 to 1024 samples); "auto" keeps drums at 128 and, on a small CPU, gives keys and guitar 256 (5.3 ms);
your own choice wins, down as well as up. The engine watches its own CPU use and, above 85 % of a core for half a
minute, says so in the status line, notes it in the recovery log and steps the block size up once for that preset
only (`latency_by_kit`: the row shows "now 512"; choosing a size in the row clears it). A delay that starts small
and grows means the preset is just over budget at that block size: every block takes a little longer than its
time and the backlog adds up, so a bigger block (fewer calls per second) or a lighter rig, never waiting, fixes it.
Engines run at a higher priority than the screen (`nice -5` below the UI); the guitar interface's capture side
keeps its whole ring buffer; the Guitarix chains are mono (the guitar is one channel; the stereo amp cost twice as
much for nothing) and carry no reverb of their own (the FX page adds one). The System check names the CPU and the
running preset's CPU use; the shared report carries the engine threads with their priorities and the TONE3000
plugin's parameter list.

What to set inside the TONE3000 rig on this computer: NAM A2 size Lite (its default), oversampling off, Mono (not
Stereo or Dual Mono), one amp capture plus a short cab IR, no reverb block (SoundJam's master reverb is far
cheaper), unused blocks powered off. Pedal-type effects are cheap in SoundJam's own chains (Crunch, Lead + Delay).

## Latency

The CPU runs at its top clock all the time: governor *performance*, the Intel driver pinned at 100 % with turbo
allowed and the performance preference set, and the cores kept out of deep sleep (`max_cstate=1` on the kernel
command line, unless setup.sh ran with `--no-kernel-tune`). That is the nearest thing to an overclock a NUC has:
its CPU multiplier is locked, there is nothing to raise beyond turbo. It costs a few watts and a few degrees.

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
| `app/visualizer.py` | drum kit on its stands / piano keys with chord names / the guitar signal path (pedal, head, cab, FX icons) |
| `app/tone3000.py` | TONE3000 rig format (JUCE value-tree binary): read/write `.t3kpreset`, pull the pedal → head → cab chain out of a saved plugin state |
| `app/fxchain.py` | master FX builder: echo + reverb slots -> Carla rack project with parameters by LV2 symbol |
| `app/calibration.py` | touch calibration math + wizard (libinput matrix via the `soundjam-touchcal` root helper) |
| `app/theory.py` | note names and chord recognition |
| `app/config.py` | settings + kits.json loading, chain lookup |
| `app/library.py` | the SoundJam Library: watches Drums/Keys/Guitar/Plugins, imports / installs / removes, CLI `soundjam library` |
| `app/looper.py`, `app/click.py` | looper transport (state machine + scheduler + timing score, injectable clock, hi-hat / any / pad start trigger, free-length song mode, MIDI-only fallback) and the metronome click (FluidSynth over its command pipe) |
| `app/tracks.py` | songs and tracks on disk (`Recordings/<piece>/song.json` + float32 WAVs), the mixer (gain/pan/EQ, compressors, echo/reverb sends, two buses, master), mixdown and export |
| `app/tracks_engine.py` | the realtime audio process: pw-cat playback + capture streams, self-measured round trip, sample-exact layer recording, loop/song playback; `FakeIO` for tests and the demo |
| `app/tracks_client.py`, `app/tracks_session.py` | the app's handle on the engine (JSON lines, audio-locked clock) and the glue that turns takes into tracks, picks the record source, exports, previews |
| `app/tracks_ui.py`, `app/health.py` | the Loop/Song, Demos and System check pages with their dialogs (touch keyboard included); the system-check probes |
| `app/updates.py` | over-the-air update check against the git origin; version string |
| `kiosk/` | `soundjam-kiosk` launcher (Cage or Openbox), `run-app.sh`, X11 files, root helpers `soundjam-touchcal`, `soundjam-update`, `soundjam-usb` (sudo without password for the kiosk user) |
| `systemd/` | `soundjam-kiosk.service` (system unit with `PAMName=login` on tty1 – a user unit cannot own the seat), CPU governor unit |
| `config/` | PipeWire/WirePlumber drop-ins, limits, sysctl, udev touch template, earlyoom, polkit, Samba share |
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
| a plugin's window covers the screen | that is the plugin window (Settings → *Open the plugin window now*, or *Presets open their plugin window*): on Cage it closes by itself after the chosen 2 / 5 / 15 minutes; on the X11 kiosk **Back** at the bottom left returns and − / + switch presets. Stuck anyway: a short press of the power button shuts down cleanly, or `soundjam restart` over SSH |
| touch does nothing (any screen system) | the panel's touch controller came up deaf on the USB bus (pulling its cable and putting it back cured it once); the kiosk does that replug in software at every start (`soundjam-touchreset`, `TOUCHRESET=0` in kiosk.conf turns it off), and in the first two minutes after start the app checks every 5 s whether it has a touch screen at all and replugs the panel's USB up to three times until it does, no button needed; the System check's Startup rows say whether the input layer sees the touch screen and whether the app got it |
| touch does nothing after the move to X11 | keyboard (Ctrl+Alt+F2) or SSH: `cd ~/Soundjam && sudo ./setup.sh --skip-apt --cage` brings Cage back and keeps that choice; the System check's Startup rows say whether X11 sees the touch screen |
| the screen restarts and the crash screen says `cage: xwayland/xwm.c ... Assertion` | a Cage bug when an X11 window (a plugin's) goes away; the app no longer opens plugin windows by itself and keeps them closed after a crash; for plugin windows use the X11 kiosk (see *A plugin's own window*) |
| DrumGizmo kit too loud / clipping | the multi-channel sum is hot: lower the volume slider or set `"audio_out": {"left": ["AmbL","OHL","Snare_top"], "right": ["AmbR","OHR","Snare_top"]}` to pick channels |
| want a shell | Ctrl+Alt+F2 (keyboard; logged in automatically, `sudo` asks no password - `setup.sh --keep-passwords` restores Ubuntu's prompts) or SSH (password); Ctrl+Alt+F1 returns to SoundJam; `soundjam logs` (the app's output is filed under its login session: `journalctl -t soundjam-kiosk`, not `-u`) |
| `git pull` / `soundjam update` says "Could not resolve host" | no network: `soundjam net` shows addresses; cable in, or `soundjam wifi "Network name" "password"` (kept across reboots) |
| boot splash sits there for 2 minutes | Ubuntu waiting for an unplugged network cable; setup.sh caps the wait at 15 s (re-run `soundjam update` or `sudo bash setup.sh` on older installs) |
| after boot a mouse cursor blinks in the middle of the screen every few seconds | the app crashes at start and systemd restarts it; after 6 crashes the screen shows the crash log and a login prompt. Log in there (or SSH), `soundjam errors` shows the traceback, `soundjam update` installs a fix, `soundjam start` tries again |
| Update says it failed | no network, or a private GitHub repository without a deploy key: `cat /var/log/soundjam-update.log`; `git push nuc main` from the PC works offline from GitHub |
| a folder dropped into the Library does nothing | wait a minute after the copy finished (half-copied folders are left alone); `soundjam library --list` shows its state; loose files are ignored, it must be a folder or zip |
| `\\soundjam\SoundJam` not found from Windows | try `\\soundjam.local\SoundJam` or the IP from Settings; user is `luke`, password `soundjam` (change: `sudo smbpasswd luke`) |
| SFZ presets say "not installed" | the sfizz build failed during setup (log in `/var/cache/soundjam/sfizz-build.log`); a failed build is not retried automatically: `sudo ./setup.sh --skip-apt --rebuild-sfizz` |
| Salamander / DRSKit / Crocell / Mellotron still "not downloaded" after the USB import | they are not in the Library, they come from the internet: Settings → **Download free kits and plugins** (or `soundjam kits --drums --drumgizmo --crocell --mellotron`); Crocell is 5.5 GB, it runs in the background and shows the time left |
| Loop / Record page says "Audio layers off" | numpy/scipy or `pw-cat` missing: `soundjam update` (or `sudo apt install python3-numpy python3-scipy pipewire-bin`); until then loops are MIDI-only |
| `sfizz_jack not installed` in the System check, SFZ presets grey | sfizz 1.2.3 does not build with the newest compilers out of the box; setup.sh retries with work-arounds on the next update and the System check shows the first compiler errors (photograph them if it still fails) |
| layers sound slightly late against the click | System check shows "alignment estimated": the loopback test failed at start; Settings → Restart audio, open the Loop page again |
| USB import sits at "Drums: 8603 files" | it is copying (6 GB takes minutes on USB 2); since build 89f3946 a progress line appears every few seconds |
