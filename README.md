# Bambu Native PA for OrcaSlicer

A single-file slicing pipeline plugin that restores Bambu's native pressure advance command format in exported G-code.

> [!IMPORTANT]
> **Use a measured Bambu K for this plugin.** Run **Flow Dynamics Calibration** for your filament and printer from **Bambu Studio**, or read the K already measured for that filament from the **printer's filament panel** if your model displays it. Enter that number in OrcaSlicer's filament preset under **Pressure Advance**. Do not use a K obtained from Orca's PA Line, Pattern, or Tower test with this conversion. Flow Dynamics Calibration measures K. Flow Rate Calibration adjusts the extrusion multiplier. [Bambu Studio Flow Dynamics Calibration](https://wiki.bambulab.com/en/software/bambu-studio/calibration_pa)

## What it does

```gcode
; Before (OrcaSlicer)
M900 K0.054 L1000 M10 ; Override pressure advance value
; After (plugin)
M900 K0.054 ; Override pressure advance value
```

On Bambu Lab presets, the plugin checks each line for the complete `M900 K… L1000 M10` command, the exact trailing comment `; Override pressure advance value`, and a K matching a fixed-PA value enabled in the resolved slice configuration. Orca writes K to four significant digits, so the plugin rounds the configured value to that precision and compares the number on the line. It removes only the whitespace and parameters between K and the comment, preserving the original whitespace before the comment, the K spelling, and the line ending. A native startup command such as `M900 K0.040` passes through even when the filament K is also 0.040.

**Conversion is all-or-nothing.** If any line in that exact writer format carries a K that does not match a PA-enabled filament (for example a PA Line or Tower test value, or the K of a filament whose PA is disabled), the plugin skips the whole plate and lists the offending lines. The file is left unchanged rather than mixing linear and native PA commands in one print.

The plugin checks K against the enabled filament settings for the slice and deliberately skips per-line slot tracking. If two slots use the same K, an Orca fixed-PA command for either slot needs exactly the same edit. Removing `L1000 M10` changes the PA mode in place and preserves the K value and tool-change order.

A rare false match is possible if a startup template or another script intends to use linear PA and emits the full `M900 K… L1000 M10` command with both an enabled K and Orca's exact `; Override pressure advance value` comment. The export hook has no record of who wrote that line, so the plugin would switch it to native PA too. Tracking the active slot would not establish its origin. No such collision appeared in the 89 official machine G-code templates checked or in G-code sliced from the A1, A1 mini, P2S and X1C sample projects. A custom template can use its own comment to keep an intentional linear PA command. If an earlier script removes Orca's comment from a genuine override, that line also passes through.

**Adaptive PA is detected automatically.** If any configured filament slot has both **Pressure Advance** and **Adaptive Pressure Advance** enabled, the plugin skips the whole plate before opening the G-code. This also applies to a mixed plate with fixed PA on other filaments.

## Why the source of K matters

In the maintainer's prints, K values obtained through Bambu's manual line test or sensor-based calibration gave good compensation across the tested flow rates and accelerations when slicing with Bambu Studio. Entering the same number as a fixed PA in OrcaSlicer gave less consistent results as speed changed. On supported printers such as the A1, Bambu's automatic workflow uses an eddy-current sensor at the nozzle. [Bambu Lab A1 flow compensation](https://bambulab.com/en/a1)

