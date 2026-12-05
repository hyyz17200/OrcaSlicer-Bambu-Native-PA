# /// script
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Bambu Native PA"
# author = "hyyz17200"
# description = "Rewrites Orca's fixed PA to native Bambu M900 K (A1/P1 tested). Use K from Bambu Flow Dynamics Calibration. Disable for Orca PA tests."
# version = "1.1.0"
# ///
#
# NOTE: The block above is PEP 723 inline metadata read by OrcaSlicer.
# Keep its "# " prefixes and "# ///" delimiters intact. When releasing,
# bump "version" here and use a matching Git tag (e.g. v1.1.0).
# The "_any.py" filename suffix marks the plugin as platform-independent
# for Orca Cloud uploads; do not rename the file without that suffix.

# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) hyyz17200
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License as published by the Free
# Software Foundation, either version 3 of the License, or (at your option)
# any later version. It is distributed WITHOUT ANY WARRANTY; see the LICENSE
# file for details.
#
# This project is independent of, and not endorsed by, Bambu Lab or the
# OrcaSlicer project.

"""Bambu Native PA - OrcaSlicer slicing pipeline plugin.

What it does
------------
For Bambu Lab printer presets, OrcaSlicer writes pressure advance as::

    M900 K0.054 L1000 M10 ; Override pressure advance value

For regular prints the plugin rewrites these lines to the shorter
native Bambu form, keeping the K value text and any comment unchanged::

    M900 K0.054 ; Override pressure advance value

Use the measured K from a Flow Dynamics Calibration run initiated in Bambu
Studio, or read the measured K for this filament on the printer's filament
panel if the model displays it. Enter that K in Orca's filament preset.
Orca PA calibration results belong to Orca's PA workflow.

Adaptive PA and Orca PA calibration
-----------------------------------
If any configured filament has both PA and Adaptive PA enabled, the plugin
skips the entire plate before opening the G-code.
Either standalone PA Pattern layer marker causes the plugin to skip the
entire file. Line and Tower use the ordinary PA writer and expose no
reliable task identifier to this hook, but their test K values normally
differ from the filament K, which skips the plate (see below). Disabling
the plugin for those tests is still recommended.

What it does NOT do
-------------------
* It does not convert, scale or recalculate K. The number Orca generated is
  copied verbatim, so K must be calibrated for the PA behaviour the firmware
  applies to the native command. Values tuned for Orca's original command
  are not guaranteed to give the same result.
* It does not detect the physical printer the file is sent to. It only
  checks the printer model of the preset used for slicing.

Command selection
-----------------
Only the full Orca command with its standard override comment and an enabled
filament's fixed K qualifies. Conversion is all-or-nothing: if any command
in that exact writer format carries another K, the whole plate is skipped
unchanged. Zero matches skip the plate, including on a second run. Template or calibration lines identical to the writer's output
can also qualify. The export hook provides no per-line source information.

Runtime
-------
Runs inside OrcaSlicer's embedded Python interpreter, standard library only.
No network access and no subprocesses. The ``orca`` module is provided by
OrcaSlicer at runtime and is not installable from PyPI; tests use a fake.
"""

from decimal import Decimal, InvalidOperation
import math
import os
import re
import orca
import shutil
import stat
import tempfile
import time


# In the maintainer's prints, a K obtained with Bambu Studio flow dynamics
# calibration (manual lines or sensor-based calibration on supported hardware)
# gave consistent compensation across the tested flows and accelerations in
# Bambu Studio. Reusing that K in Orca's fixed linear mode did not.
# The maintainer interprets native K as one filament calibration input to a
# nonlinear compensation model in the firmware. The internal fit is unknown.
# Orca Adaptive PA instead interpolates user measurements in the slicer.
# Preserve the calibrated number and change only the command that carries it.
#
# Orca current Bambu PA format:
# M900 K0.025 L1000 M10 ; Override pressure advance value
#
# GCodeWriter::set_pressure_advance() emits this suffix and English comment.
# A rare false match is a template requesting linear PA with this same command,
# an enabled K and Orca's exact comment. The export hook cannot identify its author.
# Capture only the bytes to remove so the K spelling and spacing survive.
# The G-code is scanned as raw bytes (see find_edits()); every pattern here is
# ASCII, so non-UTF-8 bytes elsewhere in the file never need decoding.
PA_PATTERN = re.compile(
    rb"[ \t]*M900[ \t]+K(?P<k>[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
    rb"(?P<suffix>[ \t]+L1000[ \t]+M10)[ \t]*; Override pressure advance value[ \t]*"
)

