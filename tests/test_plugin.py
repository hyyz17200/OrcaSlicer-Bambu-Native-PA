import importlib.util
import io
import json
import os
import random
import re
import stat
import sys
import tempfile
import threading
import tracemalloc
import types
import unittest
import zipfile
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from pathlib import Path
from unittest.mock import patch


class Result:
    @staticmethod
    def success(message=""):
        return ("success", message)

    @staticmethod
    def skipped(message=""):
        return ("skipped", message)

    @staticmethod
    def failure(status, message):
        return (status, message)


POST_PROCESS = object()
NOTIFICATIONS = []  # (level, text) passed to orca.host.ui.push_notification()
FAKE_HOST = types.SimpleNamespace(
    ui=types.SimpleNamespace(
        NotificationLevel=types.SimpleNamespace(
            RegularNotificationLevel="regular", WarningNotificationLevel="warning"),
        push_notification=lambda level, text: NOTIFICATIONS.append((level, text)),
    ),
    model=lambda: types.SimpleNamespace(current_plate_index=lambda: 0),
)
FAKE_ORCA = types.SimpleNamespace(
    slicing=types.SimpleNamespace(
        Step=types.SimpleNamespace(psGCodePostProcess=POST_PROCESS),
        SlicingPipelineCapabilityBase=object,
    ),
    ExecutionResult=Result,
    PluginResult=types.SimpleNamespace(RecoverableError="error"),
    LifecycleEvent=types.SimpleNamespace(SlicingJobComplete="complete", SliceStarted="started",
                                         GCodeExportStarted="export", GCodeExportFinished="exported",
                                         PlateSelected="plate", NewProject="new project",
                                         ProjectOpened="project opened",
                                         ProjectClosed="project closed"),
    LifecycleEvtCode=types.SimpleNamespace(Ok="ok", Error="error", Warn="warn"),
    host=FAKE_HOST,
    plugin=lambda cls: cls,
    base=object,
    register_capability=lambda cls: None,
)
PLUGIN_PATH = Path(__file__).resolve().parents[1] / "bambu_native_pa_plugin_any.py"
with patch.dict(sys.modules, {"orca": FAKE_ORCA}):
    spec = importlib.util.spec_from_file_location("native_pa_test_target", PLUGIN_PATH)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)


class Context:
    # Defaults describe OrcaSlicer's in-place run for a Bambu Lab plate:
    # host "File" and output_name equal to the working G-code path.
    def __init__(self, path, model, step=POST_PROCESS, *, adaptive="0", enabled="1", k="0.054",
                 output_name=None):
        self.gcode_path = str(path)
        self.host = "File"
        self.output_name = str(path) if output_name is None else output_name
        self.model = model
        self.step = step
        self.adaptive = adaptive
        self.enabled = enabled
        self.k = k

    def config_value(self, key):
        return {"printer_model": self.model, "adaptive_pressure_advance": self.adaptive,
                "enable_pressure_advance": self.enabled, "pressure_advance": self.k}[key]


