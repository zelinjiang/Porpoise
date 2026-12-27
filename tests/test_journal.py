import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

from porpoise.journal import Journal


class JournalTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        env = patch.dict(os.environ, PORPOISE_HOME=str(base / "state"))
        env.start()
        self.addCleanup(env.stop)
        self.project = base / "project"
        self.project.mkdir()
        self.state = dict(project=str(self.project), run=uuid.uuid4().hex, status="working")
        self.other = dict(self.state, run=uuid.uuid4().hex)

    def test_restart_and_exclusive_run(self):
        with Journal(self.project) as journal:
            journal.start(self.state)
            reader = Journal(self.project)
            self.assertEqual(reader.snapshot(self.state["run"]), self.state)
            with self.assertRaises(RuntimeError):
                reader.start(self.other)
        with Journal(self.project) as journal:
            with self.assertRaisesRegex(RuntimeError, "Unresolved"):
                journal.start(self.other)
            self.assertEqual(journal.load(self.state["run"]), self.state)
            journal.save(dict(self.state, status="done"))
            with self.assertRaises(RuntimeError):
                journal.save(self.state)
            journal.start(self.other)
            with self.assertRaises(RuntimeError):
                journal.save(self.state)
        self.assertFalse(list(self.project.iterdir()))

    def test_same_directory_spelling(self):
        alias = self.project.with_name("PROJECT")
        if not alias.exists():
            self.skipTest("Case-sensitive filesystem")
        self.assertEqual(Journal(alias).root, Journal(self.project).root)
        with patch.dict(os.environ, PORPOISE_HOME=str(alias / "state")):
            with self.assertRaisesRegex(RuntimeError, "outside"):
                Journal(self.project)

    def test_server_inherits_lock(self):
        with Journal(self.project) as journal:
            child = subprocess.Popen(
                [sys.executable, "-B", "-c", "import sys; sys.stdin.read()"],
                stdin=subprocess.PIPE, pass_fds=(journal.fd,))
        with child:
            with self.assertRaisesRegex(RuntimeError, "Cannot lock"):
                with Journal(self.project):
                    self.fail("Locked project admitted a second controller")
            child.communicate(timeout=5)
        with Journal(self.project) as journal:
            journal.start(self.state)

    def test_interrupted_replace_preserves_previous_state(self):
        with Journal(self.project) as journal:
            journal.start(self.state)
            with patch("porpoise.journal.os.replace", side_effect=OSError("write failed")):
                with self.assertRaises(OSError):
                    journal.save(dict(self.state, status="done"))
            self.assertEqual(journal.load(self.state["run"]), self.state)

    def test_corruption_and_missing_checkpoint_block_dispatch(self):
        with Journal(self.project) as journal:
            journal.start(self.state)
            path = journal.path
            record = json.loads(path.read_bytes())
            record["state"]["status"] = "done"
            path.write_text(json.dumps(record))
            for error in ("checksum", "Missing"):
                with self.assertRaisesRegex(RuntimeError, error):
                    journal.load(self.state["run"])
                with self.assertRaisesRegex(RuntimeError, error):
                    journal.start(self.other)
                path.unlink(missing_ok=True)

    def test_other_run_and_project_checkpoints_rejected(self):
        with Journal(self.project) as journal:
            journal.start(dict(self.state, status="done"))
            first = journal.path.read_bytes()
            journal.start(self.other)
            journal.path.write_bytes(first)
            with self.assertRaisesRegex(RuntimeError, "identity"):
                journal.load(self.other["run"])
        other_project = self.project / "nested"
        other_project.mkdir()
        with Journal(other_project) as journal:
            journal.start(dict(self.state, project=str(other_project)))
            journal.path.write_bytes(first)
            with self.assertRaisesRegex(RuntimeError, "identity"):
                journal.load(self.state["run"])