# Diagnostics only, never used to rewrite: a line that starts like Orca's
# command ("M900 K... L1000 M10") but is not an exact PA_PATTERN match, e.g.
# with a different or missing comment. Reported when nothing was converted so
# a change in Orca's output format is visible. Startup forms such as
# "M900 K0.0 L1000.0 M1.0" do not count. Case-insensitive for ASCII letters only.
PA_NEAR_MISS_PATTERN = re.compile(
    rb"[ \t]*M900[ \t]+K[^ \t;]+[ \t]+L1000[ \t]+M10(?![0-9.])",
    re.IGNORECASE,
)

# CalibPressureAdvancePattern::generate_custom_gcodes() writes these comments
# on their own lines. Either boundary identifies a plate to leave untouched.
# Compared after decoding and str.strip(), so Unicode whitespace around a
# marker is ignored. PA_MARKER_NEEDLE only locates candidate lines.
PA_PATTERN_MARKERS = {
    "; start pressure advance pattern for layer",
    "; end pressure advance pattern for layer",
}
PA_MARKER_NEEDLE = b"pressure advance pattern"

UTF8_BOM = b"\xef\xbb\xbf"
LINE_END = re.compile(rb"[\r\n]")


class SkipPlate(Exception):
    """Expected reason to leave the whole plate unchanged.

    Raised by rewrite_gcode() before anything is written and reported to
    OrcaSlicer as a skipped result, not an error.
    """


class NativePAError(RuntimeError):
    """Expected, user-facing failure.

    Caught in BambuNativePACapability.execute() and reported to OrcaSlicer
    as a recoverable plugin error. Every message should state whether the
    G-code was modified (it never is when this error is raised).
    """


def fail(message):
    # Never terminate Orca's embedded Python interpreter.
    # (No sys.exit()/os._exit(): the plugin runs inside the slicer process.)
    raise NativePAError(message)


def require_bambu_printer(ctx):
    """Return the resolved printer model, or fail if it is not Bambu Lab.

    The check is a simple prefix match on "Bambu Lab " (with the trailing
    space), so "Bambu Lab A1", "Bambu Lab P1S", "Bambu Lab X1 Carbon", etc.
    are accepted, while "Bambu Lab", "Bambu Labs A1" or user-defined models
    with other names are rejected. Passing the check does NOT mean the model
    has been tested; see the README for the verified models.
    """
    # Read the resolved model of this slice, not the editable preset name,
    # active GUI selection, filament brand, or generic G-code flavor.
    # At psGCodePostProcess, Orca exposes the full export config via this API.
    try:
        model = ctx.config_value("printer_model")
    except Exception as exc:
        fail(
            "Unable to read printer_model from OrcaSlicer. "
            "Use a build with slicing-context config support. "
            f"The G-code was NOT modified. Details: {exc}"
        )

    # Fail closed if the API cannot identify a Bambu Lab printer preset.
    # This checks the preset, not the physical destination printer.
    if not isinstance(model, str) or not model.strip():
        fail(
            "Cannot identify the selected printer model. "
            "Bambu Native PA requires a Bambu Lab printer preset. "
            "The G-code was NOT modified."
        )

    model = model.strip()
    if not model.startswith("Bambu Lab "):
        fail(
            f"Unsupported printer model: {model!r}. "
            "Bambu Native PA is for Bambu Lab printer presets only. "
            "Remove this plugin from the current process preset. "
            "The G-code was NOT modified."
        )
    return model


def config_items(ctx, key):
    """Read one resolved Orca numeric or boolean vector."""
    try:
        value = ctx.config_value(key)
    except Exception as exc:
        fail(f"Unable to read {key}: {exc}. The G-code was NOT modified.")
    if not isinstance(value, str) or not value.strip():
        fail(f"Missing {key} in the slice config. The G-code was NOT modified.")
    return [item.strip() for item in value.split(",")]


def read_pa_flags(ctx, key):
    flags = config_items(ctx, key)
    if any(item not in ("0", "1") for item in flags):
        fail(f"Invalid {key} in the slice config. The G-code was NOT modified.")
    return [item == "1" for item in flags]