class PluginTests(unittest.TestCase):
    comment = b"; Override pressure advance value"
    original = (b"G90\r\nM900 S\r\nM900 K0.054 L1000 M10 " + comment +
                b"\nM900 C\nM900 R\r;M900 K9\nM900 K5.4e-2 L1000 M10\t" + comment)
    converted = original.replace(b" L1000 M10", b"")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "plate.gcode"
        self.path.write_bytes(self.original)
        self.cap = plugin.BambuNativePACapability()
        plugin._pending.clear()
        NOTIFICATIONS.clear()

    def test_bambu_models_and_exact_bytes(self):
        for model in ("Bambu Lab A1", "Bambu Lab P1S", "Bambu Lab P1P", "Bambu Lab X1 Carbon", "Bambu Lab P2S"):
            with self.subTest(model=model):
                self.path.write_bytes(self.original)
                status, msg = self.cap.execute(Context(self.path, model))
                self.assertEqual(status, "success")
                self.assertIn("converted 2", msg)
                self.assertEqual(self.path.read_bytes(), self.converted)

    def test_non_bambu_and_unknown_models_unchanged(self):
        for model in ("Prusa MK4", "Creality K1", "Voron 2.4", "Bambu Lab", "Bambu Labs A1", "Fake Bambu Lab A1", "", "   ", None, ["Bambu Lab A1"], 123):
            with self.subTest(model=model):
                with patch.object(plugin, "rewrite_gcode") as rewrite:
                    status, msg = self.cap.execute(Context(self.path, model))
                    rewrite.assert_not_called()
                self.assertEqual(status, "error")
                self.assertIn("NOT modified", msg)
                self.assertEqual(self.path.read_bytes(), self.original)

    def test_missing_config_api(self):
        ctx = types.SimpleNamespace(step=POST_PROCESS, gcode_path=str(self.path))
        self.assertEqual(self.cap.execute(ctx)[0], "error")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_config_api_exception(self):
        ctx = Context(self.path, "Bambu Lab A1")
        with patch.object(ctx, "config_value", side_effect=RuntimeError("Unavailable")):
            self.assertEqual(self.cap.execute(ctx)[0], "error")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_non_postprocess_step_untouched(self):
        ctx = types.SimpleNamespace(step=object())
        self.assertEqual(self.cap.execute(ctx)[0], "success")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_adaptive_pa_skips_before_reading_the_file(self):
        for adaptive, enabled in (("1", "1"), ("0,1", "1,1"),
                                  ("1", "0,1"), ("0,0,1", "1,0")):
            with self.subTest(adaptive=adaptive, enabled=enabled):
                ctx = Context(self.path, "Bambu Lab A1 mini", adaptive=adaptive, enabled=enabled)
                with patch.object(plugin, "rewrite_gcode") as rewrite:
                    status, msg = self.cap.execute(ctx)
                    rewrite.assert_not_called()
                self.assertEqual(status, "skipped")
                self.assertIn("Adaptive PA", msg)
                self.assertEqual(self.path.read_bytes(), self.original)

    def test_adaptive_and_pa_must_be_enabled_on_the_same_slot(self):
        ctx = Context(self.path, "Bambu Lab A1", adaptive="0,1", enabled="1,0")
        self.assertEqual(self.cap.execute(ctx)[0], "success")
        self.assertEqual(self.path.read_bytes(), self.converted)

    def test_invalid_adaptive_config_fails_before_rewrite(self):
        for adaptive, enabled in ((None, "1"), ("", "1"), ("0,bad", "1"), ("1", None)):
            with self.subTest(adaptive=adaptive, enabled=enabled):
                ctx = Context(self.path, "Bambu Lab A1", adaptive=adaptive, enabled=enabled)
                with patch.object(plugin, "rewrite_gcode") as rewrite:
                    status, msg = self.cap.execute(ctx)
                    rewrite.assert_not_called()
                self.assertEqual(status, "error")
                self.assertIn("NOT modified", msg)

    def test_other_m900_commands_pass_through_even_with_matching_k(self):
        other = b"\r\n".join((
            b"M900 K0.054", b"M900 K0.0 L1000.0 M1.0", b"M900 L1000.0 M1.0",
            b"M900 K0.054 L999 M10 " + self.comment,
            b"M900 K0.054 L1000 M10", b"M900 K0.054 L1000 M10 ; custom",
            b"M900 K0.054 L1000 M10 " + self.comment + b" (custom)",
            b";M900 K0.054 L1000 M10 " + self.comment,
            b"N12 M900 K0.054 L1000 M10 " + self.comment,
        )) + b"\r\n"
        self.path.write_bytes(other + self.original)
        ctx = Context(self.path, "Bambu Lab X1 Carbon")
        self.assertEqual(self.cap.execute(ctx)[0], "success")
        self.assertEqual(self.path.read_bytes(), other + self.converted)
        with patch.object(plugin.os, "replace") as replace:
            self.assertEqual(self.cap.execute(ctx)[0], "skipped")
            replace.assert_not_called()

    def test_config_precision_and_bom(self):
        first = b"\xef\xbb\xbf\tM900  K0.05432\tL1000  M10  " + self.comment + b"\r\n"
        rest = b"M900 K0.054320 L1000 M10 " + self.comment + b"\rG90"
        self.path.write_bytes(first + rest)
        ctx = Context(self.path, "Bambu Lab A1", enabled="1,0", k="0.054321,0.033")
        self.assertEqual(self.cap.execute(ctx)[0], "success")
        self.assertEqual(self.path.read_bytes(),
                         first.replace(b"\tL1000  M10", b"") + rest.replace(b" L1000 M10", b""))

    def test_fixed_k_comparison_ignores_digits_after_third_decimal(self):
        cases = (
            ("0.054325", b"0.05433"),  # Orca 2.5.3, A1 mini preset K=0.05432501
            ("0.054", b"5.499e-2"),  # truncate rather than round the comparison
            ("0.053999", b"0.054"),  # Orca rounds the writer output before comparison
        )
        for configured, emitted in cases:
            with self.subTest(configured=configured, emitted=emitted):
                data = b"M900 K" + emitted + b" L1000 M10 " + self.comment + b"\n"
                self.path.write_bytes(data)
                status, message = self.cap.execute(Context(self.path, "Bambu Lab A1", k=configured))
                self.assertEqual(status, "success", message)
                self.assertEqual(self.path.read_bytes(), data.replace(b" L1000 M10", b""))

    def test_comments_and_bom_round_trip(self):
        command = b"M900 K0.054 L1000 M10 " + self.comment
        bom = b"\xef\xbb\xbf"
        utf8_comment = b"; \xe4\xb8\xad\xe6\x96\x87"
        gbk_comment = b"; \xd6\xd0\xce\xc4"
        cases = (
            ("UTF-8", command + b"\r\n" + utf8_comment + b"\r", 1),
            ("BOM and one command", bom + command, 1),
            ("BOM and two commands", bom + command + b"\r\n" + command + b"\n", 2),
            ("GBK", command + b"\r\n" + gbk_comment + b"\n", 1),
            ("BOM, GBK and invalid byte", bom + command + b"\r" + gbk_comment + b"\n; \xff\r\n" + command, 2),
        )
        ctx = Context(self.path, "Bambu Lab A1")
        for name, data, count in cases:
            with self.subTest(name=name):
                self.path.write_bytes(data)
                status, msg = self.cap.execute(ctx)
                self.assertEqual(status, "success", msg)
                self.assertIn(f"converted {count} command(s)", msg)
                self.assertEqual(self.path.read_bytes(), data.replace(b" L1000 M10", b""))

    def test_unexpected_k_skips_whole_plate(self):
        for extra in (b"M900 K0.05399 L1000 M10 ",  # adjacent three-decimal value
                      b"M900 K1.054 L1000 M10 ",   # different integer part
                      b"M900 K0.033 L1000 M10 ",    # K of a filament with PA disabled
                      b"M900 K0.056 L1000 M10 "):   # e.g. a Line/Tower test value
            with self.subTest(extra=extra):
                data = self.original + b"\n" + extra + self.comment + b"\n"
                self.path.write_bytes(data)
                ctx = Context(self.path, "Bambu Lab A1", enabled="1,0", k="0.054,0.033")
                with patch.object(plugin.tempfile, "NamedTemporaryFile") as create_temp:
                    status, msg = self.cap.execute(ctx)
                    create_temp.assert_not_called()
                self.assertEqual(status, "skipped")
                self.assertIn("NOT modified", msg)
                self.assertIn("line 8: " + extra.decode().strip(), msg)
                self.assertEqual(self.path.read_bytes(), data)

    def test_tower_like_k_sequence_skips_and_truncates_details(self):
        tower = b"".join(b"M900 K0.0%02d L1000 M10 " % i + self.comment + b"\nG1 Z1\n"
                         for i in range(0, 80, 5))
        data = self.original + b"\n" + tower
        self.path.write_bytes(data)
        status, msg = self.cap.execute(Context(self.path, "Bambu Lab A1"))
        self.assertEqual(status, "skipped")
        self.assertIn("16 Orca PA command(s)", msg)  # K0.000 ... K0.075, none is 0.054
        self.assertIn("... and 11 more", msg)
        self.assertEqual(self.path.read_bytes(), data)

    def test_invalid_fixed_k_fails_without_writes(self):
        for k in (None, "no-value", "NaN", "inf", "-1"):
            with self.subTest(k=k):
                self.assertEqual(self.cap.execute(Context(self.path, "Bambu Lab A1", k=k))[0], "error")
                self.assertEqual(self.path.read_bytes(), self.original)

    def test_no_match_skips_without_changes(self):
        data = b"G90\n;M900 K0.054 L1000 M10\nM900 S\n"
        self.path.write_bytes(data)
        with patch.object(plugin.tempfile, "NamedTemporaryFile") as create_temp:
            status, message = self.cap.execute(Context(self.path, "Bambu Lab A1"))
            self.assertEqual(status, "skipped")
            self.assertIn("No Orca fixed PA command found.", message)
            create_temp.assert_not_called()
        self.assertEqual(self.path.read_bytes(), data)

    def test_pattern_marker_skips_whole_plate_before_writing(self):
        # Even a late marker takes precedence over a pending rewrite or error.
        data = (b"M900 K0.054 L1000 M10 " + self.comment + b"\r\nM900 K0.040\n"
                b"M900 K0.03 L1000 M10 " + self.comment + b"\n"
                b"; \xd6\xd0\xce\xc4\r"
                b"; start pressure advance pattern for layer\r\n"
                b"M900 K0.02 L1000 M10\n; end pressure advance pattern for layer")
        self.path.write_bytes(data)
        with patch.object(plugin.tempfile, "NamedTemporaryFile") as create_temp:
            status, msg = self.cap.execute(Context(self.path, "Bambu Lab X1 Carbon"))
            create_temp.assert_not_called()
        self.assertEqual(status, "skipped")
        self.assertIn("PA Pattern", msg)
        self.assertEqual(self.path.read_bytes(), data)

    def test_either_standalone_pattern_marker_suffices(self):
        for marker in (b"; start pressure advance pattern for layer",
                       b"; end pressure advance pattern for layer"):
            with self.subTest(marker=marker):
                data = b"\xef\xbb\xbf\t" + marker + b" \rG90"
                self.path.write_bytes(data)
                self.assertEqual(self.cap.execute(Context(self.path, "Bambu Lab A1"))[0], "skipped")
                self.assertEqual(self.path.read_bytes(), data)

    def test_mention_of_pattern_in_ordinary_gcode_does_not_skip(self):
        mentions = (b"; example: ; start pressure advance pattern for layer\n"
                    b"G90 ; end pressure advance pattern for layer\n"
                    b"; start pressure advance pattern for layer 1\n")
        self.path.write_bytes(mentions + self.original)
        self.assertEqual(self.cap.execute(Context(self.path, "Bambu Lab A1"))[0], "success")
        self.assertEqual(self.path.read_bytes(), mentions + self.converted)

    def assert_error_unmodified(self, ctx, expected=None):
        status, msg = self.cap.execute(ctx)
        self.assertEqual(status, "error")
        self.assertIn("The G-code was NOT modified.", msg)
        if expected is not None:
            self.assertEqual(self.path.read_bytes(), expected)
        return msg

    def test_missing_gcode_path(self):
        ctx = Context(self.path, "Bambu Lab A1")
        ctx.gcode_path = None
        self.assert_error_unmodified(ctx, self.original)

    def test_nonexistent_gcode_file(self):
        ctx = Context(Path(self.temp.name) / "missing.gcode", "Bambu Lab A1")
        self.assertIn("does not exist", self.assert_error_unmodified(ctx, self.original))

    def test_non_utf8_path_in_missing_file_message(self):
        ctx = Context(self.path, "Bambu Lab A1")
        ctx.gcode_path += "\udcff"
        with patch.object(plugin.os.path, "isfile", return_value=False):
            msg = self.assert_error_unmodified(ctx, self.original)
        self.assertIn(b"plate.gcode\\udcff", msg.encode("utf-8"))

    def test_unreadable_gcode_file(self):
        ctx = Context(self.path, "Bambu Lab A1")
        error = PermissionError("Access denied: plate\udcff.gcode")
        with patch.object(plugin, "open", side_effect=error, create=True):
            msg = self.assert_error_unmodified(ctx, self.original)
        self.assertIn("Unable to read G-code", msg)
        self.assertIn(b"plate\\udcff.gcode", msg.encode("utf-8"))

    def test_non_utf8_model_in_success_and_early_skip_messages(self):
        for adaptive, expected in (("1", "skipped"), ("0", "success")):
            with self.subTest(adaptive=adaptive):
                ctx = Context(self.path, "Bambu Lab A1\udcff", adaptive=adaptive)
                status, msg = self.cap.execute(ctx)
                self.assertEqual(status, expected)
                self.assertIn(b"Bambu Lab A1\\udcff", msg.encode("utf-8"))

    def test_non_utf8_byte_on_pa_line_prevents_match(self):
        data = b"M900 K0.054 L1000 M10 " + self.comment + b"\xff\n"
        self.path.write_bytes(data)
        with patch.object(plugin.tempfile, "NamedTemporaryFile") as create_temp:
            status, msg = self.cap.execute(Context(self.path, "Bambu Lab A1"))
            create_temp.assert_not_called()
        self.assertEqual(status, "skipped")
        self.assertIn("No exact Orca PA command", msg)
        self.assertIn(b"\\udcff", msg.encode("utf-8"))
        self.assertEqual(self.path.read_bytes(), data)

    def test_near_miss_commands_are_reported_when_nothing_matches(self):
        near = (b"M900 K0.054 L1000 M10\n"
                b"M900 K0.054 L1000 M10 ; Override PA\n"
                b"m900 k0.054 l1000 m10 ; override pressure advance value\n")
        startup = b"M900 K0.0 L1000.0 M1.0\nM900 L1000.0 M1.0\nM900 K0.040\nM900 K0.054 L1000 M100\n"
        for data, expect_near in ((startup + near, True), (startup, False)):
            with self.subTest(expect_near=expect_near):
                self.path.write_bytes(data)
                status, msg = self.cap.execute(Context(self.path, "Bambu Lab A1"))
                self.assertEqual(status, "skipped")
                self.assertIn("NOT modified", msg)
                if expect_near:
                    self.assertIn("3 line(s) look like Orca's PA command", msg)
                    self.assertIn("line 5: M900 K0.054 L1000 M10", msg)
                else:
                    self.assertNotIn("look like", msg)
                self.assertEqual(self.path.read_bytes(), data)

    def test_atomic_replace_failure(self):
        ctx = Context(self.path, "Bambu Lab A1")
        for platform, error in (("nt", OSError("Test failure")), ("posix", PermissionError("Test failure"))):
            with self.subTest(platform=platform):
                with (
                    patch.object(plugin.os, "name", platform),
                    patch.object(plugin.os, "replace", side_effect=error) as replace,
                    patch.object(plugin.time, "sleep") as sleep,
                ):
                    self.assert_error_unmodified(ctx, self.original)
                    replace.assert_called_once()
                    sleep.assert_not_called()
                self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_windows_replace_retries_after_permission_error(self):
        real_replace = os.replace
        attempts = []

        def replace_after_first_attempt(source, dest):
            attempts.append((source, dest))
            self.assertEqual(self.path.read_bytes(), self.original)
            if len(attempts) == 1:
                raise PermissionError("File in use")
            real_replace(source, dest)

        with (
            patch.object(plugin.os, "name", "nt"),
            patch.object(plugin.os, "replace", side_effect=replace_after_first_attempt),
            patch.object(plugin.time, "sleep") as sleep,
        ):
            status, msg = self.cap.execute(Context(self.path, "Bambu Lab A1"))
        self.assertEqual(status, "success", msg)
        sleep.assert_called_once_with(0.05)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(self.path.read_bytes(), self.converted)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_windows_replace_stops_after_five_attempts(self):
        error = PermissionError("Access denied: plate\udcff.gcode")
        with (
            patch.object(plugin.os, "name", "nt"),
            patch.object(plugin.os, "replace", side_effect=error) as replace,
            patch.object(plugin.time, "sleep") as sleep,
        ):
            msg = self.assert_error_unmodified(Context(self.path, "Bambu Lab A1"), self.original)
        self.assertIn("Unable to write modified G-code", msg)
        self.assertIn(b"plate\\udcff.gcode", msg.encode("utf-8"))
        self.assertNotIn("read-only", msg)
        self.assertEqual(replace.call_count, 5)
        self.assertEqual(sleep.call_args_list, [((0.05,), {})] * 4)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    @unittest.skipUnless(os.name == "nt", "Windows read-only file attribute")
    def test_windows_readonly_file_leaves_no_temp_copy(self):
        self.path.chmod(stat.S_IREAD)
        ctx = Context(self.path, "Bambu Lab A1")
        msg = self.assert_error_unmodified(ctx, self.original)
        self.assertIn("Unable to write modified G-code because the file is "
                      f"read-only: {self.path}.", msg)
        self.assertNotIn(".bambu_native_pa_", msg)
        self.assertFalse(self.path.stat().st_mode & stat.S_IWRITE)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    @unittest.skipIf(os.name == "nt", "POSIX permission bits only")
    def test_file_mode_preserved(self):
        self.path.chmod(0o644)
        status, _ = self.cap.execute(Context(self.path, "Bambu Lab A1"))
        self.assertEqual(status, "success")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o644)

    def test_copymode_failure_leaves_file_unchanged(self):
        with patch.object(plugin.shutil, "copymode", side_effect=OSError("Test failure")):
            self.assert_error_unmodified(Context(self.path, "Bambu Lab A1"), self.original)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [self.path])


