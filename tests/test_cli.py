"""Exercise the installed entry point without starting a model turn."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from porpoise import cli, server
from porpoise.journal import Journal


class CommandTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.project = root / "有 空格"
        self.project.mkdir()
        env = patch.dict(os.environ, PORPOISE_HOME=str(root / "state"))
        env.start()
        self.addCleanup(env.stop)
        work = patch("porpoise.mission.advance")
        self.advance = work.start()
        self.addCleanup(work.stop)

    def invoke(self, *args):
        out = StringIO()
        with patch.object(sys, "argv", ["porpoise", *map(str, args)]), redirect_stdout(out):
            cli.main()
        return out.getvalue()

    def start(self, *args):
        output = self.invoke("start", "--project", self.project, *args)
        journal, run, _, _ = self.advance.call_args.args
        self.assertIn(str(journal.log_path(run)), output)
        return json.loads(self.invoke("status", self.project, run))

    def test_literal_prompt_and_defaults(self):
        text = '  # 潮汐\n"today\'s" $HOME $(echo hello) \\n\n{"steps":[]}\n'
        state = self.start("--prompt", text)
        self.assertEqual(state["contract"], {"prompt": text})
        self.assertEqual(state["version"], 2)
        self.assertEqual((state["reserve"], state["threshold"], state["effort"]), (10, 70, "medium"))
        self.assertFalse(state["allow_new"])

    def test_codex_search_order_and_missing_command(self):
        with patch("porpoise.server.shutil.which", return_value="/bin/codex") as lookup:
            self.assertEqual(server.codex_path(), "/bin/codex")
            lookup.assert_called_once_with("codex")
        with patch("porpoise.server.shutil.which", side_effect=[None, "/Applications/bundled"]):
            self.assertEqual(server.codex_path(), "/Applications/bundled")
        with patch("porpoise.server.shutil.which", return_value=None):
            with self.assertRaisesRegex(FileNotFoundError, "ChatGPT"):
                server.codex_path()

    def test_dispatch_threshold_is_independent(self):
        for value in ("-1", "9", "10", "101"):
            with self.assertRaisesRegex(SystemExit, "Drain threshold"):
                self.invoke("start", "--project", self.project, "--prompt", "work",
                            "--drain-threshold", value)
        self.advance.assert_not_called()
        state = self.start("--prompt", "work", "--drain-threshold", "96", "--quota-reserve", "93")
        self.assertEqual((state["drain"], state["reserve"]), (96, 93))

    def test_upper_edge_obeys_the_same_percentage_arithmetic(self):
        with self.assertRaisesRegex(SystemExit, "Drain threshold"):
            self.invoke("start", "--project", self.project, "--prompt", "work", "--quota-reserve", "91")
        state = self.start("--prompt", "work", "--quota-reserve", "99", "--drain-threshold", "100")
        self.assertEqual((state["reserve"], state["drain"]), (99, 100))

    def test_filename_is_literal_unless_prompt_file_requested(self):
        path = self.project / "任务 1.md"
        text = "---\r\n# 标题\r\n'quoted' \"words\"\n" + "文" * 33000 + "\r\n"
        path.write_bytes(text.encode("utf-8"))
        state = self.start("--prompt", path)
        self.assertEqual(state["contract"], {"prompt": str(path)})
        self.invoke("cancel", self.project, state["run"])
        state = self.start("--prompt-file", path, "--once", "--model", "requested",
                           "--reasoning-effort", "high", "--quota-reserve", "25",
                           "--context-threshold", "80", "--allow-new-thread")
        self.assertEqual(state["contract"], {"prompt": text})
        self.assertEqual((state["model"], state["effort"]), ("requested", "high"))
        self.assertEqual((state["reserve"], state["threshold"], state["allow_new"]), (25, 80, True))
        self.assertTrue(self.advance.call_args.args[-1])

    def test_requires_project_and_one_source_without_legacy_modes(self):
        project = ("--project", self.project)
        for args in (project, ("--prompt", "x"), (*project, "spec.json"),
                     (*project, "--prompt-file", "x", "--prompt", "y"),
                     (*project, "--prompt", "x", "--simulate-reset-after", "label")):
            with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                self.invoke("start", *args)
            self.assertEqual(error.exception.code, 2)
        self.advance.assert_not_called()

    def test_invalid_text_rejected_before_dispatch(self):
        path = self.project / "bad.txt"
        path.write_bytes(b"\xff")
        for args in (("--prompt-file", path), ("--prompt-file", self.project / "missing"),
                     ("--prompt", " \n")):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.start(*args)
        self.advance.assert_not_called()

    def test_legacy_checkpoint_cannot_resume(self):
        run = "1" * 32
        with Journal(self.project) as journal:
            journal.start(dict(version=1, run=run, project=str(journal.project), status="ready"))
        with self.assertRaisesRegex(SystemExit, "V2"):
            self.invoke("resume", self.project, run)
        self.advance.assert_not_called()

    def test_cancel_signals_live_writer_without_claiming_completion(self):
        state = self.start("--prompt", "Read the log")
        run = state["run"]
        with Journal(self.project) as writer:
            self.assertIn("cancellation requested", self.invoke("cancel", self.project, run))
            self.assertTrue(writer.cancel_requested(run))
            self.assertEqual(writer.snapshot(run), state)
            with self.assertRaisesRegex(SystemExit, "lock"):
                self.invoke("resume", self.project, run)
