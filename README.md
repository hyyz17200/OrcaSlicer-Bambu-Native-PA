# Bambu Native PA for OrcaSlicer

A single-file slicing pipeline plugin that restores Bambu's native pressure advance command format in exported G-code.

## What it does

```gcode
; Before (OrcaSlicer)
M900 K0.054 L1000 M10 ; Override pressure advance value
; After (plugin)
M900 K0.054 ; Override pressure advance value
```

The plugin keeps the K value exactly as generated; it does **not** convert values between pressure advance models, calibrate PA, or guarantee equivalent results. Calibrate K for the intended native PA model before use.

## Compatibility

- Requires an OrcaSlicer build with Python slicing pipeline plugins and `SlicingPipelineContext.config_value()` support.
- The maintainer has tested the original conversion on Bambu Lab A1 and P1 printers. Other Bambu models, firmware versions, multi-material and adaptive PA workflows are not verified.
- Only resolved printer models beginning with `Bambu Lab ` are accepted. Other or unidentified models cause an explicit post-processing error before the file is modified. This is a preset check, not detection of the physical destination printer.
- Platform-independent Python source, with no third-party dependencies. Cross-platform integration testing is not claimed.

## Installation

1. Open OrcaSlicer **File > Plugins**, then choose **Install local plugin** and select `bambu_native_pa_plugin_any.py`. Alternatively, subscribe via Orca Cloud once the plugin is published.
2. Activate **Bambu Native PA**.
3. Enable Pressure Advance and set a suitable K value in the filament preset.
4. In the process preset, select **Bambu Native PA** under **Slicing Pipeline Plugin**. Remove any existing script or plugin that performs the same rewrite.
5. Slice and export a small test model. Inspect the exported G-code before printing.

Local updates: if replacing an earlier local installation named `bambu_native_pa_plugin.py`, keep that basename when updating the installed file, reload OrcaSlicer, and verify the process preset reference. Do not activate both copies.

## Safety and behavior

- Only runs at `psGCodePostProcess`; the preview before export may not reflect the rewritten command text.
- Preserves K text, comments, line endings, and bare `M900 S`, `M900 C`, and `M900 R` commands.
- Rejects unrecognized active M900 syntax (including compact or line-numbered variants), or zero matching commands. It is intentionally not an idempotent rewrite. Do not run it twice on the same G-code or combine it with the original post-processing script.
- Writes only after validation, using a temporary file in the same folder and atomic replacement. The original file's permission bits are preserved.
- No network access, subprocesses, or external Python dependencies.
- Inspect new firmware/model combinations before use. This project is independent of Bambu Lab and OrcaSlicer.

## Development and release

Run the standard-library tests from the repository root:

```sh
python -m unittest discover -s tests -v
```

Tests use a simulated `orca` module. They verify file conversion and failure behavior, not real OrcaSlicer or printer integration.

For a release, update the version in the plugin's inline metadata, create a matching GitHub release tag (e.g. `v1.1.0`), and attach `bambu_native_pa_plugin_any.py`. The `_any.py` suffix is required for a universal Orca Cloud upload. Only the Python plugin file needs to be uploaded to Orca Cloud.

See the [OrcaSlicer plugin development wiki](https://github.com/OrcaSlicer/OrcaSlicer/wiki/plugin_development) and [Orca Cloud Help Guide](https://cloud.orcaslicer.com/wiki/) for current publishing instructions.