def on_worker_thread(fn, *args):
    """Call fn(*args) on another thread, as OrcaSlicer's slicing jobs do."""
    outcome = {}

    def run():
        try:
            outcome["value"] = fn(*args)
        except BaseException as exc:  # re-raised on the calling thread
            outcome["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def plate_model(index):
    """Fake orca.host.model factory whose selected plate is `index`."""
    return lambda: types.SimpleNamespace(current_plate_index=lambda: index)


class NotificationTests(unittest.TestCase):
    """execute() records the result; SlicingJobComplete shows it once."""

    comment = PluginTests.comment
    pa = b"M900 K0.054 L1000 M10 " + PluginTests.comment + b"\n"
    odd_k = b"M900 K0.056 L1000 M10 " + PluginTests.comment + b"\n"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "plate.gcode"
        self.cap = plugin.BambuNativePACapability()
        plugin._pending.clear()
        plugin._plate_changed[0] = False
        NOTIFICATIONS.clear()

    def run_plate(self, data, model="Bambu Lab A1", **config):
        """Run the plugin on the slicing worker thread."""
        self.path.write_bytes(data)
        return on_worker_thread(self.cap.execute, Context(self.path, model, **config))

    def complete(self, code="ok", event="complete", index=-1):
        self.cap.on_lifecycle_event(event, types.SimpleNamespace(code=code, index=index))

    def test_result_is_shown_once_when_the_job_completes(self):
        self.assertEqual(self.run_plate(self.pa * 2)[0], "success")
        self.assertEqual(NOTIFICATIONS, [])  # never from the slicing worker thread
        self.complete()
        self.assertEqual(NOTIFICATIONS, [
            ("regular", "Bambu Native PA, plate 1: converted 2 command(s) to native M900 K.")])
        # Exporting the sliced plate is a new job without a new run.
        self.complete()
        self.assertEqual(len(NOTIFICATIONS), 1)

    def test_level_follows_the_outcome(self):
        cases = (
            ("converted", self.pa, {}, "regular", ("converted 1 command(s)",)),
            ("adaptive", self.pa, {"adaptive": "1"}, "regular",
             ("G-code NOT modified. Adaptive PA is enabled.",)),
            ("PA off", self.pa, {"enabled": "0"}, "regular",
             ("G-code NOT modified. PA is disabled for all filaments.",)),
            ("pattern", self.pa + b"; start pressure advance pattern for layer\n", {}, "regular",
             ("G-code NOT modified. Orca PA Pattern test detected.",)),
            ("no match", b"G90\nM900 K0.054\n", {}, "regular",
             ("G-code NOT modified. No Orca fixed PA command found.",)),
            ("unexpected K", self.pa + self.odd_k, {}, "warning",
             ("G-code NOT modified. 1 Orca PA command(s) use a K",
              "\n  line 2: M900 K0.056 L1000 M10")),
            ("near miss", b"G90\nM900 K0.054 L1000 M10 ; Override PA\n", {}, "warning",
             ("G-code NOT modified. No exact Orca PA command, but 1 line(s)",
              "\n  line 2: M900 K0.054 L1000 M10 ; Override PA")),
            ("converted and near miss", self.pa + b"M900 K0.054 L1000 M10 ; Override PA\n", {},
             "warning",
             ("converted 1 command(s) to native M900 K. 1 other line(s) look like Orca's PA "
              "command in another format and were left unchanged.",
              "\n  line 2: M900 K0.054 L1000 M10 ; Override PA")),
        )
        for name, data, config, level, texts in cases:
            with self.subTest(name):
                NOTIFICATIONS.clear()
                self.run_plate(data, **config)
                self.complete()
                self.assertEqual(len(NOTIFICATIONS), 1)
                self.assertEqual(NOTIFICATIONS[0][0], level)
                for text in texts:
                    self.assertIn(text, NOTIFICATIONS[0][1])

    def test_failed_run_leaves_only_orcas_error(self):
        self.run_plate(self.pa)
        self.assertEqual(self.run_plate(self.pa, model="Prusa MK4")[0], "error")
        self.complete()
        self.assertEqual(NOTIFICATIONS, [])

    def test_unexpected_exception_leaves_no_result(self):
        self.run_plate(self.pa)
        with patch.object(plugin, "rewrite_gcode", side_effect=RuntimeError("bug")):
            with self.assertRaises(RuntimeError):
                self.run_plate(self.pa)
        self.complete()
        self.assertEqual(NOTIFICATIONS, [])

    def test_failed_or_cancelled_job_drops_the_result(self):
        for code in ("error", "warn"):
            with self.subTest(code=code):
                self.run_plate(self.pa)
                self.complete(code)
                self.complete()
                self.assertEqual(NOTIFICATIONS, [])

    def test_converted_file_keeps_near_miss_lines(self):
        near = b"M900 K0.054 L1000 M10 ; Override PA\n"
        status, msg = self.run_plate(self.pa + near)
        self.assertEqual(status, "success")
        self.assertIn("1 other line(s) look like", msg)
        self.assertEqual(self.path.read_bytes(),
                         self.pa.replace(b" L1000 M10", b"") + near)

    def test_other_events_and_steps_keep_the_result(self):
        self.run_plate(self.pa)
        self.complete(event="exported")
        self.cap.execute(types.SimpleNamespace(step=object()))
        self.assertEqual(NOTIFICATIONS, [])
        self.complete()
        self.assertEqual(len(NOTIFICATIONS), 1)

    def test_new_slice_or_export_drops_a_result_left_by_a_cancelled_job(self):
        # Orca cancels some jobs internally without a completion event.
        for event in ("started", "export"):
            with self.subTest(event=event):
                self.run_plate(self.pa)
                self.complete(event=event)
                self.complete()
                self.assertEqual(NOTIFICATIONS, [])

    def test_3mf_packing_run_is_only_logged(self):
        # OrcaSlicer packs G-code into a 3MF on the UI thread (Python's main
        # thread), outside any slicing job; the output name does not matter.
        for output_name in ("C:/out/Plate 1.GCODE.3MF", "C:/out/renamed.gcode"):
            with self.subTest(output_name=output_name):
                self.path.write_bytes(self.pa)
                status, msg = self.cap.execute(
                    Context(self.path, "Bambu Lab A1", output_name=output_name))
                self.assertEqual(status, "success")
                self.assertIn("converted 1 command(s)", msg)
                self.complete()
                self.assertEqual(NOTIFICATIONS, [])
        # A job's run is reported even if a script renamed its output to .3mf.
        self.run_plate(self.pa, output_name="C:/out/Plate 1.gcode.3mf")
        self.complete()
        self.assertEqual(len(NOTIFICATIONS), 1)

    def test_plate_number(self):
        def no_plater():
            raise RuntimeError("no plater")

        cases = ((plate_model(2), "Bambu Native PA, plate 3: "),
                 (plate_model(-1), "Bambu Native PA: "),
                 (plate_model(None), "Bambu Native PA: "),
                 (no_plater, "Bambu Native PA: "))
        for case, (model, prefix) in enumerate(cases):
            with self.subTest(case=case):
                NOTIFICATIONS.clear()
                self.run_plate(self.pa)
                with patch.object(FAKE_HOST, "model", model):
                    self.complete()
                self.assertTrue(NOTIFICATIONS[0][1].startswith(prefix + "converted"), NOTIFICATIONS)

    def test_plate_switch_during_the_job_discards_its_notification(self):
        with patch.object(FAKE_HOST, "model", plate_model(1)):
            # The selection changes after the worker recorded the result ...
            self.complete(event="started")
            self.run_plate(self.pa)
            self.complete(event="plate", index=1)
            self.complete()
            # ... or before it, while the plate was still slicing.
            self.complete(event="started")
            self.complete(event="plate", index=1)
            self.run_plate(self.pa)
            self.complete()
            self.assertEqual(NOTIFICATIONS, [])
            # The next slice starts with a clean slate.
            self.complete(event="started")
            self.run_plate(self.pa)
            self.complete()
        self.assertEqual([text.split(":")[0] for _, text in NOTIFICATIONS],
                         ["Bambu Native PA, plate 2"])

    def test_project_change_during_the_job_discards_its_notification(self):
        for event in ("new project", "project opened", "project closed"):
            with self.subTest(event=event):
                NOTIFICATIONS.clear()
                # After the worker recorded the result ...
                self.complete(event="started")
                self.run_plate(self.pa)
                self.complete(event=event)
                self.complete()
                # ... or before it.
                self.complete(event="started")
                self.complete(event=event)
                self.run_plate(self.pa)
                self.complete()
                self.assertEqual(NOTIFICATIONS, [])
                # The next slice is reported again.
                self.complete(event="started")
                self.run_plate(self.pa)
                self.complete()
                self.assertEqual(len(NOTIFICATIONS), 1)

    def test_slice_all_reports_each_plate(self):
        # Orca selects each plate, then slices it, then reports completion.
        for index, data in enumerate((self.pa, self.pa + self.odd_k)):
            self.complete(event="plate", index=index)
            self.complete(event="started")
            self.run_plate(data)
            with patch.object(FAKE_HOST, "model", plate_model(index)):
                self.complete()
        self.assertEqual([(level, text.split(":")[0]) for level, text in NOTIFICATIONS],
                         [("regular", "Bambu Native PA, plate 1"),
                          ("warning", "Bambu Native PA, plate 2")])

    def test_notification_text_is_utf8(self):
        self.run_plate(b"M900 K0.054 L1000 M10 ; Override PA \xff\n")
        self.complete()
        self.assertEqual(NOTIFICATIONS[0][0], "warning")
        self.assertIn(b"Override PA \\udcff", NOTIFICATIONS[0][1].encode("utf-8"))

    def test_long_warning_excerpt_preserves_command_and_line_number(self):
        command = b"M900 K0.054 L1000 M10 ; Override PA "
        data = self.pa + b" " * 1024 + command + b"\xff" + "打印".encode() * 4096 + b" END\n"
        status, message = self.run_plate(data)
        self.assertEqual(status, "success", message)
        self.assertEqual(self.path.read_bytes(), self.pa.replace(b" L1000 M10", b"") + data[len(self.pa):])

        self.complete()
        self.assertEqual(len(NOTIFICATIONS), 1)
        level, notification = NOTIFICATIONS[0]
        self.assertEqual(level, "warning")
        expected_start = command.decode("ascii") + "\\udcff打印"
        for text in (message, notification):
            with self.subTest(text=text.splitlines()[0]):
                excerpt = text.split("\n  line 2: ", 1)[1]
                self.assertTrue(excerpt.startswith(expected_start), excerpt)
                self.assertTrue(excerpt.endswith("..."), excerpt)
                self.assertLessEqual(len(excerpt), 240)


def reference_rewrite(data, allowed):
    """A line-by-line implementation kept as a test oracle.

    Decodes the whole file, splits it with readlines(newline="") and checks
    every line with str patterns. Returns ("ok", count, output_bytes,
    near_miss_count, near_miss_details) or
    ("skip", message, warning). find_edits() must give identical results,
    messages and warning flag included. Known, intended difference not exercised here: the near-miss
    diagnostic now folds ASCII case only (e.g. not U+212A KELVIN SIGN).
    """
    pa = re.compile(
        r"[ \t]*M900[ \t]+K(?P<k>[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)"
        r"(?P<suffix>[ \t]+L1000[ \t]+M10)[ \t]*; Override pressure advance value[ \t]*")
    near_pattern = re.compile(r"[ \t]*M900[ \t]+K[^ \t;]+[ \t]+L1000[ \t]+M10(?![0-9.])", re.IGNORECASE)
    markers = {"; start pressure advance pattern for layer", "; end pressure advance pattern for layer"}

    def details(entries):
        excerpts = []
        for n, line in entries[:5]:
            line = line.encode("utf-8", errors="backslashreplace").decode("utf-8")
            if len(line) > 240:
                line = line[:237].rstrip() + "..."
            excerpts.append(f"  line {n}: {line}")
        text = "\n".join(excerpts)
        if len(entries) > 5:
            text += f"\n  ... and {len(entries) - 5} more"
        return text

    lines = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="surrogateescape",
                             newline="").readlines()
    count, unexpected, near = 0, [], []
    for index, line in enumerate(lines):
        content = line.rstrip("\r\n")
        start = 1 if index == 0 and content.startswith("﻿") else 0
        if content[start:].strip() in markers:
            return ("skip", "Orca PA Pattern test detected. Disable this plugin for Orca PA tests.",
                    False)
        match = pa.fullmatch(content, start)
        if not match:
            if near_pattern.match(content, start):
                near.append((index + 1, content[start:].strip()))
            continue
        try:
            k = Decimal(match["k"])
            matches_k = k >= 0 and k.quantize(Decimal("0.001"), rounding=ROUND_DOWN) in allowed
        except InvalidOperation:
            matches_k = False
        if matches_k:
            left, right = match.span("suffix")
            lines[index] = line[:left] + line[right:]
            count += 1
        else:
            unexpected.append((index + 1, content[start:].strip()))
    if unexpected:
        return ("skip",
                f"{len(unexpected)} Orca PA command(s) use a K that is not set for "
                "any PA-enabled filament, e.g. in an Orca PA Line or Tower test. "
                "Converting only some commands would mix PA modes.\n" + details(unexpected),
                True)
    if count == 0:
        if near:
            return ("skip",
                    f"No exact Orca PA command, but {len(near)} line(s) look "
                    "like Orca's PA command in another format. Orca may have changed "
                    "its PA output; check before relying on this plugin.\n" + details(near),
                    True)
        return ("skip", "No Orca fixed PA command found.", False)
    return ("ok", count, "".join(lines).encode("utf-8", errors="surrogateescape"),
            len(near), details(near) if near else "")


