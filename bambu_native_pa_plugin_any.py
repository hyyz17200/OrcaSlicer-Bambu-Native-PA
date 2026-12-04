# /// script
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Bambu Native PA"
# description = "Converts Orca Bambu PA commands to native M900 K commands. Bambu Lab presets only. Tested on A1 and P1 printers; other models unverified."
# version = "1.1.0"
# ///

import os
import re
import orca
import tempfile


# Orca current Bambu PA format:
# M900 K0.025 L1000 M10 ; Override pressure advance value
#
# Deliberately strict:
# If Orca changes the command format in a future version,
# this script should FAIL instead of silently doing the wrong thing.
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
NATIVE_M900_PATTERN = re.compile(
    r'^\s*M900\s+(?:S|C|R)\s*(?:;.*)?$',
    re.IGNORECASE
)

# Also detect unexpected compact or line-numbered M900 commands.
# They are rejected, not rewritten, because their syntax is not verified.
ANY_M900_PATTERN = re.compile(
    r'^\s*(?:N\d+\s*)?M0*900(?!\d)',
    re.IGNORECASE
)


class NativePAError(RuntimeError):
    pass


def fail(message):
    # Never terminate Orca's embedded Python interpreter.
    raise NativePAError(message)


def require_bambu_printer(ctx):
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
    if not os.path.isfile(path):
        fail(f"G-code file does not exist: {path}")

    try:
        with open(path, "r", encoding="utf-8", newline="") as f:
            lines = f.readlines()
    except Exception as e:
        fail(f"Unable to read G-code: {e}")

    output = []
    matched_count = 0
    abnormal_m900 = []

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
    def get_name(self):
        return "Bambu Native PA"

    def execute(self, ctx):
        if ctx.step != orca.slicing.Step.psGCodePostProcess:
            return orca.ExecutionResult.success()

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


@orca.plugin
class BambuNativePAPlugin(orca.base):
    def register_capabilities(self):
        orca.register_capability(BambuNativePACapability)
