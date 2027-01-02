# Copyright 2017, Inderpreet Singh, All rights reserved.

import os
import subprocess
import tarfile

from common import AppError


class ExtractError(AppError):
    """
    Indicates an extraction error
    """

    pass


# Magic byte signatures for archive formats.
# All formats are extracted via 7z; signatures are used for fast detection only.
_ARCHIVE_SIGNATURES = [
    (b"\x52\x61\x72\x21\x1a\x07\x01\x00", "RAR5"),  # RAR5 (8 bytes, check before RAR4)
    (b"\x52\x61\x72\x21\x1a\x07\x00", "RAR4"),  # RAR4 (7 bytes)
    (b"\x50\x4b\x03\x04", "ZIP"),  # ZIP (4 bytes; also covers .zipx variant)
    (b"\x37\x7a\xbc\xaf\x27\x1c", "7Z"),  # 7Z (6 bytes)
    (b"\xfd\x37\x7a\x58\x5a\x00", "XZ"),  # XZ (6 bytes)
    (b"\x42\x5a\x68", "BZIP2"),  # BZIP2 (3 bytes)
    (b"\x1f\x8b", "GZIP"),  # GZIP (2 bytes)
]


def is_later_rar_part(archive_path: str) -> bool:
    """
    True for the second or a later file of a RAR set. 7z reads these itself when it extracts
    the first one; on their own they give a damaged copy of the same output.
    The header decides, as a complete archive can be named "Dune.Part2.rar" too.
    """
    try:
        with open(archive_path, "rb") as f:
            header = f.read(64)
    except OSError:  # left to the extraction to report
        return False
    if header.startswith(b"Rar!\x1a\x07\x00"):  # RAR4
        flags = int.from_bytes(header[10:12], "little")
        # Part of a set, and not marked as its first. RAR before 3.0 didn't mark that one, so an
        # x.rar only counts if the set has x.part2.rar names (0x10), and not x.r00 names
        return flags & 0x0101 == 0x0001 and (bool(flags & 0x10) or not archive_path.lower().endswith(".rar"))
    if not header.startswith(b"Rar!\x1a\x07\x01\x00"):
        return False
    # RAR5: numbers of 7 bits per byte, lowest first, with the high bit set on all but the last byte
    numbers: list[int] = []
    value = shift = 0
    for byte in header[12:]:
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            numbers.append(value)
            value = shift = 0
    # Header size, header type, header flags, size of the extra area if flag 1 is set, archive flags
    if len(numbers) < 5 or numbers[1] != 1:  # cut off or encrypted
        return False
    archive_flags = numbers[3 + (numbers[2] & 1)]
    return bool(archive_flags & 2)  # has a part number, which the first one doesn't