def skip_kind(result):
    """Name the outcome of a reference_rewrite()/plugin_rewrite() result."""
    if result[0] == "ok":
        return "ok"
    message = result[1]
    for prefix, kind in (("Orca PA Pattern", "pattern"), ("No exact", "near miss"),
                         ("No Orca fixed", "no match")):
        if message.startswith(prefix):
            return kind
    return "unexpected K"


def plugin_rewrite(data, allowed):
    try:
        edits, near = plugin.find_edits(data, allowed)
    except plugin.SkipPlate as exc:
        return ("skip", str(exc), exc.warning)
    out = io.BytesIO()
    plugin.write_edited(out, data, edits)
    return ("ok", len(edits), out.getvalue(), near.count, plugin.format_lines(data, near))


class ByteScannerTests(unittest.TestCase):
    """find_edits() scans raw bytes and jumps between candidate lines."""

    COMMENT = b" ; Override pressure advance value"
    ALLOWED = {Decimal("0.054")}

    def test_matches_reference_implementation(self):
        c = self.COMMENT
        pieces = (
            b"G1 X1 Y2 F9000", b"G1 E0.0900", b"M9000", b"M900 S", b"M900 K0.0 L1000.0 M1.0",
            b"M900 K0.054 L1000 M10" + c, b"M900 K0.0540 L1000 M10" + c,
            b"M900 K0.05433 L1000 M10" + c, b"M900 K0.05399 L1000 M10" + c,
            b"\tM900  K5.4e-2 L1000  M10" + c + b" ", b"M900 K0.056 L1000 M10" + c,
            b"M900 K0.054 L1000 M10", b"m900 k0.054 l1000 m10 ; x",
            b"; M900 K0.054 L1000 M10" + c, b"N1 M900 K0.054 L1000 M10" + c,
            b"M900 K0.054 L1000 M10 ; M900 K0.054 L1000 M10",          # two M900 on one line
            b"M900 S ; M900 K0.054 L1000 M10" + c,
            b"; start pressure advance pattern for layer", b"  ; end pressure advance pattern for layer ",
            b"\xe3\x80\x80; end pressure advance pattern for layer",     # U+3000 ideographic space
            b"; start pressure advance pattern for layer 2",              # mentions, not markers
            b"G1 ; end pressure advance pattern for layer",
        )
        markers = (b"pattern for layer", b"pattern for layer ")
        bytes_pool = [b for b in range(256) if b not in (10, 13)]
        rng = random.Random(20261205)
        seen = set()
        for case in range(3000):
            lines = [rng.choice(pieces) if rng.random() < 0.5
                     else b"; " + bytes(rng.choice(bytes_pool) for _ in range(rng.randint(0, 8)))
                     for _ in range(rng.randint(1, 15))]
            if rng.random() < 0.8:  # keep most cases free of real markers
                lines = [line for line in lines if not line.rstrip().endswith(markers)
                         or line.startswith(b"G1")]
            eol = rng.choice((b"\n", b"\r", b"\r\n", None))           # None: mixed, incl. no break
            data = b"".join(line + (eol if eol is not None
                                    else rng.choice((b"\n", b"\r", b"\r\n", b""))) for line in lines)
            if rng.random() < 0.3:
                data = b"\xef\xbb\xbf" + data
            if rng.random() < 0.5:
                data = data.rstrip(b"\r\n")                           # last line without a terminator
            expected = reference_rewrite(data, self.ALLOWED)
            seen.add(skip_kind(expected))
            self.assertEqual(plugin_rewrite(data, self.ALLOWED), expected, f"case {case}: {data!r}")
        # Every outcome exercised.
        self.assertEqual(seen, {"ok", "pattern", "unexpected K", "near miss", "no match"})

    def test_line_numbers_with_cr_only_and_unterminated_last_line(self):
        data = (b"G90\rM900 K0.054 L1000 M10" + self.COMMENT +
                b"\rG1 F9000\rM900 K0.056 L1000 M10" + self.COMMENT)
        status, msg, warning = plugin_rewrite(data, self.ALLOWED)
        self.assertEqual((status, warning), ("skip", True))
        self.assertIn("line 4: M900 K0.056 L1000 M10 ; Override", msg)
        status, count, out, _, _ = plugin_rewrite(data.replace(b"K0.056", b"K0.054"), self.ALLOWED)
        self.assertEqual((status, count), ("ok", 2))
        self.assertEqual(out, data.replace(b"K0.056", b"K0.054").replace(b" L1000 M10", b""))

    def test_near_miss_folds_ascii_case_only(self):
        # Intended change from the str implementation: U+212A KELVIN SIGN no
        # longer counts as "K" in the near-miss diagnostic.
        kelvin = "M900 K0.054 L1000 M10 ; Override PA".encode("utf-8")
        ascii_k = b"m900 k0.054 l1000 m10 ; override pa"
        self.assertIn("line(s) look like", reference_rewrite(kelvin, self.ALLOWED)[1])
        self.assertEqual(plugin_rewrite(kelvin, self.ALLOWED),
                         ("skip", "No Orca fixed PA command found.", False))
        self.assertIn("1 line(s) look like", plugin_rewrite(ascii_k, self.ALLOWED)[1])

    def test_diagnostics_keep_only_a_bounded_sample(self):
        near = b"M900 K0.054 L1000 M10 ; Override PA\n" * 50000
        unexpected = b"M900 K0.056 L1000 M10" + self.COMMENT + b"\n"
        cases = (
            (near, "50000 line(s) look like", "... and 49995 more"),
            (unexpected * 50000, "50000 Orca PA command(s)", "... and 49995 more"),
            # Matching commands before an unexpected K are not kept either.
            (b"M900 K0.054 L1000 M10" + self.COMMENT + b"\n" + unexpected
             + (b"M900 K0.054 L1000 M10" + self.COMMENT + b"\n") * 50000,
             "1 Orca PA command(s)", "line 2: M900 K0.056"),
        )
        for data, count_text, detail_text in cases:
            with self.subTest(count_text=count_text):
                tracemalloc.start()
                try:
                    status, msg, _ = plugin_rewrite(data, self.ALLOWED)
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertEqual(status, "skip")
                self.assertIn(count_text, msg)
                self.assertIn(detail_text, msg)
                self.assertLess(peak, 1 << 20)  # storing every hit needs several MiB

    class CountingBytes(bytes):
        """bytes that records how many bytes find()/rfind() examined."""

        def find(self, sub, start=0, end=None):
            stop = len(self) if end is None else end
            result = super().find(sub, start, stop)
            self.scanned += (result if result != -1 else stop) - start
            return result

        def rfind(self, sub, start=0, end=None):
            stop = len(self) if end is None else end
            result = super().rfind(sub, start, stop)
            self.scanned += stop - (result if result != -1 else start)
            return result

    def test_scan_is_linear_for_lf_and_cr_files(self):
        # Many candidate lines and no terminator of the other kind. Searching
        # for "\n" and "\r" separately rescans to the end of the file for
        # every candidate. Timing cannot catch that reliably (memchr is very
        # fast), so count the bytes the searches examine instead.
        block = [b"G1 X10.5 Y20.25 F9000"] * 9 + [b"M900 K0.054 L1000 M10" + self.COMMENT]
        for eol in (b"\n", b"\r", b"\r\n"):
            with self.subTest(eol=eol):
                data = self.CountingBytes(eol.join(block * 2000) + eol)
                data.scanned = 0
                edits, _ = plugin.find_edits(data, self.ALLOWED)
                self.assertEqual(len(edits), 2000)
                self.assertLess(data.scanned, 4 * len(data))


