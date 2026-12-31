# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Tests that Controller wires Lftp/RemoteScanner with the right transfer
protocol, port selection, and SSL params, while keeping the scanner on SSH."""

import logging
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from common import Args, Config, Constants, Context, Status
from controller.controller import Controller, restore_staged_nested, staged_top_level_names
from controller.controller_persist import ControllerPersist
from controller.persist_keys import persist_key
from model import ModelFile
from system import SystemFile


def _make_context(protocol: str, remote_port: int, remote_ftp_port: int | None, verify_cert: bool) -> Context:
    config = Config()
    config.lftp.remote_address = "host"
    config.lftp.remote_username = "user"
    config.lftp.remote_password = "secret"
    config.lftp.remote_port = remote_port
    config.lftp.remote_path_to_scan_script = "/scan"
    config.lftp.remote_python_path = ""
    config.lftp.use_ssh_key = False
    config.lftp.use_temp_file = False
    config.lftp.num_max_parallel_downloads = 2
    config.lftp.num_max_parallel_files_per_download = 3
    config.lftp.num_max_connections_per_root_file = 4
    config.lftp.num_max_connections_per_dir_file = 5
    config.lftp.num_max_total_connections = 0
    config.lftp.protocol = protocol
    config.lftp.remote_ftp_port = remote_ftp_port
    config.lftp.ftp_ssl_verify_certificate = verify_cert
    config.controller.interval_ms_remote_scan = 5000
    config.controller.interval_ms_local_scan = 3000
    config.controller.interval_ms_downloading_scan = 1000
    config.controller.use_local_path_as_extract_path = True
    config.controller.use_staging = False
    config.general.verbose = False
    config.autoqueue.auto_delete_remote = False

    args = Args()
    args.local_path_to_scanfs = "/scanfs"
    logger = logging.getLogger("test")
    return Context(
        logger=logger, web_access_logger=logging.getLogger("test.web"), config=config, args=args, status=Status()
    )


class TestControllerLftpWiring(unittest.TestCase):
    """Drives Controller._create_pair_context in isolation, patching the
    collaborators it constructs so we can inspect the kwargs passed to Lftp
    and RemoteScanner."""

    def _build_controller(self, context: Context) -> Controller:
        # Skip __init__ (which starts processes); seed only what
        # _create_pair_context reads via name-mangled attributes.
        controller = Controller.__new__(Controller)
        controller.logger = context.logger.getChild("Controller")
        controller._Controller__context = context
        controller._Controller__password = context.config.lftp.remote_password
        controller._Controller__persist = ControllerPersist()
        mp_logger = MagicMock()
        mp_logger.queue = MagicMock()
        mp_logger.log_level = logging.INFO
        controller._Controller__mp_logger = mp_logger
        return controller

    def _run(self, context: Context):
        controller = self._build_controller(context)
        with (
            patch("controller.controller.Lftp") as mock_lftp,
            patch("controller.controller.RemoteScanner") as mock_remote_scanner,
            patch("controller.controller.ActiveScanner"),
            patch("controller.controller.LocalScanner"),
            patch("controller.controller.ScannerProcess"),
            patch("controller.controller.ModelBuilder"),
            patch("controller.controller.configure_lftp"),
        ):
            controller._create_pair_context(pair_id="p1", name="pair", remote_path="/remote", local_path="/local")
        return mock_lftp, mock_remote_scanner

    def test_sftp_uses_remote_port_and_sftp_protocol(self):
        ctx = _make_context(protocol="sftp", remote_port=22, remote_ftp_port=21, verify_cert=False)
        mock_lftp, mock_remote_scanner = self._run(ctx)

        _, kwargs = mock_lftp.call_args
        self.assertEqual(kwargs["protocol"], "sftp")
        # Under sftp the transfer port is the SSH/SFTP control port
        self.assertEqual(kwargs["port"], 22)
        self.assertEqual(kwargs["remote_ftp_port"], 21)
        self.assertEqual(kwargs["ssl_verify_certificate"], False)
        self.assertEqual(kwargs["address"], "host")
        self.assertEqual(kwargs["user"], "user")

        # Scanner always uses the SSH remote_port, never the FTP port
        _, scanner_kwargs = mock_remote_scanner.call_args
        self.assertEqual(scanner_kwargs["remote_port"], 22)

    def test_ftps_uses_remote_ftp_port_and_ftps_protocol(self):
        ctx = _make_context(protocol="ftps", remote_port=22, remote_ftp_port=990, verify_cert=True)
        mock_lftp, mock_remote_scanner = self._run(ctx)

        _, kwargs = mock_lftp.call_args
        self.assertEqual(kwargs["protocol"], "ftps")
        # Under ftps the transfer port is the dedicated FTPS port
        self.assertEqual(kwargs["port"], 990)
        self.assertEqual(kwargs["remote_ftp_port"], 990)
        self.assertEqual(kwargs["ssl_verify_certificate"], True)

        # Scanner stays on SSH remote_port (22), not the FTP port (990)
        _, scanner_kwargs = mock_remote_scanner.call_args
        self.assertEqual(scanner_kwargs["remote_port"], 22)

    def test_ssh_key_replaces_the_password_for_ssh_but_not_for_ftps(self):
        """FTPS has no key login, so it needs the password even with the key on (#930)"""
        for protocol, use_ssh_key, lftp_password, ssh_password in (
            ("sftp", False, "S3CRET", "S3CRET"),
            ("sftp", True, None, None),
            ("ftps", False, "S3CRET", "S3CRET"),
            ("ftps", True, "S3CRET", None),
        ):
            with self.subTest(protocol=protocol, use_ssh_key=use_ssh_key):
                ctx = _make_context(protocol=protocol, remote_port=22, remote_ftp_port=21, verify_cert=False)
                ctx.config.lftp.remote_password = "S3CRET"
                ctx.config.lftp.use_ssh_key = use_ssh_key
                ctx.config.lftp.remote_path = "/remote"
                ctx.config.lftp.local_path = "/local"
                with (
                    patch("controller.controller.Lftp") as mock_lftp,
                    patch("controller.controller.RemoteScanner") as mock_remote_scanner,
                    patch("controller.controller.CommandPipeline") as mock_pipeline,
                    patch("controller.controller.ModelUpdater") as mock_updater,
                    patch("controller.controller.configure_lftp"),
                    # These allocate semaphores, which musl caps at 256 per process (#654)
                    patch("controller.controller.MultiprocessingLogger"),
                    patch("controller.controller.ExtractProcess"),
                    patch("controller.controller.ValidateProcess"),
                    patch("controller.controller.ActiveScanner"),
                    patch("controller.controller.ScannerProcess"),
                ):
                    Controller(ctx, ControllerPersist())

                self.assertEqual(lftp_password, mock_lftp.call_args.kwargs["password"])
                self.assertEqual(ssh_password, mock_remote_scanner.call_args.kwargs["remote_password"])
                # Remote delete and validation
                self.assertEqual(ssh_password, mock_pipeline.call_args.kwargs["password"])
                self.assertEqual(ssh_password, mock_updater.call_args.kwargs["password"])

    def test_active_scanner_recognises_lftp_temp_files_with_use_temp_file_off(self):
        """use_temp_file is hot-applied to lftp, so it can be switched on after
        the scanners are built; they must recognise temp files regardless or a
        download shows up twice (the file and its local-only ".lftp" temp)."""
        ctx = _make_context(protocol="sftp", remote_port=22, remote_ftp_port=21, verify_cert=False)
        controller = self._build_controller(ctx)
        with (
            patch("controller.controller.Lftp"),
            patch("controller.controller.RemoteScanner"),
            patch("controller.controller.ActiveScanner") as mock_active_scanner,
            patch("controller.controller.LocalScanner"),
            patch("controller.controller.ScannerProcess"),
            patch("controller.controller.ModelBuilder"),
            patch("controller.controller.configure_lftp"),
        ):
            controller._create_pair_context(pair_id="p1", name="pair", remote_path="/remote", local_path="/local")

        _, kwargs = mock_active_scanner.call_args
        self.assertEqual(Constants.LFTP_TEMP_FILE_SUFFIX, kwargs["lftp_temp_suffix"])

    def _pending_completion_for(self, ctx: Context):
        controller = self._build_controller(ctx)
        with (
            patch("controller.controller.Lftp"),
            patch("controller.controller.RemoteScanner"),
            patch("controller.controller.ActiveScanner") as mock_active_scanner,
            patch("controller.controller.LocalScanner"),
            patch("controller.controller.ScannerProcess"),
            patch("controller.controller.ModelBuilder"),
            patch("controller.controller.configure_lftp"),
        ):
            pc = controller._create_pair_context(pair_id="p1", name="pair", remote_path="/remote", local_path="/local")
        # The scanner's first scan covers them too, ahead of the first update cycle
        self.assertEqual(sorted(pc.pending_completion), mock_active_scanner.call_args.kwargs["initial_files"])
        return pc.pending_completion

    def test_downloads_left_in_staging_are_scanned_after_a_restart(self):
        """pending_completion is in memory only, so a download that finished
        or was stopped in staging before a restart would otherwise go unseen:
        the local scan covers only local_path."""
        ctx = _make_context(protocol="sftp", remote_port=22, remote_ftp_port=21, verify_cert=False)
        with tempfile.TemporaryDirectory() as staging:
            ctx.config.controller.use_staging = True
            ctx.config.controller.staging_path = staging
            os.makedirs(os.path.join(staging, "p1", "Show.S01"))
            open(os.path.join(staging, "p1", "Show.S01", "ep1.mkv"), "w").close()
            open(os.path.join(staging, "p1", "movie.mkv.lftp"), "w").close()

            self.assertEqual({"Show.S01", "movie.mkv"}, self._pending_completion_for(ctx))

    def test_nested_downloads_left_in_staging_are_scanned_from_the_first_scan(self):
        """staging/Top holds only the nested download: scanned as "Top" it would
        stand in for Top's local_path copy and flip a Downloaded row to Default
        for a scan. Sent after construction, the corrected names can lose the
        race with the first scan, so the scanner is built with them."""
        ctx = _make_context(protocol="sftp", remote_port=22, remote_ftp_port=21, verify_cert=False)
        with tempfile.TemporaryDirectory() as staging:
            ctx.config.controller.use_staging = True
            ctx.config.controller.staging_path = staging
            os.makedirs(os.path.join(staging, "p1", "Top", "Sub", "inner"))
            os.makedirs(os.path.join(staging, "p1", "Show.S01"))
            open(os.path.join(staging, "p1", "Show.S01", "ep1.mkv"), "w").close()
            controller = self._build_controller(ctx)
            controller._Controller__persist.staged_nested_file_names.update(
                persist_key("p1", name) for name in ("Top/Sub", "Top/Sub/inner")
            )
            with (
                patch("controller.controller.Lftp"),
                patch("controller.controller.RemoteScanner"),
                patch("controller.controller.ActiveScanner") as mock_active_scanner,
                patch("controller.controller.LocalScanner"),
                patch("controller.controller.ScannerProcess"),
                patch("controller.controller.ModelBuilder"),
                patch("controller.controller.configure_lftp"),
            ):
                pc = controller._create_pair_context(
                    pair_id="p1", name="pair", remote_path="/remote", local_path="/local"
                )

        self.assertEqual(
            ["Show.S01", "Top/Sub", "Top/Sub/inner"], mock_active_scanner.call_args.kwargs["initial_files"]
        )
        self.assertEqual({"Show.S01"}, pc.pending_completion)
        self.assertEqual({"Top/Sub", "Top/Sub/inner"}, pc.staged_nested)
        # One move for the outermost name: an inner one would empty part of its tree
        self.assertEqual({"Top/Sub"}, pc.pending_nested_moves)

    def _restart_with_nested(self, staged_files, local_dirs=(), nested="Top/Sub/f.bin"):
        """Seeded state after a restart with `staged_files` (a trailing "/" makes an
        empty dir) in the pair's staging dir, `local_dirs` (a ".bin" one is
        a file) in local_path, and nested download `nested` tracked."""
        ctx = _make_context(protocol="sftp", remote_port=22, remote_ftp_port=21, verify_cert=False)
        with tempfile.TemporaryDirectory() as staging, tempfile.TemporaryDirectory() as local:
            ctx.config.controller.use_staging = True
            ctx.config.controller.staging_path = staging
            for rel in staged_files:
                path = os.path.join(staging, "p1", rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                if not rel.endswith("/"):
                    with open(path, "w") as f:
                        f.write("x")
            for rel in local_dirs:
                if rel.endswith(".bin"):
                    os.makedirs(os.path.dirname(os.path.join(local, rel)))
                    open(os.path.join(local, rel), "w").close()
                else:
                    os.makedirs(os.path.join(local, rel))
            controller = self._build_controller(ctx)
            controller._Controller__persist.staged_nested_file_names.add(persist_key("p1", nested))
            with (
                patch("controller.controller.Lftp"),
                patch("controller.controller.RemoteScanner"),
                patch("controller.controller.ActiveScanner") as mock_active_scanner,
                patch("controller.controller.LocalScanner"),
                patch("controller.controller.ScannerProcess"),
                patch("controller.controller.ModelBuilder"),
                patch("controller.controller.configure_lftp"),
            ):
                pc = controller._create_pair_context(pair_id="p1", name="pair", remote_path="/remote", local_path=local)
        self.assertEqual({nested}, pc.staged_nested)
        self.assertEqual({nested}, pc.pending_nested_moves)
        return pc, mock_active_scanner.call_args.kwargs["initial_files"]

    def test_stopped_partial_holding_a_nested_download_is_scanned_after_a_restart(self):
        """The rest of the partial is seen by no other scan (#879). With files of
        Top in local_path that it lacks, scanning it would hide those."""
        for local_dirs, seeded in (((), ["Top"]), (("Top/Sub",), ["Top"]), (("Top/Sub/old.bin",), [])):
            with self.subTest(local_dirs=local_dirs):
                pc, initial_files = self._restart_with_nested(
                    ["Top/Sub/f.bin", "Top/Sub/g.bin.lftp", "Top/Sub/g.bin.lftp-pget-status"], local_dirs
                )
                self.assertEqual(set(seeded), pc.pending_completion)
                self.assertEqual([*seeded, "Top/Sub/f.bin"], initial_files)

    def _row_after_restart(self, *, local, staged, remote):
        """Top's row from the first scans after a restart, given {name: size} of
        its files in each place, with nested download Top/f.bin tracked."""
        ctx = _make_context(protocol="sftp", remote_port=22, remote_ftp_port=21, verify_cert=False)
        with tempfile.TemporaryDirectory() as staging, tempfile.TemporaryDirectory() as local_path:
            ctx.config.controller.use_staging = True
            ctx.config.controller.staging_path = staging
            for top, files in ((os.path.join(local_path, "Top"), local), (os.path.join(staging, "p1", "Top"), staged)):
                if files:
                    os.makedirs(top)
                for name, size in files.items():
                    with open(os.path.join(top, name), "w") as f:
                        f.write("x" * size)
            controller = self._build_controller(ctx)
            controller._Controller__persist.staged_nested_file_names.add(persist_key("p1", "Top/f.bin"))
            with (
                patch("controller.controller.Lftp"),
                patch("controller.controller.RemoteScanner"),
                patch("controller.controller.ScannerProcess"),
                patch("controller.controller.configure_lftp"),
            ):
                pc = controller._create_pair_context(
                    pair_id="p1", name="pair", remote_path="/remote", local_path=local_path
                )
            self.addCleanup(pc.active_scanner.close)
            remote_top = SystemFile("Top", sum(remote.values()), True)
            for name, size in remote.items():
                remote_top.add_child(SystemFile(name, size, False))
            pc.model_builder.set_downloaded_files({"Top"})
            pc.model_builder.set_remote_files([remote_top])
            pc.model_builder.set_local_files(pc.local_scanner.scan())
            pc.model_builder.set_active_files(pc.active_scanner.scan())
            row = pc.model_builder.build_model().get_file("Top", pair_id="p1")
        return row.state, {child.name: child.local_size for child in row.get_children()}

    def test_stray_file_in_staging_does_not_hide_the_local_copy_after_a_restart(self):
        """Top reading Default would also have AutoQueue download it again."""
        state, sizes = self._row_after_restart(
            local={"f.bin": 10, "g.bin": 20},
            staged={"f.bin": 10, "stray.txt": 3},
            remote={"f.bin": 10, "g.bin": 20},
        )
        self.assertEqual({"f.bin": 10, "g.bin": 20}, sizes)
        self.assertEqual(ModelFile.State.DOWNLOADED, state)

    def test_requeued_then_stopped_root_does_not_hide_the_local_copy_after_a_restart(self):
        """The remote gained new.bin, so Top is incomplete and reads Default."""
        state, sizes = self._row_after_restart(
            local={"f.bin": 10, "g.bin": 20},
            staged={"f.bin": 10, "new.bin": 3},
            remote={"f.bin": 10, "g.bin": 20, "new.bin": 10},
        )
        self.assertEqual({"f.bin": 10, "g.bin": 20, "new.bin": None}, sizes)
        self.assertEqual(ModelFile.State.DEFAULT, state)

    def test_stopped_partial_shows_its_sizes_after_a_restart(self):
        state, sizes = self._row_after_restart(
            local={}, staged={"f.bin": 4, "g.bin": 5}, remote={"f.bin": 10, "g.bin": 20}
        )
        self.assertEqual({"f.bin": 4, "g.bin": 5}, sizes)
        self.assertEqual(ModelFile.State.DEFAULT, state)

    def test_sibling_sharing_a_nested_downloads_name_prefix_is_not_taken_for_part_of_it(self):
        for local_dirs, seeded in (((), ["Top"]), (("Top/Sub", "Top/Sub2"), ["Top"])):
            with self.subTest(local_dirs=local_dirs):
                pc, initial_files = self._restart_with_nested(
                    ["Top/Sub/f.bin.lftp", "Top/Sub2/a"], local_dirs, nested="Top/Sub"
                )
                self.assertEqual(set(seeded), pc.pending_completion)
                self.assertEqual([*seeded, "Top/Sub"], initial_files)

    def test_real_file_named_like_a_pget_status_file_counts_as_content(self):
        """Only lftp's own ".lftp-pget-status" suffix marks a progress file."""
        pc, _ = self._restart_with_nested(["Top/Sub/f.bin", "Top/notes-pget-status"])
        self.assertEqual({"Top"}, pc.pending_completion)

    def test_staging_dir_holding_only_nested_download_files_is_not_scanned_as_a_download(self):
        """Its temp and pget status files are the nested download's too."""
        for staged_files in (
            ["Top/Sub/f.bin"],
            ["Top/Sub/f.bin", "Top/Sub/f.bin.lftp-pget-status"],
            ["Top/Sub/f.bin.lftp", "Top/Sub/f.bin.lftp.lftp-pget-status"],
            ["Top/Sub/f.bin", "Top/Sub2/"],
        ):
            with self.subTest(staged_files=staged_files):
                pc, initial_files = self._restart_with_nested(staged_files)
                self.assertEqual(set(), pc.pending_completion)
                self.assertEqual(["Top/Sub/f.bin"], initial_files)

    def test_nothing_seeded_with_staging_off(self):
        ctx = _make_context(protocol="sftp", remote_port=22, remote_ftp_port=21, verify_cert=False)
        self.assertEqual(set(), self._pending_completion_for(ctx))


class TestStagedTopLevelNames(unittest.TestCase):
    def test_lists_downloads_in_staging_by_their_final_name(self):
        """lftp's "<name>.lftp" temp file is the download <name>; its
        "<name>.lftp-pget-status" progress file is not a download."""
        with tempfile.TemporaryDirectory() as staging:
            os.makedirs(os.path.join(staging, "Show.S01"))
            for name in ("movie.mkv", "partial.mkv.lftp", "movie.mkv.lftp-pget-status"):
                with open(os.path.join(staging, name), "w") as f:
                    f.write("x")

            self.assertEqual({"Show.S01", "movie.mkv", "partial.mkv"}, staged_top_level_names(staging))

    def test_missing_staging_dir_lists_nothing(self):
        with tempfile.TemporaryDirectory() as parent:
            self.assertEqual(set(), staged_top_level_names(os.path.join(parent, "nope")))


class TestRestoreStagedNested(unittest.TestCase):
    def test_restores_this_pairs_names_still_in_staging_and_forgets_the_rest(self):
        persist = ControllerPersist()
        other_pair_key = persist_key("p2", "X/y.bin")
        persist.staged_nested_file_names.update(
            {
                persist_key("p1", "Top/Sub/f.bin"),
                persist_key("p1", "Top/temp.bin"),
                persist_key("p1", "Top/gone.bin"),
                other_pair_key,
            }
        )
        with tempfile.TemporaryDirectory() as staging:
            os.makedirs(os.path.join(staging, "Top", "Sub"))
            for name in ("Top/Sub/f.bin", "Top/temp.bin" + Constants.LFTP_TEMP_FILE_SUFFIX):
                with open(os.path.join(staging, name), "w") as f:
                    f.write("x")

            names = restore_staged_nested(persist, "p1", staging)

        self.assertEqual({"Top/Sub/f.bin", "Top/temp.bin"}, names)
        self.assertEqual(
            {persist_key("p1", "Top/Sub/f.bin"), persist_key("p1", "Top/temp.bin"), other_pair_key},
            persist.staged_nested_file_names,
        )


if __name__ == "__main__":
    unittest.main()
