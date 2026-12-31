# vendor/ — your sounds and plugins, in the shape the device expects

Nothing in here is committed to git (only this README). The four folders mirror the **SoundJam Library** on the
device (`~/soundjam-library`, shared on the network as `\\soundjam\SoundJam`): `setup.sh` copies them in on the first
install, and the same four folders are what you drop things into later, from Windows Explorer or a USB stick.

| folder | put in | becomes |
|---|---|---|
| `Drums/<Kit>/` | a drum sample library: Kontakt / Logic / Pianobook / plain WAV folders, kits with their own `.sfz` (Larry Seyer, Dry Clean Stick, Donut Stick), sforzando banks (Virtuosity Drums), Decent Sampler `.dslibrary` (SSF 02 API Drums) | GM-mapped SFZ kit preset(s) (sfizz) |
| `Keys/<Instrument>/` | pitched libraries, `.dspreset`, `.sfz` (Steinway Grand, Matt's Fender Rhodes, Arctic Pad, Spooky Organ) | instrument preset(s) |
| `Guitar/` | `.nam` captures (pedals, heads, cabinets) and IR `.wav` files | loadable inside TONE3000 (Settings → Plugin UI) |
| `Plugins/<Vendor>/` | Linux plugin folders or zips: `Omni-84-2.2.0/` (install.sh + samples + VST3), `TONE3000-v0.0.14-linux-x64/` (install.sh, LV2/VST3/CLAP, factory rigs), `Decent_Sampler-1.49.0-Linux-Static-x86_64/` (bare VST3/CLAP/VST2), `MT-PowerDrumKit-2.1.5.3/` (bare VST3 drum kit) | installed for the SoundJam user; the presets that need them light up |

Plugins with an `install.sh` are installed by running it (per user, no root); bare folders are installed by copying
each format to `~/.vst3`, `~/.clap`, `~/.lv2`, `~/.vst`. `soundjam kits --omni84 / --tone3000 / --decentsampler /
--vendor <folder>` do the same by hand and also look in `~/Downloads`, `/media/*`, `/mnt/*`.

Where the plugins come from: Omni-84 <https://store.dehlimusikk.no/l/omni-84> (free / pay what you want),
TONE3000 <https://www.tone3000.com> (free), Decent Sampler <https://www.decentsamples.com/product/decent-sampler-plugin/> (free).