SAMPLES = Path(__file__).resolve().parent / "3mf_sample"


class SampleProjectTests(unittest.TestCase):
    """Run the plugin with the real printer start G-code and filament
    settings stored in the sample projects (A1, A1 mini, P2S, X1C).

    The projects contain no sliced G-code, so each test builds a file from
    the raw machine_start_gcode template plus one Orca PA override line per
    PA-enabled filament K. Every startup M900 form must pass through
    byte-for-byte while the Orca lines are converted.
    """

    def test_sample_projects(self):
        samples = sorted(SAMPLES.glob("*.3mf"))
        self.assertTrue(samples, f"no sample projects in {SAMPLES}")
        for sample in samples:
            with self.subTest(sample=sample.name):
                with zipfile.ZipFile(sample) as archive:
                    cfg = json.loads(archive.read("Metadata/project_settings.config"))
                values = {key: ",".join(cfg[key]) for key in
                          ("enable_pressure_advance", "adaptive_pressure_advance", "pressure_advance")}
                enabled = cfg["enable_pressure_advance"]
                ks = cfg["pressure_advance"]
                orca_ks = sorted({format(float(ks[i] if i < len(ks) else ks[0]), ".4g")
                                  for i, flag in enumerate(enabled) if flag == "1"})
                self.assertTrue(orca_ks)

                start = "\n".join(cfg["machine_start_gcode"]) if isinstance(
                    cfg["machine_start_gcode"], list) else cfg["machine_start_gcode"]
                start_bytes = start.encode("utf-8") + b"\n"
                pa = b"".join(b"M900 K" + k.encode() + b" L1000 M10 ; Override pressure advance value\n"
                              for k in orca_ks)
                with tempfile.TemporaryDirectory() as temp:
                    path = Path(temp) / "plate.gcode"
                    path.write_bytes(start_bytes + pa + b"G1 X10\n")
                    ctx = Context(path, cfg["printer_model"],
                                  adaptive=values["adaptive_pressure_advance"],
                                  enabled=values["enable_pressure_advance"],
                                  k=values["pressure_advance"])
                    status, msg = plugin.BambuNativePACapability().execute(ctx)
                    self.assertEqual(status, "success", msg)
                    self.assertIn(f"converted {len(orca_ks)}", msg)
                    self.assertEqual(path.read_bytes(),
                                     start_bytes + pa.replace(b" L1000 M10", b"") + b"G1 X10\n")


if __name__ == "__main__":
    unittest.main()
