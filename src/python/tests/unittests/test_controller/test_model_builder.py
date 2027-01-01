# Copyright 2017, Inderpreet Singh, All rights reserved.

import logging
import os
import sys
import unittest
from datetime import datetime
from unittest.mock import patch

from controller import ModelBuilder
from controller.extract import ExtractStatus
from controller.validate import ValidateStatus
from lftp import LftpJobStatus
from model import Model, ModelError, ModelFile
from system import SystemFile


class TestModelBuilder(unittest.TestCase):
    def setUp(self):
        logger = logging.getLogger(TestModelBuilder.__name__)
        handler = logging.StreamHandler(sys.stdout)
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
        handler.setFormatter(formatter)
        self.model_builder = ModelBuilder()
        self.model_builder.set_base_logger(logger)

    def __build_test_model_children_tree_1(self) -> Model:
        """Build a test model for children testing"""
        self.model_builder.clear()

        r_a = SystemFile("a", 1024, True)
        r_aa = SystemFile("aa", 512, False)
        r_a.add_child(r_aa)
        r_ab = SystemFile("ab", 512, False)
        r_a.add_child(r_ab)
        r_b = SystemFile("b", 3090, True)
        r_ba = SystemFile("ba", 2048, True)
        r_b.add_child(r_ba)
        r_baa = SystemFile("baa", 2048, False)
        r_ba.add_child(r_baa)
        r_bb = SystemFile("bb", 42, True)  # only in remote
        r_b.add_child(r_bb)
        r_bba = SystemFile("bba", 42, False)  # only in remote
        r_bb.add_child(r_bba)
        r_bd = SystemFile("bd", 1000, False)
        r_b.add_child(r_bd)
        r_c = SystemFile("c", 1234, False)  # only in remote
        r_d = SystemFile("d", 5678, True)  # only in remote
        r_da = SystemFile("da", 5678, False)  # only in remote
        r_d.add_child(r_da)

        l_a = SystemFile("a", 1024, True)
        l_aa = SystemFile("aa", 512, False)
        l_a.add_child(l_aa)
        l_ab = SystemFile("ab", 512, False)
        l_a.add_child(l_ab)
        l_b = SystemFile("b", 1611, True)
        l_ba = SystemFile("ba", 512, True)
        l_b.add_child(l_ba)
        l_baa = SystemFile("baa", 512, False)
        l_ba.add_child(l_baa)
        l_bc = SystemFile("bc", 99, True)  # only in local
        l_b.add_child(l_bc)
        l_bca = SystemFile("bca", 99, False)  # only in local
        l_bc.add_child(l_bca)
        l_bd = SystemFile("bd", 1000, False)
        l_b.add_child(l_bd)

        s_b = LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "b", "")
        s_b.total_transfer_state = LftpJobStatus.TransferState(1611, 3090, 52, 10, 1000)
        s_b.add_active_file_transfer_state("ba/baa", LftpJobStatus.TransferState(512, 2048, 25, 5, 500))
        s_c = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "c", "")
        s_d = LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.QUEUED, "d", "")

        self.model_builder.set_remote_files([r_a, r_b, r_c, r_d])
        self.model_builder.set_local_files([l_a, l_b])
        self.model_builder.set_lftp_statuses([s_b, s_c, s_d])
        return self.model_builder.build_model()

    def test_build_file_names(self):
        remote_files = [SystemFile("a", 0, False), SystemFile("b", 0, False)]
        local_files = [SystemFile("b", 0, False), SystemFile("c", 0, False)]
        statuses = [
            LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "b", ""),
            LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "d", ""),
        ]
        self.model_builder.set_remote_files(remote_files)
        self.model_builder.set_local_files(local_files)
        self.model_builder.set_lftp_statuses(statuses)
        model = self.model_builder.build_model()
        self.assertEqual({"a", "b", "c", "d"}, model.get_file_names())

    def test_build_is_dir(self):
        # remote
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 0, False)])
        model = self.model_builder.build_model()
        self.assertEqual(False, model.get_file("a").is_dir)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 0, True)])
        model = self.model_builder.build_model()
        self.assertEqual(True, model.get_file("a").is_dir)

        # local
        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 0, False)])
        model = self.model_builder.build_model()
        self.assertEqual(False, model.get_file("a").is_dir)
        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 0, True)])
        model = self.model_builder.build_model()
        self.assertEqual(True, model.get_file("a").is_dir)

        # statuses
        self.model_builder.clear()
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "a", "")]
        )
        model = self.model_builder.build_model()
        self.assertEqual(False, model.get_file("a").is_dir)
        self.model_builder.clear()
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.QUEUED, "a", "")]
        )
        model = self.model_builder.build_model()
        self.assertEqual(True, model.get_file("a").is_dir)

        # all three
        self.model_builder.set_remote_files([SystemFile("a", 0, False)])
        self.model_builder.set_local_files([SystemFile("a", 0, False)])
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "a", "")]
        )
        model = self.model_builder.build_model()
        self.assertEqual(False, model.get_file("a").is_dir)
        self.model_builder.set_remote_files([SystemFile("a", 0, True)])
        self.model_builder.set_local_files([SystemFile("a", 0, True)])
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.QUEUED, "a", "")]
        )
        model = self.model_builder.build_model()
        self.assertEqual(True, model.get_file("a").is_dir)

    def test_build_mismatch_is_dir(self):
        """Mismatching is_dir raises error"""
        # remote mismatches
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 0, True)])
        self.model_builder.set_local_files([SystemFile("a", 0, False)])
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "a", "")]
        )
        with self.assertRaises(ModelError) as context:
            self.model_builder.build_model()
        self.assertTrue(str(context.exception).startswith("Mismatch in is_dir"))

        # local mismatches
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 0, False)])
        self.model_builder.set_local_files([SystemFile("a", 0, True)])
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "a", "")]
        )
        with self.assertRaises(ModelError) as context:
            self.model_builder.build_model()
        self.assertTrue(str(context.exception).startswith("Mismatch in is_dir"))

        # status mismatches
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 0, False)])
        self.model_builder.set_local_files([SystemFile("a", 0, False)])
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.QUEUED, "a", "")]
        )
        with self.assertRaises(ModelError) as context:
            self.model_builder.build_model()
        self.assertTrue(str(context.exception).startswith("Mismatch in is_dir"))

        # extracting mismatches
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 0, False)])
        self.model_builder.set_local_files([SystemFile("a", 0, False)])
        self.model_builder.set_extract_statuses([ExtractStatus("a", True, ExtractStatus.State.EXTRACTING)])
        with self.assertRaises(ModelError) as context:
            self.model_builder.build_model()
        self.assertTrue(str(context.exception).startswith("Mismatch in is_dir between file and extract status"))

    def test_build_state(self):
        # Queued
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 0, False)])
        self.model_builder.set_local_files([SystemFile("a", 0, False)])
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "a", "")]
        )
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.QUEUED, model.get_file("a").state)

        # Downloading
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 0, False)])
        self.model_builder.set_local_files([SystemFile("a", 0, False)])
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")]
        )
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DOWNLOADING, model.get_file("a").state)

        # Default
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 0, False)])
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

        # Default - local only
        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

        # Downloaded
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DOWNLOADED, model.get_file("a").state)

        # Deleted
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_downloaded_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DELETED, model.get_file("a").state)

        # Deleted but Queued
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_downloaded_files({"a"})
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "a", "")]
        )
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.QUEUED, model.get_file("a").state)

        # Deleted but Downloading
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_downloaded_files({"a"})
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")]
        )
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DOWNLOADING, model.get_file("a").state)

        # Deleted, then partially Downloaded
        # Partial file overrides persist: local < remote means re-download needed
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 50, False)])
        self.model_builder.set_downloaded_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

        # Downloaded, and Extracting
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_extract_statuses([ExtractStatus("a", False, ExtractStatus.State.EXTRACTING)])
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.EXTRACTING, model.get_file("a").state)

        # Local-only, and Extracting
        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_extract_statuses([ExtractStatus("a", False, ExtractStatus.State.EXTRACTING)])
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.EXTRACTING, model.get_file("a").state)

        # Remote-only, and Extracting (unexpected: should fall-back to Default)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_extract_statuses([ExtractStatus("a", False, ExtractStatus.State.EXTRACTING)])
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

        # Extracting and Downloading/Queued (unexpected: should ignore Extracting)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 50, False)])
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")]
        )
        self.model_builder.set_extract_statuses([ExtractStatus("a", False, ExtractStatus.State.EXTRACTING)])
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DOWNLOADING, model.get_file("a").state)

        # Extracting and Deleted (unexpected: should ignore Extracting)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_downloaded_files({"a"})
        self.model_builder.set_extract_statuses([ExtractStatus("a", False, ExtractStatus.State.EXTRACTING)])
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DELETED, model.get_file("a").state)

        # Downloaded+Extracted, but extracting again
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_downloaded_files({"a"})
        self.model_builder.set_extracted_files({"a"})
        self.model_builder.set_extract_statuses([ExtractStatus("a", False, ExtractStatus.State.EXTRACTING)])
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.EXTRACTING, model.get_file("a").state)

        # Downloaded, and Extracted
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_extracted_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.EXTRACTED, model.get_file("a").state)

        # Local-only, and Extracted
        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_extracted_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

        # Remote-only, and Extracted
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_extracted_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

        # Extracted, but Downloading/Queued (possible after deletion)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 50, False)])
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")]
        )
        self.model_builder.set_extracted_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DOWNLOADING, model.get_file("a").state)

        # Extracted and Deleted
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_downloaded_files({"a"})
        self.model_builder.set_extracted_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DELETED, model.get_file("a").state)

    def test_persist_authority_waits_for_a_remote_listing(self):
        """Before the first remote scan a missing remote size means "not
        scanned yet", not "deleted remotely". A stopped partial left in
        staging, seen by the active scanner after a restart, must not read
        as Downloaded (and be moved) in that window."""
        self.model_builder.clear()
        self.model_builder.set_auto_delete_remote(False)
        self.model_builder.set_active_files([SystemFile("a", 30, False)])
        self.model_builder.set_downloaded_files({"a"})
        self.assertEqual(ModelFile.State.DEFAULT, self.model_builder.build_model().get_file("a").state)

        # Once a listing without "a" is in, persist authority applies
        self.model_builder.set_remote_files([])
        self.assertEqual(ModelFile.State.DOWNLOADED, self.model_builder.build_model().get_file("a").state)

    def test_persist_authority_does_not_wait_for_rows_outside_staging(self):
        """Only a download left in staging (an active file) waits for the
        first remote listing. A persisted download in local_path reads as
        Downloaded from startup, so the listing doesn't turn it from Default
        to Downloaded, which would re-run auto-validate on every restart."""
        self.model_builder.clear()
        self.model_builder.set_auto_delete_remote(False)
        self.model_builder.set_local_files([SystemFile("a", 30, False)])
        self.model_builder.set_downloaded_files({"a"})
        self.assertEqual(ModelFile.State.DOWNLOADED, self.model_builder.build_model().get_file("a").state)

        self.model_builder.set_remote_files([SystemFile("a", 30, False)])
        self.assertEqual(ModelFile.State.DOWNLOADED, self.model_builder.build_model().get_file("a").state)

    def test_build_state_persist_with_auto_delete_remote(self):
        """Test persist authority behavior under different auto_delete_remote settings"""

        # auto_delete_remote=False, remote exists, local absent, persist → DELETED
        self.model_builder.clear()
        self.model_builder.set_auto_delete_remote(False)
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_downloaded_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DELETED, model.get_file("a").state)

        # auto_delete_remote=False, remote absent, local exists, persist → DOWNLOADED
        self.model_builder.clear()
        self.model_builder.set_auto_delete_remote(False)
        self.model_builder.set_remote_files([])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_downloaded_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DOWNLOADED, model.get_file("a").state)

        # auto_delete_remote=False, remote absent, local absent, persist → DELETED
        self.model_builder.clear()
        self.model_builder.set_auto_delete_remote(False)
        self.model_builder.set_remote_files([])
        self.model_builder.set_downloaded_files({"a"})
        # Need at least one source for 'a' to appear in model — use lftp status
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "b", "")]
        )
        # 'a' won't appear in model at all if not in any source,
        # so this tests the case where file is only in persist
        # Actually, a file only in persist won't be in the model at all.
        # This is by design — persist-only entries are cleaned by controller.
        # Instead test: remote absent via local-only + persist
        self.model_builder.clear()
        self.model_builder.set_auto_delete_remote(False)
        self.model_builder.set_remote_files([])
        self.model_builder.set_downloaded_files({"a"})
        # File must exist in some source to appear in model
        # If remote_size=None and local_size=None but file in lftp status:
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "a", "")]
        )
        model = self.model_builder.build_model()
        # LFTP status sets it to QUEUED, which takes priority over persist
        self.assertEqual(ModelFile.State.QUEUED, model.get_file("a").state)

        # auto_delete_remote=False, remote exists, local partial, persist → DEFAULT (partial override)
        self.model_builder.clear()
        self.model_builder.set_auto_delete_remote(False)
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 50, False)])
        self.model_builder.set_downloaded_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

        # auto_delete_remote=True, remote absent, local exists, persist → DOWNLOADED
        self.model_builder.clear()
        self.model_builder.set_auto_delete_remote(True)
        self.model_builder.set_remote_files([])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_downloaded_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DOWNLOADED, model.get_file("a").state)

        # auto_delete_remote=True, remote absent, local absent, persist → DELETED
        # (file must appear via some source - use lftp as QUEUED overrides)
        # In practice this means remote_size is None — test with local-only absent too
        # The realistic case: remote deleted, local deleted, file only in persist
        # File won't appear in model → controller cleans persist. Skip this combo.

        # auto_delete_remote=True, remote exists, local absent, persist → DEFAULT (re-downloadable)
        self.model_builder.clear()
        self.model_builder.set_auto_delete_remote(True)
        self.model_builder.set_remote_files([])
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_downloaded_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

        # auto_delete_remote=True, remote exists, local exists (full), persist → DOWNLOADED
        # (size check: local >= remote means already downloaded)
        self.model_builder.clear()
        self.model_builder.set_auto_delete_remote(True)
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_downloaded_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DOWNLOADED, model.get_file("a").state)

    def test_build_state_dir_persist_new_remote_children(self):
        """Issue #83: Directory in persist.downloaded_files gets new children on remote.
        Should return to DEFAULT so auto-queue can re-download."""
        # Phase 1: directory fully downloaded (2 children match)
        r_a = SystemFile("a", 200, True)
        r_a.add_child(SystemFile("part1.rar", 100, False))
        r_a.add_child(SystemFile("part2.rar", 100, False))

        l_a = SystemFile("a", 200, True)
        l_a.add_child(SystemFile("part1.rar", 100, False))
        l_a.add_child(SystemFile("part2.rar", 100, False))

        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_local_files([l_a])
        self.model_builder.set_downloaded_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DOWNLOADED, model.get_file("a").state)

        # Phase 2: new parts appear on remote (part3, part4)
        self.model_builder.clear()
        r_a2 = SystemFile("a", 400, True)
        r_a2.add_child(SystemFile("part1.rar", 100, False))
        r_a2.add_child(SystemFile("part2.rar", 100, False))
        r_a2.add_child(SystemFile("part3.rar", 100, False))
        r_a2.add_child(SystemFile("part4.rar", 100, False))

        self.model_builder.set_remote_files([r_a2])
        self.model_builder.set_local_files([l_a])  # local unchanged
        self.model_builder.set_downloaded_files({"a"})
        model = self.model_builder.build_model()
        # Must be DEFAULT so auto-queue can re-download the missing parts
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)
        # remote_size should reflect new total
        self.assertEqual(400, model.get_file("a").remote_size)
        # local_size should be unchanged
        self.assertEqual(200, model.get_file("a").local_size)

    def test_build_state_dir_persist_extra_local_files(self):
        """Directory in persist with extra local files inflating local_size.
        Even when local_size >= remote_size, missing remote children should keep DEFAULT."""
        # Remote: 3 parts (300 total)
        r_a = SystemFile("a", 300, True)
        r_a.add_child(SystemFile("part1.rar", 100, False))
        r_a.add_child(SystemFile("part2.rar", 100, False))
        r_a.add_child(SystemFile("part3.rar", 100, False))

        # Local: only 2 parts downloaded + extracted content (500 total, > remote_size)
        l_a = SystemFile("a", 500, True)
        l_a.add_child(SystemFile("part1.rar", 100, False))
        l_a.add_child(SystemFile("part2.rar", 100, False))
        l_a.add_child(SystemFile("extracted_movie.mkv", 300, False))  # extra local file

        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_local_files([l_a])
        self.model_builder.set_downloaded_files({"a"})
        model = self.model_builder.build_model()
        # Must be DEFAULT: part3.rar is on remote but not local
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

    def test_build_remote_size(self):
        self.model_builder.set_remote_files([SystemFile("a", 42, False)])
        model = self.model_builder.build_model()
        self.assertEqual(42, model.get_file("a").remote_size)

        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 42, False)])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").remote_size)

        self.model_builder.clear()
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "a", "")]
        )
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").remote_size)

    def test_build_remote_size_from_status_is_ignored(self):
        self.model_builder.set_remote_files([SystemFile("a", 42, False)])
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, 12345, None, None, None)
        self.model_builder.set_lftp_statuses([s])
        model = self.model_builder.build_model()
        self.assertEqual(42, model.get_file("a").remote_size)

    def test_build_local_size(self):
        self.model_builder.set_local_files([SystemFile("a", 42, False)])
        model = self.model_builder.build_model()
        self.assertEqual(42, model.get_file("a").local_size)

        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 42, False)])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").local_size)

        self.model_builder.clear()
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "a", "")]
        )
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").local_size)

    def test_build_local_size_from_status_is_ignored(self):
        self.model_builder.set_local_files([SystemFile("a", 42, False)])
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(12345, 1000, 0.25, None, None)
        self.model_builder.set_lftp_statuses([s])
        model = self.model_builder.build_model()
        self.assertEqual(42, model.get_file("a").local_size)

    def test_build_local_size_downloading(self):
        self.model_builder.set_local_files([SystemFile("a", 42, False)])
        self.model_builder.set_active_files([SystemFile("a", 99, False)])
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(12345, 1000, 0.25, None, None)
        self.model_builder.set_lftp_statuses([s])
        model = self.model_builder.build_model()
        self.assertEqual(99, model.get_file("a").local_size)

    def test_build_downloading_falls_back_to_local_when_active_clears(self):
        # When active files are present, they override local sizes
        self.model_builder.set_local_files([SystemFile("a", 42, False)])
        self.model_builder.set_active_files([SystemFile("a", 99, False)])
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(12345, 1000, 0.25, None, None)
        self.model_builder.set_lftp_statuses([s])
        model = self.model_builder.build_model()
        self.assertEqual(99, model.get_file("a").local_size)

        # When active files clear, model falls back to local scan data
        self.model_builder.set_active_files([])
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(12345, 1000, 0.25, None, None)
        self.model_builder.set_lftp_statuses([s])
        model = self.model_builder.build_model()
        self.assertEqual(42, model.get_file("a").local_size)

    def test_build_downloading_speed(self):
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 1234, None)
        self.model_builder.set_lftp_statuses([s])
        model = self.model_builder.build_model()
        self.assertEqual(1234, model.get_file("a").downloading_speed)

        self.model_builder.clear()
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        self.model_builder.set_lftp_statuses([s])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").downloading_speed)

        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 42, False)])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").downloading_speed)

        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 42, False)])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").downloading_speed)

    def test_build_eta(self):
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, None, 4567)
        self.model_builder.set_lftp_statuses([s])
        model = self.model_builder.build_model()
        self.assertEqual(4567, model.get_file("a").eta)

        self.model_builder.clear()
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        self.model_builder.set_lftp_statuses([s])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").eta)

        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 42, False)])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").eta)

        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 42, False)])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").eta)

    def test_build_estimated_eta(self):
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 100, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_remote_files([SystemFile("a", 2000, False)])
        self.model_builder.set_local_files([SystemFile("a", 1000, False)])
        model = self.model_builder.build_model()
        self.assertEqual(10, model.get_file("a").eta)

        # round up
        self.model_builder.clear()
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 133, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_remote_files([SystemFile("a", 2000, False)])
        self.model_builder.set_local_files([SystemFile("a", 1000, False)])
        model = self.model_builder.build_model()
        self.assertEqual(8, model.get_file("a").eta)

        # round up
        self.model_builder.clear()
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 133, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_remote_files([SystemFile("a", 2000, False)])
        self.model_builder.set_local_files([SystemFile("a", 1999, False)])
        model = self.model_builder.build_model()
        self.assertEqual(1, model.get_file("a").eta)

        # zero downloading speed
        self.model_builder.clear()
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 0, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_remote_files([SystemFile("a", 2000, False)])
        self.model_builder.set_local_files([SystemFile("a", 1000, False)])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").eta)

        # finished
        self.model_builder.clear()
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 200, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_remote_files([SystemFile("a", 2000, False)])
        self.model_builder.set_local_files([SystemFile("a", 2000, False)])
        model = self.model_builder.build_model()
        self.assertEqual(0, model.get_file("a").eta)

        # local size larger than remote
        self.model_builder.clear()
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 200, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_remote_files([SystemFile("a", 2000, False)])
        self.model_builder.set_local_files([SystemFile("a", 3000, False)])
        model = self.model_builder.build_model()
        self.assertEqual(0, model.get_file("a").eta)

    def test_build_estimated_eta_uses_lftp_transfer_state_for_dirs(self):
        """Directory ETA uses LFTP's real-time sizes, not stale filesystem sizes"""
        # Remote filesystem says 3000 bytes downloaded (stale)
        # LFTP transfer state says 7000 bytes downloaded (fresh)
        # Total size is 10000, speed is 100
        # Expected: (10000-7000)/100 = 30, NOT (10000-3000)/100 = 70
        r_a = SystemFile("a", 10000, True)
        r_aa = SystemFile("aa", 10000, False)
        r_a.add_child(r_aa)
        l_a = SystemFile("a", 3000, True)
        l_aa = SystemFile("aa", 3000, False)
        l_a.add_child(l_aa)
        s = LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(7000, 10000, 70, 100, None)
        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_local_files([l_a])
        self.model_builder.set_lftp_statuses([s])
        model = self.model_builder.build_model()
        self.assertEqual(30, model.get_file("a").eta)

    def test_build_estimated_eta_files_unaffected(self):
        """Single file (pget) ETA still uses filesystem sizes"""
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        # Even if transfer state has size_local/size_remote, files should use filesystem sizes
        s.total_transfer_state = LftpJobStatus.TransferState(9000, 10000, 90, 100, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_remote_files([SystemFile("a", 2000, False)])
        self.model_builder.set_local_files([SystemFile("a", 1000, False)])
        model = self.model_builder.build_model()
        # Uses filesystem: (2000-1000)/100 = 10
        self.assertEqual(10, model.get_file("a").eta)

    def test_build_eta_smoothing(self):
        """EMA dampens speed fluctuations across multiple builds"""
        # First build: raw ETA = (2000-1000)/100 = 10.0, smoothed = 10.0
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 100, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_remote_files([SystemFile("a", 2000, False)])
        self.model_builder.set_local_files([SystemFile("a", 1000, False)])
        model = self.model_builder.build_model()
        self.assertEqual(10, model.get_file("a").eta)

        # Second build (no clear): speed drops, local size advances slightly
        # raw ETA = (2000-1001)/50 = 19.98, smoothed = 10.0 + 0.3*(19.98 - 10.0) = 12.994
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 50, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_local_files([SystemFile("a", 1001, False)])
        model = self.model_builder.build_model()
        self.assertEqual(13, model.get_file("a").eta)  # ceil(12.994) = 13

        # Third build: speed stays low, local advances again
        # raw ETA = (2000-1002)/50 = 19.96, smoothed = 12.994 + 0.3*(19.96 - 12.994) = 15.084
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 50, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_local_files([SystemFile("a", 1002, False)])
        model = self.model_builder.build_model()
        self.assertEqual(16, model.get_file("a").eta)  # ceil(15.084) = 16

    def test_build_eta_smoothing_reset_on_clear(self):
        """clear() resets smoothed ETA state"""
        # First build: raw = 10.0, smoothed = 10.0
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 100, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_remote_files([SystemFile("a", 2000, False)])
        self.model_builder.set_local_files([SystemFile("a", 1000, False)])
        model = self.model_builder.build_model()
        self.assertEqual(10, model.get_file("a").eta)

        # Clear resets smoothed state
        self.model_builder.clear()

        # After clear: raw = 20.0, smoothed = 20.0 (first value, unsmoothed)
        s = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")
        s.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 50, None)
        self.model_builder.set_lftp_statuses([s])
        self.model_builder.set_remote_files([SystemFile("a", 2000, False)])
        self.model_builder.set_local_files([SystemFile("a", 1000, False)])
        model = self.model_builder.build_model()
        self.assertEqual(20, model.get_file("a").eta)

    def test_build_children_names(self):
        model = self.__build_test_model_children_tree_1()
        self.assertEqual({"a", "b", "c", "d"}, model.get_file_names())
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        self.assertEqual({"aa", "ab"}, m_a_ch.keys())
        m_b_ch = {m.name: m for m in model.get_file("b").get_children()}
        self.assertEqual({"ba", "bb", "bc", "bd"}, m_b_ch.keys())
        m_ba_ch = {m.name: m for m in m_b_ch["ba"].get_children()}
        self.assertEqual({"baa"}, m_ba_ch.keys())
        m_baa_ch = {m.name: m for m in m_ba_ch["baa"].get_children()}
        self.assertEqual(0, len(m_baa_ch.keys()))
        m_bb_ch = {m.name: m for m in m_b_ch["bb"].get_children()}
        self.assertEqual({"bba"}, m_bb_ch.keys())
        m_bba_ch = {m.name: m for m in m_bb_ch["bba"].get_children()}
        self.assertEqual(0, len(m_bba_ch.keys()))
        m_bc_ch = {m.name: m for m in m_b_ch["bc"].get_children()}
        self.assertEqual({"bca"}, m_bc_ch.keys())
        m_bca_ch = {m.name: m for m in m_bc_ch["bca"].get_children()}
        self.assertEqual(0, len(m_bca_ch.keys()))
        m_c_ch = {m.name: m for m in model.get_file("c").get_children()}
        self.assertEqual(0, len(m_c_ch.keys()))
        m_d_ch = {m.name: m for m in model.get_file("d").get_children()}
        self.assertEqual({"da"}, m_d_ch.keys())
        m_da_ch = {m.name: m for m in m_d_ch["da"].get_children()}
        self.assertEqual(0, len(m_da_ch.keys()))

    def test_build_children_is_dir(self):
        model = self.__build_test_model_children_tree_1()
        m_a = model.get_file("a")
        self.assertEqual(True, m_a.is_dir)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(False, m_aa.is_dir)
        m_ab = m_a_ch["ab"]
        self.assertEqual(False, m_ab.is_dir)
        m_b = model.get_file("b")
        self.assertEqual(True, m_b.is_dir)
        m_b_ch = {m.name: m for m in model.get_file("b").get_children()}
        m_ba = m_b_ch["ba"]
        self.assertEqual(True, m_ba.is_dir)
        m_baa = m_ba.get_children()[0]
        self.assertEqual(False, m_baa.is_dir)
        m_bb = m_b_ch["bb"]
        self.assertEqual(True, m_bb.is_dir)
        m_bba = m_bb.get_children()[0]
        self.assertEqual(False, m_bba.is_dir)
        m_bc = m_b_ch["bc"]
        self.assertEqual(True, m_bc.is_dir)
        m_bca = m_bc.get_children()[0]
        self.assertEqual(False, m_bca.is_dir)
        m_bd = m_b_ch["bd"]
        self.assertEqual(False, m_bd.is_dir)
        m_c = model.get_file("c")
        self.assertEqual(False, m_c.is_dir)
        m_d = model.get_file("d")
        self.assertEqual(True, m_d.is_dir)
        m_d_ch = {m.name: m for m in model.get_file("d").get_children()}
        m_da = m_d_ch["da"]
        self.assertEqual(False, m_da.is_dir)

    def test_build_children_mismatch_is_dir(self):
        """Mismatching is_dir in a child raises error"""
        r_a = SystemFile("a", 0, True)
        r_aa = SystemFile("aa", 0, True)
        r_a.add_child(r_aa)
        l_a = SystemFile("a", 0, True)
        l_aa = SystemFile("aa", 0, False)
        l_a.add_child(l_aa)
        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_local_files([l_a])
        with self.assertRaises(ModelError) as context:
            self.model_builder.build_model()
        self.assertTrue(str(context.exception).startswith("Mismatch in is_dir between child"))

    def test_build_children_sizes(self):
        model = self.__build_test_model_children_tree_1()
        m_a = model.get_file("a")
        self.assertEqual((1024, 1024, 1024), (m_a.remote_size, m_a.local_size, m_a.transferred_size))
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual((512, 512, 512), (m_aa.remote_size, m_aa.local_size, m_aa.transferred_size))
        m_ab = m_a_ch["ab"]
        self.assertEqual((512, 512, 512), (m_ab.remote_size, m_ab.local_size, m_ab.transferred_size))
        m_b = model.get_file("b")
        self.assertEqual((3090, 1611, 1512), (m_b.remote_size, m_b.local_size, m_b.transferred_size))
        m_b_ch = {m.name: m for m in model.get_file("b").get_children()}
        m_ba = m_b_ch["ba"]
        self.assertEqual((2048, 512, 512), (m_ba.remote_size, m_ba.local_size, m_ba.transferred_size))
        m_baa = m_ba.get_children()[0]
        self.assertEqual((2048, 512, 512), (m_baa.remote_size, m_baa.local_size, m_baa.transferred_size))
        m_bb = m_b_ch["bb"]
        self.assertEqual((42, None, None), (m_bb.remote_size, m_bb.local_size, m_bb.transferred_size))
        m_bba = m_bb.get_children()[0]
        self.assertEqual((42, None, None), (m_bba.remote_size, m_bba.local_size, m_bba.transferred_size))
        m_bc = m_b_ch["bc"]
        self.assertEqual((None, 99, None), (m_bc.remote_size, m_bc.local_size, m_bc.transferred_size))
        m_bca = m_bc.get_children()[0]
        self.assertEqual((None, 99, None), (m_bca.remote_size, m_bca.local_size, m_bca.transferred_size))
        m_bd = m_b_ch["bd"]
        self.assertEqual((1000, 1000, 1000), (m_bd.remote_size, m_bd.local_size, m_bd.transferred_size))
        m_c = model.get_file("c")
        self.assertEqual((1234, None, None), (m_c.remote_size, m_c.local_size, m_c.transferred_size))
        m_d = model.get_file("d")
        self.assertEqual((5678, None, None), (m_d.remote_size, m_d.local_size, m_d.transferred_size))
        m_d_ch = {m.name: m for m in model.get_file("d").get_children()}
        m_da = m_d_ch["da"]
        self.assertEqual((5678, None, None), (m_da.remote_size, m_da.local_size, m_da.transferred_size))

    def test_build_children_state_default(self):
        """File only exists remotely"""
        r_a = SystemFile("a", 300, True)
        r_aa = SystemFile("aa", 100, True)
        r_a.add_child(r_aa)
        r_aaa = SystemFile("aaa", 100, False)
        r_aa.add_child(r_aaa)
        r_ab = SystemFile("ab", 200, False)
        r_a.add_child(r_ab)

        self.model_builder.set_remote_files([r_a])
        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DEFAULT, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.DEFAULT, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.DEFAULT, m_ab.state)

    def test_build_children_state_default_partial(self):
        """File is partially downloaded"""
        r_a = SystemFile("a", 300, True)
        r_aa = SystemFile("aa", 100, True)
        r_a.add_child(r_aa)
        r_aaa = SystemFile("aaa", 100, False)
        r_aa.add_child(r_aaa)
        r_ab = SystemFile("ab", 200, False)
        r_a.add_child(r_ab)

        l_a = SystemFile("a", 150, True)
        l_aa = SystemFile("aa", 50, True)
        l_a.add_child(l_aa)
        l_aaa = SystemFile("aaa", 50, False)
        l_aa.add_child(l_aaa)
        l_ab = SystemFile("ab", 100, False)
        l_a.add_child(l_ab)

        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_local_files([l_a])
        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DEFAULT, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.DEFAULT, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.DEFAULT, m_ab.state)

    def test_build_children_state_default_extra(self):
        """File only exists locally"""
        l_a = SystemFile("a", 150, True)
        l_aa = SystemFile("aa", 50, True)
        l_a.add_child(l_aa)
        l_aaa = SystemFile("aaa", 50, False)
        l_aa.add_child(l_aaa)
        l_ab = SystemFile("ab", 100, False)
        l_a.add_child(l_ab)

        self.model_builder.set_local_files([l_a])
        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DEFAULT, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.DEFAULT, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.DEFAULT, m_ab.state)

    def test_build_children_state_downloaded_full(self):
        r_a = SystemFile("a", 300, True)
        r_aa = SystemFile("aa", 100, True)
        r_a.add_child(r_aa)
        r_aaa = SystemFile("aaa", 100, False)
        r_aa.add_child(r_aaa)
        r_ab = SystemFile("ab", 200, False)
        r_a.add_child(r_ab)

        l_a = SystemFile("a", 300, True)
        l_aa = SystemFile("aa", 100, True)
        l_a.add_child(l_aa)
        l_aaa = SystemFile("aaa", 100, False)
        l_aa.add_child(l_aaa)
        l_ab = SystemFile("ab", 200, False)
        l_a.add_child(l_ab)

        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_local_files([l_a])

        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DOWNLOADED, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.DOWNLOADED, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.DOWNLOADED, m_ab.state)

    @staticmethod
    def __build_deep_wide_tree(name: str, depth: int, breadth: int, leaf_size: int) -> SystemFile:
        """Build a balanced tree `depth` levels deep with `breadth` children per dir.

        Leaves (depth == 0) are files of `leaf_size`; interior nodes are directories
        whose size is the sum of their descendants. `leaf_size` may be a callable
        taking the dotted leaf path to vary individual leaf sizes (used to simulate
        an incomplete branch). Exercises the BFS in _check_root_downloaded over a
        large tree (depth=4, breadth=4 -> 256 leaves).
        """
        if depth == 0:
            size = leaf_size(name) if callable(leaf_size) else leaf_size
            return SystemFile(name, size, False)
        children = [
            TestModelBuilder.__build_deep_wide_tree(f"{name}.{i}", depth - 1, breadth, leaf_size)
            for i in range(breadth)
        ]
        sized = SystemFile(name, sum(c.size for c in children), True)
        for child in children:
            sized.add_child(child)
        return sized

    def test_build_state_deep_wide_tree_downloaded(self):
        """_check_root_downloaded over a multi-level, multi-sibling tree resolves DOWNLOADED."""
        # 4 levels deep, 4 children per directory -> 4^4 = 256 leaves
        remote = TestModelBuilder.__build_deep_wide_tree("a", depth=4, breadth=4, leaf_size=10)
        local = TestModelBuilder.__build_deep_wide_tree("a", depth=4, breadth=4, leaf_size=10)

        self.model_builder.set_remote_files([remote])
        self.model_builder.set_local_files([local])

        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        # every remote leaf is fully present locally -> root is DOWNLOADED
        self.assertEqual(ModelFile.State.DOWNLOADED, m_a.state)

    def test_build_state_deep_wide_tree_incomplete_leaf(self):
        """A single under-sized deep leaf keeps the root DEFAULT (incomplete_children)."""
        remote = TestModelBuilder.__build_deep_wide_tree("a", depth=4, breadth=4, leaf_size=10)
        # One specific deep leaf is only partially present locally (1 < remote 10)
        incomplete_leaf = "a.3.3.3.3"

        def local_leaf_size(leaf_name: str) -> int:
            return 1 if leaf_name == incomplete_leaf else 10

        local = TestModelBuilder.__build_deep_wide_tree("a", depth=4, breadth=4, leaf_size=local_leaf_size)

        self.model_builder.set_remote_files([remote])
        self.model_builder.set_local_files([local])

        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        # one deep leaf is not downloaded -> root cannot be DOWNLOADED
        self.assertEqual(ModelFile.State.DEFAULT, m_a.state)

    def test_build_children_state_downloaded_full_extra(self):
        """Fully downloaded but with an extra local-only file"""
        r_a = SystemFile("a", 300, True)
        r_aa = SystemFile("aa", 100, True)
        r_a.add_child(r_aa)
        r_aaa = SystemFile("aaa", 100, False)
        r_aa.add_child(r_aaa)
        r_ab = SystemFile("ab", 200, False)
        r_a.add_child(r_ab)

        l_a = SystemFile("a", 400, True)
        l_aa = SystemFile("aa", 100, True)
        l_a.add_child(l_aa)
        l_aaa = SystemFile("aaa", 100, False)
        l_aa.add_child(l_aaa)
        l_ab = SystemFile("ab", 200, False)
        l_a.add_child(l_ab)
        l_ac = SystemFile("ac", 100, True)  # local only
        l_a.add_child(l_ac)
        l_aca = SystemFile("aca", 100, False)  # local only
        l_ac.add_child(l_aca)

        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_local_files([l_a])

        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DOWNLOADED, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.DOWNLOADED, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.DOWNLOADED, m_ab.state)
        l_ac = SystemFile("ac", 100, True)  # local only
        l_a.add_child(l_ac)
        l_aca = SystemFile("aca", 100, False)  # local only
        l_ac.add_child(l_aca)

    def test_build_children_state_downloaded_partial(self):
        r_a = SystemFile("a", 300, True)
        r_aa = SystemFile("aa", 100, True)
        r_a.add_child(r_aa)
        r_aaa = SystemFile("aaa", 100, False)
        r_aa.add_child(r_aaa)
        r_ab = SystemFile("ab", 200, False)
        r_a.add_child(r_ab)

        l_a = SystemFile("a", 250, True)
        l_aa = SystemFile("aa", 50, True)
        l_a.add_child(l_aa)
        l_aaa = SystemFile("aaa", 50, False)
        l_aa.add_child(l_aaa)
        l_ab = SystemFile("ab", 200, False)
        l_a.add_child(l_ab)

        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_local_files([l_a])

        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DEFAULT, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.DEFAULT, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.DOWNLOADED, m_ab.state)

    def test_build_children_state_downloaded_partial_extra(self):
        """Partially downloaded but with an extra local-only file"""
        r_a = SystemFile("a", 300, True)
        r_aa = SystemFile("aa", 100, True)
        r_a.add_child(r_aa)
        r_aaa = SystemFile("aaa", 100, False)
        r_aa.add_child(r_aaa)
        r_ab = SystemFile("ab", 200, False)
        r_a.add_child(r_ab)

        l_a = SystemFile("a", 350, True)
        l_aa = SystemFile("aa", 50, True)
        l_a.add_child(l_aa)
        l_aaa = SystemFile("aaa", 50, False)
        l_aa.add_child(l_aaa)
        l_ab = SystemFile("ab", 200, False)
        l_a.add_child(l_ab)
        l_ac = SystemFile("ac", 100, True)  # local only
        l_a.add_child(l_ac)
        l_aca = SystemFile("aca", 100, False)  # local only
        l_ac.add_child(l_aca)

        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_local_files([l_a])

        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DEFAULT, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.DEFAULT, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.DOWNLOADED, m_ab.state)
        m_ac = m_a_ch["ac"]
        self.assertEqual(ModelFile.State.DEFAULT, m_ac.state)
        m_aca = m_ac.get_children()[0]
        self.assertEqual(ModelFile.State.DEFAULT, m_aca.state)

    def test_build_children_state_queued(self):
        r_a = SystemFile("a", 0, True)
        r_aa = SystemFile("aa", 0, True)
        r_a.add_child(r_aa)
        r_aaa = SystemFile("aaa", 0, False)
        r_aa.add_child(r_aaa)
        r_ab = SystemFile("ab", 0, False)
        r_a.add_child(r_ab)
        s_a = LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.QUEUED, "a", "")
        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_lftp_statuses([s_a])

        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.QUEUED, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.QUEUED, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.QUEUED, m_ab.state)

    def test_build_children_state_downloading_1(self):
        # Child files are active
        r_a = SystemFile("a", 0, True)
        r_aa = SystemFile("aa", 0, True)
        r_a.add_child(r_aa)
        r_aaa = SystemFile("aaa", 0, False)
        r_aa.add_child(r_aaa)
        r_ab = SystemFile("ab", 0, False)
        r_a.add_child(r_ab)
        s_a = LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "a", "")
        s_a.add_active_file_transfer_state("aa/aaa", LftpJobStatus.TransferState(None, None, None, None, None))
        s_a.add_active_file_transfer_state("ab", LftpJobStatus.TransferState(None, None, None, None, None))
        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_lftp_statuses([s_a])

        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DOWNLOADING, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.DOWNLOADING, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.DOWNLOADING, m_ab.state)

    def test_build_children_state_downloading_2(self):
        # Child files are finished
        r_a = SystemFile("a", 150, True)
        r_aa = SystemFile("aa", 100, True)
        r_a.add_child(r_aa)
        r_aaa = SystemFile("aaa", 100, False)
        r_aa.add_child(r_aaa)
        r_ab = SystemFile("ab", 50, False)
        r_a.add_child(r_ab)

        s_a = LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "a", "")
        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_local_files([r_a])
        self.model_builder.set_lftp_statuses([s_a])

        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DOWNLOADING, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.DOWNLOADED, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.DOWNLOADED, m_ab.state)

    def test_build_children_state_downloading_3(self):
        # Child files are queued
        r_a = SystemFile("a", 0, True)
        r_aa = SystemFile("aa", 0, True)
        r_a.add_child(r_aa)
        r_aaa = SystemFile("aaa", 0, False)
        r_aa.add_child(r_aaa)
        r_ab = SystemFile("ab", 0, False)
        r_a.add_child(r_ab)
        s_a = LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "a", "")
        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_lftp_statuses([s_a])

        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DOWNLOADING, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.QUEUED, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.QUEUED, m_ab.state)

    def test_build_children_state_downloading_4(self):
        # Child files are only present in local
        r_a = SystemFile("a", 0, True)
        r_aa = SystemFile("aa", 0, True)
        r_a.add_child(r_aa)
        l_a = SystemFile("a", 0, True)
        l_aa = SystemFile("aa", 0, True)
        l_a.add_child(l_aa)
        l_aaa = SystemFile("aaa", 0, False)
        l_aa.add_child(l_aaa)
        l_ab = SystemFile("ab", 0, False)
        l_a.add_child(l_ab)
        s_a = LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "a", "")
        self.model_builder.set_remote_files([r_a])
        self.model_builder.set_local_files([l_a])
        self.model_builder.set_lftp_statuses([s_a])

        model = self.model_builder.build_model()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DOWNLOADING, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DEFAULT, m_aa.state)
        m_aaa = m_aa.get_children()[0]
        self.assertEqual(ModelFile.State.DEFAULT, m_aaa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.DEFAULT, m_ab.state)

    def test_build_children_state_all(self):
        model = self.__build_test_model_children_tree_1()
        m_a = model.get_file("a")
        self.assertEqual(ModelFile.State.DOWNLOADED, m_a.state)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(ModelFile.State.DOWNLOADED, m_aa.state)
        m_ab = m_a_ch["ab"]
        self.assertEqual(ModelFile.State.DOWNLOADED, m_ab.state)
        m_b = model.get_file("b")
        self.assertEqual(ModelFile.State.DOWNLOADING, m_b.state)
        m_b_ch = {m.name: m for m in model.get_file("b").get_children()}
        m_ba = m_b_ch["ba"]
        self.assertEqual(ModelFile.State.DEFAULT, m_ba.state)
        m_baa = m_ba.get_children()[0]
        self.assertEqual(ModelFile.State.DOWNLOADING, m_baa.state)
        m_bb = m_b_ch["bb"]
        self.assertEqual(ModelFile.State.DEFAULT, m_bb.state)
        m_bba = m_bb.get_children()[0]
        self.assertEqual(ModelFile.State.QUEUED, m_bba.state)
        m_bc = m_b_ch["bc"]
        self.assertEqual(ModelFile.State.DEFAULT, m_bc.state)
        m_bca = m_bc.get_children()[0]
        self.assertEqual(ModelFile.State.DEFAULT, m_bca.state)
        m_bd = m_b_ch["bd"]
        self.assertEqual(ModelFile.State.DOWNLOADED, m_bd.state)
        m_c = model.get_file("c")
        self.assertEqual(ModelFile.State.QUEUED, m_c.state)
        m_d = model.get_file("d")
        self.assertEqual(ModelFile.State.QUEUED, m_d.state)
        m_d_ch = {m.name: m for m in model.get_file("d").get_children()}
        m_da = m_d_ch["da"]
        self.assertEqual(ModelFile.State.QUEUED, m_da.state)

    def test_build_children_downloading_speed(self):
        model = self.__build_test_model_children_tree_1()
        m_a = model.get_file("a")
        self.assertEqual(None, m_a.downloading_speed)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(None, m_aa.downloading_speed)
        m_ab = m_a_ch["ab"]
        self.assertEqual(None, m_ab.downloading_speed)
        m_b = model.get_file("b")
        self.assertEqual(10, m_b.downloading_speed)
        m_b_ch = {m.name: m for m in model.get_file("b").get_children()}
        m_ba = m_b_ch["ba"]
        self.assertEqual(None, m_ba.downloading_speed)
        m_baa = m_ba.get_children()[0]
        self.assertEqual(5, m_baa.downloading_speed)
        m_bb = m_b_ch["bb"]
        self.assertEqual(None, m_bb.downloading_speed)
        m_bba = m_bb.get_children()[0]
        self.assertEqual(None, m_bba.downloading_speed)
        m_bc = m_b_ch["bc"]
        self.assertEqual(None, m_bc.downloading_speed)
        m_bca = m_bc.get_children()[0]
        self.assertEqual(None, m_bca.downloading_speed)
        m_bd = m_b_ch["bd"]
        self.assertEqual(None, m_bd.downloading_speed)
        m_c = model.get_file("c")
        self.assertEqual(None, m_c.downloading_speed)
        m_d = model.get_file("d")
        self.assertEqual(None, m_d.downloading_speed)
        m_d_ch = {m.name: m for m in model.get_file("d").get_children()}
        m_da = m_d_ch["da"]
        self.assertEqual(None, m_da.downloading_speed)

    def test_build_children_eta(self):
        model = self.__build_test_model_children_tree_1()
        m_a = model.get_file("a")
        self.assertEqual(None, m_a.eta)
        m_a_ch = {m.name: m for m in model.get_file("a").get_children()}
        m_aa = m_a_ch["aa"]
        self.assertEqual(None, m_aa.eta)
        m_ab = m_a_ch["ab"]
        self.assertEqual(None, m_ab.eta)
        m_b = model.get_file("b")
        self.assertEqual(1000, m_b.eta)
        m_b_ch = {m.name: m for m in model.get_file("b").get_children()}
        m_ba = m_b_ch["ba"]
        self.assertEqual(None, m_ba.eta)
        m_baa = m_ba.get_children()[0]
        self.assertEqual(500, m_baa.eta)
        m_bb = m_b_ch["bb"]
        self.assertEqual(None, m_bb.eta)
        m_bba = m_bb.get_children()[0]
        self.assertEqual(None, m_bba.eta)
        m_bc = m_b_ch["bc"]
        self.assertEqual(None, m_bc.eta)
        m_bca = m_bc.get_children()[0]
        self.assertEqual(None, m_bca.eta)
        m_bd = m_b_ch["bd"]
        self.assertEqual(None, m_bd.eta)
        m_c = model.get_file("c")
        self.assertEqual(None, m_c.eta)
        m_d = model.get_file("d")
        self.assertEqual(None, m_d.eta)
        m_d_ch = {m.name: m for m in model.get_file("d").get_children()}
        m_da = m_d_ch["da"]
        self.assertEqual(None, m_da.eta)

    @patch("controller.model_builder.Extract")
    def test_build_sets_is_extractable(self, mock_extract_module):
        mock_is_archive_fast = mock_extract_module.is_archive_fast
        is_archive_list = []

        def _is_archive_fast(name: str):
            return name in is_archive_list

        mock_is_archive_fast.side_effect = _is_archive_fast

        # Root local file
        self.model_builder.clear()
        is_archive_list = ["a"]
        self.model_builder.set_local_files([SystemFile("a", 10, False), SystemFile("b", 10, False)])
        model = self.model_builder.build_model()
        self.assertTrue(model.get_file("a").is_extractable)
        self.assertFalse(model.get_file("b").is_extractable)

        # Root remote file
        self.model_builder.clear()
        is_archive_list = ["b"]
        self.model_builder.set_remote_files([SystemFile("a", 10, False), SystemFile("b", 10, False)])
        model = self.model_builder.build_model()
        self.assertFalse(model.get_file("a").is_extractable)
        self.assertTrue(model.get_file("b").is_extractable)

        # Directory with archive
        self.model_builder.clear()
        is_archive_list = ["aa"]
        a = SystemFile("a", 10, True)
        aa = SystemFile("aa", 10, False)
        a.add_child(aa)
        self.model_builder.set_local_files([a])
        model = self.model_builder.build_model()
        self.assertTrue(model.get_file("a").is_extractable)
        self.assertEqual("aa", model.get_file("a").get_children()[0].name)
        self.assertTrue(model.get_file("a").get_children()[0].is_extractable)

        # Directory with non-archive
        self.model_builder.clear()
        is_archive_list = ["aa"]
        a = SystemFile("a", 10, True)
        aa = SystemFile("ab", 10, False)
        a.add_child(aa)
        self.model_builder.set_local_files([a])
        model = self.model_builder.build_model()
        self.assertFalse(model.get_file("a").is_extractable)
        self.assertEqual("ab", model.get_file("a").get_children()[0].name)
        self.assertFalse(model.get_file("a").get_children()[0].is_extractable)

        # Directory with archive and non-archive
        self.model_builder.clear()
        is_archive_list = ["ab"]
        a = SystemFile("a", 10, True)
        aa = SystemFile("aa", 10, False)
        ab = SystemFile("ab", 10, False)
        a.add_child(aa)
        a.add_child(ab)
        self.model_builder.set_local_files([a])
        model = self.model_builder.build_model()
        self.assertTrue(model.get_file("a").is_extractable)
        a_children = {f.name: f for f in model.get_file("a").get_children()}
        self.assertFalse(a_children["aa"].is_extractable)
        self.assertTrue(a_children["ab"].is_extractable)

        # Directory with archive and non-archive sub-directories
        self.model_builder.clear()
        is_archive_list = ["aba"]
        a = SystemFile("a", 10, True)
        aa = SystemFile("aa", 10, True)
        aaa = SystemFile("aaa", 10, False)
        ab = SystemFile("ab", 10, True)
        aba = SystemFile("aba", 10, False)
        a.add_child(aa)
        a.add_child(ab)
        aa.add_child(aaa)
        ab.add_child(aba)
        self.model_builder.set_local_files([a])
        model = self.model_builder.build_model()
        self.assertTrue(model.get_file("a").is_extractable)
        a_children = {f.name: f for f in model.get_file("a").get_children()}
        self.assertFalse(a_children["aa"].is_extractable)
        self.assertEqual("aaa", a_children["aa"].get_children()[0].name)
        self.assertFalse(a_children["aa"].get_children()[0].is_extractable)
        self.assertTrue(a_children["ab"].is_extractable)
        self.assertEqual("aba", a_children["ab"].get_children()[0].name)
        self.assertTrue(a_children["ab"].get_children()[0].is_extractable)

        # Directory name passes is_archive, but not file
        self.model_builder.clear()
        is_archive_list = ["a"]
        a = SystemFile("a", 10, True)
        aa = SystemFile("aa", 10, False)
        a.add_child(aa)
        self.model_builder.set_local_files([a])
        model = self.model_builder.build_model()
        self.assertFalse(model.get_file("a").is_extractable)
        self.assertEqual("aa", model.get_file("a").get_children()[0].name)
        self.assertFalse(model.get_file("a").get_children()[0].is_extractable)

    def test_build_transferred_size(self):
        # both remote and local
        self.model_builder.set_remote_files([SystemFile("a", 42, False)])
        self.model_builder.set_local_files([SystemFile("a", 22, False)])
        model = self.model_builder.build_model()
        self.assertEqual(22, model.get_file("a").transferred_size)

        # remote but no local
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 42, False)])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").transferred_size)

        # local but no remote
        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 22, False)])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").transferred_size)

        # local size larger than remote
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 42, False)])
        self.model_builder.set_local_files([SystemFile("a", 55, False)])
        model = self.model_builder.build_model()
        self.assertEqual(42, model.get_file("a").transferred_size)

        # both remote and local directory (but no children specified)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 42, True)])
        self.model_builder.set_local_files([SystemFile("a", 22, True)])
        model = self.model_builder.build_model()
        self.assertEqual(0, model.get_file("a").transferred_size)

        # remote only directory
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 42, True)])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").transferred_size)

        # local only directory
        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 22, True)])
        model = self.model_builder.build_model()
        self.assertEqual(None, model.get_file("a").transferred_size)

    def test_build_local_created_timestamp(self):
        self.model_builder.set_local_files(
            [SystemFile("a", 42, False, time_created=datetime(2018, 11, 9, 21, 40, 18)), SystemFile("b", 42, False)]
        )
        model = self.model_builder.build_model()
        self.assertEqual(datetime(2018, 11, 9, 21, 40, 18), model.get_file("a").local_created_timestamp)
        self.assertIsNone(model.get_file("b").local_created_timestamp)

    def test_build_local_modified_timestamp(self):
        self.model_builder.set_local_files(
            [SystemFile("a", 42, False, time_modified=datetime(2018, 11, 9, 21, 40, 18)), SystemFile("b", 42, False)]
        )
        model = self.model_builder.build_model()
        self.assertEqual(datetime(2018, 11, 9, 21, 40, 18), model.get_file("a").local_modified_timestamp)
        self.assertIsNone(model.get_file("b").local_modified_timestamp)

    def test_build_remote_created_timestamp(self):
        self.model_builder.set_remote_files(
            [SystemFile("a", 42, False, time_created=datetime(2018, 11, 9, 21, 40, 18)), SystemFile("b", 42, False)]
        )
        model = self.model_builder.build_model()
        self.assertEqual(datetime(2018, 11, 9, 21, 40, 18), model.get_file("a").remote_created_timestamp)
        self.assertIsNone(model.get_file("b").remote_created_timestamp)

    def test_build_remote_modified_timestamp(self):
        self.model_builder.set_remote_files(
            [SystemFile("a", 42, False, time_modified=datetime(2018, 11, 9, 21, 40, 18)), SystemFile("b", 42, False)]
        )
        model = self.model_builder.build_model()
        self.assertEqual(datetime(2018, 11, 9, 21, 40, 18), model.get_file("a").remote_modified_timestamp)
        self.assertIsNone(model.get_file("b").remote_modified_timestamp)

    def test_rebuild(self):
        remote_files = [SystemFile("a", 0, False), SystemFile("b", 0, False)]
        local_files = [SystemFile("b", 0, False), SystemFile("c", 0, False)]
        statuses = [
            LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "b", ""),
            LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "d", ""),
        ]
        self.model_builder.set_remote_files(remote_files)
        self.model_builder.set_local_files(local_files)
        self.model_builder.set_lftp_statuses(statuses)
        model = self.model_builder.build_model()
        self.assertEqual({"a", "b", "c", "d"}, model.get_file_names())

        self.assertFalse(self.model_builder.has_changes())

        # Set without any changes
        remote_files = [SystemFile("a", 0, False), SystemFile("b", 0, False)]
        self.model_builder.set_remote_files(remote_files)
        self.assertFalse(self.model_builder.has_changes())
        model = self.model_builder.build_model()
        self.assertEqual({"a", "b", "c", "d"}, model.get_file_names())

        # Set with changes
        remote_files = [SystemFile("b", 0, False), SystemFile("e", 0, False)]
        self.model_builder.set_remote_files(remote_files)
        self.assertTrue(self.model_builder.has_changes())
        model = self.model_builder.build_model()
        self.assertEqual({"b", "c", "d", "e"}, model.get_file_names())

    def test_rebuild_on_active_files(self):
        self.assertTrue(self.model_builder.has_changes())

        # Initial set
        self.model_builder.set_active_files([SystemFile("a", 10), SystemFile("b", 20)])
        self.model_builder.build_model()
        self.assertFalse(self.model_builder.has_changes())

        # Invalidates even on same active files
        self.model_builder.set_active_files([SystemFile("a", 10), SystemFile("b", 20)])
        self.assertTrue(self.model_builder.has_changes())
        self.model_builder.build_model()

        # Invalidates when active files go from non-empty to empty
        # (e.g. stopped download deleted locally — active scan returns nothing)
        self.model_builder.set_active_files([])
        self.assertTrue(self.model_builder.has_changes())
        self.model_builder.build_model()

        # Does not invalidate on repeated empty active files
        self.model_builder.set_active_files([])
        self.assertFalse(self.model_builder.has_changes())

    def test_rebuild_on_local_files(self):
        self.assertTrue(self.model_builder.has_changes())

        # Initial set
        self.model_builder.set_local_files([SystemFile("a", 10), SystemFile("b", 20)])
        self.model_builder.build_model()
        self.assertFalse(self.model_builder.has_changes())

        # Does not invalidate on same
        self.model_builder.set_local_files([SystemFile("a", 10), SystemFile("b", 20)])
        self.assertFalse(self.model_builder.has_changes())

        # Invalidate on different
        self.model_builder.set_local_files([SystemFile("a", 10), SystemFile("b", 21)])
        self.assertTrue(self.model_builder.has_changes())

    def test_rebuild_on_remote_files(self):
        self.assertTrue(self.model_builder.has_changes())

        # Initial set
        self.model_builder.set_remote_files([SystemFile("a", 10), SystemFile("b", 20)])
        self.model_builder.build_model()
        self.assertFalse(self.model_builder.has_changes())

        # Does not invalidate on same
        self.model_builder.set_remote_files([SystemFile("a", 10), SystemFile("b", 20)])
        self.assertFalse(self.model_builder.has_changes())

        # Invalidate on different
        self.model_builder.set_remote_files([SystemFile("a", 10), SystemFile("b", 21)])
        self.assertTrue(self.model_builder.has_changes())

    def test_rebuild_on_lftp_statuses(self):
        self.assertTrue(self.model_builder.has_changes())

        # Initial set
        s1 = LftpJobStatus(3, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "a", "flags")
        s1.total_transfer_state = LftpJobStatus.TransferState(100, 200, 50, 10, 50)
        s2 = LftpJobStatus(3, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "b", "flags")
        self.model_builder.set_lftp_statuses([s1, s2])
        self.model_builder.build_model()
        self.assertFalse(self.model_builder.has_changes())

        # Does not invalidate on same
        s1a = LftpJobStatus(3, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "a", "flags")
        s1a.total_transfer_state = LftpJobStatus.TransferState(100, 200, 50, 10, 50)
        s2a = LftpJobStatus(3, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "b", "flags")
        self.model_builder.set_lftp_statuses([s1a, s2a])
        self.assertFalse(self.model_builder.has_changes())

        # Invalidate on different
        s1b = LftpJobStatus(3, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "a", "flags")
        s1b.total_transfer_state = LftpJobStatus.TransferState(150, 200, 50, 10, 50)
        s2b = LftpJobStatus(3, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "b", "flags")
        self.model_builder.set_lftp_statuses([s1b, s2b])
        self.assertTrue(self.model_builder.has_changes())

    def test_rebuild_on_downloaded_files(self):
        self.assertTrue(self.model_builder.has_changes())

        # Initial set
        self.model_builder.set_downloaded_files({"a", "b"})
        self.model_builder.build_model()
        self.assertFalse(self.model_builder.has_changes())

        # Does not invalidate on same
        self.model_builder.set_downloaded_files({"a", "b"})
        self.assertFalse(self.model_builder.has_changes())

        # Invalidate on different
        self.model_builder.set_downloaded_files({"a", "c"})
        self.assertTrue(self.model_builder.has_changes())

    def test_rebuild_on_extract_statuses(self):
        self.assertTrue(self.model_builder.has_changes())

        # Initial set
        self.model_builder.set_extract_statuses(
            [
                ExtractStatus("a", True, ExtractStatus.State.EXTRACTING),
                ExtractStatus("a", True, ExtractStatus.State.EXTRACTING),
            ]
        )
        self.model_builder.build_model()
        self.assertFalse(self.model_builder.has_changes())

        # Does not invalidate on same
        self.model_builder.set_extract_statuses(
            [
                ExtractStatus("a", True, ExtractStatus.State.EXTRACTING),
                ExtractStatus("a", True, ExtractStatus.State.EXTRACTING),
            ]
        )
        self.assertFalse(self.model_builder.has_changes())

        # Invalidate on different
        self.model_builder.set_extract_statuses(
            [
                ExtractStatus("a", True, ExtractStatus.State.EXTRACTING),
                ExtractStatus("c", True, ExtractStatus.State.EXTRACTING),
            ]
        )
        self.assertTrue(self.model_builder.has_changes())

    def test_rebuild_on_extracted_files(self):
        self.assertTrue(self.model_builder.has_changes())

        # Initial set
        self.model_builder.set_extracted_files({"a", "b"})
        self.model_builder.build_model()
        self.assertFalse(self.model_builder.has_changes())

        # Does not invalidate on same
        self.model_builder.set_extracted_files({"a", "b"})
        self.assertFalse(self.model_builder.has_changes())

        # Invalidate on different
        self.model_builder.set_extracted_files({"a", "c"})
        self.assertTrue(self.model_builder.has_changes())

    def test_build_state_validated(self):
        # Downloaded + validated → VALIDATED
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_validated_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.VALIDATED, model.get_file("a").state)

        # Extracted + validated → VALIDATED (validated wins)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_extracted_files({"a"})
        self.model_builder.set_validated_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.VALIDATED, model.get_file("a").state)

        # Extract failed + validated → EXTRACT_FAILED (a pass must not hide the failure)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_extract_failed_files({"a"})
        self.model_builder.set_validated_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.EXTRACT_FAILED, model.get_file("a").state)

        # Local-only + validated → DEFAULT (validated requires Downloaded/Extracted base)
        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_validated_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

        # Downloading + validated → DOWNLOADING (active download overrides)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 50, False)])
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")]
        )
        self.model_builder.set_validated_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DOWNLOADING, model.get_file("a").state)

    def test_build_state_corrupt(self):
        # Downloaded + corrupt → CORRUPT
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_corrupt_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.CORRUPT, model.get_file("a").state)

        # Extracted + corrupt → CORRUPT
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_extracted_files({"a"})
        self.model_builder.set_corrupt_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.CORRUPT, model.get_file("a").state)

        # Extract failed + corrupt → CORRUPT
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_extract_failed_files({"a"})
        self.model_builder.set_corrupt_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.CORRUPT, model.get_file("a").state)

        # Local-only + corrupt → DEFAULT
        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_corrupt_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

    def test_build_state_corrupt_overrides_validated(self):
        # Both validated + corrupt → CORRUPT (corrupt wins since it's checked last)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_validated_files({"a"})
        self.model_builder.set_corrupt_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.CORRUPT, model.get_file("a").state)

    def test_rebuild_on_validated_files(self):
        self.assertTrue(self.model_builder.has_changes())

        # Initial set
        self.model_builder.set_validated_files({"a", "b"})
        self.model_builder.build_model()
        self.assertFalse(self.model_builder.has_changes())

        # Does not invalidate on same
        self.model_builder.set_validated_files({"a", "b"})
        self.assertFalse(self.model_builder.has_changes())

        # Invalidate on different
        self.model_builder.set_validated_files({"a", "c"})
        self.assertTrue(self.model_builder.has_changes())

    def test_build_state_validating(self):
        """Files with active validate statuses should be in VALIDATING state."""
        r = [SystemFile("a", 100, False)]
        local_files = [SystemFile("a", 100, False)]
        self.model_builder.set_remote_files(r)
        self.model_builder.set_local_files(local_files)
        self.model_builder.set_validate_statuses(
            [
                ValidateStatus("a", False, ValidateStatus.State.VALIDATING),
            ]
        )

        model = self.model_builder.build_model()
        a = model.get_file("a")
        self.assertEqual(ModelFile.State.VALIDATING, a.state)

    def test_build_state_validating_requires_local(self):
        """VALIDATING state should not be set if file has no local copy."""
        r = [SystemFile("a", 100, False)]
        self.model_builder.set_remote_files(r)
        self.model_builder.set_validate_statuses(
            [
                ValidateStatus("a", False, ValidateStatus.State.VALIDATING),
            ]
        )

        model = self.model_builder.build_model()
        a = model.get_file("a")
        self.assertEqual(ModelFile.State.DEFAULT, a.state)

    def test_rebuild_on_validate_statuses(self):
        self.assertTrue(self.model_builder.has_changes())

        # Initial set
        self.model_builder.set_validate_statuses(
            [
                ValidateStatus("a", False, ValidateStatus.State.VALIDATING),
            ]
        )
        self.model_builder.build_model()
        self.assertFalse(self.model_builder.has_changes())

        # Does not invalidate on same keys
        self.model_builder.set_validate_statuses(
            [
                ValidateStatus("a", False, ValidateStatus.State.VALIDATING),
            ]
        )
        self.assertFalse(self.model_builder.has_changes())

        # Invalidate on different keys
        self.model_builder.set_validate_statuses(
            [
                ValidateStatus("b", False, ValidateStatus.State.VALIDATING),
            ]
        )
        self.assertTrue(self.model_builder.has_changes())

    def test_rebuild_on_corrupt_files(self):
        self.assertTrue(self.model_builder.has_changes())

        # Initial set
        self.model_builder.set_corrupt_files({"a", "b"})
        self.model_builder.build_model()
        self.assertFalse(self.model_builder.has_changes())

        # Does not invalidate on same
        self.model_builder.set_corrupt_files({"a", "b"})
        self.assertFalse(self.model_builder.has_changes())

        # Invalidate on different
        self.model_builder.set_corrupt_files({"a", "c"})
        self.assertTrue(self.model_builder.has_changes())

    def test_build_state_move_failed(self):
        # Downloaded + move-failed -> MOVE_FAILED (#536)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_move_failed_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.MOVE_FAILED, model.get_file("a").state)

        # Extracted + move-failed -> MOVE_FAILED
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_extracted_files({"a"})
        self.model_builder.set_move_failed_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.MOVE_FAILED, model.get_file("a").state)

        # Validated + move-failed -> MOVE_FAILED
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_validated_files({"a"})
        self.model_builder.set_move_failed_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.MOVE_FAILED, model.get_file("a").state)

        # Local-only + move-failed -> DEFAULT (move-failed requires a post-download base)
        self.model_builder.clear()
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_move_failed_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("a").state)

        # Downloading + move-failed -> DOWNLOADING (active download overrides)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 50, False)])
        self.model_builder.set_lftp_statuses(
            [LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "a", "")]
        )
        self.model_builder.set_move_failed_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.DOWNLOADING, model.get_file("a").state)

    def test_build_state_move_failed_overrides_corrupt(self):
        # Both corrupt + move-failed -> MOVE_FAILED (move-failed checked last)
        self.model_builder.clear()
        self.model_builder.set_remote_files([SystemFile("a", 100, False)])
        self.model_builder.set_local_files([SystemFile("a", 100, False)])
        self.model_builder.set_corrupt_files({"a"})
        self.model_builder.set_move_failed_files({"a"})
        model = self.model_builder.build_model()
        self.assertEqual(ModelFile.State.MOVE_FAILED, model.get_file("a").state)

    def test_rebuild_on_move_failed_files(self):
        self.assertTrue(self.model_builder.has_changes())

        # Initial set
        self.model_builder.set_move_failed_files({"a", "b"})
        self.model_builder.build_model()
        self.assertFalse(self.model_builder.has_changes())

        # Does not invalidate on same
        self.model_builder.set_move_failed_files({"a", "b"})
        self.assertFalse(self.model_builder.has_changes())

        # Invalidate on different
        self.model_builder.set_move_failed_files({"a", "c"})
        self.assertTrue(self.model_builder.has_changes())


