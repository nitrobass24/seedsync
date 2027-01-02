# Copyright 2017, Inderpreet Singh, All rights reserved.

import threading
import unittest
from unittest.mock import MagicMock

from controller.controller import Controller
from lftp import LftpError


class TestControllerLftpSettings(unittest.TestCase):
    def test_settings_change_is_retried_when_lftp_fails(self):
        """One pair's lftp failing must not stop the app, nor keep the settings from the other pair (#919)"""
        controller = Controller.__new__(Controller)
        controller.logger = MagicMock()
        controller._Controller__started = True
        controller._Controller__needs_lftp_reconfigure = threading.Event()
        controller._Controller__pipeline = MagicMock()
        updater = controller._Controller__updater = MagicMock()
        first, second = MagicMock(), MagicMock()
        controller._Controller__pair_contexts = [first, second]
        configure = controller._configure_lftp = MagicMock(side_effect=[LftpError("x"), None, None, None])

        controller.request_lftp_reconfigure()
        for _ in range(3):
            controller.process()

        self.assertEqual([first.lftp, second.lftp] * 2, [c.args[0] for c in configure.call_args_list])
        self.assertEqual(3, updater.update.call_count)
        controller.logger.info.assert_called_once_with("Reapplied LFTP tuning settings")
