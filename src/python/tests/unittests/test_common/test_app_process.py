# Copyright 2017, Inderpreet Singh, All rights reserved.

import logging
import sys
import threading
import unittest
from multiprocessing import Event, Value
from typing import override

import timeout_decorator

from common import AppOneShotProcess, AppProcess, PipeStream


class DummyException(Exception):
    pass


class DummyProcess(AppProcess):
    def __init__(self, fail: bool):
        super().__init__(name=self.__class__.__name__)
        self.fail = fail
        self.looped = Event()
        self.time = Value("i", 0)
        self.last_loop_time = Value("i", -1)
        self.last_init_time = Value("i", -1)
        self.last_cleanup_time = Value("i", -1)

    @override
    def run_loop(self):
        self.last_loop_time.value = self.time.value
        self.time.value += 1
        self.looped.set()
        if self.fail:
            raise DummyException()

    @override
    def run_init(self):
        self.last_init_time.value = self.time.value
        self.time.value += 1

    @override
    def run_cleanup(self):
        self.last_cleanup_time.value = self.time.value
        self.time.value += 1


class LongRunningProcess(AppProcess):
    def __init__(self):
        super().__init__(name=self.__class__.__name__)
        self.running = Event()

    @override
    def run_init(self):
        pass

    @override
    def run_loop(self):
        self.running.set()
        while True:
            pass

    @override
    def run_cleanup(self):
        pass


class LongRunningThreadProcess(AppProcess):
    def __init__(self):
        super().__init__(name=self.__class__.__name__)
        self.running = Event()

    @override
    def run_init(self):
        self.thread = threading.Thread(target=self.long_task)
        self.thread.start()

    @override
    def run_loop(self):
        pass

    @override
    def run_cleanup(self):
        pass

    def long_task(self):
        print("Thread task started")
        self.running.set()
        while True:
            pass


class FloodProcess(AppProcess):
    """Floods its result stream with large payloads so terminate()'s SIGTERM
    kills it mid-send, leaving a partial message in the pipe."""

    def __init__(self):
        super().__init__(name=self.__class__.__name__)
        self.stream = PipeStream()

    @override
    def run_init(self):
        pass

    @override
    def run_loop(self):
        self.stream.put(b"x" * (1024 * 1024))

    @override
    def run_cleanup(self):
        pass


class DummyOneShotProcess(AppOneShotProcess):
    def __init__(self):
        super().__init__(name=self.__class__.__name__)
        self.time = Value("i", 0)

    @override
    def run_once(self):
        self.time.value += 1


class OneShotLongRunningProcess(AppOneShotProcess):
    def __init__(self):
        super().__init__(name=self.__class__.__name__)
        self.running = Event()

    @override
    def run_once(self):
        self.running.set()
        while True:
            pass


class TestAppProcess(unittest.TestCase):
    @override
    def setUp(self):
        logger = logging.getLogger()
        handler = logging.StreamHandler(sys.stdout)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        logger.setLevel(logging.DEBUG)
        formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
        handler.setFormatter(formatter)

        # Assign process to this variable so that it can be cleaned up
        # even after an error
        self.process = None

    @override
    def tearDown(self):
        if self.process:
            self.process.terminate()

    @timeout_decorator.timeout(15)
    def test_exception_propagates(self):
        self.process = DummyProcess(fail=True)
        self.process.start()
        self.process.join()  # it exits on its own after the exception
        with self.assertRaises(DummyException):
            self.process.propagate_exception()

    @timeout_decorator.timeout(2)
    def test_process_terminates(self):
        self.process = DummyProcess(fail=False)
        self.process.start()
        self.process.terminate()
        self.process.join()
        self.process = None

    @timeout_decorator.timeout(15)
    def test_init_called_before_loop(self):
        self.process = DummyProcess(fail=False)
        self.process.start()
        self.assertTrue(self.process.looped.wait(10))
        self.assertGreater(self.process.last_init_time.value, -1)
        self.assertGreater(self.process.last_loop_time.value, -1)
        self.assertGreater(self.process.last_loop_time.value, self.process.last_init_time.value)

    @timeout_decorator.timeout(15)
    def test_cleanup_called_after_loop(self):
        self.process = DummyProcess(fail=False)
        self.process.start()
        self.assertTrue(self.process.looped.wait(10))
        self.process.terminate()
        self.process.join()
        self.assertGreater(self.process.last_cleanup_time.value, -1)
        self.assertGreater(self.process.last_loop_time.value, -1)
        self.assertLess(self.process.last_loop_time.value, self.process.last_cleanup_time.value)
        self.process = None

    @timeout_decorator.timeout(15)
    def test_long_running_process_is_force_terminated(self):
        self.process = LongRunningProcess()
        self.process.start()
        self.assertTrue(self.process.running.wait(10))
        self.process.terminate()
        self.process.join()
        self.process = None

    @timeout_decorator.timeout(15)
    def test_process_with_long_running_thread_terminates_properly(self):
        self.process = LongRunningThreadProcess()
        self.process.start()
        self.assertTrue(self.process.running.wait(10))
        self.process.terminate()
        self.process.join()
        self.process = None

    @timeout_decorator.timeout(15)
    def test_pop_after_kill_mid_send_does_not_block(self):
        # A child killed mid-send of a large payload leaves a partial message.
        # The parent's subsequent pop_all must return (EOF via the closed
        # send-end copy) instead of blocking forever in recv()
        self.process = FloodProcess()
        self.process.start()
        # Wait until the child's first send is observable (poll does not
        # consume). A 1MB payload cannot fit the ~64KB pipe buffer, so once
        # data appears the child is deterministically blocked mid-send —
        # a fixed sleep could terminate before the child ever entered put()
        self.assertTrue(self.process.stream._PipeStream__recv_conn.poll(10))
        self.process.terminate()
        self.process.join()
        self.process.stream.pop_all()  # hangs without the fix
        self.process.stream.close()
        self.process.close_queues()
        self.process = None


class TestAppOneShotProcess(unittest.TestCase):
    @override
    def setUp(self):
        logger = logging.getLogger()
        handler = logging.StreamHandler(sys.stdout)
        logger.addHandler(handler)
        self.addCleanup(logger.removeHandler, handler)
        logger.setLevel(logging.DEBUG)
        formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(name)s - %(message)s")
        handler.setFormatter(formatter)

        # Assign process to this variable so that it can be cleaned up
        # even after an error
        self.process = None

    @override
    def tearDown(self):
        if self.process:
            self.process.terminate()

    @timeout_decorator.timeout(15)
    def test_run_once_called_once(self):
        self.process = DummyOneShotProcess()
        self.process.start()
        self.process.join()  # it exits on its own after one run
        self.assertEqual(self.process.time.value, 1)

    @timeout_decorator.timeout(15)
    def test_long_running_process_is_force_terminated(self):
        self.process = OneShotLongRunningProcess()
        self.process.start()
        self.assertTrue(self.process.running.wait(10))
        self.process.terminate()
        self.process.join()
        self.process = None
