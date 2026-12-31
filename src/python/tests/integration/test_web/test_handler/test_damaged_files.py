# Copyright 2017, Inderpreet Singh, All rights reserved.

import json
import os
from typing import override

from webtest import TestApp

from common import ArrInstance, DamagedFile, PathPair
from controller import AutoQueuePattern
from tests.integration.test_web.test_web_app import BaseTestWebApp


class TestRefusedWhileDamaged(BaseTestWebApp):
    """While a saved file is damaged, a request that would save is refused before it changes anything (#947)."""

    @override
    def setUp(self):
        super().setUp()
        self.test_app = TestApp(self.web_app, extra_environ={"REMOTE_ADDR": "127.0.0.1"})
        self.instance = ArrInstance(name="Sonarr", kind="sonarr", url="http://sonarr", api_key="key")
        self.context.integrations_config.add_instance(self.instance)
        self.pair = PathPair(name="TV", remote_path="/r", local_path="/l", arr_target_ids=[self.instance.id])
        self.context.path_pairs_config.add_pair(self.pair)
        self.auto_queue_persist.add_pattern(AutoQueuePattern("old"))
        self.context.status.server.damaged_files = (DamagedFile("controller.persist", "invalid JSON"),)

    def _state(self):
        return (
            self.context.config.to_str(),
            self.context.path_pairs_config.to_str(),
            self.context.integrations_config.to_str(),
            self.auto_queue_persist.to_str(),
        )

    def test_every_save_is_refused_and_changes_nothing(self):
        pair = {"name": "Movies", "remote_path": "/a", "local_path": "/b"}
        instance = {"name": "Radarr", "kind": "radarr", "url": "http://radarr", "api_key": "k"}
        before = self._state()
        for method, url, body in (
            ("GET", "/server/config/set/general/log_level/DEBUG", None),
            ("GET", "/server/autoqueue/add/new", None),
            ("GET", "/server/autoqueue/remove/old", None),
            ("POST", "/server/pathpairs", pair),
            ("PUT", f"/server/pathpairs/{self.pair.id}", pair),
            ("DELETE", f"/server/pathpairs/{self.pair.id}", None),
            ("POST", "/server/integrations", instance),
            ("PUT", f"/server/integrations/{self.instance.id}", instance),
            ("DELETE", f"/server/integrations/{self.instance.id}", None),
        ):
            # A retry gets the same answer, not "already exists" or "not found"
            for attempt in (1, 2):
                with self.subTest(method=method, url=url, attempt=attempt):
                    resp = self.test_app.request(
                        url, method=method, body=json.dumps(body).encode() if body else b"", expect_errors=True
                    )
                    self.assertEqual(503, resp.status_int)
                    self.assertEqual("text/plain", resp.content_type)
                    self.assertEqual(
                        "Not saved: a saved file is damaged or can't be read. Fix it and restart first. "
                        "controller.persist: invalid JSON",
                        resp.text,
                    )
                    self.assertEqual(before, self._state())
        self.assertEqual([], os.listdir(self._test_tmpdir))

    def test_reading_and_restarting_still_work(self):
        for url in ("config/get", "autoqueue/get", "pathpairs", "integrations", "status", "command/restart"):
            with self.subTest(url=url):
                self.assertEqual(200, self.test_app.get(f"/server/{url}").status_int)
