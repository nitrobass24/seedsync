"""Extraction touches only its own output (#1000, #1001). Real 7z on real files."""

import base64
import bz2
import errno
import io
import lzma
import os
import shutil
import struct
import tarfile
import tempfile
import threading
import unittest
import zipfile
import zlib
from typing import override
from unittest.mock import MagicMock, call, patch

from controller.extract import Extract, ExtractDispatch, ExtractError, ExtractRequest
from model import ModelFile

DATA = b"extracted data\n"

# Made with: rar a -m0 -ma5 -v1200b movie.rar movie.mkv, where movie.mkv is DATA 200 times. Each part: zlib, base 85.
RAR_PARTS = (
    b"c-jj}EK-zWXJp8IsG-iy$jZ*h#>m*v(7=$9Zk?*mB+NaTgJp;Kl4hp7K-LQl42+z)`DK}@db!zUT+G7DILxyj2;62%ttcr<OfE@HQAkNFN#q*kj&eu2Bb(dp9;n95%EHJ%Z2$m9Oq5&",
    b"c-jj}EK-zWXJlA;=*TG^MpkxaMm9#qhK2?P`{fs&t20S+PvT(NA-<%U>5#|QqYVs<oVodBnW=iY*=1bJ!pk_!vmXfDW=l~>Ni0d^O06g<N=z<E9p#R4N4X=K+wC5x#>~pX$UtoX0NJIM=>",
    b"c-jj}EK-zWXJqg?>g~eA$jZ*l#Ky?j(9poJt1iMqor#-!GCRu-@g>bnb&d168yFZlbMwnGQ}uGQ%ea_@mvNY9KM=UhmReC#l$czSnxc@BSdz#!${pp7atD?xTOJn3%*w(50Izyw7y",
)


def gzip_bytes(stored_name: bytes) -> bytes:
    """A .gz with any stored name; the gzip module would reduce it to a base name."""
    deflate = zlib.compressobj(wbits=-15)
    body = deflate.compress(DATA) + deflate.flush()
    header = b"\x1f\x8b\x08\x08" + bytes(6) + stored_name + b"\0"
    return header + body + struct.pack("<II", zlib.crc32(DATA), len(DATA))