def slot_value(values, index):
    # ConfigOptionVector::get_at() uses its first entry past the end.
    return values[index] if index < len(values) else values[0]


def enabled_k_values(ctx, enabled):
    # Slots sharing a K need the same suffix removed. Keeping K and command
    # order intact makes tracking the active slot during the rewrite unnecessary.
    values = config_items(ctx, "pressure_advance")
    allowed = set()
    for i in range(max(len(values), len(enabled))):
        if slot_value(enabled, i):
            try:
                k = float(slot_value(values, i))
            except ValueError:
                fail("Invalid pressure_advance in the slice config. The G-code was NOT modified.")
            if not math.isfinite(k) or k < 0:
                fail("Invalid pressure_advance in the slice config. The G-code was NOT modified.")
            # Match the writer's std::setprecision(4) with defaultfloat.
            # Round the setting once. The command itself must equal that value.
            allowed.add(Decimal(format(k, ".4g")))
    return allowed


def line_bounds(data, pos, floor):
    """Return (start, end) of the line containing data[pos].

    Lines end at "\\n", "\\r" or "\\r\\n"; end excludes the terminator. floor
    is a position no candidate line starts before (0, or the end of the
    previous line examined). Bounding the backward search by floor and
    finding the nearest CR or LF in one forward search keeps the whole scan
    linear for LF, CR, CRLF and mixed files. Searching for one terminator
    first and then the other would rescan to the end of a file that never
    uses the first one.
    """
    start = max(data.rfind(b"\n", floor, pos), data.rfind(b"\r", floor, pos)) + 1
    start = max(start, floor)
    match = LINE_END.search(data, pos)
    return start, (match.start() if match else len(data))


def line_number(data, line_start):
    """1-based line number of the line starting at line_start.

    Counts terminators the same way as line_bounds() (CRLF is one). Used
    only for the few lines quoted in a skip message.
    """
    return (data.count(b"\n", 0, line_start) + data.count(b"\r", 0, line_start)
            - data.count(b"\r\n", 0, line_start) + 1)


def line_text(data, start, end):
    # Message text only. surrogateescape keeps undecodable bytes visible;
    # execute() escapes them before the message reaches Orca.
    return data[start:end].decode("utf-8", errors="surrogateescape").strip()


MESSAGE_LINE_LIMIT = 5


class LineSample:
    """Count matching lines but keep only the first few spans for a message.

    A file can contain a huge number of matching lines; storing all of them
    would add memory proportional to the match count for no benefit.
    """

    def __init__(self, limit=MESSAGE_LINE_LIMIT):
        self.limit = limit
        self.count = 0
        self.spans = []

    def add(self, start, end):
        self.count += 1
        if len(self.spans) < self.limit:
            self.spans.append((start, end))


def format_lines(data, sample):
    """Format a LineSample for a user-facing message."""
    details = "\n".join(
        f"  line {line_number(data, start)}: {line_text(data, start, end)}"
        for start, end in sample.spans
    )
    if sample.count > len(sample.spans):
        details += f"\n  ... and {sample.count - len(sample.spans)} more"
    return details


