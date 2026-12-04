# /// script
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Bambu Native PA"
# author = "hyyz17200"
# description = "Converts Orca Bambu PA commands to native M900 K commands. Bambu Lab presets only. Tested on A1 and P1 printers; other models unverified."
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

This plugin rewrites every such line in the exported G-code to the shorter
native Bambu form, keeping the K value text and any comment unchanged::

    M900 K0.054 ; Override pressure advance value

What it does NOT do
-------------------
* It does not convert, scale or recalculate K. The number Orca generated is
  copied verbatim, so K must be calibrated for the PA behaviour the firmware
  applies to the native command. Values tuned for Orca's original command
  are not guaranteed to give the same result.
* It does not detect the physical printer the file is sent to. It only
  checks the printer model of the preset used for slicing.
* It is NOT idempotent. Running it twice on the same file fails on the
  second run (the already-converted "M900 K..." lines are treated as
  unexpected M900 syntax). Do not combine it with another script or plugin
  that performs the same rewrite.

Safety model ("fail closed")
----------------------------
Any doubt aborts the rewrite and reports an error, leaving the G-code file
byte-for-byte unchanged. This includes: non-Bambu or unknown printer model,
unreadable file, unrecognised active M900 syntax, or zero matching PA
commands. The file is only replaced after every check has passed.

