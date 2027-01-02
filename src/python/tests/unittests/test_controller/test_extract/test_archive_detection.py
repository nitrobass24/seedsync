# What counts as an archive, tested on real files. 7z itself is not run here.

import bz2
import gzip
import io
import lzma
import os
import shutil
import tarfile
import tempfile
import threading
import unittest
from typing import override
from unittest.mock import MagicMock, patch

import timeout_decorator

from controller.extract import Extract, ExtractDispatch, ExtractDispatchError, ExtractRequest
from model import ModelFile

# The first 32 bytes of files made by rar 7.01 (RAR5) and rar 6.23 -ma4 (RAR4)
RAR5_SINGLE = bytes.fromhex("526172211a07010056fb98150c010508000701019fa892800002169843290203")
RAR5_PART_1 = bytes.fromhex("526172211a070100c177f00e0c010508010701019d9f868000f62a4cfe290213")
RAR5_PART_2 = bytes.fromhex("526172211a0701002ed59b100d01050803010701019d9f868000e41b76682902")
RAR5_PART_3 = bytes.fromhex("526172211a0701007835eea60d0105080302070101aeef85800079db98d12902")
RAR4_SINGLE = bytes.fromhex("526172211a0700cf907300000d0000000000000047627460902e00e0930400e0")
RAR4_PART_1 = bytes.fromhex("526172211a07005a6e7311010d00000000000000dc9d7462902e00aa8f0100e0")
RAR4_PART_2 = bytes.fromhex("526172211a0700197a7311000d000000000000007c797463902e00aa8f0100e0")
RAR4_OLD_NAMES_PART_1 = bytes.fromhex("526172211a0700b2ef7301010d00000000000000dc9d7462902e00aa8f0100e0")
RAR4_R00 = bytes.fromhex("526172211a0700f1fb7301000d000000000000007c797463902e00aa8f0100e0")


class TestArchiveDetection(unittest.TestCase):
    @override
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="test_archive_detection_")
        self.addCleanup(shutil.rmtree, self.dir)

    def _write(self, name: str, content: bytes) -> str:
        path = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(content)
        return path

    def test_zero_filled_file_is_not_an_archive(self):
        # An ISO image starts with 32 KB of zeros, which tarfile takes for an empty tar (#1011)
        for name, content in (
            ("zeros.bin", bytes(100_000)),
            ("disc.iso", bytes(32_768) + b"\x01CD001\x01" + bytes(2_041)),
        ):
            with self.subTest(name):
                self.assertFalse(Extract.is_archive(self._write(name, content)))

    def test_compressed_iso_gives_the_iso(self):
        iso = bytes(32_768) + b"\x01CD001\x01" + bytes(2_041)
        archive = self._write("disc.iso.gz", gzip.compress(iso))
        out_dir = os.path.join(self.dir, "out")

        def fake_7z(archive_path: str, out_dir_path: str):
            self.assertEqual(archive, archive_path, "the ISO itself must not be unpacked")
            with open(os.path.join(out_dir_path, "disc.iso"), "wb") as f:
                f.write(iso)

        with patch.object(Extract, "_run_7z", side_effect=fake_7z):
            Extract.extract_archive(archive, out_dir)
        self.assertEqual(["disc.iso"], os.listdir(out_dir))

    # Magic bytes, version and dictionary size, then any data
    LZIP = b"LZIP\x01\x0c" + bytes(range(64))

    def test_lzip_is_not_an_archive(self):
        # 7z can't open it (#1012)
        for name in ("movie.mkv.lz", "movie.tar.lz"):
            with self.subTest(name):
                self.assertFalse(Extract.is_archive_fast(name))
                self.assertFalse(Extract.is_archive(self._write(name, self.LZIP)))

    def _request(self, name: str, children: tuple[str, ...] = ()) -> ExtractRequest:
        file = ModelFile(name, bool(children))
        file.local_size = 10
        for child_name in children:
            child = ModelFile(child_name, False)
            child.local_size = 10
            file.add_child(child)
        return ExtractRequest(model_file=file, local_path=self.dir, out_dir_path=os.path.join(self.dir, "out"))

    @timeout_decorator.timeout(10)
    def test_lzip_does_not_fail_its_folder(self):
        self._write("folder/a.lz", self.LZIP)
        archive = self._write("folder/b.zip", b"PK\x03\x04")
        done = threading.Event()
        listener = MagicMock()
        listener.extract_completed.side_effect = lambda *_: done.set()
        dispatch = ExtractDispatch()
        dispatch.add_listener(listener)
        with patch.object(Extract, "extract_archive") as extract_archive:
            dispatch.start()
            self.addCleanup(dispatch.stop)
            dispatch.extract(self._request("folder", ("a.lz", "b.zip")))
            self.assertTrue(done.wait(5))
        self.assertEqual([archive], [call.kwargs["archive_path"] for call in extract_archive.call_args_list])

    def test_later_part_of_a_rar_set_is_refused(self):
        # Extracting it would overwrite the good output of the first part with a damaged copy (#1017)
        for name, content in (
            ("rar5.part2.rar", RAR5_PART_2),
            ("rar5.part03.rar", RAR5_PART_3),
            ("RAR4.PART2.RAR", RAR4_PART_2),
            ("rar4.r00", RAR4_R00),
        ):
            with self.subTest(name):
                self._write(name, content)
                dispatch = ExtractDispatch()
                with self.assertRaises(ExtractDispatchError) as ctx:
                    dispatch.extract(self._request(name))
                self.assertEqual(f"Not the first part of a RAR set: {name}", str(ctx.exception))
                self.assertEqual([], dispatch.status())

    def test_archives_that_can_be_extracted_are_accepted(self):
        for name, content in (
            ("a.part1.rar", RAR5_PART_1),
            ("b.part01.rar", RAR5_PART_1),
            ("c.part1.rar", RAR4_PART_1),
            ("d.rar", RAR4_OLD_NAMES_PART_1),  # next to d.r00
            ("e.rar", RAR5_SINGLE),
            # Complete archives that only look like a later part
            ("Dune.Part2.rar", RAR5_SINGLE),
            ("Dune.Part2.RAR", RAR4_SINGLE),
            ("Dune.Part3.rar", RAR4_OLD_NAMES_PART_1),  # next to Dune.Part3.r00
            # Cut off in its header: left to 7z to report
            ("cut.part2.rar", RAR5_PART_2[:13]),
            ("f.zip", b"PK\x03\x04"),
            ("g.7z", b"7z\xbc\xaf\x27\x1c"),
            ("h.7z.001", b"7z\xbc\xaf\x27\x1c"),
            ("i.zip.001", b"PK\x03\x04"),
            ("j.tar", self._tar("w")),
            ("k.tar.gz", self._tar("w:gz")),
            ("l.tgz", self._tar("w:gz")),
            ("m.tar.bz2", self._tar("w:bz2")),
            ("n.tar.xz", self._tar("w:xz")),
            ("o.gz", gzip.compress(b"data")),
            ("p.bz2", bz2.compress(b"data")),
            ("q.xz", lzma.compress(b"data")),
        ):
            with self.subTest(name):
                self._write(name, content)
                dispatch = ExtractDispatch()
                dispatch.extract(self._request(name))
                self.assertEqual([name], [status.name for status in dispatch.status()])

    @staticmethod
    def _tar(mode: str) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode=mode) as tar:
            tar.addfile(tarfile.TarInfo("file"))
        return buffer.getvalue()