class TestSharedLocalDeduplication(unittest.TestCase):
    """
    Tests the deduplication logic used in Controller.__update_model()
    when multiple pairs share the same local directory.
    """

    @staticmethod
    def _aggregate(builders, local_paths=None):
        """Simulate Controller.__update_model() aggregation with per-path dedup.

        Args:
            builders: list of ModelBuilder instances
            local_paths: optional list of local_path strings (one per builder).
                         If None, all builders share the same default path.
        """
        if local_paths is None:
            local_paths = ["/default"] * len(builders)

        seen_names_by_path = {}
        deferred_local_only = []  # (file, norm_path)
        aggregate = Model()
        aggregate.set_base_logger(logging.getLogger("test"))

        for builder, lp in zip(builders, local_paths, strict=True):
            norm_path = os.path.normpath(os.path.abspath(lp))
            if norm_path not in seen_names_by_path:
                seen_names_by_path[norm_path] = set()
            pair_model = builder.build_model()
            for file in pair_model.get_all_files():
                is_local_only = file.remote_size is None and file.state == ModelFile.State.DEFAULT
                if is_local_only:
                    deferred_local_only.append((file, norm_path))
                else:
                    aggregate.add_file(file)
                    seen_names_by_path[norm_path].add(file.name)

        for file, norm_path in deferred_local_only:
            if file.name not in seen_names_by_path[norm_path]:
                aggregate.add_file(file)
                seen_names_by_path[norm_path].add(file.name)

        return aggregate

    def test_local_only_file_appears_once_across_pairs_same_dir(self):
        """A file that exists only locally should appear once, not once per pair,
        when both pairs share the same local directory."""
        builder_a = ModelBuilder(pair_id="pairA")
        builder_b = ModelBuilder(pair_id="pairB")

        local_file = SystemFile("shared.txt", 100, False)
        builder_a.set_local_files([local_file])
        builder_b.set_local_files([local_file])

        shared_path = "/downloads/shared"
        model = self._aggregate([builder_a, builder_b], local_paths=[shared_path, shared_path])
        files = model.get_all_files()
        self.assertEqual(1, len(files))
        self.assertEqual("shared.txt", files[0].name)

    def test_local_only_file_appears_in_each_distinct_dir(self):
        """A file that exists only locally should appear once per distinct
        local directory — pairs with different local paths should not collide."""
        builder_a = ModelBuilder(pair_id="pairA")
        builder_b = ModelBuilder(pair_id="pairB")

        local_file = SystemFile("shared.txt", 100, False)
        builder_a.set_local_files([local_file])
        builder_b.set_local_files([local_file])

        model = self._aggregate([builder_a, builder_b], local_paths=["/downloads/dir_a", "/downloads/dir_b"])
        files = model.get_all_files()
        self.assertEqual(2, len(files))
        pair_ids = {f.pair_id for f in files}
        self.assertEqual({"pairA", "pairB"}, pair_ids)

    def test_managed_file_not_duplicated_by_local_only(self):
        """A file managed by pair A (has remote) should not be duplicated
        by pair B's local-only version of the same file."""
        builder_a = ModelBuilder(pair_id="pairA")
        builder_b = ModelBuilder(pair_id="pairB")

        remote_file = SystemFile("movie.mkv", 1000, False)
        local_file = SystemFile("movie.mkv", 1000, False)

        # Pair A has both remote and local (DOWNLOADED)
        builder_a.set_remote_files([remote_file])
        builder_a.set_local_files([local_file])

        # Pair B only has local (shared directory)
        builder_b.set_local_files([local_file])

        shared_path = "/downloads/shared"
        model = self._aggregate([builder_a, builder_b], local_paths=[shared_path, shared_path])
        files = model.get_all_files()
        self.assertEqual(1, len(files))
        self.assertEqual("pairA", files[0].pair_id)

    def test_different_remote_files_both_kept(self):
        """Files on different remotes should both appear even if they
        share the same local directory."""
        builder_a = ModelBuilder(pair_id="pairA")
        builder_b = ModelBuilder(pair_id="pairB")

        remote_a = SystemFile("file_a.mkv", 500, False)
        remote_b = SystemFile("file_b.mkv", 600, False)

        builder_a.set_remote_files([remote_a])
        builder_b.set_remote_files([remote_b])

        model = self._aggregate([builder_a, builder_b])
        names = {f.name for f in model.get_all_files()}
        self.assertEqual({"file_a.mkv", "file_b.mkv"}, names)

    def test_same_file_on_both_remotes_both_kept(self):
        """Same file name on both remotes (different pair_ids) should both appear."""
        builder_a = ModelBuilder(pair_id="pairA")
        builder_b = ModelBuilder(pair_id="pairB")

        remote = SystemFile("same.mkv", 1000, False)
        builder_a.set_remote_files([remote])
        builder_b.set_remote_files([remote])

        model = self._aggregate([builder_a, builder_b])
        files = model.get_all_files()
        self.assertEqual(2, len(files))
        pair_ids = {f.pair_id for f in files}
        self.assertEqual({"pairA", "pairB"}, pair_ids)