def find_edits(data, allowed):
    """Return the (left, right) byte spans to delete, one per converted command.

    `data` is the whole G-code file as bytes. Conversion is all-or-nothing:
    SkipPlate is raised when an Orca PA Pattern marker is found, when any
    writer-format command carries a K that is not an enabled fixed-PA value,
    or when no command qualifies. Converting only some commands would leave
    linear and native PA mixed in one print.

    Only lines that can matter are examined: lines containing the Pattern
    marker text, and lines containing "M900"/"m900". Every pattern needs one
    of these, so skipping all other lines changes no result. Each line is
    examined once.
    """
    bom = len(UTF8_BOM) if data.startswith(UTF8_BOM) else 0

    # 1. Pattern markers take precedence over everything else, wherever
    #    they appear in the file.
    pos = floor = 0
    while (pos := data.find(PA_MARKER_NEEDLE, pos)) != -1:
        start, end = line_bounds(data, pos, floor)
        if start == 0:
            start = bom
        if line_text(data, start, end) in PA_PATTERN_MARKERS:
            raise SkipPlate("skipped Orca PA Pattern calibration. The G-code was NOT modified.")
        pos = floor = end

    # 2. Candidate PA lines. find(b"900") is much faster than a regex here;
    #    the preceding-byte check drops feed rates such as "F9000".
    edits = []
    unexpected = LineSample()
    near_misses = LineSample()
    pos = floor = 0
    while (pos := data.find(b"900", pos)) != -1:
        if pos == 0 or data[pos - 1] not in b"Mm":
            pos += 3
            continue
        start, end = line_bounds(data, pos, floor)
        if start == 0:
            start = bom
        pos = floor = end
        match = PA_PATTERN.fullmatch(data, start, end)
        if not match:
            if PA_NEAR_MISS_PATTERN.match(data, start, end):
                near_misses.add(start, end)
            continue
        try:
            k = Decimal(match["k"].decode("ascii"))
        except InvalidOperation:
            k = None
        if k is not None and k in allowed:
            # Once the plate is going to be skipped, the spans are not needed.
            if not unexpected.count:
                edits.append(match.span("suffix"))
        else:
            # E.g. Orca PA Line/Tower values, a K for a filament with PA
            # disabled, or a K written with more digits than Orca uses.
            unexpected.add(start, end)
            edits.clear()

    if unexpected.count:
        raise SkipPlate(
            f"skipped plate: {unexpected.count} Orca PA command(s) use a K that "
            "is not set for any PA-enabled filament (e.g. an Orca PA Line or "
            "Tower test). Converting only some commands would mix PA modes. "
            "The G-code was NOT modified.\n"
            f"{format_lines(data, unexpected)}"
        )

    if not edits:
        if near_misses.count:
            raise SkipPlate(
                f"0 matching fixed PA commands, but {near_misses.count} line(s) "
                "look like Orca's PA command without its exact format. Orca may "
                "have changed its PA output; check before relying on this plugin. "
                "The G-code was NOT modified.\n"
                f"{format_lines(data, near_misses)}"
            )
        raise SkipPlate("0 matching fixed PA commands. The G-code was NOT modified.")

    return edits


def write_edited(out, data, edits):
    """Write `data` to the binary stream `out` without the `edits` spans.

    Unchanged ranges are written straight from a memoryview, so the edited
    file is never assembled as a second copy in memory.
    """
    previous = 0
    with memoryview(data) as view:
        for left, right in edits:
            out.write(view[previous:left])
            previous = right
        out.write(view[previous:])


def rewrite_gcode(path, allowed):
    """Rewrite the file and return the number of converted commands (>= 1).

    Raises SkipPlate (see find_edits()) or NativePAError without touching
    the file. The file is read once as raw bytes: memory use is about the
    size of the G-code plus one span per converted command (diagnostics keep
    only a count and the first few lines). Every byte outside the removed
    " L1000 M10" spans (BOM, line endings, non-UTF-8 comments) is written
    back unchanged.
    """
    if not os.path.isfile(path):
        fail(f"G-code file does not exist: {path}. The G-code was NOT modified.")

    try:
        with open(path, "rb") as f:
            data = f.read()
    except Exception as e:
        fail(f"Unable to read G-code: {e}. The G-code was NOT modified.")

    edits = find_edits(data, allowed)

    # Atomic replacement:
    # write a temporary file first, then replace the original only after
    # everything has passed validation.
    #
    # Notes:
    # - The temp file is created in the SAME directory as the G-code, because
    #   os.replace() is only atomic within one filesystem/volume.
    # - The temp file name starts with "." so it is hidden on POSIX systems;
    #   cleanup is attempted if anything goes wrong.
    # - os.replace() overwrites the target on all platforms. On Windows it
    #   can fail if another process holds the G-code open without delete
    #   sharing. Retry briefly before reporting the error.
    # - The plugin never intends to change file permissions. NamedTemporaryFile
    #   creates files with mode 0600 (owner-only) on Linux/macOS, and the
    #   replaced file would inherit that mode. shutil.copymode() therefore
    #   copies the original G-code's permission bits onto the temp file
    #   before the replacement. Owner/group are not copied; the new file
    #   belongs to the user running OrcaSlicer, which is normally the owner
    #   of the original.
    # - A read-only G-code file behaves differently per platform. On
    #   Linux/macOS, replacement depends on the directory's permissions, so a
    #   read-only (e.g. 0444) file is replaced and the new file keeps 0444.
    #   On Windows, copymode() only copies the read-only attribute, and
    #   os.replace() refuses a read-only target. The plugin then removes the
    #   temp copy and reports that the file is read-only.
    # - The data is not fsync'ed: replacement is atomic for other readers,
    #   but not guaranteed durable across a sudden power loss.
    directory = os.path.dirname(os.path.abspath(path))

    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=directory,
            prefix=".bambu_native_pa_",
            suffix=".tmp",
            delete=False
        ) as tmp:
            temp_path = tmp.name
            write_edited(tmp, data, edits)

        # Keep the original file's permission bits (see notes above).
        shutil.copymode(path, temp_path)
        max_attempts = 5 if os.name == "nt" else 1
        for attempt in range(1, max_attempts + 1):
            try:
                os.replace(temp_path, path)
                break
            except PermissionError:
                if attempt == max_attempts:
                    raise
                time.sleep(0.05)

    except Exception as e:
        if temp_path:
            try:
                if os.name == "nt" and not (os.stat(temp_path).st_mode & stat.S_IWRITE):
                    # copymode() may have copied the target's read-only attribute.
                    os.chmod(temp_path, stat.S_IWRITE)
                os.remove(temp_path)
            except OSError:
                pass

        # Any failure here happens before or inside os.replace(), which
        # either swaps the whole file or leaves the original in place.
        if os.name == "nt" and isinstance(e, PermissionError):
            try:
                read_only = not (os.stat(path).st_mode & stat.S_IWRITE)
            except OSError:
                read_only = False
            if read_only:
                # The WinError names the temp copy, which no longer exists.
                fail(
                    "Unable to write modified G-code because the file is "
                    f"read-only: {path}. The G-code was NOT modified."
                )
        fail(f"Unable to write modified G-code: {e}. The G-code was NOT modified.")

    return len(edits)


