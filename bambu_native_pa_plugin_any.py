# /// script
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Bambu Native PA"
# author = "hyyz17200"
# description = "Overrides Bambu printer slot K: writes the filament K as native M900 K, aiming to match slot values (A1/P1 tested). Use K from Bambu Flow Dynamics Calibration. Disable for Orca PA tests."
# version = "1.2.0"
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

Purpose
-------
Bambu Lab printers apply the K stored for each filament slot; Bambu Studio
writes no K into the G-code for them. OrcaSlicer can write a filament's K,
but its command (L1000 M10) switches the firmware to a linear PA model with a
single static K. This plugin turns it into the native M900 K command, which
the firmware applies with its own PA model, as it does for a slot value. A K
entered in Orca's filament preset then overrides the slot K for the print;
the design goal is that it behaves like the same K set on the printer.
Filaments with PA disabled get no PA
command and keep the printer's slot K, as with Bambu Studio.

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

Notifications
-------------
Results are shown as OrcaSlicer notifications once the slicing job reports
completion. A change of selected plate or project discards the notification.
A teal notification reports a conversion or an expected skip. An orange one
stays open when a result needs attention, such as an unexpected K or lines
resembling Orca's PA command in another format.
Failures are returned to OrcaSlicer, which stops the operation and shows its
own error. See record_result() and on_lifecycle_event().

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
filament's fixed K qualifies. The comparison ignores digits after the third
decimal place. A K mismatch in any command in that exact writer format skips
the whole plate. Zero matches skip the plate, including on a second run.
Template or calibration lines identical to the writer's output can also
qualify. The export hook provides no per-line source information.

