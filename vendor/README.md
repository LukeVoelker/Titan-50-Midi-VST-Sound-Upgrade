# vendor/ — plugins that are not in the Linux package repositories

Drop a vendor's **Linux** plugin folder in here before running `setup.sh` (or copy it to the
NUC later and run `soundjam kits --vendor <folder>`). Each folder must contain the vendor's
own per-user `install.sh`; SoundJam runs it as the kiosk user, so the plugin lands in
`~/.vst3`, `~/.local/bin` and `~/.local/share` of that user. Nothing in here is committed
to git (only this README), and the folder is not copied to `/opt/soundjam`.

| Folder | What it is | Presets it unlocks |
|---|---|---|
| `Omni-84-2.2.0/` | Dehli Musikk **Omni-84**, the sampled Suzuki Omnichord OM-84 (free / pay what you want, <https://store.dehlimusikk.no/l/omni-84>, Linux x86-64: VST3 + standalone + 135 MB sample pack) | Keys: Omni-84 Chords, Chords (Looped), SonicStrings, AutoStrum, Keyboard, Bass. Drums: Omni-84 Rhythm Box |

Expected layout (exactly what the vendor's zip contains):

```
vendor/Omni-84-2.2.0/
├── install.sh
├── samples/samples.pak(.json)
├── standalone/Omni-84
└── vst3/Omni-84.vst3/
```

`soundjam kits --omni84` also looks in `~/Downloads`, `~/vendor`, `/media/*/*` and `/mnt/*`
(folder or zip named `Omni-84*`), so a USB stick works too.