def zip_bytes(files: dict[str, bytes], links: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, target in links.items():
            info = zipfile.ZipInfo(name)
            info.create_system = 3  # Unix, so that the mode below counts
            info.external_attr = 0o120777 << 16
            archive.writestr(info, target)
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def tar_bytes(files: dict[str, bytes], links: dict[str, str], mode: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as archive:
        for name, target in links.items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            archive.addfile(info)
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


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

    def dispatch(self, request: ExtractRequest) -> MagicMock:
        """Run one request through the real worker; returns the listener it reported to."""
        listener, done = MagicMock(), threading.Event()
        listener.extract_completed.side_effect = listener.extract_failed.side_effect = lambda *_: done.set()
        dispatch = ExtractDispatch()
        dispatch.add_listener(listener)
        dispatch.extract(request)
        dispatch.start()
        self.addCleanup(dispatch.stop)
        self.assertTrue(done.wait(20))
        return listener

    def test_links_the_extraction_did_not_create_are_kept(self):
        """The output folder is shared: the local folder, the Extract Path or the staging folder."""
        in_folder = ModelFile("Top", True)
        in_folder.add_child(ModelFile("movie.zip", False))
        single = ModelFile("movie.zip", False)
        for file in (single, in_folder.get_children()[0]):
            file.local_size = 100
        # Where the archive is, where its output goes, and the staging folder when that is on
        for archive_in, out, staging in (
            ("local", "local", None),
            ("local", "extract", None),
            ("staging", "staging", "staging"),
            ("local", "local", "staging"),
            ("local", "extract", "staging"),
        ):
            for file, folder in ((single, ""), (in_folder, "Top/")):
                with self.subTest(archive_in=archive_in, out=out, staging=staging, item=file.name):
                    before: dict[str, bytes | str] = {}
                    for shared in ("local", "extract", "staging"):
                        shutil.rmtree(os.path.join(self.root, shared), ignore_errors=True)
                        self.write(f"{shared}/Other/ep.mkv")
                        self.write(f"{shared}/{folder}keep")
                        before |= {f"{shared}/Other/ep.mkv": b"mine", f"{shared}/{folder}keep": b"mine"}
                        for link, target in {
                            "tv": "/etc",
                            "broken": "nowhere",
                            "Other/link": "ep.mkv",
                            folder + "own": "keep",
                        }.items():
                            os.symlink(target, os.path.join(self.root, shared, link))
                            before[f"{shared}/{link}"] = "-> " + target
                    archive = self.write(f"{archive_in}/{folder}movie.zip", zip_bytes({"movie.mkv": DATA}, {}))

                    listener = self.dispatch(
                        ExtractRequest(
                            model_file=file,
                            local_path=os.path.join(self.root, staging or "local"),
                            out_dir_path=os.path.join(self.root, staging or out),
                            local_path_fallback=os.path.join(self.root, "local") if staging else None,
                            out_dir_path_fallback=os.path.join(self.root, out) if staging else None,
                        )
                    )

                    listener.extract_completed.assert_called_once()
                    os.remove(archive)
                    self.assertEqual(before | {f"{out}/{folder}movie.mkv": DATA}, self.tree())

    def test_link_in_an_archive_is_not_created_or_followed(self):
        outside = os.path.join(self.root, "outside")
        for target in ("../outside", outside, "inside"):
            files, links = {"good.mkv": DATA, "link/victim": DATA}, {"link": target, "other": "good.mkv"}
            for archive, content in {
                "a.zip": zip_bytes(files, links),
                "a.tar": tar_bytes(files, links, "w"),
                "a.tar.gz": tar_bytes(files, links, "w:gz"),
            }.items():
                with self.subTest(target=target, archive=archive):
                    self.write("outside/victim")
                    self.write("out/inside/victim")
                    os.symlink(outside, os.path.join(self.out, "own"))
                    Extract.extract_archive(self.write("archives/" + archive, content), self.out)
                    self.assertEqual(
                        {
                            "outside/victim": b"mine",
                            "out/inside/victim": b"mine",
                            "out/own": "-> " + outside,
                            "out/good.mkv": DATA,
                            "out/link/victim": DATA,
                        },
                        self.tree(),
                    )
                shutil.rmtree(self.out)

    def test_failed_extraction_leaves_no_link_for_the_next_one(self):
        """An archive that fails halfway must not leave a link that the next archive writes through."""
        self.write("out/folder/keep")
        bad = tar_bytes({"folder": DATA}, {"link": "good.mkv"}, "w")  # a file over a folder: 7z refuses
        with self.assertRaises(ExtractError):
            Extract.extract_archive(self.write("archives/bad.tar", bad), self.out)
        self.assertEqual({"out/folder/keep": b"mine"}, self.tree())

    def test_archive_that_fails_does_not_stop_the_others_in_its_folder(self):
        for failing, content in {
            "Subs.gz": gzip_bytes(b"Subs"),  # the folder Subs is in the way
            "damaged.zip": zip_bytes({"lost.mkv": DATA}, {})[:40],
        }.items():
            with self.subTest(failing):
                item = ModelFile("Top", True)
                for name, archive in {
                    "before.zip": zip_bytes({"before.mkv": DATA}, {}),
                    failing: content,
                    "movie.zip": zip_bytes({"movie.mkv": DATA}, {}),
                }.items():
                    self.write("out/Top/" + name, archive)
                    child = ModelFile(name, False)
                    child.local_size = len(archive)
                    item.add_child(child)
                self.write("out/Top/Subs/en.srt")

                with self.assertLogs("ExtractDispatch", "ERROR") as logs:
                    listener = self.dispatch(ExtractRequest(item, self.out, self.out))

                self.assertEqual([call.extract_failed("Top", True, None)], listener.mock_calls)
                self.assertEqual(1, len(logs.output))
                self.assertIn(failing, logs.output[0])
                found = self.tree()
                self.assertEqual(
                    [DATA, DATA, b"mine"],
                    [found.get("out/Top/" + name) for name in ("before.mkv", "movie.mkv", "Subs/en.srt")],
                )
                shutil.rmtree(self.out)

    def test_extracting_again_with_a_folder_in_the_stored_name(self):
        self.write("out/sub/deep/x", b"old")
        self.write("out/sub/deep/keep")
        Extract.extract_archive(self.write("archives/a.gz", gzip_bytes(b"sub/deep/x")), self.out)
        self.assertEqual({"out/sub/deep/x": DATA, "out/sub/deep/keep": b"mine"}, self.tree())

    def test_stored_name_is_not_written_through_a_link(self):
        self.write("elsewhere/x")
        self.write("out/sub/keep")
        for link, stored_name in {"out/tv": b"tv/x", "out/sub/tv": b"sub/tv/x"}.items():
            os.symlink(os.path.join(self.root, "elsewhere"), os.path.join(self.root, link))
            before = self.tree()
            with self.subTest(stored_name), self.assertRaisesRegex(ExtractError, "link is in the way"):
                Extract.extract_archive(self.write("archives/a.gz", gzip_bytes(stored_name)), self.out)
            self.assertEqual(before, self.tree())

    def extract_rar_parts(self, *numbers: int) -> tuple[list, int]:
        """Extract a folder with these parts of the set; returns what the listener got and the number of 7z runs."""
        item = ModelFile("Top", True)
        for number in numbers:
            part = zlib.decompress(base64.b85decode(RAR_PARTS[number - 1]))
            self.write(f"out/Top/movie.part{number}.rar", part)
            child = ModelFile(f"movie.part{number}.rar", False)
            child.local_size = len(part)
            item.add_child(child)
        with patch.object(Extract, "extract_archive", side_effect=Extract.extract_archive) as extract:
            listener = self.dispatch(ExtractRequest(item, self.out, self.out))
        return listener.mock_calls, extract.call_count

    def test_multi_part_rar_is_extracted_once(self):
        for order in ((1, 2, 3), (3, 1, 2)):
            with self.subTest(order=order):
                self.assertEqual(([call.extract_completed("Top", True, None)], 1), self.extract_rar_parts(*order))
                self.assertEqual(DATA * 200, self.tree()["out/Top/movie.mkv"])
                shutil.rmtree(self.out)

    def test_multi_part_rar_without_its_first_part_fails_after_one_try(self):
        self.assertEqual(([call.extract_failed("Top", True, None)], 1), self.extract_rar_parts(2, 3))
