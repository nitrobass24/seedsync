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

from controller.extract import Extract, ExtractDispatch, ExtractRequest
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
# Before RAR 3.0 the first volume had no flag for that: header made from the one above
RAR2_PART_1 = bytes.fromhex("526172211a0700f1fb7301000d00000000000000dc9d7462902e00aa8f0100e0")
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
            ("no_members.tar", self._empty_tar()),
            ("disc.iso", bytes(32_768) + b"\x01CD001\x01" + bytes(2_041)),
        ):
            with self.subTest(name):
                self.assertFalse(Extract.is_archive(self._write(name, content)))

    def test_tar_that_starts_with_an_empty_name_is_extracted(self):
        # A 100 character folder name goes in the prefix field, and leaves the name field at the start empty
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            folder = tarfile.TarInfo("a" * 100 + "/")
            folder.type = tarfile.DIRTYPE
            tar.addfile(folder)
            payload = tarfile.TarInfo("payload.txt")
            payload.size = 7
            tar.addfile(payload, io.BytesIO(b"payload"))
        content = buffer.getvalue()
        self.assertEqual(bytes(100), content[:100])
        self.assertTrue(Extract.is_archive(self._write("a.tar", content)))

        archive = self._write("b.tar.gz", gzip.compress(content))
        out_dir = os.path.join(self.dir, "out")

        def fake_7z(archive_path: str, out_dir_path: str):
            name, data = ("b.tar", content) if archive_path == archive else ("payload.txt", b"payload")
            with open(os.path.join(out_dir_path, name), "wb") as f:
                f.write(data)

        with patch.object(Extract, "_run_7z", side_effect=fake_7z):
            Extract.extract_archive(archive, out_dir)
        self.assertEqual(["payload.txt"], os.listdir(out_dir))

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

    def _start_dispatch(self) -> tuple[ExtractDispatch, MagicMock, threading.Semaphore]:
        """Returns a running dispatch, its listener, and a semaphore released for each result."""
        results = threading.Semaphore(0)
        listener = MagicMock()
        listener.extract_completed.side_effect = lambda *_: results.release()
        listener.extract_failed.side_effect = lambda *_: results.release()
        dispatch = ExtractDispatch()
        dispatch.add_listener(listener)
        dispatch.start()
        self.addCleanup(dispatch.stop)
        return dispatch, listener, results

    @timeout_decorator.timeout(10)
    def test_later_part_waits_for_its_turn_and_then_fails(self):
        # Extracting it would overwrite the good output of the first part with a damaged copy (#1017).
        # It waits, as its pending extraction keeps it in staging, where the first part needs it
        self._write("blocker.zip", b"PK\x03\x04")
        self._write("movie.part2.rar", RAR5_PART_2)
        running, finish = threading.Event(), threading.Event()
        self.addCleanup(finish.set)

        def fake_extract(archive_path: str, out_dir_path: str):
            running.set()
            finish.wait(5)

        with patch.object(Extract, "extract_archive", side_effect=fake_extract) as extract_archive:
            dispatch, listener, results = self._start_dispatch()
            dispatch.extract(self._request("blocker.zip"))
            self.assertTrue(running.wait(5))
            dispatch.extract(self._request("movie.part2.rar"))
            self.assertEqual(["blocker.zip", "movie.part2.rar"], [status.name for status in dispatch.status()])
            listener.extract_failed.assert_not_called()
            finish.set()
            self.assertTrue(results.acquire(timeout=5) and results.acquire(timeout=5))
        listener.extract_completed.assert_called_once_with("blocker.zip", False, None)
        listener.extract_failed.assert_called_once_with("movie.part2.rar", False, None)
        extract_archive.assert_called_once()

    @timeout_decorator.timeout(20)
    def test_later_parts_are_refused_whatever_their_name(self):
        files = {
            "a.part2.rar": RAR5_PART_2,
            "b.part03.rar": RAR5_PART_3,
            "c-part2.rar": RAR5_PART_2,
            "d_part2.rar": RAR5_PART_2,
            "part2.rar": RAR5_PART_2,
            "e.vol2.rar": RAR5_PART_2,
            "F.PART2.RAR": RAR4_PART_2,
            "g-part2.rar": RAR4_PART_2,
            "h.vol2.rar": RAR4_PART_2,
            "i.r00": RAR4_R00,
        }
        self.assertEqual(([], list(files)), self._results(files))

    @timeout_decorator.timeout(10)
    def test_later_part_does_not_refuse_its_folder(self):
        later_part = self._write("folder/a.part2.rar", RAR5_PART_2)
        archive = self._write("folder/b.zip", b"PK\x03\x04")
        with patch.object(Extract, "extract_archive") as extract_archive:
            dispatch, listener, results = self._start_dispatch()
            dispatch.extract(self._request("folder", ("a.part2.rar", "b.zip")))
            self.assertTrue(results.acquire(timeout=5))
        listener.extract_completed.assert_called_once_with("folder", True, None)
        self.assertEqual(
            [later_part, archive], [call.kwargs["archive_path"] for call in extract_archive.call_args_list]
        )

    @timeout_decorator.timeout(10)
    def test_part_that_disappears_is_a_failed_extraction(self):
        dispatch, listener, results = self._start_dispatch()
        with patch.object(Extract, "is_archive", return_value=True):  # it was there a moment ago
            dispatch.extract(self._request("gone.part2.rar"))
        self.assertTrue(results.acquire(timeout=5))
        listener.extract_failed.assert_called_once_with("gone.part2.rar", False, None)

    def _results(self, files: dict[str, bytes]) -> tuple[list[str], list[str]]:
        """Extracts each file as an item of its own. Returns those given to 7z, and those refused."""
        for name, content in files.items():
            self._write(name, content)
        with patch.object(Extract, "extract_archive") as extract_archive:
            dispatch, listener, results = self._start_dispatch()
            for name in files:
                dispatch.extract(self._request(name))
            for name in files:
                self.assertTrue(results.acquire(timeout=5), name)
        return (
            [os.path.basename(call.kwargs["archive_path"]) for call in extract_archive.call_args_list],
            [call.args[0] for call in listener.extract_failed.call_args_list],
        )

    @timeout_decorator.timeout(20)
    def test_archives_that_can_be_extracted_are_extracted(self):
        files = {
            "a.part1.rar": RAR5_PART_1,
            "b.part01.rar": RAR5_PART_1,
            "c.part1.rar": RAR4_PART_1,
            "d.rar": RAR4_OLD_NAMES_PART_1,  # next to d.r00
            "Dune.Part1.rar": RAR2_PART_1,  # next to Dune.Part1.r00
            "e.rar": RAR5_SINGLE,
            # Complete archives that only look like a later part
            "Dune.Part2.rar": RAR5_SINGLE,
            "Dune4.Part2.rar": RAR4_SINGLE,
            "Dune.Part3.rar": RAR4_OLD_NAMES_PART_1,  # next to Dune.Part3.r00
            # Cut off in its header: left to 7z to report
            "cut.part2.rar": RAR5_PART_2[:13],
            "f.zip": b"PK\x03\x04",
            "g.7z": b"7z\xbc\xaf\x27\x1c",
            "h.7z.001": b"7z\xbc\xaf\x27\x1c",
            "i.zip.001": b"PK\x03\x04",
            "j.tar": self._tar("w"),
            "k.tar.gz": self._tar("w:gz"),
            "l.tgz": self._tar("w:gz"),
            "m.tar.bz2": self._tar("w:bz2"),
            "n.tar.xz": self._tar("w:xz"),
            "o.gz": gzip.compress(b"data"),
            "p.bz2": bz2.compress(b"data"),
            "q.xz": lzma.compress(b"data"),
        }
        self.assertEqual((list(files), []), self._results(files))

    @staticmethod
    def _empty_tar() -> bytes:
        buffer = io.BytesIO()
        tarfile.open(fileobj=buffer, mode="w").close()
        return buffer.getvalue()

    @staticmethod
    def _tar(mode: str) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode=mode) as tar:
            tar.addfile(tarfile.TarInfo("file"))
        return buffer.getvalue()
