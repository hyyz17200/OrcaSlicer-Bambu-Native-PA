import importlib.util
import os
import stat
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


class Result:
    @staticmethod
    def success(message=""):
        return ("success", message)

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
    def __init__(self, path, model, step=POST_PROCESS):
        self.gcode_path = str(path)
        self.model = model
        self.step = step

    def config_value(self, key):
        if key != "printer_model":
            raise AssertionError(f"Unexpected config key: {key}")
        return self.model


class PluginTests(unittest.TestCase):
    original = b"G90\r\nM900 S\r\nM900 K0.054 L1000 M10 ; PA\nM900 C\nM900 R\r;M900 K9\nM900 K2.5e-2 L1000 M10"
    converted = b"G90\r\nM900 S\r\nM900 K0.054 ; PA\nM900 C\nM900 R\r;M900 K9\nM900 K2.5e-2"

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

    def test_unexpected_m900_is_fail_closed(self):
        for command in (b"M900 K0.02", b"M900 K0.02 L999 M10", b"M900K0.02", b"N12 M900 K0.02", b"N12M0900K0.02"):
            with self.subTest(command=command):
                data = self.original + b"\n" + command + b"\n"
                self.path.write_bytes(data)
                self.assertEqual(self.cap.execute(Context(self.path, "Bambu Lab A1"))[0], "error")
                self.assertEqual(self.path.read_bytes(), data)

    def test_no_match_fails_without_changes(self):
        data = b"G90\n;M900 K0.054 L1000 M10\nM900 S\n"
        self.path.write_bytes(data)
        self.assertEqual(self.cap.execute(Context(self.path, "Bambu Lab A1"))[0], "error")
        self.assertEqual(self.path.read_bytes(), data)

    def test_missing_gcode_path(self):
        ctx = Context(self.path, "Bambu Lab A1")
        ctx.gcode_path = None
        self.assertEqual(self.cap.execute(ctx)[0], "error")
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_atomic_replace_failure(self):
        with patch.object(plugin.os, "replace", side_effect=OSError("Test failure")):
            self.assertEqual(self.cap.execute(Context(self.path, "Bambu Lab A1"))[0], "error")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [self.path])

    @unittest.skipIf(os.name == "nt", "POSIX permission bits only")
    def test_file_mode_preserved(self):
        self.path.chmod(0o644)
        status, _ = self.cap.execute(Context(self.path, "Bambu Lab A1"))
        self.assertEqual(status, "success")
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o644)

    def test_copymode_failure_leaves_file_unchanged(self):
        with patch.object(plugin.shutil, "copymode", side_effect=OSError("Test failure")):
            self.assertEqual(self.cap.execute(Context(self.path, "Bambu Lab A1"))[0], "error")
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(list(Path(self.temp.name).iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
