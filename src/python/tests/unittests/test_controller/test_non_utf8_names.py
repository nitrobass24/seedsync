# Copyright 2017, Inderpreet Singh, All rights reserved.

"""Names that are not valid UTF-8, from both scanners to the model (#963)."""

import json
import os
import tempfile
import unittest
from typing import override
from unittest.mock import patch
from urllib.parse import unquote_to_bytes

import scan_fs
from controller.model_builder import ModelBuilder
from model import ModelFile
from system import SystemFile, SystemScanner

_real_scandir = os.scandir


class _RawNameEntry:
    """The entry of a file created as "caf%E9.txt", named as Linux names one whose bytes
    are b"caf\\xe9.txt". macOS can't create such a file, so the name on disk is the escape."""

    def __init__(self, entry: os.DirEntry[str]):
        self.name = os.fsdecode(unquote_to_bytes(entry.name))
        self.path = entry.path
        self.is_dir = entry.is_dir
        self.stat = entry.stat


def _scandir(path: str) -> list[_RawNameEntry]:
    with _real_scandir(path) as entries:
        return [_RawNameEntry(entry) for entry in entries]


class TestNonUtf8Names(unittest.TestCase):
    @override
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.remote = os.path.join(temp_dir.name, "remote")
        self.local = os.path.join(temp_dir.name, "local")
        patcher = patch("os.scandir", _scandir)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _create(root: str, *paths: str) -> None:
        for path in paths:
            full_path = os.path.join(root, path)
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            with open(full_path, "wb") as f:
                f.write(b"0123456789")

    def _scan_remote(self) -> list[SystemFile]:
        # The way the listing travels: JSON printed by the script, parsed by RemoteScanner
        listing = json.dumps([f.to_dict() for f in scan_fs.SystemScanner(self.remote).scan()])
        return [SystemFile.from_dict(d) for d in json.loads(listing)]

    def _build_show(self) -> ModelFile:
        builder = ModelBuilder()
        builder.set_remote_files(self._scan_remote())
        builder.set_local_files(SystemScanner(self.local).scan())
        return builder.build_model().get_file("Show")

    def test_folder_missing_one_of_two_such_files_is_not_downloaded(self):
        self._create(self.remote, "Show/caf%E8.txt", "Show/caf%E9.txt")
        self._create(self.local, "Show/caf%E8.txt")

        show = self._build_show()

        self.assertEqual(ModelFile.State.DEFAULT, show.state)
        states = {child.name: child.state for child in show.get_children()}
        self.assertEqual({r"caf\xe8.txt": ModelFile.State.DOWNLOADED, r"caf\xe9.txt": ModelFile.State.DEFAULT}, states)

    def test_folder_missing_a_file_in_one_of_two_such_subfolders_is_not_downloaded(self):
        self._create(self.remote, "Show/s%E8/a", "Show/s%E9/a")
        self._create(self.local, "Show/s%E8/a")
        self.assertEqual(ModelFile.State.DEFAULT, self._build_show().state)

    def test_folder_with_both_files_is_downloaded(self):
        for root in (self.remote, self.local):
            self._create(root, "Show/caf%E8.txt", "Show/caf%E9.txt", "Show/caf%C3%A9.txt")
        show = self._build_show()
        self.assertEqual(ModelFile.State.DOWNLOADED, show.state)
        self.assertEqual({r"caf\xe8.txt", r"caf\xe9.txt", "café.txt"}, {c.name for c in show.get_children()})

    def test_such_top_level_names_are_separate_rows(self):
        self._create(self.remote, "caf%E8.txt", "caf%E9.txt")
        builder = ModelBuilder()
        builder.set_remote_files(self._scan_remote())
        self.assertEqual({r"caf\xe8.txt", r"caf\xe9.txt"}, set(builder.build_model().get_file_names()))
