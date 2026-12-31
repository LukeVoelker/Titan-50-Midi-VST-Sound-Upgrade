# vendor/ — plugins that are not in the Linux package repositories

Drop a vendor's **Linux** plugin folder in here before running `setup.sh` (or copy it to the
NUC later and run `soundjam kits --vendor <folder>`). Each folder must contain the vendor's
own per-user `install.sh`; SoundJam runs it as the kiosk user, so the plugin lands in
`~/.vst3`, `~/.local/bin` and `~/.local/share` of that user. Nothing in here is committed
to git (only this README), and the folder is not copied to `/opt/soundjam`.

| Folder | What it is | Presets it unlocks |
|---|---|---|
| `Omni-84-2.2.0/` | Dehli Musikk **Omni-84**, the sampled Suzuki Omnichord OM-84 (free / pay what you want, <https://store.dehlimusikk.no/l/omni-84>, Linux x86-64: VST3 + standalone + 135 MB sample pack) | Keys: Omni-84 Chords, Chords (Looped), SonicStrings, AutoStrum, Keyboard, Bass. Drums: Omni-84 Rhythm Box |
| `TONE3000-v0.0.14-linux-x64/` | **TONE3000** NAM player (Neural Amp Modeler amps/cabs, free, <https://www.tone3000.com>): LV2 + VST3 + CLAP + 9 factory rigs (Marshall, Dumble, Matchless, Bogner, Orange, Mesa, Ampeg...) | Guitar: TONE3000 NAM Rig (pick the rig once in its window, Save plugin state) |
| `Decent_Sampler-1.49.0-Linux-Static-x86_64/` | **Decent Sampler** (free, <https://www.decentsamples.com>): VST3 + CLAP + VST2 + standalone; plays Pianobook `.dspreset` libraries | Keys: Decent Sampler (open a library once in its window, Save plugin state) |
| `libraries/<Name>/` | **your sample libraries**: Pianobook / Kontakt / Logic folders with WAVs (the whole "Audio Plugins" folder works). `setup.sh` runs `soundjam import` on it | one preset per library (SFZ built from the file names, played by sfizz) |

Expected layout (exactly what the vendor's zip contains):

```
vendor/Omni-84-2.2.0/
├── install.sh
├── samples/samples.pak(.json)
├── standalone/Omni-84
└── vst3/Omni-84.vst3/
```

`soundjam kits --omni84` / `--tone3000` / `--decentsampler` also look in `~/Downloads`, `~/vendor`,
`/media/*/*` and `/mnt/*` (folder or zip), so a USB stick works too. Folders without an `install.sh`
(Decent Sampler) are installed by copying each format to `~/.vst3`, `~/.clap`, `~/.lv2`, `~/.vst`.