class BambuNativePACapability(orca.slicing.SlicingPipelineCapabilityBase):
    """Slicing pipeline capability that performs the rewrite.

    OrcaSlicer calls execute() at several pipeline steps; this capability
    only acts at psGCodePostProcess, i.e. after the G-code file has been
    written and before it is exported/sent. Because of that, the slicer's
    G-code preview may still show the original "L1000 M10" text.
    """

    def get_name(self):
        # User-visible name in OrcaSlicer's plugin UI. Keep it stable between
        # releases so existing process presets keep finding the plugin.
        return "Bambu Native PA"

    def execute(self, ctx):
        # All other pipeline steps are a successful no-op.
        if ctx.step != orca.slicing.Step.psGCodePostProcess:
            return orca.ExecutionResult.success()

        def safe_message(message):
            # Orca's C++ API requires UTF-8, including for paths and excerpts.
            return message.encode("utf-8", errors="backslashreplace").decode("utf-8")

        # Expected failures (NativePAError) are returned as a recoverable
        # error so OrcaSlicer can show the message to the user; the G-code is
        # guaranteed unmodified in that case. Any other exception indicates a
        # bug and is deliberately left to propagate to OrcaSlicer.
        try:
            model = require_bambu_printer(ctx)
            enabled = read_pa_flags(ctx, "enable_pressure_advance")
            adaptive = read_pa_flags(ctx, "adaptive_pressure_advance")
            if any(slot_value(enabled, i) and slot_value(adaptive, i)
                   for i in range(max(len(enabled), len(adaptive)))):
                raise SkipPlate(
                    "skipped plate because Adaptive PA is enabled. "
                    "The G-code was NOT modified."
                )
            if not ctx.gcode_path:
                fail("No G-code path was supplied by OrcaSlicer. The G-code was NOT modified.")
            if not any(enabled):
                raise SkipPlate("PA disabled for all filaments. The G-code was NOT modified.")
            count = rewrite_gcode(ctx.gcode_path, enabled_k_values(ctx, enabled))
        except SkipPlate as exc:
            return orca.ExecutionResult.skipped(safe_message(f"Bambu Native PA ({model}): {exc}"))
        except NativePAError as exc:
            return orca.ExecutionResult.failure(
                orca.PluginResult.RecoverableError, safe_message(str(exc))
            )

        return orca.ExecutionResult.success(
            safe_message(f"Bambu Native PA ({model}): converted {count} command(s).")
        )


# Plugin entry point. OrcaSlicer discovers the class decorated with
# @orca.plugin and calls register_capabilities() when the plugin is loaded.
@orca.plugin
class BambuNativePAPlugin(orca.base):
    def register_capabilities(self):
        orca.register_capability(BambuNativePACapability)
