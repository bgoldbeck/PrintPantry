# Slicing on the NAS

Print Pantry can slice for you: open a model, then press **Slice for Snapmaker
U1** (or **Slice for Bambu P1S**) next to a project 3MF, or next to the STL
when the model has no project. The new file is saved next to the source in a
`sliced` folder (for example `Tools/Wrench Holder/sliced/wrench_holder_U1.gcode`)
and shows up under **Print files**, ready for **Print on Snapmaker U1**.
Slicing again replaces the earlier file of the same name.

## How it works

A second container, `slicer`, runs [OrcaSlicer](https://github.com/OrcaSlicer/OrcaSlicer)
2.4.2 headless from its command line, behind a tiny HTTP API
([slicer/service.py](../slicer/service.py)). Only the main app talks to it.
OrcaSlicer ships the Snapmaker U1 and Bambu P1S profiles, so one slicer covers
both printers. (Snapmaker's own Orca fork crashes when it slices a 3MF from
the command line, so upstream OrcaSlicer is used.)

- One slice runs at a time; the container is limited to 3 GB of memory.
- The image is about 1.4 GB, built on the NAS the first time you deploy
  (it downloads the OrcaSlicer AppImage, checked against a fixed SHA-256).
- Plate thumbnails can't be drawn without a screen, so sliced files have none.
  The U1 still prints them; it just shows no picture.

## Settings

The dialog offers two ways:

- **Use the project's own settings** (only when the 3MF was set up for that
  printer): slices exactly what the project says.
- **Pick presets**: printer, process, bed plate and one filament per slot.
  Use this to slice a P1S project for the U1. The objects, plates, painting
  and filament slots stay as they are in the project; the presets replace the
  printer, process and filament settings.

The U1 has 4 toolheads, so projects with more than 4 filaments can't be
sliced for it. The dialog warns when a filament has no bed temperature for the
chosen plate (OrcaSlicer's "Snapmaker PLA @U1", for example, only defines one
for the smooth PEI / High Temp plate).

### A colour per object

When the file has more than one piece, the dialog adds a **Colours** section
with a 3D preview. Each piece gets its own toolhead (T1-T4 on the U1): pick
it in the list, or choose a toolhead button and click pieces in the preview.
Pieces show in the colour loaded on that toolhead, and the filament rows grow
to match the highest toolhead used, with presets matching what's loaded.

- **Project 3MF**: one row per object, or per part when an object is made of
  several parts (a multi-colour model). The file's own choices are the
  starting point; only what you change is written into the copy that gets
  sliced (`Metadata/model_settings.config`), never into your file. Painted
  colours stay as painted; the toolhead applies to the unpainted rest, and a
  painted project can only use the filaments it already has. Moving objects
  onto more toolheads than the project has filaments slices its meshes with
  your chosen presets only (OrcaSlicer can't add filaments to a project), so
  per-object settings and modifiers from the project are left out.
- **STL with separate bodies** (e.g. a sign whose letters are separate
  pieces): each body gets a row, starting on different toolheads.
- **Several STLs in one model** (colour sets as downloaded from model sites):
  tick *Slice together with* to add them. *Keep their positions* (on when the
  STLs touch or overlap) keeps them where they were designed to fit;
  untick it for separate pieces and the slicer lays them out on the bed.

STLs are combined into a 3MF for the slicer (one part per body, filament per
part). STLs over 600,000 triangles aren't split into bodies.

### Print settings per part

On the model page, **Print settings > Add settings** keeps what a part should be
printed with: walls, infill, layer height, brim, supports and about 260 other
settings, plus the filament and a note. They can count for one part, or for every
part of the model without its own (also ones Customize makes later).

- The Slice dialog uses them by itself. They go on the part, not the whole plate,
  so parts with different settings can print together. Untick *Use the settings
  saved for this part* to leave them out. It warns when another filament is picked.
- They win over the same setting under *Settings* in that dialog. Height range
  modifiers inside a project 3MF still win over them.
- **Open in ... with settings** and **Download .3mf with settings** give a desktop
  slicer the same part with the settings on the object, lying as saved under Print
  orientation (else as the file lies). There is no printer, process or filament
  profile in the file, so the slicer keeps its own. Pick the filament there.
  If the slicer asks, open the file rather than importing only its geometry.
- Settings for a whole plate (skirt, prime tower, first layer speed) can't belong
  to a part. Set those in the Slice dialog.

### Preview layers

Choose **Preview layers** in the Slice dialog to run OrcaSlicer with the current
settings, including Fuzzy Skin or Custom Skin. Select one plate for multi-plate
projects. The result is temporary, even when Print when sliced is checked. It
does not replace a saved slice or send a print. The setup mesh still shows layout.
Use **View layers** on a saved print file to inspect its actual G-code.

Drag the right-hand handles to bound the visible layers. **Layer only** isolates
the upper layer. **Layer path** follows moves in print order across tools. Try
**Top view** for concentric fill. In **Slicing result**, filter individual line
types or switch to filament colors. On narrow screens expand the panel below
the preview.

Roles and bead dimensions depend on the comments in the G-code. Untagged
extrusions use a generic label. Missing dimensions default to 0.42 × 0.20 mm.
Seams are inferred from closed wall loops. Times estimate motion at commanded
feed rates and exclude acceleration, heating and waits. The preview omits startup
moves before the first printed layer. Detailed previews stop at two million
segments rather than silently skipping paths. Card thumbnails stay simplified.

### Custom Skin

In the slice dialog, open **Settings → Edit → Others → Fuzzy Skin → Custom Skin**.
Try **Wood Grain**, or choose a PNG, JPEG, or WebP heightmap. White raises the
surface by the selected depth (0.1–0.6 mm). Black and transparent areas stay flat.
The image spans the part once across the print bed's X and Y axes.

Use one printable STL part with a closed mesh and a nearly flat top. Custom Skin
adds relief to upward-facing surfaces in the chosen print orientation. The base
and walls retain their shape. Use broad features and check the sliced toolpath
before printing, especially at coarse layer heights.

The image belongs to the slice, and Print Pantry keeps the STL and regular slice
files intact. Clear the image to make a regular slice again.

### Your own presets

Built-in presets need nothing. To use your own printer or process presets,
export them (File > Export > Export Preset Bundle, or Export Configs) into
`D:\PrintPantry\config` and run:

```
scripts\sync-config.cmd
```

That copies the folder to `testpool/printpantry/config` on the NAS. The slicer
reads loose `.json` presets and `.orca_printer`, `.bbscfg`, `.orca_filament`
and `.bbsflmt` bundles, resolves what they inherit from the built-in profiles,
and lists them first, marked "(yours)". Presets made in Snapmaker Orca work
too, even though it names some built-in processes slightly differently
(`0.20mm Standard` vs `0.20 Standard`).

## Troubleshooting

- **No Slice buttons**: the app can't reach the slicer. Check Apps >
  printpantry > Logs on TrueNAS for the `slicer` container.
- **"Slicer failed"**: open *Slicer log* in the dialog. OrcaSlicer sometimes
  crashes on a file that slices fine on the next try, so the service retries a
  crash twice before giving up.
- **Out of disk space**: the slicer image needs about 1.4 GB plus ~0.5 GB of
  build cache on testpool. `docker builder prune` on the NAS frees the cache.