class Extract:
    """
    Utility to extract archive files.
    All extraction is performed via 7z (built from source with RAR codec).
    """

    _7Z_TIMEOUT_SECS = 3600

    @staticmethod
    def _format_7z_error(result: subprocess.CompletedProcess[str], prefix: str) -> str:
        """Format a 7z failure message with both stderr and stdout details."""
        details = result.stderr.strip()
        if result.stdout.strip():
            stdout_lines = result.stdout.strip().splitlines()
            stdout_tail = "\n".join(stdout_lines[-20:])
            details = f"{details}\n--- stdout (last 20 lines) ---\n{stdout_tail}"
        return f"{prefix} (exit {result.returncode}): {details}"

    @staticmethod
    def _detect_format(archive_path: str) -> str | None:
        """
        Detect archive format using magic bytes.
        Returns format name or None if unrecognized.
        """
        try:
            with open(archive_path, "rb") as f:
                header = f.read(8)
            for signature, name in _ARCHIVE_SIGNATURES:
                if header[: len(signature)] == signature:
                    return name
            # tarfile takes zeros, as at the start of an ISO image, for an empty tar. A real one starts with a file name
            if not any(header):
                return None
        except OSError:
            return None
        # Also check if it's a plain tar (no magic bytes in _ARCHIVE_SIGNATURES)
        try:
            with tarfile.open(archive_path):
                return "TAR"
        except (tarfile.TarError, OSError):
            pass
        return None

    @staticmethod
    def is_archive(archive_path: str) -> bool:
        if not os.path.isfile(archive_path):
            return False
        return Extract._detect_format(archive_path) is not None

    @staticmethod
    def is_archive_fast(archive_path: str) -> bool:
        """
        Fast version of is_archive that only looks at file extension.
        May return false negatives.
        """
        file_ext = os.path.splitext(os.path.basename(archive_path))[1]
        if file_ext:
            file_ext = file_ext[1:]  # remove the dot
            # noinspection SpellCheckingInspection
            return file_ext in ["7z", "bz2", "gz", "xz", "rar", "tar", "tgz", "tbz2", "zip", "zipx"]
        return False

    @staticmethod
    def extract_archive(archive_path: str, out_dir_path: str):
        """
        Extract an archive using 7z.
        Supports all formats handled by 7z: zip, rar, 7z, tar, gz, bz2, xz, and more.
        """
        if not os.path.isfile(archive_path):
            raise ExtractError(f"Path is not a valid archive: {archive_path}")

        fmt = Extract._detect_format(archive_path)
        if fmt is None:
            raise ExtractError(f"Path is not a valid archive: {archive_path}")

        try:
            if not os.path.exists(out_dir_path):
                os.makedirs(out_dir_path)

            # For .tar.gz, .tar.bz2, .tar.xz — 7z extracts the outer compression
            # to get the .tar, then we need a second pass to extract the tar contents.
            # Detect this by checking if the inner content is a tar.
            if fmt in ("GZIP", "BZIP2", "XZ"):
                # Two-pass extraction: decompress → extract tar (if applicable)
                Extract._extract_compressed_archive(archive_path, out_dir_path)
            else:
                Extract._run_7z(archive_path, out_dir_path)

        except ExtractError:
            raise
        except FileNotFoundError as e:
            raise ExtractError(str(e)) from e

        # Post-extraction path validation: ensure nothing escaped the output directory
        real_out_dir = os.path.realpath(out_dir_path)
        for dirpath, dirnames, filenames in os.walk(real_out_dir):
            for name in filenames + dirnames:
                full_path = os.path.realpath(os.path.join(dirpath, name))
                if os.path.islink(os.path.join(dirpath, name)):
                    os.remove(os.path.join(dirpath, name))
                    continue
                try:
                    common = os.path.commonpath([real_out_dir, full_path])
                except ValueError:
                    common = None
                if common != real_out_dir:
                    raise ExtractError(
                        f"Zip-slip detected: extracted path '{full_path}' escapes target directory '{real_out_dir}'"
                    )

    @staticmethod
    def _run_7z(archive_path: str, out_dir_path: str):
        """Run 7z extraction with standard options."""
        try:
            result = subprocess.run(
                ["7z", "x", "-o" + out_dir_path, "-y", "-aoa", "--", archive_path],
                capture_output=True,
                text=True,
                timeout=Extract._7Z_TIMEOUT_SECS,
            )
        except subprocess.TimeoutExpired:
            raise ExtractError(f"7z timed out after {Extract._7Z_TIMEOUT_SECS}s: {archive_path}") from None
        except FileNotFoundError as e:
            raise ExtractError("7z binary not found; cannot extract archive") from e

        if result.returncode != 0:
            raise ExtractError(Extract._format_7z_error(result, "7z failed"))

    @staticmethod
    def _extract_compressed_archive(archive_path: str, out_dir_path: str):
        """
        Handle .tar.gz, .tar.bz2, .tar.xz and plain .gz, .bz2, .xz files.
        First pass decompresses to a temp location; if the result is a tar,
        second pass extracts the tar. Otherwise moves the decompressed file.
        """
        import shutil
        import tempfile

        # Decompress to a temp directory first
        with tempfile.TemporaryDirectory(prefix="seedsync_extract_", dir=out_dir_path) as tmp_dir:
            Extract._run_7z(archive_path, tmp_dir)

            # Check what we got
            extracted = os.listdir(tmp_dir)
            if len(extracted) == 1:
                inner_path = os.path.join(tmp_dir, extracted[0])
                # If the inner file is a tar, extract it
                if os.path.isfile(inner_path) and Extract._detect_format(inner_path) == "TAR":
                    Extract._run_7z(inner_path, out_dir_path)
                    return

            # Not a tar inside — move everything to the output directory
            for item in extracted:
                src = os.path.join(tmp_dir, item)
                dst = os.path.join(out_dir_path, item)
                if os.path.exists(dst):
                    if os.path.isdir(dst):
                        shutil.rmtree(dst)
                    else:
                        os.remove(dst)
                shutil.move(src, dst)