Runtime
-------
Runs inside OrcaSlicer's embedded Python interpreter, standard library only.
No network access and no subprocesses. The ``orca`` module is provided by
OrcaSlicer at runtime and is not installable from PyPI; tests use a fake.
"""

import os
import re
import orca
import shutil
import tempfile


# Orca current Bambu PA format:
# M900 K0.025 L1000 M10 ; Override pressure advance value
#
# Deliberately strict:
# If Orca changes the command format in a future version,
# this script should FAIL instead of silently doing the wrong thing.
#
# Pattern notes (matched against one line with its line ending removed):
# - indent:   leading whitespace, re-emitted unchanged.
# - k:        the K number exactly as written, including sign, decimals and
#             exponent forms such as "2.5e-2". It is never parsed as a float,
#             so formatting and precision are preserved byte-for-byte.
# - L1000 and M10 must be these exact literals. A different L/M value means
#   Orca's output has changed and the line is rejected (see ANY_M900_PATTERN)
#   rather than guessed at.
# - trailing: optional whitespace plus an inline "; comment", re-emitted.
# - IGNORECASE also accepts lowercase "m900 k... l1000 m10".
PA_PATTERN = re.compile(
    r'^'
    r'(?P<indent>\s*)'
    r'M900\s+'
    r'K(?P<k>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)'
    r'\s+L1000'
    r'\s+M10'
    r'(?P<trailing>\s*(?:;.*)?)'
    r'$',
    re.IGNORECASE
)

# Known native Bambu M900 commands that must be left untouched.
# Only the bare forms "M900 S", "M900 C" and "M900 R" (optionally followed by
# a comment) are whitelisted; they can come from Bambu Lab's own machine
# G-code in the printer preset.
#
# On Bambu firmware these bare forms appear to control the printer's PA
# calibration state. Based on observed behaviour only (NOT confirmed by any
# official documentation), the letters are believed to mean:
#   S = Save, C = Clear, R = Restore
# This plugin does not rely on that interpretation; it only passes these
# lines through unchanged. Any of these letters followed by a value
# (e.g. "M900 S1") is NOT whitelisted and will abort the rewrite as
# unexpected syntax.
NATIVE_M900_PATTERN = re.compile(
    r'^\s*M900\s+(?:S|C|R)\s*(?:;.*)?$',
    re.IGNORECASE
)

# Also detect unexpected compact or line-numbered M900 commands.
# They are rejected, not rewritten, because their syntax is not verified.
#
# This is the catch-all safety net, checked only after PA_PATTERN and
# NATIVE_M900_PATTERN did not match. It catches:
# - optional line numbers:   "N123 M900 ..."
# - zero-padded codes:       "M0900 ..."
# - any other parameters:    "M900 K0.02" (already converted, i.e. a second
#                            run), "M900 K0.02 L1000 M20", "M900K0.02", ...
# "(?!\d)" prevents false positives on unrelated codes such as M9000.
ANY_M900_PATTERN = re.compile(
    r'^\s*(?:N\d+\s*)?M0*900(?!\d)',
    re.IGNORECASE
)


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


def rewrite_gcode(path):
    """Rewrite Orca Bambu PA commands in the G-code file at ``path``.

    Returns the number of converted lines. Raises NativePAError (via fail())
    without touching the file if anything unexpected is found.

    Processing is two-phase: the whole file is read and transformed in
    memory, validated, and only then written back atomically. Memory use is
    therefore proportional to the G-code size.
    """
    if not os.path.isfile(path):
        fail(f"G-code file does not exist: {path}")

    # newline="" disables universal-newline translation: readlines() still
    # splits on "\r\n", "\n" and "\r", but each line keeps its original
    # terminator so it can be written back unchanged.
    # The file is decoded as UTF-8 (OrcaSlicer's output encoding). A file
    # that is not valid UTF-8 fails here, before anything is modified.
    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            lines = f.readlines()
    except Exception as e:
        fail(f"Unable to read G-code: {e}")

    output = []
    matched_count = 0
    abnormal_m900 = []

    # The order of the checks below matters:
    #   1. full-line comments      -> copied unchanged
    #   2. PA_PATTERN              -> rewritten
    #   3. NATIVE_M900_PATTERN     -> copied unchanged
    #   4. ANY_M900_PATTERN        -> recorded as abnormal (aborts later)
    #   5. everything else         -> copied unchanged
    # Abnormal lines are collected rather than failing immediately so the
    # error message can list all of them at once.
    for line_number, line in enumerate(lines, start=1):

        # Preserve original LF / CRLF exactly.
        if line.endswith("\r\n"):
            content = line[:-2]
            newline = "\r\n"
        elif line.endswith("\n"):
            content = line[:-1]
            newline = "\n"
        elif line.endswith("\r"):
            content = line[:-1]
            newline = "\r"
        else:
            content = line
            newline = ""

        # Ignore commented-out G-code such as:
        # ;M900 K...
        # Only lines that START with ";" (after whitespace) are skipped.
        # Inline comments after a command are handled by the patterns.
        stripped = content.lstrip()
        if stripped.startswith(";"):
            output.append(line)
            continue

        # Target Orca Bambu linear-PA command.
        m = PA_PATTERN.match(content)

        if m:
            matched_count += 1

            # Keep K exactly as Orca generated it.
            # Only remove "L1000 M10".
            replacement = (
                f"{m.group('indent')}"
                f"M900 K{m.group('k')}"
                f"{m.group('trailing')}"
                f"{newline}"
            )

            output.append(replacement)
            continue

        # Known A1-native M900 commands are safe and untouched.
        if NATIVE_M900_PATTERN.match(content):
            output.append(line)
            continue

        # Any other active M900 is unexpected.
        if ANY_M900_PATTERN.match(content):
            abnormal_m900.append((line_number, content))
            output.append(line)
            continue

        output.append(line)

    # Abort before modifying the file if anything suspicious was found.
    if abnormal_m900:
        details = "\n".join(
            f"  line {line_no}: {text}"
            for line_no, text in abnormal_m900[:10]
        )

        if len(abnormal_m900) > 10:
            details += f"\n  ... and {len(abnormal_m900) - 10} more"

        fail(
            "Unexpected M900 command(s) found.\n"
            "The G-code was NOT modified.\n"
            f"{details}"
        )

    # Zero matches is treated as an error, not a no-op: it usually means
    # pressure advance is disabled in the filament preset, the file was
    # already converted, or Orca changed its output format. In all cases
    # the user should notice rather than print with unexpected PA.
    if matched_count == 0:
        fail(
            "No Orca Bambu PA command matched.\n"
            "Expected something like:\n"
            "  M900 K0.025 L1000 M10\n"
            "The G-code was NOT modified.\n"
            "Check that Enable Pressure Advance is enabled, or that Orca "
            "has not changed its Bambu PA output format."
        )

    # Final safety verification in memory.
    # Defence in depth: by construction no Orca-format PA line should remain,
    # but re-checking the output guards against future edits to the loop.
    for line_number, line in enumerate(output, start=1):
        content = line.rstrip("\r\n")

        if PA_PATTERN.match(content):
            fail(
                f"Internal verification failed: linear PA command still "
                f"exists at line {line_number}. "
                "The G-code was NOT modified."
            )

    # Atomic replacement:
    # write a temporary file first, then replace the original only after
    # everything has passed validation.
    #
    # Notes:
    # - The temp file is created in the SAME directory as the G-code, because
    #   os.replace() is only atomic within one filesystem/volume.
    # - The temp file name starts with "." so it is hidden on POSIX systems;
    #   it is deleted again if anything goes wrong.
    # - os.replace() overwrites the target on all platforms. On Windows it
    #   can fail if another process holds the G-code open without delete
    #   sharing (e.g. antivirus scanning); the original is then left intact
    #   and the error is reported.
    # - The plugin never intends to change file permissions. NamedTemporaryFile
    #   creates files with mode 0600 (owner-only) on Linux/macOS, and the
    #   replaced file would inherit that mode. shutil.copymode() therefore
    #   copies the original G-code's permission bits onto the temp file
    #   before the replacement. (On Windows this only affects the read-only
    #   flag.) Owner/group are not copied; the new file belongs to the user
    #   running OrcaSlicer, which is normally the owner of the original.
    # - The data is not fsync'ed: replacement is atomic for other readers,
    #   but not guaranteed durable across a sudden power loss.
    directory = os.path.dirname(os.path.abspath(path))

    temp_path = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=directory,
            prefix=".bambu_native_pa_",
            suffix=".tmp",
            delete=False
        ) as tmp:
            temp_path = tmp.name
            tmp.writelines(output)

        # Keep the original file's permission bits (see notes above).
        shutil.copymode(path, temp_path)
        os.replace(temp_path, path)

    except Exception as e:
        if temp_path:
            try:
                if os.path.exists(temp_path):
                    os.remove(temp_path)
            except Exception:
                pass

        fail(f"Unable to write modified G-code: {e}")

    return matched_count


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

        # Expected failures (NativePAError) are returned as a recoverable
        # error so OrcaSlicer can show the message to the user; the G-code is
        # guaranteed unmodified in that case. Any other exception indicates a
        # bug and is deliberately left to propagate to OrcaSlicer.
        try:
            model = require_bambu_printer(ctx)
            if not ctx.gcode_path:
                fail("No G-code path was supplied by OrcaSlicer.")
            count = rewrite_gcode(ctx.gcode_path)
        except NativePAError as exc:
            return orca.ExecutionResult.failure(
                orca.PluginResult.RecoverableError, str(exc)
            )

        return orca.ExecutionResult.success(
            f"Bambu Native PA ({model}): converted {count} command(s)."
        )


# Plugin entry point. OrcaSlicer discovers the class decorated with
# @orca.plugin and calls register_capabilities() when the plugin is loaded.
@orca.plugin
class BambuNativePAPlugin(orca.base):
    def register_capabilities(self):
        orca.register_capability(BambuNativePACapability)
