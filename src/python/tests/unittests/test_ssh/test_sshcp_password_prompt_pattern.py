# Copyright 2017, Inderpreet Singh, All rights reserved.

import re
import time
import unittest

import timeout_decorator

from ssh.sshcp import _PASSWORD_PROMPT_RE


# noinspection SpellCheckingInspection
class TestSshcpPasswordPromptPattern(unittest.TestCase):
    @timeout_decorator.timeout(60)
    def test_repeated_prompt_pattern_is_fast_for_any_output(self):
        # The server controls this text: an unbounded pattern takes seconds to search a long line
        size = 65536
        for text in ("a@", "@", "\n(a@b) "):
            data = "\n" + text * (size // len(text))
            started = time.monotonic()
            match = re.search(_PASSWORD_PROMPT_RE, data)
            elapsed = time.monotonic() - started
            with self.subTest(text=text):
                self.assertIsNone(match)
                self.assertLess(elapsed, 1.0, f"search took {elapsed:.2f}s")
