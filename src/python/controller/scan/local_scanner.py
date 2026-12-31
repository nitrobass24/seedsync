# Copyright 2017, Inderpreet Singh, All rights reserved.

import logging
from typing import override

from common import Constants, Localization
from system import SystemFile, SystemScanner, SystemScannerError

from .scanner_process import IScanner, ScannerError


class LocalScanner(IScanner):
    """
    Scanner implementation to scan the local filesystem
    """

    def __init__(self, local_path: str):
        self.__scanner = SystemScanner(local_path)
        self.__scanner.set_lftp_temp_suffix(Constants.LFTP_TEMP_FILE_SUFFIX)
        self.logger = logging.getLogger("LocalScanner")

    @override
    def set_base_logger(self, base_logger: logging.Logger):
        self.logger = base_logger.getChild("LocalScanner")

    @override
    def scan(self) -> list[SystemFile]:
        try:
            result = self.__scanner.scan()
        except (SystemScannerError, OSError) as e:
            # Recoverable: a missing or unreadable local path is usually a mount that
            # went away and will come back; keep scanning rather than stopping. Never
            # an empty result: everything would look deleted (#916).
            self.logger.warning(f"Local scan failed: {e}")
            raise ScannerError(Localization.Error.LOCAL_SERVER_SCAN, recoverable=True) from None
        return result
