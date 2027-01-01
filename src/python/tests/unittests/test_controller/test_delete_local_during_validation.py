# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Files deleted on either side while their root is being validated, or waits for it
(#956, #972, #973): the real pipeline, updater, local delete and check on real dirs.
The check runs inline, with only its ssh connection faked."""

import hashlib
import os
import queue
import shlex
from typing import override
from unittest.mock import MagicMock, patch

from controller.commands import Command
from controller.persist_keys import persist_key
from controller.validate import ValidateProcess
from controller.worker_supervisor import WorkerSupervisor
from model import ModelFile
from ssh import RemoteCommandError, SshcpError
from tests.unittests.test_controller import test_nested_downloads_in_staging as staging

S = ModelFile.State
Action = Command.Action
PAIR = staging.PAIR
SIZE = staging.SIZE
KEY = persist_key(PAIR, "Show")


# The harness of that module, which deletes its name so that it isn't collected
class TestDeleteLocalDuringValidation(staging.TestEmptyStagingDirs.__base__):
    @override
    def setUp(self):
        super().setUp()
        self.context.config.controller.use_staging = False
        self.context.config.validate.enabled = True
        self.remote[:] = ["Show/ep1", "Show/ep2", "Show/Sub/ep3"]
        self.start()
        for name in self.remote:
            self.write(name, root=self.local)
        self.on_listing = lambda: None  # runs while the check waits for the remote listing
        self.on_hash = lambda name: None  # and for the remote checksum of `name`, with the local one done

        with patch("controller.validate.validate_process.multiprocessing.Queue", queue.Queue):
            validate = WorkerSupervisor(factory=ValidateProcess, logger=self.context.logger, feature="Validate")
        validate.recreate_if_dead = lambda: False  # it is never started, so it reads as dead
        validate.worker._create_ssh = lambda _: MagicMock(shell=self._remote_shell)
        self.validate = self.pipeline._validate_process = self.updater._validate_process = validate
        self.updater._auto_validator._validate_process = validate

    def _remote_shell(self, cmd, extra_timeout=0):
        if "find" in cmd:
            self.on_listing()
            files = [name for name in self.remote if not name.endswith("/")]
            return "".join(f"./{name.removeprefix('Show/')}\0" for name in files).encode()
        name = shlex.split(cmd)[1].removeprefix("/remote/")
        if name not in self.remote:
            raise RemoteCommandError(f"sha256sum: /remote/{name}: No such file or directory")
        self.on_hash(name)
        return hashlib.sha256(b"x" * SIZE).hexdigest().encode()

    def request_check(self, auto):
        self.context.config.validate.auto_validate = auto
        self.cycle()
        if not auto:
            self.send(Action.VALIDATE, "Show").on_success.assert_called_once_with()
        self.assertEqual({KEY}, self.pipeline.pending_validation_keys)

    def send(self, action, name):
        command, callback = Command(action, name, PAIR), MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.pipeline.step()
        return callback

    def delete(self, name):
        self.send(Action.DELETE_LOCAL, name).on_success.assert_called_once_with()
        self.assertFalse(os.path.exists(os.path.join(self.local, name)))

    def write_bad(self, name):
        with open(os.path.join(self.local, name), "w") as f:
            f.write("y" * SIZE)

    def finish_check(self):
        self.validate.worker.run_loop()
        self.cycle(2)

    def assert_no_result(self):
        self.assertEqual(set(), self.persist.corrupt_file_names)
        self.assertEqual(set(), self.persist.validated_file_names)

    def test_deleted_file_does_not_make_the_folder_corrupt(self):
        for auto in (False, True):
            for deleted in ("Show/ep1", "Show/Sub"):
                with self.subTest(auto=auto, deleted=deleted):
                    self.setUp()
                    self.request_check(auto)
                    self.delete(deleted)
                    self.finish_check()
                    self.assert_no_result()
                    self.assertEqual(S.DEFAULT, self.state("Show"))

                    # Downloaded again. Only auto-validate checks it by itself
                    for name in self.remote:
                        self.write(name, root=self.local)
                    self.cycle()
                    self.assertEqual(S.DOWNLOADED, self.state("Show"))
                    if auto:
                        self.finish_check()
                        self.assertEqual(S.VALIDATED, self.state("Show"))

    def test_deleted_before_the_running_check_reads_it(self):
        """The check has listed the file and can't read it, which is an error"""
        for auto in (False, True):
            with self.subTest(auto=auto):
                self.setUp()
                self.request_check(auto)
                self.on_listing = lambda: self.delete("Show/ep1")
                self.finish_check()
                self.assert_no_result()
                self.assertEqual(S.DEFAULT, self.state("Show"))

    def test_deleted_after_the_running_check_read_it(self):
        """The check passes, which says nothing about what is left"""
        for auto in (False, True):
            with self.subTest(auto=auto):
                self.setUp()
                self.request_check(auto)
                self.on_hash = lambda name: self.delete(name) if name == "Show/ep1" else None
                self.validate.worker.run_loop()
                self.assertEqual(1, len(passes := self.validate.pop_completed()))
                self.validate._buffered_completed = passes  # put back
                self.cycle()
                self.assert_no_result()  # already now: the next scan would drop a pass anyway
                self.cycle()
                self.assert_no_result()
                self.assertEqual(S.DEFAULT, self.state("Show"))

    def test_deleted_on_both_sides(self):
        self.request_check(auto=False)
        self.delete("Show/ep1")
        self.validate.worker.run_loop()
        self.remote.remove("Show/ep1")
        self.cycle(2)
        self.assert_no_result()
        self.assertEqual(S.DOWNLOADED, self.state("Show"))

    def test_folder_partly_deleted_when_the_check_lists_it(self):
        """The whole folder's delete is accepted until its row reads Validating"""
        self.request_check(auto=False)
        with patch.object(self.validate.worker, "_validate_file", wraps=self.validate.worker._validate_file) as check:
            self.delete("Show")
            os.makedirs(os.path.join(self.local, "Show"))  # as rmtree leaves it until the end
            self.finish_check()
            check.assert_called_once()
        self.assert_no_result()

    def test_wrong_checksum_beside_a_deleted_file_is_corrupt(self):
        """Dropping it would release the remote copy of a file known to be bad"""
        for auto in (False, True):
            with self.subTest(auto=auto):
                self.setUp()
                self.request_check(auto)
                with open(os.path.join(self.local, "Show/ep2"), "w") as f:
                    f.write("y" * SIZE)
                self.delete("Show/ep1")
                self.finish_check()
                self.assertEqual({KEY}, self.persist.corrupt_file_names)

    def test_file_missing_for_another_reason_is_corrupt(self):
        self.request_check(auto=False)
        os.remove(os.path.join(self.local, "Show/ep2"))
        self.delete("Show/ep1")
        self.finish_check()
        self.assertEqual({KEY}, self.persist.corrupt_file_names)

    def test_earlier_corrupt_record_stays(self):
        self.persist.corrupt_file_names.add(KEY)
        self.request_check(auto=False)
        self.delete("Show/ep1")
        self.finish_check()
        self.assertEqual({KEY}, self.persist.corrupt_file_names)

    def test_delete_after_the_check_ended(self):
        for bad, corrupt in ((False, set()), (True, {KEY})):
            with self.subTest(bad=bad):
                self.setUp()
                self.request_check(auto=False)
                if bad:
                    with open(os.path.join(self.local, "Show/ep1"), "w") as f:
                        f.write("y" * SIZE)
                self.finish_check()
                self.assertEqual(S.CORRUPT if bad else S.VALIDATED, self.state("Show"))
                self.delete("Show/ep1")
                self.cycle(2)
                self.assertEqual(corrupt, self.persist.corrupt_file_names)
                self.assertEqual(set(), self.persist.validated_file_names)

    def test_remote_files_deleted_before_the_check_lists_them(self):
        """Nothing was compared, so it is neither a pass nor a mismatch (#972)"""
        for auto in (False, True):
            for corrupt in (set(), {KEY}):
                with self.subTest(auto=auto, corrupt=corrupt):
                    self.setUp()
                    self.remote[:] = ["Show/ep1"]
                    self.request_check(auto)
                    self.persist.corrupt_file_names.update(corrupt)
                    self.remote[:] = ["Show/"]  # on the server itself; the folder stays
                    self.finish_check()
                    self.assertEqual(corrupt, self.persist.corrupt_file_names)
                    self.assertEqual(set(), self.persist.validated_file_names)

    def test_wrong_checksum_counts_when_another_file_vanishes_during_the_check(self):
        """Whichever is read first: ep1, then ep2 (#973)"""
        for auto in (False, True):
            for bad, deleted in (("Show/ep1", "Show/ep2"), ("Show/ep2", "Show/ep1")):
                with self.subTest(auto=auto, bad=bad):
                    self.setUp()
                    self.request_check(auto)
                    self.write_bad(bad)
                    self.on_listing = lambda deleted=deleted: self.delete(deleted)
                    self.finish_check()
                    self.assertEqual({KEY}, self.persist.corrupt_file_names)

    def test_remote_delete_is_refused_until_the_check_has_ended(self):
        """#979: the check would pass without having compared the deleted file"""
        for auto in (False, True):
            for name in ("Show/ep1", "Show/Sub", "Show"):
                with self.subTest(auto=auto, name=name):
                    self.setUp()
                    self.request_check(auto)
                    with patch("controller.command_pipeline.DeleteRemoteProcess") as delete_process:
                        refused = self.send(Action.DELETE_REMOTE, name)
                        refused.on_failure.assert_called_once_with("A validation is in progress for 'Show'")
                        delete_process.assert_not_called()
                        self.finish_check()
                        self.assertEqual(S.VALIDATED, self.state("Show"))
                        self.send(Action.DELETE_REMOTE, name).on_success.assert_called_once_with()

    def test_wrong_checksum_counts_when_a_remote_file_vanishes_during_the_check(self):
        for auto in (False, True):
            with self.subTest(auto=auto):
                self.setUp()
                self.request_check(auto)
                self.write_bad("Show/ep1")
                self.on_hash = lambda name: self.remote.remove("Show/ep2") if name == "Show/ep1" else None
                self.finish_check()
                self.assertEqual({KEY}, self.persist.corrupt_file_names)

    def test_remote_file_that_cannot_be_read_does_not_hide_a_later_wrong_checksum(self):
        """#979: ep1 vanishes after the listing, ep2 is bad"""
        for auto in (False, True):
            with self.subTest(auto=auto):
                self.setUp()
                self.request_check(auto)
                self.write_bad("Show/ep2")
                self.on_hash = lambda name: self.remote.remove("Show/ep1") if name == "Show/Sub/ep3" else None
                self.finish_check()
                self.assertEqual({KEY}, self.persist.corrupt_file_names)

    def test_remote_file_vanishing_during_the_check_is_an_error(self):
        self.request_check(auto=True)
        self.on_hash = lambda name: self.remote.remove("Show/ep2") if name == "Show/ep1" else None
        self.finish_check()
        self.assert_no_result()
        self.assertTrue(self.pipeline.validation_retries.is_owed(KEY))

    def test_comparison_error_beside_a_deleted_file_is_a_failed_attempt(self):
        """The deleted file is ignored, the error is not: the check is retried later"""

        def fail_ep2(name):
            if name == "Show/ep2":
                raise SshcpError("Timed out")

        for auto in (False, True):
            for corrupt in (set(), {KEY}):
                with self.subTest(auto=auto, corrupt=corrupt):
                    self.setUp()
                    self.request_check(auto)
                    self.persist.corrupt_file_names.update(corrupt)
                    self.delete("Show/ep1")
                    self.on_hash = fail_ep2
                    self.finish_check()
                    self.assertEqual(corrupt, self.persist.corrupt_file_names)
                    self.assertEqual(set(), self.persist.validated_file_names)
                    retries = self.pipeline.validation_retries
                    self.assertTrue(retries.is_owed(KEY))
                    self.assertGreater(retries.not_before(KEY), 0)