class TestModelBuilderNestedNavigation(unittest.TestCase):
    """Nested standalone lftp jobs (name contains '/') must route to the
    matching child in the tree, not create a spurious duplicate top-level
    entry - and must roll a nested directory job up to Downloaded once its
    subtree finishes, mirroring the existing root-level rollup."""

    def setUp(self):
        logger = logging.getLogger(TestModelBuilderNestedNavigation.__name__)
        logger.addHandler(logging.NullHandler())
        self.model_builder = ModelBuilder()
        self.model_builder.set_base_logger(logger)

    def test_nested_file_job_routes_to_child_not_duplicate_top_level(self):
        r_top = SystemFile("Top", 1000, True)
        r_leaf = SystemFile("leaf.rar", 1000, False)
        r_top.add_child(r_leaf)
        self.model_builder.set_remote_files([r_top])

        nested_status = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "Top/leaf.rar", "")
        nested_status.total_transfer_state = LftpJobStatus.TransferState(500, 1000, 50, 100, 5)
        self.model_builder.set_lftp_statuses([nested_status])

        model = self.model_builder.build_model()

        self.assertEqual({"Top"}, model.get_file_names())
        leaf = next(c for c in model.get_file("Top").get_children() if c.name == "leaf.rar")
        self.assertEqual(ModelFile.State.DOWNLOADING, leaf.state)
        self.assertEqual(100, leaf.downloading_speed)
        self.assertEqual(5, leaf.eta)

    def test_nested_active_child_leaves_top_level_own_state_default(self):
        """A top-level folder's own state must stay Default while only a
        nested descendant is independently downloading - the frontend's
        "nested downloading" indicator relies on this to never coexist with
        the folder's own state being active."""
        r_top = SystemFile("Top", 1000, True)
        r_leaf = SystemFile("leaf.rar", 1000, False)
        r_top.add_child(r_leaf)
        self.model_builder.set_remote_files([r_top])

        nested_status = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "Top/leaf.rar", "")
        self.model_builder.set_lftp_statuses([nested_status])

        model = self.model_builder.build_model()

        self.assertEqual(ModelFile.State.DEFAULT, model.get_file("Top").state)

    def test_nested_queued_file_job(self):
        r_top = SystemFile("Top", 1000, True)
        r_leaf = SystemFile("leaf.rar", 1000, False)
        r_top.add_child(r_leaf)
        self.model_builder.set_remote_files([r_top])

        nested_status = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.QUEUED, "Top/leaf.rar", "")
        self.model_builder.set_lftp_statuses([nested_status])

        model = self.model_builder.build_model()

        leaf = next(c for c in model.get_file("Top").get_children() if c.name == "leaf.rar")
        self.assertEqual(ModelFile.State.QUEUED, leaf.state)

    def test_nested_dir_job_rolls_up_to_downloaded(self):
        r_top = SystemFile("Top", 2000, True)
        r_sub = SystemFile("Sub", 1000, True)
        r_leaf = SystemFile("leaf.rar", 1000, False)
        r_sub.add_child(r_leaf)
        r_top.add_child(r_sub)

        l_top = SystemFile("Top", 1000, True)
        l_sub = SystemFile("Sub", 1000, True)
        l_leaf = SystemFile("leaf.rar", 1000, False)
        l_sub.add_child(l_leaf)
        l_top.add_child(l_sub)

        self.model_builder.set_remote_files([r_top])
        self.model_builder.set_local_files([l_top])

        # Standalone job on the nested dir itself; its lone child is already
        # fully downloaded, so finalize should roll Sub up to Downloaded.
        nested_status = LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "Top/Sub", "")
        self.model_builder.set_lftp_statuses([nested_status])

        model = self.model_builder.build_model()

        sub = next(c for c in model.get_file("Top").get_children() if c.name == "Sub")
        self.assertEqual(ModelFile.State.DOWNLOADED, sub.state)

    def test_nested_dir_job_stays_downloading_when_incomplete(self):
        r_top = SystemFile("Top", 2000, True)
        r_sub = SystemFile("Sub", 1000, True)
        r_leaf = SystemFile("leaf.rar", 1000, False)
        r_sub.add_child(r_leaf)
        r_top.add_child(r_sub)

        self.model_builder.set_remote_files([r_top])
        # No local files at all - leaf isn't downloaded yet.

        nested_status = LftpJobStatus(0, LftpJobStatus.Type.MIRROR, LftpJobStatus.State.RUNNING, "Top/Sub", "")
        self.model_builder.set_lftp_statuses([nested_status])

        model = self.model_builder.build_model()

        sub = next(c for c in model.get_file("Top").get_children() if c.name == "Sub")
        self.assertEqual(ModelFile.State.DOWNLOADING, sub.state)

    def test_nested_child_move_failed(self):
        """A nested child whose staging->final move failed renders MOVE_FAILED
        even though it sits in staging and never reaches a post-download local
        state - unlike a root, there's no DOWNLOADED/EXTRACTED/etc. to require."""
        r_top = SystemFile("Top", 2000, True)
        r_sub = SystemFile("Sub", 1000, True)
        r_leaf = SystemFile("f.bin", 1000, False)
        r_sub.add_child(r_leaf)
        r_top.add_child(r_sub)
        self.model_builder.set_remote_files([r_top])
        self.model_builder.set_move_failed_files({"Top/Sub/f.bin"})

        model = self.model_builder.build_model()

        sub = next(c for c in model.get_file("Top").get_children() if c.name == "Sub")
        leaf = next(c for c in sub.get_children() if c.name == "f.bin")
        self.assertEqual(ModelFile.State.MOVE_FAILED, leaf.state)

    def test_nested_child_move_failed_stays_downloading_with_active_job(self):
        """An active standalone job on the same name overrides MOVE_FAILED -
        e.g. a re-queue just restarted it."""
        r_top = SystemFile("Top", 2000, True)
        r_sub = SystemFile("Sub", 1000, True)
        r_leaf = SystemFile("f.bin", 1000, False)
        r_sub.add_child(r_leaf)
        r_top.add_child(r_sub)
        self.model_builder.set_remote_files([r_top])
        self.model_builder.set_move_failed_files({"Top/Sub/f.bin"})
        nested_status = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "Top/Sub/f.bin", "")
        self.model_builder.set_lftp_statuses([nested_status])

        model = self.model_builder.build_model()

        sub = next(c for c in model.get_file("Top").get_children() if c.name == "Sub")
        leaf = next(c for c in sub.get_children() if c.name == "f.bin")
        self.assertEqual(ModelFile.State.DOWNLOADING, leaf.state)

    def test_staged_nested_file_shows_its_staging_size(self):
        """A nested download sitting in staging (e.g. a stopped partial) shows
        its staged size, like a top-level one does, and stays a nested row."""
        r_top = SystemFile("Top", 1000, True)
        r_sub = SystemFile("Sub", 1000, True)
        r_sub.add_child(SystemFile("f.bin", 1000, False))
        r_top.add_child(r_sub)
        self.model_builder.set_remote_files([r_top])
        self.model_builder.set_active_files([SystemFile("Top/Sub/f.bin", 400, False)])

        model = self.model_builder.build_model()

        self.assertEqual({"Top"}, set(model.get_file_names()))
        sub = next(c for c in model.get_file("Top").get_children() if c.name == "Sub")
        leaf = next(c for c in sub.get_children() if c.name == "f.bin")
        self.assertEqual(400, leaf.local_size)

    def test_staged_nested_dir_shows_its_staging_tree(self):
        r_top = SystemFile("Top", 1000, True)
        r_sub = SystemFile("Sub", 1000, True)
        r_sub.add_child(SystemFile("f.bin", 1000, False))
        r_top.add_child(r_sub)
        self.model_builder.set_remote_files([r_top])
        s_sub = SystemFile("Top/Sub", 300, True)
        s_sub.add_child(SystemFile("f.bin", 300, False))
        self.model_builder.set_active_files([s_sub])

        model = self.model_builder.build_model()

        sub = next(c for c in model.get_file("Top").get_children() if c.name == "Sub")
        leaf = next(c for c in sub.get_children() if c.name == "f.bin")
        self.assertEqual(300, sub.local_size)
        self.assertEqual(300, leaf.local_size)

    def _build_with_staged(self, *staged, local=(), remote=()):
        self.model_builder.set_local_files(list(local))
        self.model_builder.set_remote_files(list(remote))
        self.model_builder.set_active_files(list(staged))
        return self.model_builder.build_model()

    def test_folders_that_only_hold_staged_nested_files_are_sized_by_them(self):
        s_dir = SystemFile("Top/Dir", 30, True)
        s_dir.add_child(SystemFile("x", 30, False))
        model = self._build_with_staged(
            SystemFile("Top/Sub/a", 400, False), SystemFile("Top/Sub/b", 5, False), s_dir, SystemFile("Top/Dir/x", 30)
        )
        self.assertEqual({"Top"}, model.get_file_names())
        top = model.get_file("Top")
        self.assertEqual((ModelFile.State.DEFAULT, 435, None), (top.state, top.local_size, top.remote_size))
        folders = {c.name: (c.local_size, {f.name: f.local_size for f in c.get_children()}) for c in top.get_children()}
        self.assertEqual({"Sub": (405, {"a": 400, "b": 5}), "Dir": (30, {"x": 30})}, folders)

    def test_staged_nested_file_is_left_out_where_its_folder_is_now_a_file(self):
        """Such as a folder the remote replaced with a file of that name"""
        staged = SystemFile("Top/Sub/f", 5, False)
        top = SystemFile("Top", 10, True)
        top.add_child(SystemFile("Sub", 10, False))
        for side in ("local", "remote"):
            for tree in (SystemFile("Top", 10, False), top):
                with self.subTest(side=side, tree=tree):
                    model = self._build_with_staged(staged, **{side: [tree]})
                    file = model.get_file("Top")
                    self.assertEqual(tree.is_dir, file.is_dir)
                    self.assertEqual([[]] * len(tree.children), [c.get_children() for c in file.get_children()])

    def test_nested_status_never_creates_a_phantom_top_level_entry(self):
        """A '/'-containing status name is always routed to its nested child,
        even with nested navigation off (e.g. a nested job still running
        after the toggle was turned off), never added as a top-level entry."""
        r_top = SystemFile("Top", 1000, True)
        r_leaf = SystemFile("leaf.rar", 1000, False)
        r_top.add_child(r_leaf)
        self.model_builder.set_remote_files([r_top])

        nested_status = LftpJobStatus(0, LftpJobStatus.Type.PGET, LftpJobStatus.State.RUNNING, "Top/leaf.rar", "")
        self.model_builder.set_lftp_statuses([nested_status])

        model = self.model_builder.build_model()

        self.assertEqual({"Top"}, model.get_file_names())
        leaf = next(c for c in model.get_file("Top").get_children() if c.name == "leaf.rar")
        self.assertEqual(ModelFile.State.DOWNLOADING, leaf.state)
