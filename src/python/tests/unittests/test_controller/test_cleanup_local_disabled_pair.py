"""Cleanup Local next to configured pairs that aren't running in their folder (#953), through the
real pipeline, updater, scanner and cleanup on real dirs."""

import os
from typing import override
from unittest.mock import MagicMock, patch

from common import PathPair
from controller.commands import Command
from controller.delete import CleanupLocalProcess
from tests.unittests.test_controller import test_nested_downloads_in_staging as staging_tests

PAIR = staging_tests.PAIR
# That module deletes the name once its own classes have it
_StagingHarness = staging_tests.TestEmptyStagingDirs.__base__


class _InlineCleanup(CleanupLocalProcess):
    """Does its work in start(), and keeps an exception for propagate_exception()."""

    @override
    def start(self):
        self.error = None
        try:
            self.run_once()
        except RuntimeError as e:
            self.error = e

    @override
    def is_alive(self):
        return False

    @override
    def propagate_exception(self):
        if self.error is not None:
            raise self.error


class TestCleanupLocalDisabledPair(_StagingHarness):
    @override
    def setUp(self):
        super().setUp()
        patcher = patch("controller.command_pipeline.CleanupLocalProcess", _InlineCleanup)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.context.config.controller.use_staging = False
        self.downloads = self._tempdir()
        self.other_runs_at = None
        self.set_local("tv")
        self.remote[:] = ["Show/Extras/a", "Show/ep1"]
        self.write("Show/Extras/a")
        self.write("Show/ep1")
        self.write("Show/ep2")  # not on the running pair's remote

    def set_local(self, name):
        self.local = os.path.join(self.downloads, name)
        os.makedirs(self.local, exist_ok=True)
        self.context.path_pairs_config.pairs = [PathPair(PAIR, "one", "/remote", self.local)]

    @override
    def write(self, path, size=10, root=None):
        super().write(path, size, root or self.local)

    def add_other(self, *path, enabled=False):
        self.context.path_pairs_config.add_pair(
            PathPair("p2", "two", "/remote2", os.path.join(self.downloads, *path), enabled=enabled)
        )

    def clean(self, name="Show"):
        self.start()
        self.cycle()
        if self.other_runs_at is not None:
            other = MagicMock(pair_id="p2", local_path=os.path.join(self.downloads, self.other_runs_at))
            self.pipeline._pair_contexts = [self.pc, other]
        command, callback = Command(Command.Action.CLEANUP_LOCAL, name, PAIR), MagicMock()
        command.add_callback(callback)
        self.pipeline.queue(command)
        self.pipeline.step()
        return callback

    def assert_refused(self, name="Show"):
        before = self.files(self.downloads)
        callback = self.clean(name)
        self.assertEqual(before, self.files(self.downloads))
        callback.on_success.assert_not_called()
        callback.on_failure.assert_called_once_with(
            f"Cannot clean up '{name}': it may hold files of 'two', a path pair that is not running "
            "in its overlapping local folder"
        )

    def assert_cleaned(self, name="Show"):
        self.clean(name).on_success.assert_called_once_with()
        self.assertFalse(os.path.exists(os.path.join(self.local, "Show/ep2")))
        self.assertTrue(os.path.exists(os.path.join(self.local, "Show/ep1")))
        self.assertTrue(os.path.exists(os.path.join(self.local, "Show/Extras/a")))

    def test_refused_when_a_disabled_pair_has_the_same_folder(self):
        self.add_other("tv")
        self.assert_refused()

    def test_nested_folder_is_refused_too(self):
        self.write("Show/Extras/b")
        self.add_other("tv")
        self.assert_refused("Show/Extras")

    def test_refused_when_a_disabled_pairs_folder_contains_this_one(self):
        self.add_other()
        self.assert_refused()

    def test_refused_when_a_disabled_pairs_folder_is_or_is_inside_the_cleaned_one(self):
        for path in ("Show", "Show/two"):
            with self.subTest(path=path):
                self.set_local("tv")
                self.write(f"{path}/ep3")
                self.add_other("tv", path)
                self.assert_refused()

    def test_refused_when_a_symlink_leads_to_the_same_folder(self):
        os.symlink(os.path.join(self.downloads, "tv"), os.path.join(self.downloads, "link"))
        for path, other in (("tv", "link"), ("link", "tv")):
            with self.subTest(path=path):
                self.set_local(path)
                self.add_other(other)
                self.assert_refused()

    def test_refused_when_the_other_pair_was_added_since_startup(self):
        """It is enabled, but gets no context until the restart"""
        self.add_other("tv", enabled=True)
        self.assert_refused()

    def test_refused_when_a_running_pairs_folder_was_changed_to_this_one(self):
        """It works in its old folder until the restart"""
        self.other_runs_at = "old"
        for path in ("tv", "tv/Show/two", "."):
            with self.subTest(path=path):
                self.set_local("tv")
                self.add_other(path, enabled=True)
                self.assert_refused()

    def test_running_pair_in_its_configured_folder_is_left_to_the_other_check(self):
        """Also when the configured path is a symlink to where it runs"""
        os.symlink(os.path.join(self.downloads, "tv"), os.path.join(self.downloads, "link"))
        self.other_runs_at = "tv"
        self.add_other("link", enabled=True)
        self.assert_cleaned()

    def test_changing_its_own_folder_does_not_block_a_pairs_cleanup(self):
        """It cleans the folder it runs in, not the new one"""
        self.write("Show/ep2", root=os.path.join(self.downloads, "new"))
        for path in ("new", "tv/Show"):
            with self.subTest(path=path):
                self.write("Show/ep2")
                self.context.path_pairs_config.pairs = [
                    PathPair(PAIR, "one", "/remote", os.path.join(self.downloads, path))
                ]
                self.assert_cleaned()
        self.assertEqual({"Show/ep2"}, self.files(os.path.join(self.downloads, "new")))

    def test_allowed_when_a_disabled_pairs_folder_is_elsewhere(self):
        """Next to this one, with it as a name prefix, or beside the cleaned folder in it"""
        for path in ("movies", "tv2", "tv/Other", "tv/Show2"):
            with self.subTest(path=path):
                self.set_local("tv")
                self.write("Show/ep2")
                self.add_other(path)
                self.assert_cleaned()

    def test_allowed_once_the_disabled_pair_is_deleted(self):
        self.add_other("tv")
        self.context.path_pairs_config.remove_pair("p2")
        self.assert_cleaned()

    def test_single_pair_reports_a_partial_failure(self):
        self.write("Show/Locked/x")
        self.chmod(os.path.join(self.local, "Show/Locked"), 0o555)
        self.assert_cleaned()
        self.assertTrue(os.path.exists(os.path.join(self.local, "Show/Locked/x")))
        with patch.object(self.pipeline, "_logger") as logger:
            self.pipeline.cleanup()
        logger.error.assert_called_once()
        self.assertEqual("Show", logger.error.call_args.args[1])
