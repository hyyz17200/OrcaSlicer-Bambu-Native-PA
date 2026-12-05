import importlib.util
import json
import os
import stat
import sys
import tempfile
import types
import unittest
import zipfile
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
FAKE_ORCA = types.SimpleNamespace(
    slicing=types.SimpleNamespace(
        Step=types.SimpleNamespace(psGCodePostProcess=POST_PROCESS),
        SlicingPipelineCapabilityBase=object,
    ),
    ExecutionResult=Result,
    PluginResult=types.SimpleNamespace(RecoverableError="error"),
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
    def __init__(self, path, model, step=POST_PROCESS, *, adaptive="0", enabled="1", k="0.054"):
        self.gcode_path = str(path)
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
        for extra in (b"M900 K0.0541 L1000 M10 ",   # more digits than the config K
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
            self.assertIn("0 matching", message)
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
        self.assertIn("0 matching", msg)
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
                self.assertIn("0 matching", msg)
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