Orca's Bambu G-code writer explicitly selects a linear model with `L1000`. In its standard fixed-PA workflow, Orca sends the K from the filament preset. This is the fixed-coefficient approach familiar from open-source printer firmware. Orca's optional Adaptive PA takes measurements at several flow rates and accelerations, interpolates a K in the slicer, and writes updated commands during the print. [Orca's Bambu G-code writer](https://github.com/OrcaSlicer/OrcaSlicer/blob/cb660ecfa5cd3913dcda7a73f892801bf3359d31/src/libslic3r/GCodeWriter.cpp#L599-L606) · [Orca Adaptive PA guide](https://github.com/OrcaSlicer/OrcaSlicer/wiki/adaptive_pressure_advance_calib)

The maintainer's working explanation is that bare `M900 K…` gives Bambu's firmware one calibration parameter for the printer and filament combination. A nonlinear model fitted in firmware could then use that input to determine the effective compensation as flow and acceleration change. Bambu describes K as a proportional constant controlling compensation strength. The prints show why the choice of command matters in this workflow, but they do not establish the equation inside the closed firmware. The purpose of this plugin is to use the Bambu-calibrated input from an Orca slice. [Bambu's explanation of K](https://wiki.bambulab.com/en/software/bambu-studio/calibration_pa)

## Orca PA calibration prints

Orca's built-in PA tests have limited value for choosing a **Bambu-native K**. They remain useful when tuning Orca's own linear or Adaptive PA workflow.

> [!TIP]
> **Recommended: slice Orca's PA Pattern, Line and Tower tests with a process preset that has this plugin disabled.** The post-processing hook does not tell the plugin which calibration mode is active. The detection below is a fallback for a forgotten setting, not a substitute for disabling the plugin.

If the plugin is left enabled, the test is still left unconverted in practice, and the plugin reports a skipped plate:

- **Pattern** — If either of Orca's standalone `; start pressure advance pattern for layer` or `; end pressure advance pattern for layer` comments is present, the plugin skips the entire plate, including startup G-code before the marker. Detection depends on those comments surviving any earlier post-processing. [Orca Pattern generator](https://github.com/OrcaSlicer/OrcaSlicer/blob/cb660ecfa5cd3913dcda7a73f892801bf3359d31/src/libslic3r/calib.cpp#L847-L859)
- **Line and Tower** — Both use the same PA command writer as ordinary printing, so their commands look like regular fixed-PA overrides. Each line or layer sets a different K, however, and at least one of them normally differs from every PA-enabled filament K. The all-or-nothing rule then skips the whole plate and lists those commands, so the test prints with Orca's original linear commands. [Line generator](https://github.com/OrcaSlicer/OrcaSlicer/blob/cb660ecfa5cd3913dcda7a73f892801bf3359d31/src/libslic3r/calib.cpp#L748-L778) · [Tower generator](https://github.com/OrcaSlicer/OrcaSlicer/blob/cb660ecfa5cd3913dcda7a73f892801bf3359d31/src/libslic3r/GCode.cpp#L6803-L6809)
- **Remaining edge case** — If every K in a Line or Tower test equals a PA-enabled filament K, for example a range that collapses to a single value equal to the filament K, the file cannot be told apart from an ordinary print and is converted in full. The print then uses native PA consistently, without mixing modes, but the test no longer measures Orca's linear PA. Disabling the plugin avoids this case. [Line generator](https://github.com/OrcaSlicer/OrcaSlicer/blob/cb660ecfa5cd3913dcda7a73f892801bf3359d31/src/libslic3r/calib.cpp#L748-L778) · [Tower generator](https://github.com/OrcaSlicer/OrcaSlicer/blob/cb660ecfa5cd3913dcda7a73f892801bf3359d31/src/libslic3r/GCode.cpp#L6803-L6809)

## Compatibility

- Requires an OrcaSlicer build with Python slicing pipeline plugins and `SlicingPipelineContext.config_value()` support.
- The maintainer has tested the original conversion on Bambu Lab A1 and P1 printers. Other Bambu models, firmware versions, multi-material and adaptive PA workflows are not verified.
- Only resolved printer models beginning with `Bambu Lab ` are accepted. Other or unidentified models cause an explicit post-processing error before the file is modified. This is a preset check, not detection of the physical destination printer.
- Platform-independent Python source, with no third-party dependencies. Cross-platform integration testing is not claimed.

## Installation

1. Open OrcaSlicer **File > Plugins**, then choose **Install local plugin** and select `bambu_native_pa_plugin_any.py`. Alternatively, subscribe via Orca Cloud once the plugin is published.
2. Activate **Bambu Native PA**.
3. In the Orca filament preset, enable **Pressure Advance**, enter the measured K from Bambu Studio Flow Dynamics Calibration or the printer's calibrated filament entry, and leave **Adaptive Pressure Advance** off for this workflow.
4. In the process preset, select **Bambu Native PA** under **Slicing Pipeline Plugin**. Remove any existing script or plugin that performs the same rewrite.
5. Slice and export a small test model. Inspect the exported G-code before printing.

Local updates: if replacing an earlier local installation named `bambu_native_pa_plugin.py`, keep that basename when updating the installed file, reload OrcaSlicer, and verify the process preset reference. Do not activate both copies.

## Safety and behavior

- Only runs at `psGCodePostProcess`; the preview before export may not reflect the rewritten command text.
- All other lines, including machine-specific startup and calibration commands that differ from the writer's signature, pass through byte-for-byte. Zero matches, or any writer-format command with an unexpected K, give a skipped result without replacing the file. A second run on a converted file also skips. When nothing matches but some lines look like Orca's `M900 K… L1000 M10` command without its exact format (for example a changed comment), the skipped message lists them so a change in Orca's output is noticed.
- Rewrites preserve an existing UTF-8 BOM, original line endings, and non-UTF-8 bytes such as GBK in custom comments.
- The G-code is read once as raw bytes and only lines containing `M900` or the Pattern marker text are examined. Peak memory is about the size of the G-code file plus the positions of the converted commands; skip diagnostics keep only a count and the first five lines. A 98 MB file is processed in about 0.25 s on the maintainer's PC.
- Every error and skipped message states that the G-code was not modified.
- Writes only after validation, using a temporary file in the same folder and atomic replacement. The original file's permission bits are preserved.
- On Windows, a permission error during replacement triggers up to four retries at 50 ms intervals. If replacement still fails, the plugin reports the error and preserves the original file. A read-only G-code file cannot be replaced on Windows; the error says so.
- No network access, subprocesses, or external Python dependencies.
- Inspect new firmware/model combinations before use. This project is independent of Bambu Lab and OrcaSlicer.

## Development and release

Run the standard-library tests from the repository root:

```sh
python -m unittest discover -s tests -v
```

Tests use a simulated `orca` module. They verify file conversion and failure behavior, not real OrcaSlicer or printer integration. The projects in `tests/3mf_sample` (A1, A1 mini, P2S, X1C) supply real machine start G-code and filament PA settings. The test checks that every startup `M900` form passes through unchanged while Orca's override lines are converted. A differential test compares the byte scanner with the previous line-by-line implementation on randomized files (LF, CR, CRLF and mixed line endings, BOM, non-UTF-8 bytes, missing final newline), and a scan-cost test guards against quadratic rescans.

For a release, update the version in the plugin's inline metadata, create a matching GitHub release tag (e.g. `v1.1.0`), and attach `bambu_native_pa_plugin_any.py`. The `_any.py` suffix is required for a universal Orca Cloud upload. Only the Python plugin file needs to be uploaded to Orca Cloud.

See the [OrcaSlicer plugin development wiki](https://github.com/OrcaSlicer/OrcaSlicer/wiki/plugin_development) and [Orca Cloud Help Guide](https://cloud.orcaslicer.com/wiki/) for current publishing instructions.
