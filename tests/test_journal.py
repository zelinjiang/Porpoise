from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

from porpoise.journal import Journal, JournalBusy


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

    def age(self, journal, age):
        when = time.time() - age
        for name in ("generation", "mirror.json", "checkpoint.json"):
            os.utime(journal.path.with_name(name), (when, when))

    def test_only_start_reclaims_confirmed_old_checkpoints_and_keeps_logs(self):
        closed = dict(self.state, status="done", version=2)
        with Journal(self.project) as writer:
            writer.start(closed)
            writer.event(closed, "done")
            self.age(writer, 8 * 86400)
            log = writer.log_path(closed["run"])
            data = log.read_bytes()
            folder = writer.path.parent
            (folder / "result").write_text("retained")
        with Journal(self.project) as writer:
            self.assertEqual(writer.load(closed["run"]), closed)
            writer.start(dict(self.other, status="cancelled", version=2))
            for name in ("checkpoint.json", "mirror.json", "generation"):
                self.assertFalse((folder / name).exists())
            self.assertEqual(log.read_bytes(), data)
            self.assertEqual((folder / "result").read_text(), "retained")
            writer.start(dict(closed, run=uuid.uuid4().hex))

    def test_seven_day_boundary_and_incomplete_runs_survive(self):
        with Journal(self.project) as writer:
            writer.start(dict(self.state, version=2, status="cancelled"))
            first = writer.path
            with patch("porpoise.journal.time.time", return_value=2000000000):
                self.age(writer, 7 * 86400)
                writer.start(dict(self.other, version=2, status="ready"))
                self.assertTrue(first.exists())
                self.age(writer, 8 * 86400)
                with self.assertRaisesRegex(RuntimeError, "Unresolved"):
                    writer.start(dict(self.other, run=uuid.uuid4().hex))
                self.assertTrue(writer.path.exists())
                self.assertEqual(writer.snapshot(self.other["run"])["status"], "ready")

    def test_missing_dispatch_without_retirement_receipt_still_blocks_start(self):
        with Journal(self.project) as writer:
            writer.start(dict(self.state, version=2, status="ready"))
            writer.path.unlink()
            with self.assertRaises(RuntimeError):
                writer.start(self.other)
            self.assertTrue(writer.path.with_name("mirror.json").exists())
            self.assertFalse(writer.path.with_name("retired").exists())

    def test_cancelled_record_retires_only_at_start_and_keeps_log_and_marker(self):
        with Journal(self.project) as writer:
            saved = dict(self.state, version=2, status="ready")
            writer.start(saved)
            writer.request_cancel(saved["run"])
            saved.update(status="cancelled")
            writer.save(saved)
            writer.event(saved, "cancelled")
            old = writer.path
            self.age(writer, 7 * 86400 + 30)
            self.assertTrue(writer.snapshot(saved["run"]))
            writer.start(self.other)
            self.assertFalse(old.exists())
            self.assertTrue(writer.log_path(saved["run"]).exists())
            self.assertTrue(writer.cancel_requested(saved["run"]))

    def test_uncertain_owner_and_unconfirmed_shutdown_are_preserved(self):
        with Journal(self.project) as writer:
            writer.start(dict(self.state, version=2, status="cancelled", pid=87654))
            first = writer.path
            self.age(writer, 8 * 86400)
            writer.start(dict(self.other, version=2, status="done"))
            old = writer.path
            external = self.project / "unrelated"
            external.write_bytes(old.with_name("mirror.json").read_bytes())
            old.with_name("mirror.json").unlink()
            old.with_name("mirror.json").symlink_to(external)
            self.age(writer, 8 * 86400)
            writer.start(dict(self.other, run=uuid.uuid4().hex))
            self.assertTrue(first.is_file())
            self.assertTrue(old.is_file())
            self.assertTrue(external.is_file())
            self.assertTrue(old.with_name("mirror.json").is_symlink())

    def test_stale_inconsistent_mirror_is_preserved(self):
        with Journal(self.project) as writer:
            writer.start(dict(self.state, version=2, status="cancelled"))
            old = writer.path
            old.with_name("mirror.json").write_text("{}")
            self.age(writer, 8 * 86400)
            writer.start(self.other)
            self.assertTrue(old.exists())
            self.assertTrue(old.with_name("mirror.json").exists())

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
            with self.assertRaisesRegex(JournalBusy, "Cannot lock"):
                with Journal(self.project):
                    self.fail("Locked project admitted a second controller")
            child.communicate(timeout=5)
        with Journal(self.project) as journal:
            journal.start(self.state)

    def test_cancel_request_reaches_locked_writer_and_survives_restart(self):
        state = dict(self.state, version=2)
        run = state["run"]
        client = Journal(self.project)
        with Journal(self.project) as writer:
            writer.start(state)
            self.assertFalse(writer.cancel_requested(run))
            self.assertTrue(client.request_cancel(run))
            self.assertTrue(client.request_cancel(run))
            self.assertTrue(writer.cancel_requested(run))
            self.assertEqual(writer.snapshot(run), state)
            writer.save(dict(state, status="ready"))
            writer.path.write_text("{")  # Force recovery from the committed mirror.
        with Journal(self.project) as writer:
            self.assertEqual(writer.load(run)["status"], "ready")
            self.assertTrue(writer.cancel_requested(run))
            writer.save(dict(state, status="cancelled"))
            writer.start(self.other)
            self.assertFalse(writer.cancel_requested(self.other["run"]))

    def test_cancel_validates_target_and_leaves_terminal_runs_alone(self):
        with Journal(self.project) as journal:
            for status in ("done", "cancelled"):
                state = dict(self.state, run=uuid.uuid4().hex, version=2, status=status)
                journal.start(state)
                self.assertFalse(journal.request_cancel(state["run"]))
                self.assertFalse(journal.cancel_requested(state["run"]))
            journal.start(dict(self.state, version=1))
            with self.assertRaisesRegex(RuntimeError, "V2"):
                journal.request_cancel(self.state["run"])
            journal.path.write_bytes(journal._path(state["run"]).read_bytes())
            with self.assertRaisesRegex(RuntimeError, "identity"):
                journal.request_cancel(self.state["run"])
            self.assertFalse(journal.cancel_requested(self.state["run"]))

    def test_events_rotate_and_exclude_checkpoint_content(self):
        state = dict(self.state, version=2, supervisor="thread", contract="private",
                     progress="private", last_error="private")
        run = state["run"]
        with Journal(self.project) as writer:
            writer.start(state)
            path = Journal(self.project).log_path(run)
            self.assertEqual(path.parent, writer.path.parent)
            writer.event(state, "quota", remaining=30)
            with patch("porpoise.journal._LOG_BYTES", path.stat().st_size):
                for remaining in range(29, 24, -1):
                    writer.event(state, "quota", remaining=remaining)
            files = sorted(path.parent.glob("events.jsonl*"))
            self.assertEqual(len(files), 4)
            for index, log in enumerate(files):
                record = json.loads(log.read_bytes())
                timestamp = datetime.fromisoformat(record.pop("timestamp"))
                self.assertEqual(timestamp.tzinfo, timezone.utc)
                self.assertEqual(record, dict(run=run, supervisor="thread", event="quota",
                                              remaining=25 + index))
            self.assertEqual(writer.load(run), state)
        self.assertFalse(list(self.project.iterdir()))

    def test_unchanged_checkpoint_is_checked_without_republishing(self):
        with Journal(self.project) as journal:
            journal.start(self.state)
            with patch.object(journal, "_publish") as publish:
                journal.save(self.state)
                publish.assert_not_called()
                journal.path.write_text("{")
                with self.assertRaisesRegex(RuntimeError, "unreadable"):
                    journal.save(self.state)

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