Runtime
-------
Runs inside OrcaSlicer's embedded Python interpreter, standard library only.
No network access and no subprocesses. The ``orca`` module is provided by
OrcaSlicer at runtime and is not installable from PyPI; tests use a fake.
"""

from decimal import Decimal, InvalidOperation, ROUND_DOWN
import math
import os
import re
import orca
import shutil
import stat
import tempfile
import threading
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
LINE_INDENT = re.compile(rb"[ \t]*")
K_COMPARISON_STEP = Decimal("0.001")


class SkipPlate(Exception):
    """Expected reason to leave the whole plate unchanged.

    Raised before anything is written and reported to OrcaSlicer as a
    skipped result, not an error. `warning` marks a skip the user should
    look at: the plate may be an ordinary print that silently keeps Orca's
    linear PA. Other skips (Adaptive PA, PA off, a PA Pattern test, no Orca
    PA command) are the expected outcome for that plate.
    """

    def __init__(self, message, warning=False):
        super().__init__(message)
        self.warning = warning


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


def comparison_k(k):
    """Truncate fractional digits beyond the third decimal place."""
    if k.as_tuple().exponent < -3:
        return k.quantize(K_COMPARISON_STEP, rounding=ROUND_DOWN)
    return k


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
            # Model Orca's four-significant-digit writer, then ignore digits
            # beyond the third decimal place in the comparison. Orca exposes
            # a serialized config value that can lose precision before .4g.
            allowed.add(comparison_k(Decimal(format(k, ".4g"))))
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
    # Preserve undecodable bytes as surrogates for later escaping in messages.
    return data[start:end].decode("utf-8", errors="surrogateescape").strip()


MESSAGE_LINE_LIMIT = 5
MESSAGE_LINE_LENGTH = 240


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


def line_excerpt(data, start, end):
    start = LINE_INDENT.match(data, start, end).end()
    # Decode only enough bytes for the excerpt, allowing four per UTF-8
    # character. Apply the length limit after escaping invalid bytes.
    excerpt_end = min(end, start + 4 * MESSAGE_LINE_LENGTH)
    excerpt = safe_message(line_text(data, start, excerpt_end))
    if excerpt_end < end or len(excerpt) > MESSAGE_LINE_LENGTH:
        return excerpt[:MESSAGE_LINE_LENGTH - 3].rstrip() + "..."
    return excerpt


def format_lines(data, sample):
    """Format a LineSample for a user-facing message."""
    details = "\n".join(
        f"  line {line_number(data, start)}: {line_excerpt(data, start, end)}"
        for start, end in sample.spans
    )
    if sample.count > len(sample.spans):
        details += f"\n  ... and {sample.count - len(sample.spans)} more"
    return details


def find_edits(data, allowed):
    """Return (edits, near_misses) for the whole G-code file.

    `edits` holds the (left, right) byte spans to delete, one per converted
    command. `near_misses` is a LineSample of lines that resemble Orca's PA
    command in another format; they are never changed, but the caller warns
    about them even when other commands were converted.

    `data` is the whole G-code file as bytes. Conversion is all-or-nothing:
    SkipPlate is raised when an Orca PA Pattern marker is found, when any
    writer-format command carries a K that differs from all enabled fixed-PA
    values at the comparison precision, or when no command qualifies.
    Converting only some commands would leave
    linear and native PA mixed in one print. Messages state only the reason;
    execute() adds that the G-code was not modified.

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
            # The test prints with Orca's own PA as intended: no warning.
            raise SkipPlate("Orca PA Pattern test detected. "
                            "Disable this plugin for Orca PA tests.")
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
            matches_k = k >= 0 and comparison_k(k) in allowed
        except InvalidOperation:
            matches_k = False
        if matches_k:
            # Once the plate is going to be skipped, the spans are not needed.
            if not unexpected.count:
                edits.append(match.span("suffix"))
        else:
            # E.g. Orca PA Line/Tower values, a K for a filament with PA
            # disabled.
            unexpected.add(start, end)
            edits.clear()

    if unexpected.count:
        raise SkipPlate(
            f"{unexpected.count} Orca PA command(s) use a K that is not set for "
            "any PA-enabled filament, e.g. in an Orca PA Line or Tower test. "
            "Converting only some commands would mix PA modes.\n"
            f"{format_lines(data, unexpected)}",
            warning=True,
        )

    if not edits:
        if near_misses.count:
            raise SkipPlate(
                f"No exact Orca PA command, but {near_misses.count} line(s) look "
                "like Orca's PA command in another format. Orca may have changed "
                "its PA output; check before relying on this plugin.\n"
                f"{format_lines(data, near_misses)}",
                warning=True,
            )
        raise SkipPlate("No Orca fixed PA command found.")

    return edits, near_misses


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
    """Rewrite the file and return (count, near_misses).

    `count` is the number of converted commands (>= 1). `near_misses` is ""
    or a message about lines that resemble Orca's PA command in another
    format and were left unchanged.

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

    edits, near_misses = find_edits(data, allowed)
    near_text = ""
    if near_misses.count:
        near_text = (
            f"{near_misses.count} other line(s) look like Orca's PA command in "
            "another format and were left unchanged. Orca may have changed its "
            "PA output; check this G-code.\n"
            f"{format_lines(data, near_misses)}"
        )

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

    return len(edits), near_text


def safe_message(message):
    # Orca's C++ API requires UTF-8, including for paths and excerpts.
    return message.encode("utf-8", errors="backslashreplace").decode("utf-8")


# Notification levels, as orca.host.ui.NotificationLevel member names. Orca
# derives the colour from the level; a plugin cannot choose a colour itself.
#   Regular: teal accent, fades after about 10 s.
#   Warning: orange accent and tinted background, stays open until closed.
# A message box is deliberately not used: the completion event runs inside
# Orca's own handler, where a modal dialog would hold up "Slice all" at every
# plate until it is dismissed.
NOTIFY_INFO = "RegularNotificationLevel"
NOTIFY_WARNING = "WarningNotificationLevel"

# Result of the last run, waiting for OrcaSlicer's SlicingJobComplete event.
# execute() runs on the slicing worker thread, where calling orca.host.ui can
# deadlock; the event arrives later on the UI thread. One slot is enough:
# Orca reports a job complete before it starts the next one, and "Slice all"
# reports each plate before slicing the next. Slice assignment and list.pop()
# are single operations under the GIL, so neither thread sees a half-written
# slot.
#
# OrcaSlicer 2.5.3 gives the completion event no job id. A job that Orca
# cancels internally (e.g. after a setting change) posts no completion event,
# so its result would wait for the next job. Every job that slices or exports
# G-code fires SliceStarted or GCodeExportStarted before the plugin runs, and
# both clear the slot. A later job that only reuses finished G-code (export or
# upload of an already sliced plate) fires neither, so a result left by such
# a cancelled job can still appear if the selected plate and project have
# stayed the same; Orca gives a plugin no way to identify that job.
_pending = []

# Set when the selected plate or its project changes. Keep this set until
# the next SliceStarted, since a selection change can arrive before the
# worker records its result. Even a nameless toast could then be mistaken
# for a result of the newly selected plate.
#
# This is a safeguard only: in OrcaSlicer 2.5.3 the UI does not let the user
# select another plate or create, open or close a project while a slice is
# running (only cancelling is possible), so a job's notification is normally
# never dropped here. The completion event does not name the plate, so the
# plugin does not rely on that UI restriction.
_plate_changed = [False]


def record_result(level, detail):
    _pending[:] = [(level, detail)]


def take_result():
    """Return and clear the recorded (level, detail), or None if there is none."""
    try:
        return _pending.pop()
    except IndexError:
        return None


def reported_when_job_completes():
    """Whether OrcaSlicer fires SlicingJobComplete after this run.

    OrcaSlicer 2.5.3 runs psGCodePostProcess on the slicing worker thread
    when a Bambu Lab plate finishes slicing, and for other presets on G-code
    export and upload; all of these belong to a slicing job. For other
    presets it also runs while packing G-code into a 3MF, on the UI thread and
    outside any job. A result recorded there would be shown at a later,
    unrelated job, so it is only logged. OrcaSlicer initialises Python on the
    UI thread, so that thread is Python's main thread; ctx.output_name is not
    used because pre-processing scripts can rename it.
    """
    return threading.current_thread() is not threading.main_thread()


def plate_label():
    """Return ", plate N" for the plate Orca has selected, or "" if unknown.

    Notifications are shown only if the selection was stable during the job.
    "Slice all" selects the next plate after the completion event and before
    that plate's SliceStarted event.
    """
    try:
        index = orca.host.model().current_plate_index()
    except Exception:
        return ""
    if not isinstance(index, int) or index < 0:
        return ""
    return f", plate {index + 1}"


def show_result(level, detail):
    ui = orca.host.ui
    ui.push_notification(getattr(ui.NotificationLevel, level),
                         safe_message(f"Bambu Native PA{plate_label()}: {detail}"))


class BambuNativePACapability(orca.slicing.SlicingPipelineCapabilityBase):
    """Slicing pipeline capability that performs the rewrite.

    OrcaSlicer calls execute() at several pipeline steps; this capability
    only acts at psGCodePostProcess. For Bambu Lab presets, OrcaSlicer 2.5.3
    runs that step once when each plate finishes slicing, edits the plate's
    G-code in place and reloads the preview from it; exporting, sending or
    printing the plate afterwards reuses that file. For other presets it runs
    on a copy for each export or upload, and the preview keeps the original
    "L1000 M10" text.
    """

    def get_name(self):
        # User-visible name in OrcaSlicer's plugin UI. Keep it stable between
        # releases so existing process presets keep finding the plugin.
        return "Bambu Native PA"

    def execute(self, ctx):
        # All other pipeline steps are a successful no-op.
        if ctx.step != orca.slicing.Step.psGCodePostProcess:
            return orca.ExecutionResult.success()

        # Clear any earlier result first, so a failed run leaves only Orca's
        # own error message.
        notify = reported_when_job_completes()
        if notify:
            take_result()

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
                raise SkipPlate("Adaptive PA is enabled.")
            if not ctx.gcode_path:
                fail("No G-code path was supplied by OrcaSlicer. The G-code was NOT modified.")
            if not any(enabled):
                raise SkipPlate("PA is disabled for all filaments.")
            count, near_misses = rewrite_gcode(ctx.gcode_path, enabled_k_values(ctx, enabled))
        except SkipPlate as exc:
            detail = f"G-code NOT modified. {exc}"
            if notify:
                record_result(NOTIFY_WARNING if exc.warning else NOTIFY_INFO, detail)
            return orca.ExecutionResult.skipped(safe_message(f"Bambu Native PA ({model}): {detail}"))
        except NativePAError as exc:
            return orca.ExecutionResult.failure(
                orca.PluginResult.RecoverableError, safe_message(str(exc))
            )

        detail = f"converted {count} command(s) to native M900 K."
        if near_misses:
            detail += f" {near_misses}"
        if notify:
            record_result(NOTIFY_WARNING if near_misses else NOTIFY_INFO, detail)
        return orca.ExecutionResult.success(safe_message(f"Bambu Native PA ({model}): {detail}"))

    def on_lifecycle_event(self, event, ctx):
        """Show the recorded result once OrcaSlicer reports the job complete.

        OrcaSlicer calls this on the UI thread, inside its own completion
        handler, for every enabled plugin, whether or not the process preset
        selects this one; a job that did not run the plugin finds no result.
        Each result is shown at most once, so exporting an already sliced
        plate (a new job without a new run) shows nothing. A failed or
        cancelled job drops the result, since OrcaSlicer reports that outcome.

        A new slice or G-code export drops any result left by a job that Orca
        cancelled without a completion event. A plate or project change also
        discards the notification, even if the worker records the result
        after the change. A new slice can show its own notification.
        """
        events = orca.LifecycleEvent
        if event == events.SlicingJobComplete:
            result = take_result()
            if result is not None and not _plate_changed[0] and ctx.code == orca.LifecycleEvtCode.Ok:
                show_result(*result)
        elif event == events.SliceStarted:
            take_result()
            _plate_changed[0] = False
        elif event == events.GCodeExportStarted:
            take_result()
        elif event in (events.PlateSelected,
                       getattr(events, "NewProject", None),
                       getattr(events, "ProjectOpened", None),
                       getattr(events, "ProjectClosed", None)):
            _plate_changed[0] = True
            take_result()


# Plugin entry point. OrcaSlicer discovers the class decorated with
# @orca.plugin and calls register_capabilities() when the plugin is loaded.
@orca.plugin
class BambuNativePAPlugin(orca.base):
    def register_capabilities(self):
        orca.register_capability(BambuNativePACapability)
