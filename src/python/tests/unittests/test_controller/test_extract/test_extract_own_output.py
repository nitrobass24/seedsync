"""Extraction touches only its own output (#1000, #1001). Real 7z on real files."""

import bz2
import errno
import lzma
import os
import shutil
import struct
import tempfile
import unittest
import zlib
from typing import override
from unittest.mock import patch

from controller.extract import Extract, ExtractError

DATA = b"extracted data\n"


def gzip_bytes(stored_name: bytes) -> bytes:
    """A .gz with any stored name; the gzip module would reduce it to a base name."""
    deflate = zlib.compressobj(wbits=-15)
    body = deflate.compress(DATA) + deflate.flush()
    header = b"\x1f\x8b\x08\x08" + bytes(6) + stored_name + b"\0"
    return header + body + struct.pack("<II", zlib.crc32(DATA), len(DATA))


@unittest.skipUnless(shutil.which("7z"), "needs 7z")
class TestExtractOwnOutput(unittest.TestCase):
    @override
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="test_extract_own_output_")
        self.addCleanup(shutil.rmtree, self.root)
        self.out = os.path.join(self.root, "out")
        os.mkdir(self.out)

    def write(self, path: str, content: bytes = b"mine") -> str:
        full_path = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full_path), exist_ok=True)
        with open(full_path, "wb") as f:
            f.write(content)
        return full_path

    def tree(self) -> dict[str, bytes | str]:
        """Every file (content) and link (-> target) under the root, without the archives."""
        found: dict[str, bytes | str] = {}
        for folder, dirs, files in os.walk(self.root):
            for name in dirs + files:
                path = os.path.join(folder, name)
                key = os.path.relpath(path, self.root)
                if os.path.islink(path):
                    found[key] = "-> " + os.readlink(path)
                elif os.path.isfile(path) and not key.startswith("archives/"):
                    with open(path, "rb") as f:
                        found[key] = f.read()
        return found

    def test_folder_with_the_name_of_the_unpacked_file_is_kept(self):
        for archive, content in {
            "notes.gz": gzip_bytes(b"Movies"),
            "Movies.bz2": bz2.compress(DATA),
            "Movies.xz": lzma.compress(DATA),
        }.items():
            with self.subTest(archive):
                out = os.path.join(self.out, archive)
                episode = self.write(f"out/{archive}/Movies/S1/ep.mkv")
                with self.assertRaisesRegex(ExtractError, "Movies"):
                    Extract.extract_archive(self.write("archives/" + archive, content), out)
                self.assertTrue(os.path.isfile(episode))
                self.assertEqual(["Movies"], os.listdir(out))

    def test_file_with_the_name_of_an_unpacked_folder_is_kept(self):
        """7z turns the stored name "Movies/x" into a folder; it refuses this clash for a zip or tar."""
        self.write("out/Movies")
        with self.assertRaisesRegex(ExtractError, "Movies"):
            Extract.extract_archive(self.write("archives/a.gz", gzip_bytes(b"Movies/x")), self.out)
        self.assertEqual({"out/Movies": b"mine"}, self.tree())

    def test_link_to_a_folder_with_the_name_of_the_unpacked_file_is_kept(self):
        self.write("elsewhere/ep.mkv")
        os.symlink("../elsewhere", os.path.join(self.out, "Movies"))
        with self.assertRaisesRegex(ExtractError, "Movies"):
            Extract.extract_archive(self.write("archives/a.gz", gzip_bytes(b"Movies")), self.out)
        self.assertEqual({"out/Movies": "-> ../elsewhere", "elsewhere/ep.mkv": b"mine"}, self.tree())

    def test_stored_name_cannot_leave_the_output_folder(self):
        for stored_name, unpacked in {
            b"../victim": "victim",
            b"../../out/../victim": "out/victim",
            os.fsencode(self.root) + b"/victim": self.root[1:] + "/victim",
            b"..": "_",
            b"sub/victim": "sub/victim",
        }.items():
            with self.subTest(stored_name):
                self.write("victim")
                self.write("out/keep/victim")
                Extract.extract_archive(self.write("archives/a.gz", gzip_bytes(stored_name)), self.out)
                self.assertEqual({"victim": b"mine", "out/keep/victim": b"mine", "out/" + unpacked: DATA}, self.tree())
                shutil.rmtree(self.out)

    def test_extracting_again_replaces_the_unpacked_file(self):
        self.write("out/movie.mkv", b"old")
        Extract.extract_archive(self.write("archives/a.gz", gzip_bytes(b"movie.mkv")), self.out)
        self.assertEqual({"out/movie.mkv": DATA}, self.tree())

    def test_existing_file_is_kept_when_the_unpacked_one_cannot_be_moved_in(self):
        self.write("out/movie.mkv")
        full = OSError(errno.ENOSPC, "No space left on device")
        with patch("os.replace", side_effect=full), patch("shutil.move", side_effect=full):
            with self.assertRaisesRegex(ExtractError, "No space left on device"):
                Extract.extract_archive(self.write("archives/a.gz", gzip_bytes(b"movie.mkv")), self.out)
        self.assertEqual({"out/movie.mkv": b"mine"}, self.tree())
