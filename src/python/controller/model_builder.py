# Copyright 2017, Inderpreet Singh, All rights reserved.

import logging
import math
import os
from collections import deque
from collections.abc import Iterator

from lftp import LftpJobStatus
from model import Model, ModelError, ModelFile, is_nested_name

# my libs
from system import SystemFile

from .extract import Extract, ExtractStatus
from .validate import ValidateStatus


def _complete_files(path: str, local: SystemFile, remote: SystemFile) -> Iterator[tuple[str, int]]:
    """Path and size of the files of `remote`, itself at `path`, that `local` has at
    exactly that size. A larger one isn't known to be complete: it can be part of a
    version the remote has since replaced."""
    if not remote.is_dir:
        if not local.is_dir and local.size == remote.size:
            yield path, local.size
        return
    remote_children = {child.name: child for child in remote.children}
    for child in local.children:
        if child.name in remote_children:
            yield from _complete_files(f"{path}/{child.name}", child, remote_children[child.name])


class ModelBuilder:
    """
    ModelBuilder combines all the difference sources of file system info
    to build a model. These sources include:
      * downloading file system as a Dict[name, SystemFile]
      * local file system as a Dict[name, SystemFile]
      * remote file system as a Dict[name, SystemFile]
      * lftp status as Dict[name, LftpJobStatus]
    """

    def __init__(self, pair_id: str | None = None) -> None:
        self.logger = logging.getLogger("ModelBuilder")
        self.__pair_id = pair_id
        self.__local_files: dict[str, SystemFile] = {}
        self.__active_files: dict[str, SystemFile] = {}
        self.__staged_nested_files: dict[str, SystemFile] = {}
        self.__staged_only_paths: set[str] = set()
        # Roots recorded as downloaded that a local listing had and a later one didn't
        self.__left_local_path: set[str] = set()
        self.__remote_files: dict[str, SystemFile] = {}
        # False until the first remote listing: until then a missing remote
        # size means "not scanned yet", not "deleted remotely". The builder's
        # own copy of PairContext.remote_scan_received, which it can't see.
        self.__remote_listing_received = False
        self.__lftp_statuses: dict[str, LftpJobStatus] = {}
        self.__downloaded_files: set[str] = set()
        self.__extract_statuses: dict[str, ExtractStatus] = {}
        self.__extracted_files: set[str] = set()
        self.__extract_failed_files: set[str] = set()
        self.__validate_statuses: dict[str, ValidateStatus] = {}
        self.__validated_files: set[str] = set()
        self.__corrupt_files: set[str] = set()
        self.__move_failed_files: set[str] = set()
        self.__auto_delete_remote = False
        self.__cached_model: Model | None = None
        self.__smoothed_etas: dict[str, float] = {}

    def set_base_logger(self, base_logger: logging.Logger):
        self.logger = base_logger.getChild("ModelBuilder")

    def set_active_files(self, active_files: list[SystemFile]):
        prev = (self.__active_files, self.__staged_nested_files)
        # A nested name ("Top/Sub/f.bin") is a nested download in staging; it
        # overrides that child's local side, not a top-level entry.
        self.__active_files = {f.name: f for f in active_files if not is_nested_name(f.name)}
        self.__staged_nested_files = {f.name: f for f in active_files if is_nested_name(f.name)}
        # Always invalidate when active files present (sizes change rapidly)
        # Also invalidate when active files change (e.g. files removed after
        # a stopped download is deleted locally)
        if len(active_files) > 0 or (self.__active_files, self.__staged_nested_files) != prev:
            self.__cached_model = None

    def has_staged_nested(self, name: str) -> bool:
        """True if the last active scan found nested download `name` in staging,
        so its row's local side is the staging copy and not local_path's."""
        return name in self.__staged_nested_files

    def staged_only_paths(self) -> frozenset[str]:
        """Full paths of the rows the last build listed only because a nested download
        is in staging: neither the remote nor the root's own local copy has them."""
        return frozenset(self.__staged_only_paths)

    def _is_staged_only(self, path: str) -> bool:
        return any((path + "/").startswith(staged + "/") for staged in self.__staged_only_paths)

    def has_active_root(self, name: str) -> bool:
        """True if the last active scan found top-level `name`, so with staging on
        its row's local side is the staging copy."""
        return name in self.__active_files

    def complete_active_files(self) -> Iterator[tuple[str, int]]:
        """Full path and size of the files the last active scan has at the size the
        remote listing gives. A file that isn't listed remotely is never one of them."""
        for name, local in {**self.__active_files, **self.__staged_nested_files}.items():
            root, *parts = name.split("/")
            remote = self.__remote_files.get(root)
            for part in parts:
                remote = next((child for child in remote.children if child.name == part), None) if remote else None
            if remote is not None:
                yield from _complete_files(name, local, remote)

    def set_local_files(self, local_files: list[SystemFile]):
        prev_local_files = self.__local_files
        self.__local_files = {file.name: file for file in local_files}
        self.__left_local_path |= prev_local_files.keys() & self.__downloaded_files
        self.__left_local_path -= self.__local_files.keys()
        # Invalidate the cache
        if self.__local_files != prev_local_files:
            self.__cached_model = None

    def set_remote_files(self, remote_files: list[SystemFile]):
        prev_remote_files = self.__remote_files
        self.__remote_files = {file.name: file for file in remote_files}
        # Invalidate the cache
        if self.__remote_files != prev_remote_files or not self.__remote_listing_received:
            self.__cached_model = None
        self.__remote_listing_received = True

    def set_lftp_statuses(self, lftp_statuses: list[LftpJobStatus]):
        prev_lftp_statuses = self.__lftp_statuses
        self.__lftp_statuses = {file.name: file for file in lftp_statuses}
        # Invalidate the cache
        if self.__lftp_statuses != prev_lftp_statuses:
            self.__cached_model = None

    def set_downloaded_files(self, downloaded_files: set[str]):
        prev_downloaded_files = self.__downloaded_files
        self.__downloaded_files = downloaded_files
        self.__left_local_path &= downloaded_files  # queuing it again drops the record
        # Invalidate the cache
        if self.__downloaded_files != prev_downloaded_files:
            self.__cached_model = None

    def set_extract_statuses(self, extract_statuses: list[ExtractStatus]):
        prev_extract_statuses = self.__extract_statuses
        self.__extract_statuses = {status.name: status for status in extract_statuses}
        # Invalidate the cache
        if self.__extract_statuses != prev_extract_statuses:
            self.__cached_model = None

    def set_extracted_files(self, extracted_files: set[str]):
        prev_extracted_files = self.__extracted_files
        self.__extracted_files = extracted_files
        # Invalidate the cache
        if self.__extracted_files != prev_extracted_files:
            self.__cached_model = None

    def set_extract_failed_files(self, extract_failed_files: set[str]):
        prev_extract_failed_files = self.__extract_failed_files
        self.__extract_failed_files = extract_failed_files
        # Invalidate the cache
        if self.__extract_failed_files != prev_extract_failed_files:
            self.__cached_model = None

    def set_validate_statuses(self, validate_statuses: list[ValidateStatus]):
        prev_validate_statuses = self.__validate_statuses
        self.__validate_statuses = {status.name: status for status in validate_statuses}
        # Invalidate the cache
        if self.__validate_statuses != prev_validate_statuses:
            self.__cached_model = None

    def set_validated_files(self, validated_files: set[str]):
        prev_validated_files = self.__validated_files
        self.__validated_files = validated_files
        # Invalidate the cache
        if self.__validated_files != prev_validated_files:
            self.__cached_model = None

    def set_corrupt_files(self, corrupt_files: set[str]):
        prev_corrupt_files = self.__corrupt_files
        self.__corrupt_files = corrupt_files
        # Invalidate the cache
        if self.__corrupt_files != prev_corrupt_files:
            self.__cached_model = None

    def set_move_failed_files(self, move_failed_files: set[str]):
        prev_move_failed_files = self.__move_failed_files
        self.__move_failed_files = move_failed_files
        # Invalidate the cache
        if self.__move_failed_files != prev_move_failed_files:
            self.__cached_model = None

    def set_auto_delete_remote(self, enabled: bool):
        if self.__auto_delete_remote != enabled:
            self.__auto_delete_remote = enabled
            self.__cached_model = None

    def clear(self):
        self.__local_files.clear()
        self.__active_files.clear()
        self.__staged_nested_files.clear()
        self.__staged_only_paths.clear()
        self.__left_local_path.clear()
        self.__remote_files.clear()
        self.__remote_listing_received = False
        self.__lftp_statuses.clear()
        self.__downloaded_files.clear()
        self.__extract_statuses.clear()
        self.__extracted_files.clear()
        self.__extract_failed_files.clear()
        self.__validate_statuses.clear()
        self.__validated_files.clear()
        self.__corrupt_files.clear()
        self.__move_failed_files.clear()
        self.__auto_delete_remote = False
        self.__cached_model = None
        self.__smoothed_etas.clear()

    def has_changes(self) -> bool:
        """
        Returns true is model has changes and requires rebuild
        :return:
        """
        return self.__cached_model is None

    def build_model(self) -> Model:
        if self.__cached_model is not None:
            return self.__cached_model

        model = Model()
        _dummy = logging.getLogger("dummy")
        _dummy.propagate = False
        model.set_base_logger(_dummy)  # ignore the logs for this temp model
        effective_local = {**self.__local_files, **self.__active_files}

        # Lftp job names are either a bare top-level name, or a nested file's
        # full_path (e.g. "TopDir/file.rar") for a standalone job queued on a
        # single file/folder inside an already-tracked directory. Nested
        # statuses don't correspond to their own top-level entry - they get
        # routed to the matching child in _build_children once the tree for
        # their top-level ancestor is built. Split regardless of the
        # nested-navigation toggle: a nested job still running after the
        # toggle is turned off must not show up as a phantom top-level entry.
        top_level_statuses = {n: s for n, s in self.__lftp_statuses.items() if not is_nested_name(n)}
        nested_statuses = {n: s for n, s in self.__lftp_statuses.items() if is_nested_name(n)}

        # Roots that only staging has, to hold nested downloads. Not before the remote
        # listing, nor for a root recorded as downloaded that may have just moved: once a
        # local scan shows it, its row would turn Downloaded and be reported again.
        # After a restart ModelUpdater drops the record of a root that is gone.
        self.__staged_only_paths = set()
        nested_only_roots: dict[str, SystemFile] = {}
        if self.__remote_listing_received:
            known = effective_local.keys() | self.__remote_files.keys() | top_level_statuses.keys()
            known |= self.__downloaded_files - self.__left_local_path
            nested_only_roots = {n: f for n, f in self._staged_nested_in("").items() if n not in known}
        effective_local.update(nested_only_roots)

        all_file_names: set[str] = set[str]().union(
            effective_local.keys(), self.__remote_files.keys(), top_level_statuses.keys()
        )
        for name in all_file_names:
            remote = self.__remote_files.get(name, None)
            local = effective_local.get(name)
            status = top_level_statuses.get(name)

            if remote is None and local is None and status is None:
                # this should never happen, but just in case
                raise ModelError("Zero sources have a file object")

            # sanity check between the sources
            is_dir = (
                remote.is_dir
                if remote
                else local.is_dir
                if local
                else (status is not None and status.type == LftpJobStatus.Type.MIRROR)
            )
            if (
                (remote and is_dir != remote.is_dir)
                or (local and is_dir != local.is_dir)
                or (status and is_dir != (status.type == LftpJobStatus.Type.MIRROR))
            ):
                raise ModelError("Mismatch in is_dir between sources")

            model_file = ModelFile(name, is_dir, pair_id=self.__pair_id)
            # set the file state
            # for now we only set to Queued or Downloading
            # later after all children are built, we can set to Downloaded after performing a check
            if status:
                model_file.state = (
                    ModelFile.State.QUEUED
                    if status.state == LftpJobStatus.State.QUEUED
                    else ModelFile.State.DOWNLOADING
                )
            # fill the rest
            ModelBuilder._fill_model_file(
                model_file,
                remote,
                local,
                status.total_transfer_state if status and status.state == LftpJobStatus.State.RUNNING else None,
            )
            ModelBuilder._update_extractable_flag(model_file)

            nested_dirs_to_finalize: list[ModelFile] = []
            self._build_children(remote, local, status, model_file, nested_statuses, nested_dirs_to_finalize)
            for nested_dir in nested_dirs_to_finalize:
                self._finalize_nested_dir(nested_dir)

            self._estimate_eta(model_file, name, status)
            # What the record says was downloaded isn't what is in staging: as Downloaded,
            # it would be moved
            incomplete_children = self._check_root_downloaded(model_file) or name in nested_only_roots
            self._determine_state(model_file, incomplete_children)

            model.add_file(model_file)

        # Clean up smoothed ETAs for files no longer in model
        stale = [k for k in self.__smoothed_etas if k not in model.get_file_names()]
        for k in stale:
            del self.__smoothed_etas[k]

        self.__cached_model = model
        return model

    def _staged_nested_in(self, prefix: str) -> dict[str, SystemFile]:
        """What nested downloads put in staging directly under `prefix` ("" or "Top/"),
        by name. A folder that just holds some is sized as what they have there."""
        staged = {n: f for n, f in self.__staged_nested_files.items() if n.startswith(prefix)}
        outermost = {n: f for n, f in staged.items() if not any(n.startswith(other + "/") for other in staged)}
        result: dict[str, SystemFile] = {}
        for name in {n.removeprefix(prefix).split("/", 1)[0] for n in staged}:
            path = prefix + name
            size = sum(f.size for n, f in outermost.items() if n.startswith(path + "/"))
            result[name] = staged.get(path) or SystemFile(name, size, True)
        return result

    def _build_children(
        self,
        remote: SystemFile | None,
        local: SystemFile | None,
        status: LftpJobStatus | None,
        root_model_file: ModelFile,
        nested_statuses: dict[str, LftpJobStatus],
        nested_dirs_to_finalize: list[ModelFile],
    ):
        # Traverse SystemFile children tree in BFS order
        # Store (remote, local, status, model_file) tuple in traversal frontier where remote and local
        # correspond to the same node in both remote and local SystemFile trees, status corresponds
        # to the LFTP status for the entire tree, and model_file corresponds to the generated ModelFile
        # for the pair
        # Note: in this case the frontier contains nodes that have already been process, it is
        #       merely used for traversing children
        frontier: deque[tuple[SystemFile | None, SystemFile | None, LftpJobStatus | None, ModelFile]] = deque()
        if remote or local:
            frontier.append((remote, local, status, root_model_file))
        while frontier:
            _remote, _local, _status, _model_file = frontier.popleft()
            _remote_children: dict[str, SystemFile] = {sf.name: sf for sf in _remote.children} if _remote else {}
            _local_children: dict[str, SystemFile] = {sf.name: sf for sf in _local.children} if _local else {}
            if _model_file.is_dir:
                # Nested downloads whose remote copy is gone may be in neither tree
                for _name, _staged in self._staged_nested_in(_model_file.full_path + "/").items():
                    if _name not in _remote_children and _name not in _local_children:
                        _local_children[_name] = _staged
                        self.__staged_only_paths.add(f"{_model_file.full_path}/{_name}")
            _all_children_names: set[str] = set[str]().union(_remote_children.keys(), _local_children.keys())
            for _child_name in _all_children_names:
                _remote_child = _remote_children.get(_child_name)
                _local_child = self.__staged_nested_files.get(
                    os.path.join(_model_file.full_path, _child_name), _local_children.get(_child_name)
                )
                _is_dir = _remote_child.is_dir if _remote_child else (_local_child.is_dir if _local_child else False)
                # sanity check is_dir
                if (_remote_child and _is_dir != _remote_child.is_dir) or (
                    _local_child and _is_dir != _local_child.is_dir
                ):
                    raise ModelError("Mismatch in is_dir between child sources")
                _child_model_file = ModelFile(_child_name, _is_dir, pair_id=self.__pair_id)

                # add it to the parent right away so we can access the full path
                _model_file.add_child(_child_model_file)

                # find the transfer state (if it exists) corresponding to this child
                # Note: transfer states are in full paths
                # Note2: transfer states don't include root path
                _child_status_path = os.path.join(*(_child_model_file.full_path.split(os.sep)[1:]))
                _child_transfer_state = None
                if _status:
                    _child_transfer_state = next(
                        (ts for n, ts in _status.get_active_file_transfer_states() if n == _child_status_path), None
                    )

                # A standalone job queued directly on this nested file/folder (independent
                # of whether its parent is being mirrored), matched by full_path
                _nested_status = nested_statuses.get(_child_model_file.full_path)
                if _nested_status is not None and _is_dir:
                    nested_dirs_to_finalize.append(_child_model_file)

                _child_model_file.state, _effective_transfer_state = ModelBuilder._determine_child_state(
                    _is_dir, _child_transfer_state, _nested_status, _remote_child, _local_child, root_model_file
                )
                # A nested job whose staging->final move failed. Unlike a root
                # (_determine_state) there's no post-download state to require:
                # the file sits in staging, which the local scan doesn't cover.
                if _child_model_file.full_path in self.__move_failed_files and _child_model_file.state not in (
                    ModelFile.State.QUEUED,
                    ModelFile.State.DOWNLOADING,
                ):
                    _child_model_file.state = ModelFile.State.MOVE_FAILED

                # fill the rest
                ModelBuilder._fill_model_file(_child_model_file, _remote_child, _local_child, _effective_transfer_state)
                # Extracting the root leaves these out, so they don't make it extractable
                if not self._is_staged_only(_child_model_file.full_path):
                    ModelBuilder._update_extractable_flag(_child_model_file)
                # add child to frontier
                frontier.append((_remote_child, _local_child, _status, _child_model_file))

    @staticmethod
    def _determine_child_state(
        is_dir: bool,
        child_transfer_state: LftpJobStatus.TransferState | None,
        nested_status: LftpJobStatus | None,
        remote_child: SystemFile | None,
        local_child: SystemFile | None,
        root_model_file: ModelFile,
    ) -> tuple[ModelFile.State, LftpJobStatus.TransferState | None]:
        """Determine a child's state and effective transfer state.

        First matching criterion below decides state:
          child has its own standalone job: Queued/Downloading (files and dirs)
          child is a directory (no standalone job): Default (rolled up to
            Downloaded/etc. by _finalize_nested_dir once its descendants are final)
          child is active (part of parent's mirror job): Downloading
          child local_size >= remote_size: Downloaded
          remote child exists and root is Queued or Downloading: Queued
          Default
        A standalone job's own transfer state takes priority over the parent
        mirror's per-file state when filling in speed/eta.
        """
        if nested_status is not None:
            state = (
                ModelFile.State.QUEUED
                if nested_status.state == LftpJobStatus.State.QUEUED
                else ModelFile.State.DOWNLOADING
            )
            effective_transfer_state = (
                nested_status.total_transfer_state
                if nested_status.state == LftpJobStatus.State.RUNNING
                else child_transfer_state
            )
            return state, effective_transfer_state
        if is_dir:
            return ModelFile.State.DEFAULT, child_transfer_state
        if child_transfer_state:
            return ModelFile.State.DOWNLOADING, child_transfer_state
        if remote_child and local_child and local_child.size >= remote_child.size:
            return ModelFile.State.DOWNLOADED, child_transfer_state
        if remote_child and root_model_file.state in (ModelFile.State.QUEUED, ModelFile.State.DOWNLOADING):
            return ModelFile.State.QUEUED, child_transfer_state
        return ModelFile.State.DEFAULT, child_transfer_state

    @staticmethod
    def _all_remote_descendants_downloaded(model_file: ModelFile) -> bool:
        """Check whether every remote descendant file (not dir) of model_file is Downloaded."""
        frontier: deque[ModelFile] = deque()
        frontier.extend(model_file.iter_children())
        while frontier:
            _child_file = frontier.popleft()
            if (
                not _child_file.is_dir
                and _child_file.remote_size is not None
                and _child_file.state != ModelFile.State.DOWNLOADED
            ):
                return False
            frontier.extend(_child_file.iter_children())
        return True

    def _finalize_nested_dir(self, dir_file: ModelFile) -> None:
        """Finalize a nested directory that has its own standalone lftp job.

        Estimates its ETA (if downloading and lftp didn't report one) and rolls
        it up to Downloaded once every remote descendant file is Downloaded.
        Mirrors the root-level rollup in _check_root_downloaded/_estimate_eta,
        but a nested dir's own state is Queued/Downloading (set directly from
        its standalone job status), not Default, so it needs its own pass.
        """
        if (
            dir_file.state == ModelFile.State.DOWNLOADING
            and dir_file.eta is None
            and dir_file.downloading_speed is not None
            and dir_file.downloading_speed > 0
            and dir_file.transferred_size is not None
            and dir_file.remote_size is not None
        ):
            remaining = max(dir_file.remote_size - dir_file.transferred_size, 0)
            dir_file.eta = math.ceil(remaining / dir_file.downloading_speed)

        if (
            dir_file.state in (ModelFile.State.QUEUED, ModelFile.State.DOWNLOADING)
            and dir_file.remote_size is not None
            and ModelBuilder._all_remote_descendants_downloaded(dir_file)
        ):
            dir_file.state = ModelFile.State.DOWNLOADED

    @staticmethod
    def _fill_model_file(
        model_file: ModelFile,
        remote: SystemFile | None,
        local: SystemFile | None,
        transfer_state: LftpJobStatus.TransferState | None,
    ):
        # set local and remote sizes
        if remote:
            model_file.remote_size = remote.size
        if local:
            model_file.local_size = local.size

        # Note: no longer use lftp's file sizes
        #       they represent remaining size for resumed downloads

        # set the downloading speed and eta
        if transfer_state:
            model_file.downloading_speed = transfer_state.speed
            model_file.eta = transfer_state.eta

        # set the transferred size (only if file or dir exists on both ends)
        if local and remote:
            ModelBuilder._update_transferred_size(model_file, remote, local)

        # set the timestamps
        ModelBuilder._update_timestamps(model_file, remote, local)

    @staticmethod
    def _update_transferred_size(
        model_file: ModelFile,
        remote: SystemFile,
        local: SystemFile,
    ):
        if model_file.is_dir:
            # dir transferred size is updated by child files
            model_file.transferred_size = 0
        else:
            model_file.transferred_size = min(local.size, remote.size)

            # also update all parent directories
            parent_file = model_file.parent
            while parent_file is not None:
                if parent_file.transferred_size is not None and model_file.transferred_size is not None:  # type: ignore[reportUnnecessaryComparison]
                    parent_file.transferred_size += model_file.transferred_size
                parent_file = parent_file.parent

    @staticmethod
    def _update_extractable_flag(model_file: ModelFile):
        if not model_file.is_dir and Extract.is_archive_fast(model_file.name):
            model_file.is_extractable = True
            # Also set the flag for all of its parents
            parent_file = model_file.parent
            while parent_file is not None:
                parent_file.is_extractable = True
                parent_file = parent_file.parent

    @staticmethod
    def _update_timestamps(
        model_file: ModelFile,
        remote: SystemFile | None,
        local: SystemFile | None,
    ):
        if local:
            if local.timestamp_created:
                model_file.local_created_timestamp = local.timestamp_created
            if local.timestamp_modified:
                model_file.local_modified_timestamp = local.timestamp_modified
        if remote:
            if remote.timestamp_created:
                model_file.remote_created_timestamp = remote.timestamp_created
            if remote.timestamp_modified:
                model_file.remote_modified_timestamp = remote.timestamp_modified

    def _estimate_eta(self, model_file: ModelFile, name: str, status: LftpJobStatus | None):
        # estimate the ETA for the root if it's not available
        if not (
            model_file.state == ModelFile.State.DOWNLOADING
            and model_file.eta is None
            and model_file.downloading_speed is not None
            and model_file.downloading_speed > 0
        ):
            return

        raw_eta = None
        # For directories, prefer LFTP's real-time transfer sizes over
        # stale filesystem sizes
        if (
            model_file.is_dir
            and status
            and status.total_transfer_state.size_local is not None
            and status.total_transfer_state.size_remote is not None
            and status.total_transfer_state.size_remote > 0
        ):
            remaining = max(status.total_transfer_state.size_remote - status.total_transfer_state.size_local, 0)
            raw_eta = remaining / model_file.downloading_speed
        elif model_file.transferred_size is not None and model_file.remote_size is not None:
            remaining = max(model_file.remote_size - model_file.transferred_size, 0)
            raw_eta = remaining / model_file.downloading_speed

        if raw_eta is not None:
            # Apply EMA smoothing (alpha=0.3) to prevent wild swings
            alpha = 0.3
            if name in self.__smoothed_etas:
                smoothed = self.__smoothed_etas[name] + alpha * (raw_eta - self.__smoothed_etas[name])
            else:
                smoothed = raw_eta
            self.__smoothed_etas[name] = smoothed
            model_file.eta = math.ceil(smoothed)

    def _check_root_downloaded(self, model_file: ModelFile) -> bool:
        # now we can determine if root is Downloaded
        # root is Downloaded if all child remote files are Downloaded
        # again we use BFS to traverse
        incomplete_children = False
        if model_file.state == ModelFile.State.DEFAULT:
            if (
                not model_file.is_dir
                and model_file.local_size is not None
                and model_file.remote_size is not None
                and model_file.local_size >= model_file.remote_size
            ):
                # root is a finished single file
                model_file.state = ModelFile.State.DOWNLOADED
            elif model_file.is_dir and model_file.remote_size is not None:
                # root is a directory that also exists remotely - check all the children
                if ModelBuilder._all_remote_descendants_downloaded(model_file):
                    model_file.state = ModelFile.State.DOWNLOADED
                else:
                    incomplete_children = True
        return incomplete_children

    def _determine_state(self, model_file: ModelFile, incomplete_children: bool):
        self._check_persist_authority(model_file, incomplete_children)
        self._check_extracting(model_file)

        # next we check if root is Extracted
        # root is Extracted if it is in Downloaded state and in extracted files list
        # Note: Default files aren't marked extracted because they can still be queued
        #       for download, and it doesn't make sense to queue after extracting
        #       If a Default file is extracted, it will return back to the Default state
        if model_file.name in self.__extracted_files and model_file.state == ModelFile.State.DOWNLOADED:
            model_file.state = ModelFile.State.EXTRACTED

        # next we check if root has failed extraction
        if model_file.name in self.__extract_failed_files and model_file.state == ModelFile.State.DOWNLOADED:
            model_file.state = ModelFile.State.EXTRACT_FAILED

        self._check_validating(model_file)

        # next we check if root is Validated
        # root is Validated if it is in Downloaded/Extracted/ExtractFailed state and in validated files list
        if model_file.name in self.__validated_files and model_file.state in (
            ModelFile.State.DOWNLOADED,
            ModelFile.State.EXTRACTED,
            ModelFile.State.EXTRACT_FAILED,
        ):
            model_file.state = ModelFile.State.VALIDATED

        # next we check if root is Corrupt
        # root is Corrupt if it is in Downloaded/Extracted/ExtractFailed/Validated state and in corrupt files list
        # Corrupt overrides Validated because corruption is discovered after validation
        if model_file.name in self.__corrupt_files and model_file.state in (
            ModelFile.State.DOWNLOADED,
            ModelFile.State.EXTRACTED,
            ModelFile.State.EXTRACT_FAILED,
            ModelFile.State.VALIDATED,
        ):
            model_file.state = ModelFile.State.CORRUPT

        # finally we check if the staging->final move failed
        # root is MoveFailed if it is in a post-download state and in the move-failed list.
        # A failed move leaves the file sitting in staging (still DOWNLOADED/EXTRACTED/
        # VALIDATED), so without this it would render as silently "done" (#536).
        if model_file.name in self.__move_failed_files and model_file.state in (
            ModelFile.State.DOWNLOADED,
            ModelFile.State.EXTRACTED,
            ModelFile.State.EXTRACT_FAILED,
            ModelFile.State.VALIDATED,
            ModelFile.State.CORRUPT,
        ):
            model_file.state = ModelFile.State.MOVE_FAILED

    def _check_persist_authority(self, model_file: ModelFile, incomplete_children: bool):
        # next we check persist authority for previously downloaded files
        if not (model_file.state == ModelFile.State.DEFAULT and model_file.name in self.__downloaded_files):
            return
        # Directory with incomplete children always stays DEFAULT
        # (the children BFS check is authoritative; root-level size
        # comparisons can be fooled by extra local files like extracted content)
        if incomplete_children or (
            model_file.local_size is not None
            and model_file.remote_size is not None
            and model_file.local_size < model_file.remote_size
        ):
            return  # Stay DEFAULT for re-download
        # Before the first remote listing a missing remote size is only unknown.
        # The active files that early are the downloads a previous session left
        # in staging, and a stopped partial among them must not read as
        # Downloaded (and be moved), so those wait for the listing. Every other
        # row keeps reading as Downloaded from startup.
        if (
            model_file.remote_size is None
            and not self.__remote_listing_received
            and model_file.name in self.__active_files
        ):
            return
        # Persist authority — applies when auto_delete_remote OFF,
        # or when remote is already gone (auto_delete_remote ON, delete succeeded)
        if not self.__auto_delete_remote or model_file.remote_size is None:
            if model_file.local_size is not None:
                model_file.state = ModelFile.State.DOWNLOADED
            else:
                model_file.state = ModelFile.State.DELETED
        # else: auto_delete_remote ON + remote exists → persist doesn't apply,
        #       stay DEFAULT so auto-queue can re-download

    def _check_extracting(self, model_file: ModelFile):
        # next we check if root is Extracting
        # root is Extracting if it's part of an extract status, in an expected state,
        # and exists locally
        # if root is NOT in an expected state, then ignore the extract status
        # and report a warning message, as this shouldn't be happening
        if model_file.name not in self.__extract_statuses:
            return
        extract_status = self.__extract_statuses[model_file.name]
        if model_file.is_dir != extract_status.is_dir:
            raise ModelError("Mismatch in is_dir between file and extract status")
        if (
            model_file.state in (ModelFile.State.DEFAULT, ModelFile.State.DOWNLOADED)
            and model_file.local_size is not None
        ):
            model_file.state = ModelFile.State.EXTRACTING
        elif model_file.local_size is None:
            self.logger.warning(f"File {model_file.name} has extract status but doesn't exist locally!")
        else:
            self.logger.warning(f"File {model_file.name} has extract status but is in state {model_file.state!s}")

    def _check_validating(self, model_file: ModelFile):
        # next we check if root is Validating
        # root is Validating if it has a validate status, is in an expected state, and exists locally
        if model_file.name not in self.__validate_statuses:
            return
        if (
            model_file.state
            in (
                ModelFile.State.DEFAULT,
                ModelFile.State.DOWNLOADED,
                ModelFile.State.EXTRACTED,
                ModelFile.State.EXTRACT_FAILED,
            )
            and model_file.local_size is not None
        ):
            model_file.state = ModelFile.State.VALIDATING
        else:
            self.logger.warning(f"File {model_file.name} has validate status but is in state {model_file.state!s}")
