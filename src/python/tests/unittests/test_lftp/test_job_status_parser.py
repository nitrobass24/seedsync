# Copyright 2017, Inderpreet Singh, All rights reserved.

import unittest

import lftp.job_status_parser as jsp
from lftp import LftpJobStatus, LftpJobStatusParser, LftpJobStatusParserError


# noinspection PyPep8
class TestLftpJobStatusParser(unittest.TestCase):
    def setUp(self):
        # Show full diff
        self.maxDiff = None

    def test_size_to_bytes(self):
        self.assertEqual(345, LftpJobStatusParser._size_to_bytes("345"))
        self.assertEqual(1000, LftpJobStatusParser._size_to_bytes("1000b"))
        self.assertEqual(1000, LftpJobStatusParser._size_to_bytes("1000 b"))
        self.assertEqual(1000, LftpJobStatusParser._size_to_bytes("1000B"))
        self.assertEqual(1024, LftpJobStatusParser._size_to_bytes("1kb"))
        self.assertEqual(1024, LftpJobStatusParser._size_to_bytes("1 kb"))
        self.assertEqual(1536, LftpJobStatusParser._size_to_bytes("1.5kb"))
        self.assertEqual(2048, LftpJobStatusParser._size_to_bytes("2KiB"))
        self.assertEqual(1048576, LftpJobStatusParser._size_to_bytes("1mb"))
        self.assertEqual(1048576, LftpJobStatusParser._size_to_bytes("1 mb"))
        self.assertEqual(1572864, LftpJobStatusParser._size_to_bytes("1.5mb"))
        self.assertEqual(2097152, LftpJobStatusParser._size_to_bytes("2MiB"))
        self.assertEqual(1073741824, LftpJobStatusParser._size_to_bytes("1gb"))
        self.assertEqual(1073741824, LftpJobStatusParser._size_to_bytes("1 gb"))
        self.assertEqual(1610612736, LftpJobStatusParser._size_to_bytes("1.5gb"))
        self.assertEqual(2147483648, LftpJobStatusParser._size_to_bytes("2GiB"))

    def test_eta_to_seconds(self):
        self.assertEqual(100, LftpJobStatusParser._eta_to_seconds("100s"))
        self.assertEqual(100 * 60, LftpJobStatusParser._eta_to_seconds("100m"))
        self.assertEqual(100 * 60 * 60, LftpJobStatusParser._eta_to_seconds("100h"))
        self.assertEqual(100 * 24 * 60 * 60, LftpJobStatusParser._eta_to_seconds("100d"))
        self.assertEqual(1 * 24 * 60 * 60 + 1, LftpJobStatusParser._eta_to_seconds("1d1s"))
        self.assertEqual(1 * 24 * 60 * 60 + 1 * 60, LftpJobStatusParser._eta_to_seconds("1d1m"))
        self.assertEqual(1 * 24 * 60 * 60 + 1 * 60 * 60, LftpJobStatusParser._eta_to_seconds("1d1h"))
        self.assertEqual(1 * 24 * 60 * 60 + 1 * 60 * 60 + 1 * 60 + 1, LftpJobStatusParser._eta_to_seconds("1d1h1m1s"))
        self.assertEqual(1 * 60 * 60 + 1 * 60 + 1, LftpJobStatusParser._eta_to_seconds("1h1m1s"))
        self.assertEqual(1 * 60 + 1, LftpJobStatusParser._eta_to_seconds("1m1s"))

    def test_eta_to_seconds_digitless(self):
        """Digit-less ETA tokens (e.g. 'm', 'd') must yield 0 instead of raising ValueError."""
        self.assertEqual(0, LftpJobStatusParser._eta_to_seconds("d"))
        self.assertEqual(0, LftpJobStatusParser._eta_to_seconds("h"))
        self.assertEqual(0, LftpJobStatusParser._eta_to_seconds("m"))
        self.assertEqual(0, LftpJobStatusParser._eta_to_seconds("s"))
        self.assertEqual(0, LftpJobStatusParser._eta_to_seconds(""))

    def test_empty_output_1(self):
        output = ""
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(0, len(statuses))

    def test_empty_output_2(self):
        output = """
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(0, len(statuses))

    def test_empty_output_3(self):
        output = """
        [1] Done (queue (sftp://someone:@localhost))
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(0, len(statuses))

    def test_empty_output_4(self):
        output = """
        [0] queue (sftp://someone:@localhost)
        sftp://someone:@localhost/home/someone
        [0] Done (queue (sftp://someone:@localhost))
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(0, len(statuses))

    def test_empty_output_just_jobs_command(self):
        """Test handling when lftp returns just the jobs command echo with no data"""
        output = """
        jobs -v
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(0, len(statuses))

    def test_empty_output_jobs_command_with_blank_lines(self):
        """Test handling when lftp returns jobs command with extra blank lines"""
        output = """

        jobs -v

        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(0, len(statuses))

    def test_ansi_escape_codes_stripped(self):
        """Test that ANSI escape codes (like bracketed paste mode) are stripped from output"""
        # \x1b[?2004l and \x1b[?2004h are bracketed paste mode disable/enable
        output = """
        jobs -v
        \x1b[?2004l
        \x1b[?2004h
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(0, len(statuses))

    def test_ansi_escape_codes_in_actual_output(self):
        """Test parsing works when ANSI codes are mixed with real job data"""
        output = """
        \x1b[?2004ljobs -v
        [0] queue (sftp://someone:@localhost)\x1b[?2004h
        sftp://someone:@localhost/home/someone
        Queue is stopped.
        Commands queued:
         1. mirror -c /tmp/test_lftp/remote/a /tmp/test_lftp/local/
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))
        self.assertEqual("a", statuses[0].name)

    def test_url_without_a_password(self):
        """With --env-password, lftp prints user@host instead of user:password@host (#920)."""
        for url in ("sftp://u@h", "ftp://u@h"):
            with self.subTest(url=url):
                output = (
                    f"[0] queue ({url})  -- 15.8 KiB/s\n"
                    f"{url}/home/u\n"
                    "Now executing: [1] pget -c /tmp/a.mkv -o /tmp/local/ -- 10 B/s\n"
                    "Commands queued:\n"
                    " 1. mirror -c /tmp/b /tmp/local/ \n"
                    "[1] pget -c /tmp/a.mkv -o /tmp/local/  -- 10 B/s\n"
                    f"    {url}/home/u\n"
                    "    `/tmp/a.mkv' at 10 (1%) 10b/s eta:4m [Receiving data]\n"
                )
                statuses = LftpJobStatusParser().parse(output)
                self.assertEqual({"a.mkv", "b"}, {status.name for status in statuses})

    def test_jobs_v_echo_interleaved_mid_filename(self):
        """Test that 'jobs -v' echo interleaved mid-filename doesn't crash the parser.
        This reproduces a real crash where pexpect echoed the command in the middle
        of lftp output, splitting a chunk data line across two lines."""
        # The 'jobs -v' echo is embedded mid-filename: 'End.200' + 'jobs -v\n' + '7.mkv'
        output = (
            "jobs -v\n"
            "[2] pget -c ~/downloads/completed/SomeFile.mkv -o /data/lftpsync//  -- 2.42 MiB/s\n"
            "    sftp://user:pass@host:22/home/user\n"
            "    `~/downloads/completed/SomeFile.mkv' at 982384640 (5%) 907.0K/s eta:4h22m [Receiving data]\n"
            "[4] pget -c ~/downloads/completed/Pirates.Of.The.Caribbean.At.Worlds.End.2007.mkv -o /data/lftpsync// \n"
            "    sftp://user:pass@host:22/home/user\n"
            "    `~/downloads/completed/Pirates.Of.The.Caribbean.At.Worlds.End.2007.mkv', got 1081344 of 40825332014 (0%) \n"
            "  \\chunk 0-816506654\n"
            "    `~/downloads/completed/Pirates.Of.The.Caribbean.At.Worlds.End.2007.mkv' at 360448 (0%) [Receiving data]\n"
            "  \\chunk 11431092974-12247599613\n"
            "    `~/downloads/completed/Pirates.Of.The.Caribbean.At.Worlds.End.200jobs -v\n"
            "7.mkv' at 11431092974 (0%) [Connecting...]\n"
        )
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(2, len(statuses))
        self.assertEqual("SomeFile.mkv", statuses[0].name)
        self.assertEqual("Pirates.Of.The.Caribbean.At.Worlds.End.2007.mkv", statuses[1].name)

    def test_jobs_v_echo_on_own_line_in_chunk(self):
        """Test that 'jobs -v' echo appearing as its own line within chunk data is handled."""
        output = (
            "jobs -v\n"
            "[2] pget -c ~/downloads/completed/SomeFile.mkv -o /data/lftpsync// \n"
            "    sftp://user:pass@host:22/home/user\n"
            "    `~/downloads/completed/SomeFile.mkv', got 1000 of 2000 (50%) \n"
            "  \\chunk 0-999\n"
            "    `~/downloads/completed/jobs -v\n"
            "SomeFile.mkv' at 500 (25%) [Receiving data]\n"
        )
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))
        self.assertEqual("SomeFile.mkv", statuses[0].name)

    def test_chunk_without_range(self):
        """Test that \\chunk lines without a byte range (e.g., \\chunk 5077) don't crash."""
        output = (
            "jobs -v\n"
            "[2] pget -c ~/downloads/completed/SomeFile.mkv -o /data/lftpsync// \n"
            "    sftp://user:pass@host:22/home/user\n"
            "    `~/downloads/completed/SomeFile.mkv', got 1000 of 2000 (50%) \n"
            "  \\chunk 0-999\n"
            "    `~/downloads/completed/SomeFile.mkv' at 500 (25%) [Receiving data]\n"
            "  \\chunk 5077\n"
            "    `~/downloads/completed/SomeFile.mkv' at 5077 (0%) [Connecting...]\n"
        )
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))
        self.assertEqual("SomeFile.mkv", statuses[0].name)

    def test_chunk_without_data_line(self):
        """Test that a \\chunk line at end of output (no data line) doesn't crash."""
        output = (
            "jobs -v\n"
            "[2] pget -c ~/downloads/completed/SomeFile.mkv -o /data/lftpsync// \n"
            "    sftp://user:pass@host:22/home/user\n"
            "    `~/downloads/completed/SomeFile.mkv', got 1000 of 2000 (50%) \n"
            "  \\chunk 0-999\n"
        )
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))
        self.assertEqual("SomeFile.mkv", statuses[0].name)

    def test_chunk_without_data_line_rangeless(self):
        """Test that a rangeless \\chunk line at end of output (no data line) doesn't crash."""
        output = (
            "jobs -v\n"
            "[2] pget -c ~/downloads/completed/SomeFile.mkv -o /data/lftpsync// \n"
            "    sftp://user:pass@host:22/home/user\n"
            "    `~/downloads/completed/SomeFile.mkv', got 1000 of 2000 (50%) \n"
            "  \\chunk 5077\n"
        )
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))
        self.assertEqual("SomeFile.mkv", statuses[0].name)

    def test_queued_items(self):
        """Queued items, no jobs running"""
        output = """
        [0] queue (sftp://someone:@localhost)
        sftp://someone:@localhost/home/someone
        Queue is stopped.
        Commands queued:
         1. mirror -c /tmp/test_lftp/remote/a /tmp/test_lftp/local/
         2. pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/
         3. mirror -c /tmp/test_lftp/remote/b /tmp/test_lftp/local/
         4. mirror -c /tmp/test_lftp/remote/b /tmp/test_lftp/local/
         5. mirror -c /tmp/test_lftp/remote/b /tmp/test_lftp/local/
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden = [
            LftpJobStatus(
                job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="a", flags="-c"
            ),
            LftpJobStatus(
                job_id=2, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.QUEUED, name="c", flags="-c"
            ),
            LftpJobStatus(
                job_id=3, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b", flags="-c"
            ),
            LftpJobStatus(
                job_id=4, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b", flags="-c"
            ),
            LftpJobStatus(
                job_id=5, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b", flags="-c"
            ),
        ]
        self.assertEqual(len(golden), len(statuses))
        self.assertEqual(golden, statuses)

    def test_queued_items_with_quotes(self):
        """Queue with quotes"""
        output = """
        [0] queue (sftp://someone:@localhost)
        sftp://someone:@localhost/home/someone
        Queue is stopped.
        Commands queued:
         1. mirror -c "/tmp/test_lftp/remote/b s s" /tmp/test_lftp/local/
         2. pget -c "/tmp/test_lftp/remote/a s s" -o /tmp/test_lftp/local/
         3. mirror -c "/tmp/test_lftp/remote/b s s" "/tmp/test_lftp/local/"
         4. pget -c "/tmp/test_lftp/remote/a s s" -o "/tmp/test_lftp/local/"
         5. mirror -c /tmp/test_lftp/remote/b "/tmp/test_lftp/local/"
         6. pget -c /tmp/test_lftp/remote/a -o "/tmp/test_lftp/local/"
         7. mirror -c "/tmp/test_lftp/remote//b" "/tmp/test_lftp/local/"
         8. pget -c "/tmp/test_lftp/remote//a" -o "/tmp/test_lftp/local/"
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden = [
            LftpJobStatus(
                job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b s s", flags="-c"
            ),
            LftpJobStatus(
                job_id=2, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.QUEUED, name="a s s", flags="-c"
            ),
            LftpJobStatus(
                job_id=3, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b s s", flags="-c"
            ),
            LftpJobStatus(
                job_id=4, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.QUEUED, name="a s s", flags="-c"
            ),
            LftpJobStatus(
                job_id=5, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b", flags="-c"
            ),
            LftpJobStatus(
                job_id=6, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.QUEUED, name="a", flags="-c"
            ),
            LftpJobStatus(
                job_id=7, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b", flags="-c"
            ),
            LftpJobStatus(
                job_id=8, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.QUEUED, name="a", flags="-c"
            ),
        ]
        self.assertEqual(len(golden), len(statuses))
        self.assertEqual(golden, statuses)

    def test_queue_and_jobs_1(self):
        """Queued items, parallel jobs running, multiple files, multiple chunks"""
        output = """
        [1] queue (sftp://someone:@localhost)  -- 15.8 KiB/s
        sftp://someone:@localhost/home/someone
        Now executing: [2] mirror -c /tmp/test_lftp/remote/a /tmp/test_lftp/local/ -- 17k/26M (0%) 5.0 KiB/s
                -[3] mirror -c /tmp/test_lftp/remote/b /tmp/test_lftp/local/ -- 35k/394k (8%) 10.8 KiB/s
        Commands queued:
         1. pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/
         2. mirror -c /tmp/test_lftp/remote/b /tmp/test_lftp/local/
         3. mirror -c /tmp/test_lftp/remote/b /tmp/test_lftp/local/
        [2] mirror -c /tmp/test_lftp/remote/a /tmp/test_lftp/local/  -- 17k/26M (0%) 5.0 KiB/s
        \\transfer `aa'
        `aa' at 2976 (12%) 997b/s eta:22s [Receiving data]
        \\transfer `ab'
        `ab', got 13733 of 25165824 (0%) 4.0K/s eta:1h45m
        \\chunk 0-6291456
        `ab' at 4362 (0%) 1.1K/s eta:92m [Receiving data]
        \\chunk 18874368-25165823
        `ab' at 18877569 (0%) 1001b/s eta:1h45m [Receiving data]
        \\chunk 12582912-18874367
        `ab' at 12585895 (0%) 997b/s eta:1h45m [Receiving data]
        \\chunk 6291456-12582911
        `ab' at 6294643 (0%) 999b/s eta:1h45m [Receiving data]
        [3] mirror -c /tmp/test_lftp/remote/b /tmp/test_lftp/local/  -- 35k/394k (8%) 10.8 KiB/s
        \\transfer `bb'
        `bb', got 12333 of 131072 (9%) 3.9K/s eta:30s
        \\chunk 0-32768
        `bb' at 2970 (2%) 996b/s eta:30s [Receiving data]
        \\chunk 98304-131071
        `bb' at 101288 (9%) 998b/s eta:30s [Receiving data]
        \\chunk 65536-98303
        `bb' at 68727 (9%) 1001b/s eta:30s [Receiving data]
        \\chunk 32768-65535
        `bb' at 35956 (9%) 998b/s eta:30s [Receiving data]
        \\mirror `ba'  -- 23k/263k (8%) 6.9 KiB/s
       \\transfer `ba/baa'
        `baa', got 9342 of 131072 (7%) 2.9K/s
        \\chunk 0-32768
        `baa' at 3192 (2%) 998b/s eta:30s [Receiving data]
        \\chunk 98304-131071
        `baa' at 98304 (0%) [ssh_exchange_identification: Connection closed by remote host]
        \\chunk 65536-98303
        `baa' at 68721 (9%) 998b/s eta:30s [Receiving data]
        \\chunk 32768-65535
        `baa' at 35733 (9%) 993b/s eta:30s [Receiving data]
        \\transfer `ba/bab'
        `bab', got 13128 of 131072 (10%) 4.0K/s eta:30s
        \\chunk 0-32768
        `bab' at 4170 (3%) 1.1K/s eta:26s [Receiving data]
        \\chunk 98304-131071
        `bab' at 101297 (9%) 1001b/s eta:30s [Receiving data]
        \\chunk 65536-98303
        `bab' at 68525 (9%) 999b/s eta:30s [Receiving data]
        \\chunk 32768-65535
        `bab' at 35744 (9%) 997b/s eta:30s [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_queue = [
            LftpJobStatus(
                job_id=1, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.QUEUED, name="c", flags="-c"
            ),
            LftpJobStatus(
                job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b", flags="-c"
            ),
            LftpJobStatus(
                job_id=3, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b", flags="-c"
            ),
        ]
        golden_job1 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(17 * 1024, 26 * 1024 * 1024, 0, 5 * 1024, None)
        golden_job1.add_active_file_transfer_state("aa", LftpJobStatus.TransferState(None, None, None, 997, 22))
        golden_job1.add_active_file_transfer_state(
            "ab", LftpJobStatus.TransferState(13733, 25165824, 0, 4 * 1024, 1 * 3600 + 45 * 60)
        )
        golden_job2 = LftpJobStatus(
            job_id=3, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="b", flags="-c"
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(35 * 1024, 394 * 1024, 8, 11059, None)
        golden_job2.add_active_file_transfer_state("bb", LftpJobStatus.TransferState(12333, 131072, 9, 3993, 30))
        golden_job2.add_active_file_transfer_state("ba/baa", LftpJobStatus.TransferState(9342, 131072, 7, 2969, None))
        golden_job2.add_active_file_transfer_state("ba/bab", LftpJobStatus.TransferState(13128, 131072, 10, 4096, 30))
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_queue) + len(golden_jobs), len(statuses))
        statuses_queue = [j for j in statuses if j.state == LftpJobStatus.State.QUEUED]
        self.assertEqual(golden_queue, statuses_queue)
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_queue_and_jobs_2(self):
        """Queued items, parallel jobs running, multiple files, multiple chunks"""
        output = """
        [0] queue (sftp://someone:@localhost)  -- 15.6 KiB/s
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp/remote/a /tmp/test_lftp/local/ -- 152k/26M (0%) 3.9 KiB/s
                -[2] mirror -c /tmp/test_lftp/remote/b /tmp/test_lftp/local/ -- 350k/394k (88%) 11.7 KiB/s
        Commands queued:
         1. mirror -c /tmp/test_lftp/remote/b /tmp/test_lftp/local/
         2. mirror -c /tmp/test_lftp/remote/b /tmp/test_lftp/local/
        [1] mirror -c /tmp/test_lftp/remote/a /tmp/test_lftp/local/  -- 152k/26M (0%) 3.9 KiB/s
        \\transfer `ab'
        `ab', got 126558 of 25165824 (0%) 3.9K/s eta:1h45m
        \\chunk 0-6291456
        `ab' at 32115 (0%) 1006b/s eta:1h43m [Receiving data]
        \\chunk 18874368-25165823
        `ab' at 18906710 (0%) 1007b/s eta:1h43m [Receiving data]
        \\chunk 12582912-18874367
        `ab' at 12614060 (0%) 998b/s eta:1h45m [Receiving data]
        \\chunk 6291456-12582911
        `ab' at 6322409 (0%) 998b/s eta:1h45m [Receiving data]
        [2] mirror -c /tmp/test_lftp/remote/b /tmp/test_lftp/local/  -- 350k/394k (88%) 11.7 KiB/s
        \\transfer `bb'
        `bb', got 124150 of 131072 (94%) 3.9K/s eta:2s
        \\chunk 0-32768
        `bb' at 30932 (23%) 997b/s eta:2s [Receiving data]
        \\chunk 98304-131071
        `bb' at 129447 (95%) 998b/s eta:2s [Receiving data]
        \\chunk 65536-98303
        `bb' at 96690 (95%) 998b/s eta:2s [Receiving data]
        \\chunk 32768-65535
        `bb' at 63689 (94%) 997b/s eta:2s [Receiving data]
        \\mirror `ba'  -- 225k/263k (85%) 7.8 KiB/s
        \\transfer `ba/baa'
        `baa', got 123531 of 131072 (94%) 3.9K/s eta:2s
        \\chunk 0-32768
        `baa' at 30944 (23%) 998b/s eta:2s [Receiving data]
        \\chunk 98304-131071
        `baa' at 129234 (94%) 997b/s eta:2s [Receiving data]
        \\chunk 65536-98303
        `baa' at 96253 (93%) 998b/s eta:2s [Receiving data]
        \\chunk 32768-65535
        `baa' at 63708 (94%) 997b/s eta:2s [Receiving data]
        \\transfer `ba/bab'
        `bab', got 101391 of 131072 (77%) 3.9K/s eta:26s
        \\chunk 0-32768
        `bab' at 31890 (24%) 1003b/s eta:1s [Receiving data]
        \\chunk 98304-131071
        `bab' at 129233 (94%) 997b/s eta:2s [Receiving data]
        \\chunk 65536-98303
        `bab' at 96253 (93%) 997b/s eta:2s [Receiving data]
        \\chunk 32768-65535
        `bab' at 40623 (23%) 960b/s eta:26s [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_queue = [
            LftpJobStatus(
                job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b", flags="-c"
            ),
            LftpJobStatus(
                job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b", flags="-c"
            ),
        ]
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(152 * 1024, 26 * 1024 * 1024, 0, 3993, None)
        golden_job1.add_active_file_transfer_state(
            "ab", LftpJobStatus.TransferState(126558, 25165824, 0, 3993, 1 * 3600 + 45 * 60)
        )
        golden_job2 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="b", flags="-c"
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(350 * 1024, 394 * 1024, 88, 11980, None)
        golden_job2.add_active_file_transfer_state("bb", LftpJobStatus.TransferState(124150, 131072, 94, 3993, 2))
        golden_job2.add_active_file_transfer_state("ba/baa", LftpJobStatus.TransferState(123531, 131072, 94, 3993, 2))
        golden_job2.add_active_file_transfer_state("ba/bab", LftpJobStatus.TransferState(101391, 131072, 77, 3993, 26))
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_queue) + len(golden_jobs), len(statuses))
        statuses_queue = [j for j in statuses if j.state == LftpJobStatus.State.QUEUED]
        self.assertEqual(golden_queue, statuses_queue)
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_queue_and_jobs_3(self):
        """Queued items, parallel jobs running, 'cd' line in queued pget"""
        output = """
        [0] queue (sftp://someone:@localhost) 
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp_n_l73hx8/remote/a /tmp/test_lftp_n_l73hx8/local/
        -[2] pget -c /tmp/test_lftp_n_l73hx8/remote/d d -o /tmp/test_lftp_n_l73hx8/local/
        Commands queued:
        1.  mirror -c "/tmp/test_lftp_n_l73hx8/remote/b"  "/tmp/test_lftp_n_l73hx8/local/" 
        2.  pget -c "/tmp/test_lftp_n_l73hx8/remote/c" -o "/tmp/test_lftp_n_l73hx8/local/" 
        cd /home/someone
        3.  mirror -c "/tmp/test_lftp_n_l73hx8/remote/e e"  "/tmp/test_lftp_n_l73hx8/local/" 
        [1] mirror -c /tmp/test_lftp_n_l73hx8/remote/a /tmp/test_lftp_n_l73hx8/local/ 
        Getting file list (10) [Receiving data]
        [2] pget -c /tmp/test_lftp_n_l73hx8/remote/d d -o /tmp/test_lftp_n_l73hx8/local/ 
        sftp://someone:@localhost/home/someone
        `/tmp/test_lftp_n_l73hx8/remote/d d' at 10 (0%) [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_queue = [
            LftpJobStatus(
                job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="b", flags="-c"
            ),
            LftpJobStatus(
                job_id=2, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.QUEUED, name="c", flags="-c"
            ),
            LftpJobStatus(
                job_id=3, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="e e", flags="-c"
            ),
        ]
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_job2 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.RUNNING, name="d d", flags="-c"
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(None, None, None, None, None)
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_queue) + len(golden_jobs), len(statuses))
        statuses_queue = [j for j in statuses if j.state == LftpJobStatus.State.QUEUED]
        self.assertEqual(golden_queue, statuses_queue)
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_queue_and_jobs_4(self):
        r"""Queued items, parallel jobs running, '\mirror' line with 'Getting file list'"""
        output = """
        [0] queue (sftp://someone:@localhost) 
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_controller_zph2s53/remote/ra /tmp/test_controller_zph2s53/local/ -- 0/1.1k (0%)
        -[2] mirror -c /tmp/test_controller_zph2s53/remote/rb /tmp/test_controller_zph2s53/local/ -- 20/9.3k (0%)
        Commands queued:
        1.  pget -c "/tmp/test_controller_zph2s53/remote/rc" -o "/tmp/test_controller_zph2s53/local/" 
        [1] mirror -c /tmp/test_controller_zph2s53/remote/ra /tmp/test_controller_zph2s53/local/  -- 0/1.1k (0%)
        \\transfer `raa' 
        `raa' at 0 (0%) [Connecting...]
        \\mirror `rab' 
        rab: Getting file list (27) [Receiving data]
        [2] mirror -c /tmp/test_controller_zph2s53/remote/rb /tmp/test_controller_zph2s53/local/  -- 20/9.3k (0%)
        \\transfer `rba' 
        `rba' at 0 (0%) [Connecting...]
        \\transfer `rbb' 
        `rbb' at 0 (0%) [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_queue = [
            LftpJobStatus(
                job_id=1, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.QUEUED, name="rc", flags="-c"
            ),
        ]
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="ra", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(0, 1126, 0, None, None)
        golden_job1.add_active_file_transfer_state("raa", LftpJobStatus.TransferState(None, None, None, None, None))
        golden_job2 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="rb", flags="-c"
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(20, 9523, 0, None, None)
        golden_job2.add_active_file_transfer_state("rba", LftpJobStatus.TransferState(None, None, None, None, None))
        golden_job2.add_active_file_transfer_state("rbb", LftpJobStatus.TransferState(None, None, None, None, None))
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_queue) + len(golden_jobs), len(statuses))
        statuses_queue = [j for j in statuses if j.state == LftpJobStatus.State.QUEUED]
        self.assertEqual(golden_queue, statuses_queue)
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_queue_and_jobs_5(self):
        r"""Queued items, parallel jobs running, '\mirror' line with 'cd'"""
        # noinspection PyPep8
        output = """
        [0] queue (sftp://someone:@localhost) 
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_controllerw0sbqxe_/remote/ra /tmp/test_controllerw0sbqxe_/local/ -- 0/1.1k (0%)
        -[2] mirror -c /tmp/test_controllerw0sbqxe_/remote/rb /tmp/test_controllerw0sbqxe_/local/ -- 49/9.3k (0%)
        Commands queued:
        1.  pget -c "/tmp/test_controllerw0sbqxe_/remote/rc" -o "/tmp/test_controllerw0sbqxe_/local/" 
        [1] mirror -c /tmp/test_controllerw0sbqxe_/remote/ra /tmp/test_controllerw0sbqxe_/local/  -- 0/1.1k (0%)
        \\transfer `raa' 
        `raa' at 0 (0%) [Connecting...]
        \\mirror `rab' 
        cd `/tmp/test_controllerw0sbqxe_/remote/ra/rab' [Connecting...]
        [2] mirror -c /tmp/test_controllerw0sbqxe_/remote/rb /tmp/test_controllerw0sbqxe_/local/  -- 49/9.3k (0%)
        \\transfer `rba' 
        `rba' at 0 (0%) [Receiving data]
        \\transfer `rbb' 
        `rbb' at 0 (0%) [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_queue = [
            LftpJobStatus(
                job_id=1, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.QUEUED, name="rc", flags="-c"
            ),
        ]
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="ra", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(0, 1126, 0, None, None)
        golden_job1.add_active_file_transfer_state("raa", LftpJobStatus.TransferState(None, None, None, None, None))
        golden_job2 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="rb", flags="-c"
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(49, 9523, 0, None, None)
        golden_job2.add_active_file_transfer_state("rba", LftpJobStatus.TransferState(None, None, None, None, None))
        golden_job2.add_active_file_transfer_state("rbb", LftpJobStatus.TransferState(None, None, None, None, None))
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_queue) + len(golden_jobs), len(statuses))
        statuses_queue = [j for j in statuses if j.state == LftpJobStatus.State.QUEUED]
        self.assertEqual(golden_queue, statuses_queue)
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_queue_and_jobs_6(self):
        r"""Queued items, parallel jobs running, '\mirror' line with no units for local_size"""
        output = """
        [0] queue (sftp://someone:@localhost)  -- 252 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_controllerbsn4wlu2/remote/ra /tmp/test_controllerbsn4wlu2/local/ -- 249/8.2k (3%) 100 B/s
        -[2] mirror -c /tmp/test_controllerbsn4wlu2/remote/rb /tmp/test_controllerbsn4wlu2/local/ -- 374/9.3k (4%) 153 B/s
        Commands queued:
        1.  pget -c "/tmp/test_controllerbsn4wlu2/remote/rc" -o "/tmp/test_controllerbsn4wlu2/local/" 
        [1] mirror -c /tmp/test_controllerbsn4wlu2/remote/ra /tmp/test_controllerbsn4wlu2/local/  -- 249/8.2k (3%) 100 B/s
        \\transfer `raa' 
        `raa' at 238 (23%) 100b/s eta:8s [Receiving data]
        \\mirror `rab'  -- 0/7.2k (0%)
        \\transfer `rab/raba' 
        `raba' at 0 (0%) [Connecting...]
        \\transfer `rab/rabb' 
        `rabb' at 0 (0%) [Waiting for response...]
        [2] mirror -c /tmp/test_controllerbsn4wlu2/remote/rb /tmp/test_controllerbsn4wlu2/local/  -- 374/9.3k (4%) 153 B/s
        \\transfer `rba' 
        `rba' at 159 (3%) 77b/s eta:51s [Receiving data]
        \\transfer `rbb' 
        `rbb' at 153 (2%) 76b/s eta:66s [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_queue = [
            LftpJobStatus(
                job_id=1, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.QUEUED, name="rc", flags="-c"
            ),
        ]
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="ra", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(249, 8396, 3, 100, None)
        golden_job1.add_active_file_transfer_state("raa", LftpJobStatus.TransferState(None, None, None, 100, 8))
        golden_job1.add_active_file_transfer_state(
            "rab/raba", LftpJobStatus.TransferState(None, None, None, None, None)
        )
        golden_job1.add_active_file_transfer_state(
            "rab/rabb", LftpJobStatus.TransferState(None, None, None, None, None)
        )
        golden_job2 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="rb", flags="-c"
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(374, 9523, 4, 153, None)
        golden_job2.add_active_file_transfer_state("rba", LftpJobStatus.TransferState(None, None, None, 77, 51))
        golden_job2.add_active_file_transfer_state("rbb", LftpJobStatus.TransferState(None, None, None, 76, 66))
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_queue) + len(golden_jobs), len(statuses))
        statuses_queue = [j for j in statuses if j.state == LftpJobStatus.State.QUEUED]
        self.assertEqual(golden_queue, statuses_queue)
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_1(self):
        """1 job, 1 file, no chunks"""
        output = """
        [0] queue (sftp://someone:@localhost)
        sftp://someone:@localhost/home/someone
        Now executing: [1] pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/
        [1] pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/
        sftp://someone:@localhost/home/someone
        `/tmp/test_lftp/remote/c' at 4585 (3%) 1.2K/s eta:2m [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.RUNNING, name="c", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 1228, 2 * 60)
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_2(self):
        """1 job, 1 dir, no units in local size"""
        output = """
        [0] queue (sftp://someone:@localhost)  -- 90 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp_rm_s6oau/remote/a /tmp/test_lftp_rm_s6oau/local/ -- 345/26M (0%) 90 B/s
        [1] mirror -c /tmp/test_lftp_rm_s6oau/remote/a /tmp/test_lftp_rm_s6oau/local/  -- 345/26M (0%) 90 B/s
        \\transfer `aa' 
        `aa' at 315 (1%) 90b/s eta:4m [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(345, 26 * 1024 * 1024, 0, 90, None)
        golden_job1.add_active_file_transfer_state("aa", LftpJobStatus.TransferState(None, None, None, 90, 4 * 60))
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_3(self):
        """1 job, 1 file, chunks"""
        output = r"""
        [0] queue (sftp://someone:@localhost) 
        sftp://someone:@localhost/home/someone
        Now executing: [1] pget -c /tmp/test_lftp/remote/A.b.C.rar -o /tmp/lftp/
        [1] pget -c /tmp/test_lftp/remote/A.b.C.rar -o /tmp/lftp/ 
        sftp://someone:@localhost/home/someone
        `/tmp/test_lftp/remote/A.b.C.rar', got 2622559389 of 3274103236 (80%) 
        \chunk 0-2752841944
        `/tmp/test_lftp/remote/A.b.C.rar' at 2622559389 (0%) [Receiving data]
        \chunk 3143787913-3274103235 
        `/tmp/test_lftp/remote/A.b.C.rar' at 3143787913 (0%) [Connecting...]
        \chunk 3013472590-3143787912 
        `/tmp/test_lftp/remote/A.b.C.rar' at 3013472590 (0%) [Connecting...]
        \chunk 2883157267-3013472589 
        `/tmp/test_lftp/remote/A.b.C.rar' at 2883157267 (0%) [Connecting...]
        \chunk 2752841944-2883157266 
        `/tmp/test_lftp/remote/A.b.C.rar' at 2752841944 (0%) [Connecting...]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.RUNNING, name="A.b.C.rar", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(2622559389, 3274103236, 80, None, None)
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_quotes(self):
        output = """
        [0] queue (sftp://someone:@localhost)
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp/remote/e e /tmp/test_lftp/local/ -- 0/132k (0%)
                -[2] pget -c /tmp/test_lftp/remote/d d -o /tmp/test_lftp/local/
        [1] mirror -c /tmp/test_lftp/remote/e e /tmp/test_lftp/local/  -- 0/132k (0%)
        \\transfer `e e a'
        `e e a' at 11804 (9%) 1003b/s eta:2m [Receiving data]
        [2] pget -c /tmp/test_lftp/remote/d d -o /tmp/test_lftp/local/
        sftp://someone:@localhost/home/someone
        `/tmp/test_lftp/remote/d d' at 11982 (9%) 998b/s eta:2m [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="e e", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(0, 132 * 1024, 0, None, None)
        golden_job1.add_active_file_transfer_state("e e a", LftpJobStatus.TransferState(None, None, None, 1003, 2 * 60))
        golden_job2 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.RUNNING, name="d d", flags="-c"
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 998, 2 * 60)
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_getting_file_list(self):
        output = """
        [0] queue (sftp://someone:@localhost)
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp/remote/e e /tmp/test_lftp/local/
                -[2] pget -c /tmp/test_lftp/remote/d d -o /tmp/test_lftp/local/
        [1] mirror -c /tmp/test_lftp/remote/e e /tmp/test_lftp/local/
        Getting file list (25) [Receiving data]
        [2] pget -c /tmp/test_lftp/remote/d d -o /tmp/test_lftp/local/
        sftp://someone:@localhost/home/someone
        `/tmp/test_lftp/remote/d d' at 23 (0%) [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="e e", flags="-c"
        )
        golden_job2 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.RUNNING, name="d d", flags="-c"
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(None, None, None, None, None)
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_mirror_empty(self):
        # '-o' in filename
        output = """
        [0] queue (sftp://someone:@localhost)  -- 59 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [2] mirror -c /tmp/test_lftp_1d7axxcf/remote/a /tmp/test_lftp_1d7axxcf/local/ -- 100/100 (100%) 59 B/s
        [2] mirror -c /tmp/test_lftp_1d7axxcf/remote/a /tmp/test_lftp_1d7axxcf/local/  -- 100/100 (100%) 59 B/s
        \\transfer `aa' 
        `aa' at 59 (59%)
        \\mirror `Sample' 
        Sample: 
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(100, 100, 100, 59, None)
        golden_job1.add_active_file_transfer_state("aa", LftpJobStatus.TransferState(None, None, None, None, None))
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_mirror_mkdir(self):
        output = """        
        [0] queue (sftp://someone:@localhost:22) 
        sftp://someone:@localhost:22/home/someone
        Now executing: [1] mirror -c /tmp/test_controllerxnx7xw6x/remote/ra /tmp/test_controllerxnx7xw6x/local/ -- 0/1.1k (0%)
        [1] mirror -c /tmp/test_controllerxnx7xw6x/remote/ra /tmp/test_controllerxnx7xw6x/local/  -- 0/1.1k (0%)
        \\transfer `raa' 
        `raa' at 0 (0%) [Connecting...]
        \\mirror `rab' 
        mkdir `/tmp/test_controllerxnx7xw6x/local/ra/rab' []
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="ra", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(0, 1126, 0, None, None)
        golden_job1.add_active_file_transfer_state("raa", LftpJobStatus.TransferState(None, None, None, None, None))
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_connecting(self):
        output = """
        [0] queue (sftp://someone:@localhost) 
        sftp://someone:@localhost
        Now executing: [1] pget -c /tmp/test_lftp_jsecvi6m/remote/c -o /tmp/test_lftp_jsecvi6m/local/
        [1] pget -c /tmp/test_lftp_jsecvi6m/remote/c -o /tmp/test_lftp_jsecvi6m/local/ 
        sftp://someone:@localhost
        `/tmp/test_lftp_jsecvi6m/remote/c' at 0 [Connecting...]
        [2] mirror -c /tmp/test_lftp_yb58ogg6/remote/a /tmp/test_lftp_yb58ogg6/local/ 
        cd `/tmp/test_lftp_yb58ogg6/remote/a' [Connecting...]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.RUNNING, name="c", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(None, None, None, None, None)
        golden_job2 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_almost_done(self):
        """Almost done job has a special shorter 'at' line for child file"""
        output = """
        [0] queue (sftp://someone:@localhost)  -- 98 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [3] mirror -c /tmp/test_lftp_sbz92f__/remote/c'c'c'c /tmp/test_lftp_sbz92f__/local/ -- 100/100 (100%) 98 B/s
        [3] mirror -c /tmp/test_lftp_sbz92f__/remote/c'c'c'c /tmp/test_lftp_sbz92f__/local/  -- 100/100 (100%) 98 B/s
        \\transfer `c'''c.txt' 
        `c'''c.txt' at 100 (100%)
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=3, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="c'c'c'c", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(100, 100, 100, 98, None)
        golden_job1.add_active_file_transfer_state(
            "c'''c.txt", LftpJobStatus.TransferState(None, None, None, None, None)
        )
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_empty(self):
        output = """
        [0] queue (sftp://someone:@localhost) 
        sftp://someone:@localhost
        Now executing: [2] mirror -c /tmp/test_lftp_yb58ogg6/remote/a /tmp/test_lftp_yb58ogg6/local/
        [2] mirror -c /tmp/test_lftp_yb58ogg6/remote/a /tmp/test_lftp_yb58ogg6/local/ 
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job2 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_jobs = [golden_job2]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_with_done_line(self):
        output = """
        [0] queue (sftp://someone:@localhost)  -- 59 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [2] mirror -c /tmp/test_lftp_1d7axxcf/remote/a /tmp/test_lftp_1d7axxcf/local/ -- 100/100 (100%) 59 B/s
        [2] mirror -c /tmp/test_lftp_1d7axxcf/remote/a /tmp/test_lftp_1d7axxcf/local/  -- 100/100 (100%) 59 B/s
        \\transfer `aa' 
        `aa' at 59 (59%) 
        [0] Done (queue (sftp://someone:@localhost))
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(100, 100, 100, 59, None)
        golden_job1.add_active_file_transfer_state("aa", LftpJobStatus.TransferState(None, None, None, None, None))
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    # --- FTPS fixtures --------------------------------------------------------
    # Built from real lftp FTPS `jobs -v` output (see ftps-jobs-v-samples.md):
    # lftp prints the `ftp://` scheme (not `ftps://`); the queue header is
    # `[0] queue (ftp://user:pass@host:21) -- <rate>`; FTPS transfer status
    # strings include `[Receiving data/TLS]` and `[Logging in...]`. These
    # exercise the widened `(?:sftp|ftp)://` queue-header regexes and the
    # `_parse_pget_header_block` `://` connection-line check (formerly
    # `"sftp" not in lines[0]`). The pget flag is `-c` because that is what
    # SeedSync's `queue()` always emits (the doc's `-n 4` was a manual capture).

    def test_jobs_ftps_mirror_in_progress(self):
        """FTPS mirror in progress: ftp:// queue header + parallel files with
        the TLS-flavored status strings. Exercises the widened queue-header
        regex and confirms the mirror path parses identically to SFTP."""
        output = r"""
        [0] queue (ftp://user:pass@buzz.seedhost.eu:21)  -- 2.71 MiB/s
        ftp://user:pass@buzz.seedhost.eu:21/
        Now executing: [1] mirror -c /downloads/ready_local/Slow.Horses /tmp/m -- 7.4M/22G (0%) 2.71 MiB/s
        [1] mirror -c /downloads/ready_local/Slow.Horses /tmp/m  -- 7.4M/22G (0%) 2.71 MiB/s
        \transfer `Slow.Horses.S03E01.mkv'
        `Slow.Horses.S03E01.mkv' at 0 (0%) [Logging in...]
        \transfer `Slow.Horses.S03E02.mkv'
        `Slow.Horses.S03E02.mkv' at 1048576 (4%) 2.71M/s eta:2h [Receiving data/TLS]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1,
            job_type=LftpJobStatus.Type.MIRROR,
            state=LftpJobStatus.State.RUNNING,
            name="Slow.Horses",
            flags="-c",
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(7759462, 23622320128, 0, 2841640, None)
        golden_job1.add_active_file_transfer_state(
            "Slow.Horses.S03E01.mkv", LftpJobStatus.TransferState(None, None, None, None, None)
        )
        golden_job1.add_active_file_transfer_state(
            "Slow.Horses.S03E02.mkv", LftpJobStatus.TransferState(None, None, None, 2841640, 7200)
        )
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_ftps_pget_in_progress(self):
        """FTPS single-file pget in progress (the high-value case): the bare
        `ftp://...` connection line directly under the `[1] pget ...` header
        must be accepted as the connection-URL line. Before widening
        `_parse_pget_header_block`'s `"sftp" not in lines[0]` check to `"://"`,
        this raised ValueError and the running download reported no progress."""
        output = r"""
        [0] queue (ftp://user:pass@buzz.seedhost.eu:21)  -- 7.99 MiB/s
        ftp://user:pass@buzz.seedhost.eu:21/
        Now executing: [1] pget -c /downloads/ready_local/Slow.Horses/Slow.Horses.S03E01.mkv -o /tmp/f.bin -- 7.99 MiB/s
        [1] pget -c /downloads/ready_local/Slow.Horses/Slow.Horses.S03E01.mkv -o /tmp/f.bin  -- 7.99 MiB/s
        ftp://user:pass@buzz.seedhost.eu:21/
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1,
            job_type=LftpJobStatus.Type.PGET,
            state=LftpJobStatus.State.RUNNING,
            name="Slow.Horses.S03E01.mkv",
            flags="-c",
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(None, None, None, None, None)
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_ftps_pget_with_chunk_data(self):
        """FTPS pget with a chunk-data line following the ftp:// connection
        line (variant of the pget case with mid-flight progress)."""
        output = r"""
        [0] queue (ftp://user:pass@buzz.seedhost.eu:21)  -- 7.99 MiB/s
        ftp://user:pass@buzz.seedhost.eu:21/
        Now executing: [1] pget -c /downloads/Slow.Horses.S03E01.mkv -o /tmp/f.bin -- 7.99 MiB/s
        [1] pget -c /downloads/Slow.Horses.S03E01.mkv -o /tmp/f.bin  -- 7.99 MiB/s
        ftp://user:pass@buzz.seedhost.eu:21/
        `/downloads/Slow.Horses.S03E01.mkv' at 8380416 (1%) 7.99M/s eta:3m [Receiving data/TLS]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1,
            job_type=LftpJobStatus.Type.PGET,
            state=LftpJobStatus.State.RUNNING,
            name="Slow.Horses.S03E01.mkv",
            flags="-c",
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 8378122, 180)
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_ftps_queue_stopped(self):
        """FTPS queue in the stopped state: the ftp:// queue header plus a
        `Queue is stopped.` / `Commands queued:` block must parse to the queued
        job. Exercises the widened queue-header regex on the stopped path."""
        output = r"""
        [0] queue (ftp://user:pass@buzz.seedhost.eu:21)
        ftp://user:pass@buzz.seedhost.eu:21/
        Queue is stopped.
        Commands queued:
         1. mirror -c /downloads/ready_local/Slow.Horses /tmp/m
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))
        self.assertEqual("Slow.Horses", statuses[0].name)
        self.assertEqual(LftpJobStatus.State.QUEUED, statuses[0].state)
        self.assertEqual(LftpJobStatus.Type.MIRROR, statuses[0].type)

    def test_redact_credentials(self):
        """Passwords in scheme://user:pass@host URLs are scrubbed before logging
        (FTPS always embeds the password in jobs -v output); empty-password and
        non-URL lines are left untouched."""
        # FTPS and password-auth SFTP: password redacted, rest intact.
        self.assertEqual(
            "ftp://user:***@buzz.seedhost.eu:21/",
            jsp.redact_credentials("ftp://user:hunter2@buzz.seedhost.eu:21/"),
        )
        self.assertEqual(
            "sftp://user:***@host:22/home/user",
            jsp.redact_credentials("sftp://user:s3cret@host:22/home/user"),
        )
        # Empty password (key-based SFTP) and non-URL lines: unchanged.
        self.assertEqual("sftp://someone:@localhost", jsp.redact_credentials("sftp://someone:@localhost"))
        self.assertEqual(
            "`Slow.Horses.S03E01.mkv' at 0 (0%) [Receiving data/TLS]",
            jsp.redact_credentials("`Slow.Horses.S03E01.mkv' at 0 (0%) [Receiving data/TLS]"),
        )
        # A full jobs -v block: no cleartext password survives, structure intact.
        redacted = jsp.redact_credentials("[0] queue (ftp://user:pw@host:21)\n\tftp://user:pw@host:21/")
        self.assertNotIn("pw@", redacted)
        self.assertIn("ftp://user:***@host:21", redacted)

    def test_jobs_missing_pget_data_line(self):
        output = """
        [0] queue (sftp://seedsynctest:@localhost:22) 
        sftp://seedsynctest:@localhost:22/home/seedsynctest
        Now executing: [3] mirror -c /tmp/test_lftp_ns99k0im/remote/c -o c /tmp/test_lftp_ns99k0im/local/
        -[4] pget -c /tmp/test_lftp_ns99k0im/remote/d -o d.txt -o /tmp/test_lftp_ns99k0im/local/
        [3] mirror -c /tmp/test_lftp_ns99k0im/remote/c -o c /tmp/test_lftp_ns99k0im/local/ 
        Getting file list (162) [Receiving data]
        [4] pget -c /tmp/test_lftp_ns99k0im/remote/d -o d.txt -o /tmp/test_lftp_ns99k0im/local/ 
        sftp://seedsynctest:@localhost:22/home/seedsynctest
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=3, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="c -o c", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(None, None, None, None, None)
        golden_job2 = LftpJobStatus(
            job_id=4, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.RUNNING, name="d -o d.txt", flags="-c"
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(None, None, None, None, None)
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_pget_no_data_line_followed_by_job_header(self):
        """Regression for #555: a pget header with no data line (just connected,
        nothing transferred yet) immediately followed by another job's header
        must NOT consume that successor header.

        Before the fix '_parse_pget_header_block' unconditionally popped the line
        after 'sftp' as the data line, so the next job's '[2] mirror ...' header
        was silently dropped and only one job was parsed.
        """
        output = """
        [0] queue (sftp://someone:@localhost)
        sftp://someone:@localhost/home/someone
        Now executing: [1] pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/
        -[2] mirror -c /tmp/test_lftp/remote/a /tmp/test_lftp/local/
        [1] pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/
        sftp://someone:@localhost/home/someone
        [2] mirror -c /tmp/test_lftp/remote/a /tmp/test_lftp/local/
        cd `/tmp/test_lftp/remote/a' [Connecting...]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.RUNNING, name="c", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(None, None, None, None, None)
        golden_job2 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_raises_error_on_bad_status(self):
        output = """
        [0] queue (sftp://someone:@localhost) 
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_controllerw0sbqxe_/remote/ra /tmp/test_controllerw0sbqxe_/local/ -- 0/1.1k (0%)
        -[2] mirror -c /tmp/test_controllerw0sbqxe_/remote/rb /tmp/test_controllerw0sbqxe_/local/ -- 49/9.3k (0%)
        Commands queued:
        1.  pget -c "/tmp/test_controllerw0sbqxe_/remote/rc" -o "/tmp/test_controllerw0sbqxe_/local/" 
        bad string uh oh
        """
        parser = LftpJobStatusParser()
        with self.assertRaises(LftpJobStatusParserError):
            parser.parse(output)

    def test_jobs_special_char_1(self):
        # Apostrophe/single quote
        output = """
        [0] queue (sftp://someone:@localhost)  -- 18 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp_g6z3_el7/remote/aaa'aaa /tmp/test_lftp_g6z3_el7/local/ -- 36/128 (28%) 18 B/s
        -[2] pget -c /tmp/test_lftp_g6z3_el7/remote/b''b''b.txt -o /tmp/test_lftp_g6z3_el7/local/
        Commands queued:
        1.  mirror -c "/tmp/test_lftp_g6z3_el7/remote/c'c'c'c"  "/tmp/test_lftp_g6z3_el7/local/" 
        2.  pget -c "/tmp/test_lftp_g6z3_el7/remote/d'''d.txt" -o "/tmp/test_lftp_g6z3_el7/local/" 
        [1] mirror -c /tmp/test_lftp_g6z3_el7/remote/aaa'aaa /tmp/test_lftp_g6z3_el7/local/  -- 36/128 (28%) 18 B/s
        \\transfer `aa'aa'aa.txt' 
        `aa'aa'aa.txt' at 21 (16%) [Receiving data]
        [2] pget -c /tmp/test_lftp_g6z3_el7/remote/b''b''b.txt -o /tmp/test_lftp_g6z3_el7/local/ 
        sftp://someone:@localhost/home/someone
        `/tmp/test_lftp_g6z3_el7/remote/b''b''b.txt' at 210 (82%) 94b/s eta:0s [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_queue = [
            LftpJobStatus(
                job_id=1,
                job_type=LftpJobStatus.Type.MIRROR,
                state=LftpJobStatus.State.QUEUED,
                name="c'c'c'c",
                flags="-c",
            ),
            LftpJobStatus(
                job_id=2,
                job_type=LftpJobStatus.Type.PGET,
                state=LftpJobStatus.State.QUEUED,
                name="d'''d.txt",
                flags="-c",
            ),
        ]
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="aaa'aaa", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(36, 128, 28, 18, None)
        golden_job1.add_active_file_transfer_state(
            "aa'aa'aa.txt", LftpJobStatus.TransferState(None, None, None, None, None)
        )
        golden_job2 = LftpJobStatus(
            job_id=2,
            job_type=LftpJobStatus.Type.PGET,
            state=LftpJobStatus.State.RUNNING,
            name="b''b''b.txt",
            flags="-c",
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 94, 0)
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_queue) + len(golden_jobs), len(statuses))
        statuses_queue = [j for j in statuses if j.state == LftpJobStatus.State.QUEUED]
        self.assertEqual(golden_queue, statuses_queue)
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_special_char_2(self):
        # Double quote
        output = """
        [0] queue (sftp://someone:@localhost)  -- 12 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp_w8d2q1ot/remote/aaa"aaa /tmp/test_lftp_w8d2q1ot/local/ -- 19/128 (14%) 12 B/s
        -[2] pget -c /tmp/test_lftp_w8d2q1ot/remote/b""b""b.txt -o /tmp/test_lftp_w8d2q1ot/local/
        Commands queued:
        1.  mirror -c "/tmp/test_lftp_w8d2q1ot/remote/c\"c\"c\"c"  "/tmp/test_lftp_w8d2q1ot/local/" 
        2.  pget -c "/tmp/test_lftp_w8d2q1ot/remote/d\"\"\"d.txt" -o "/tmp/test_lftp_w8d2q1ot/local/" 
        [1] mirror -c /tmp/test_lftp_w8d2q1ot/remote/aaa"aaa /tmp/test_lftp_w8d2q1ot/local/  -- 19/128 (14%) 12 B/s
        \\transfer `aa"aa"aa.txt' 
        `aa"aa"aa.txt' at 16 (12%) [Receiving data]
        [2] pget -c /tmp/test_lftp_w8d2q1ot/remote/b""b""b.txt -o /tmp/test_lftp_w8d2q1ot/local/ 
        sftp://someone:@localhost/home/someone
        `/tmp/test_lftp_w8d2q1ot/remote/b""b""b.txt' at 203 (79%) 29b/s eta:2s [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_queue = [
            LftpJobStatus(
                job_id=1,
                job_type=LftpJobStatus.Type.MIRROR,
                state=LftpJobStatus.State.QUEUED,
                name='c"c"c"c',
                flags="-c",
            ),
            LftpJobStatus(
                job_id=2,
                job_type=LftpJobStatus.Type.PGET,
                state=LftpJobStatus.State.QUEUED,
                name='d"""d.txt',
                flags="-c",
            ),
        ]
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name='aaa"aaa', flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(19, 128, 14, 12, None)
        golden_job1.add_active_file_transfer_state(
            'aa"aa"aa.txt', LftpJobStatus.TransferState(None, None, None, None, None)
        )
        golden_job2 = LftpJobStatus(
            job_id=2,
            job_type=LftpJobStatus.Type.PGET,
            state=LftpJobStatus.State.RUNNING,
            name='b""b""b.txt',
            flags="-c",
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 29, 2)
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_queue) + len(golden_jobs), len(statuses))
        statuses_queue = [j for j in statuses if j.state == LftpJobStatus.State.QUEUED]
        self.assertEqual(golden_queue, statuses_queue)
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_special_char_3(self):
        # Mix of single quotes, double quotes and spaces
        output = """
        [0] queue (sftp://someone:@localhost)  -- 15 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp_m9mxjip7/remote/a' aa"aaa /tmp/test_lftp_m9mxjip7/local/ -- 48/128 (37%) 15 B/s
        -[2] pget -c /tmp/test_lftp_m9mxjip7/remote/"b ' "b" ' "b.txt -o /tmp/test_lftp_m9mxjip7/local/
        Commands queued:
        1.  mirror -c "/tmp/test_lftp_m9mxjip7/remote/'c\" c \" 'c' \"c\""  "/tmp/test_lftp_m9mxjip7/local/" 
        2.  pget -c "/tmp/test_lftp_m9mxjip7/remote/'d\" ' \" ' \"d.txt" -o "/tmp/test_lftp_m9mxjip7/local/" 
        [1] mirror -c /tmp/test_lftp_m9mxjip7/remote/a' aa"aaa /tmp/test_lftp_m9mxjip7/local/  -- 48/128 (37%) 15 B/s
        \\transfer `aa"a ' a"aa.txt' 
        `aa"a ' a"aa.txt' at 43 (33%) 15b/s eta:6s [Receiving data]
        [2] pget -c /tmp/test_lftp_m9mxjip7/remote/"b ' "b" ' "b.txt -o /tmp/test_lftp_m9mxjip7/local/ 
        sftp://someone:@localhost/home/someone
        `/tmp/test_lftp_m9mxjip7/remote/"b ' "b" ' "b.txt' at 236 (92%) 26b/s eta:1s [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_queue = [
            LftpJobStatus(
                job_id=1,
                job_type=LftpJobStatus.Type.MIRROR,
                state=LftpJobStatus.State.QUEUED,
                name='\'c" c " \'c\' "c"',
                flags="-c",
            ),
            LftpJobStatus(
                job_id=2,
                job_type=LftpJobStatus.Type.PGET,
                state=LftpJobStatus.State.QUEUED,
                name="'d\" ' \" ' \"d.txt",
                flags="-c",
            ),
        ]
        golden_job1 = LftpJobStatus(
            job_id=1,
            job_type=LftpJobStatus.Type.MIRROR,
            state=LftpJobStatus.State.RUNNING,
            name="a' aa\"aaa",
            flags="-c",
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(48, 128, 37, 15, None)
        golden_job1.add_active_file_transfer_state(
            'aa"a \' a"aa.txt', LftpJobStatus.TransferState(None, None, None, 15, 6)
        )
        golden_job2 = LftpJobStatus(
            job_id=2,
            job_type=LftpJobStatus.Type.PGET,
            state=LftpJobStatus.State.RUNNING,
            name='"b \' "b" \' "b.txt',
            flags="-c",
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 26, 1)
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_queue) + len(golden_jobs), len(statuses))
        statuses_queue = [j for j in statuses if j.state == LftpJobStatus.State.QUEUED]
        self.assertEqual(golden_queue, statuses_queue)
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_special_char_4(self):
        # '-o' in filename
        output = """
        [0] queue (sftp://someone:@localhost)  -- 16 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp_xi6gkbhv/remote/a -o a /tmp/test_lftp_xi6gkbhv/local/ -- 60/128 (46%) 16 B/s
        -[2] pget -c /tmp/test_lftp_xi6gkbhv/remote/b -o b.txt -o /tmp/test_lftp_xi6gkbhv/local/
        Commands queued:
        1.  mirror -c "/tmp/test_lftp_xi6gkbhv/remote/c -o c"  "/tmp/test_lftp_xi6gkbhv/local/" 
        2.  pget -c "/tmp/test_lftp_xi6gkbhv/remote/d -o d.txt" -o "/tmp/test_lftp_xi6gkbhv/local/" 
        [1] mirror -c /tmp/test_lftp_xi6gkbhv/remote/a -o a /tmp/test_lftp_xi6gkbhv/local/  -- 60/128 (46%) 16 B/s
        \\transfer `a -o a.txt' 
        `a -o a.txt' at 55 (42%) 16b/s eta:4s [Receiving data]
        [2] pget -c /tmp/test_lftp_xi6gkbhv/remote/b -o b.txt -o /tmp/test_lftp_xi6gkbhv/local/ 
        sftp://someone:@localhost/home/someone
        `/tmp/test_lftp_xi6gkbhv/remote/b -o b.txt' at 240 (93%) 26b/s eta:1s [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_queue = [
            LftpJobStatus(
                job_id=1,
                job_type=LftpJobStatus.Type.MIRROR,
                state=LftpJobStatus.State.QUEUED,
                name="c -o c",
                flags="-c",
            ),
            LftpJobStatus(
                job_id=2,
                job_type=LftpJobStatus.Type.PGET,
                state=LftpJobStatus.State.QUEUED,
                name="d -o d.txt",
                flags="-c",
            ),
        ]
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a -o a", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(60, 128, 46, 16, None)
        golden_job1.add_active_file_transfer_state("a -o a.txt", LftpJobStatus.TransferState(None, None, None, 16, 4))
        golden_job2 = LftpJobStatus(
            job_id=2, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.RUNNING, name="b -o b.txt", flags="-c"
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(None, None, None, 26, 1)
        golden_jobs = [golden_job1, golden_job2]
        self.assertEqual(len(golden_queue) + len(golden_jobs), len(statuses))
        statuses_queue = [j for j in statuses if j.state == LftpJobStatus.State.QUEUED]
        self.assertEqual(golden_queue, statuses_queue)
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_chmod(self):
        output = """
        [0] queue (sftp://someone:@localhost:22)  -- 12.26 MiB/s
        sftp://someone:@localhost:22/remote/path
        Now executing: [3] mirror -c /remote/path/Space.Trek.S23E03.720p /local/path/ -- 985M/985M (100%)
            -[4] mirror -c /remote/path/Star.Battle.Movie /local/path/ -- 116M/1.2G (9%) 12.26 MiB/s
        [3] mirror -c /remote/path/Space.Trek.S23E03.720p /local/path/  -- 985M/985M (100%)
        chmod Space.Trek.S23E03.720p.r06 
        file:/local/path/Space.Trek.S23E03.720p
        `Space.Trek.S23E03.720p.r06' []
        chmod Space.Trek.S23E03.720p.r07 
        file:/local/path/Space.Trek.S23E03.720p
        `Space.Trek.S23E03.720p.r07' []
        chmod Space.Trek.S23E03.720p.r08 
        file:/local/path/Space.Trek.S23E03.720p
        `Space.Trek.S23E03.720p.r08' []
        chmod Space.Trek.S23E03.720p.r09 
        file:/local/path/Space.Trek.S23E03.720p
        `Space.Trek.S23E03.720p.r09' []
        [4] mirror -c /remote/path/Star.Battle.Movie /local/path/  -- 116M/1.2G (9%) 12.26 MiB/s
        \\transfer `star.battle.movie.720p.r07' 
        `star.battle.movie.720p.r07', got 44628032 of 50000000 (89%) 1.10M/s eta:5s 
        \\chunk 9011200-25000000
        `star.battle.movie.720p.r07' at 19628032 (25%) 1.10M/s eta:5s [Receiving data]
        \\transfer `star.battle.movie.720p.r08' 
        `star.battle.movie.720p.r08', got 15237120 of 50000000 (30%) 2.04M/s 
        \\chunk 0-25000000
        `star.battle.movie.720p.r08' at 13664256 (27%) 1.36M/s eta:8s [Receiving data]
        \\chunk 37500000-49999999 
        `star.battle.movie.720p.r08' at 38581344 (8%) 696.2K/s eta:16s [Receiving data]
        \\chunk 25000000-37499999 
        `star.battle.movie.720p.r08' at 25491520 (3%) [Receiving data]
        \\transfer `star.battle.movie.720p.r09' 
        `star.battle.movie.720p.r09', got 21692416 of 50000000 (43%) 4.05M/s eta:16s 
        \\chunk 0-12500000
        `star.battle.movie.720p.r09' at 12419072 (24%) 1.28M/s eta:0s [Receiving data]
        \\chunk 37500000-49999999 
        `star.battle.movie.720p.r09' at 38843488 (10%) 662.8K/s eta:16s [Receiving data]
        \\chunk 25000000-37499999 
        `star.battle.movie.720p.r09' at 28047424 (24%) 963.8K/s eta:10s [Receiving data]
        \\chunk 12500000-24999999 
        `star.battle.movie.720p.r09' at 17382432 (39%) 1.19M/s eta:6s [Receiving data]
        \\transfer `star.battle.movie.720p.r10' 
        `star.battle.movie.720p.r10', got 33930272 of 50000000 (67%) 5.06M/s eta:6s 
        \\chunk 37500000-49999999 
        `star.battle.movie.720p.r10' at 43037792 (44%) 1.16M/s eta:6s [Receiving data]
        \\chunk 25000000-37499999 
        `star.battle.movie.720p.r10' at 32503872 (60%) 1.19M/s eta:4s [Receiving data]
        \\chunk 12500000-24999999 
        `star.battle.movie.720p.r10' at 20888608 (67%) 1.33M/s eta:3s [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)

        golden_job1 = LftpJobStatus(
            job_id=3,
            job_type=LftpJobStatus.Type.MIRROR,
            state=LftpJobStatus.State.RUNNING,
            name="Space.Trek.S23E03.720p",
            flags="-c",
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(1032847360, 1032847360, 100, None, None)

        golden_job2 = LftpJobStatus(
            job_id=4,
            job_type=LftpJobStatus.Type.MIRROR,
            state=LftpJobStatus.State.RUNNING,
            name="Star.Battle.Movie",
            flags="-c",
        )
        golden_job2.total_transfer_state = LftpJobStatus.TransferState(121634816, 1288490188, 9, 12855541, None)
        golden_job2.add_active_file_transfer_state(
            "star.battle.movie.720p.r07", LftpJobStatus.TransferState(44628032, 50000000, 89, 1153433, 5)
        )
        golden_job2.add_active_file_transfer_state(
            "star.battle.movie.720p.r08", LftpJobStatus.TransferState(15237120, 50000000, 30, 2139095, None)
        )
        golden_job2.add_active_file_transfer_state(
            "star.battle.movie.720p.r09", LftpJobStatus.TransferState(21692416, 50000000, 43, 4246732, 16)
        )
        golden_job2.add_active_file_transfer_state(
            "star.battle.movie.720p.r10", LftpJobStatus.TransferState(33930272, 50000000, 67, 5305794, 6)
        )

        self.assertEqual(2, len(statuses))
        self.assertEqual(golden_job1, statuses[0])
        self.assertEqual(golden_job2, statuses[1])

    def test_jobs_chmod_two_liner(self):
        output = """
        [0] queue (sftp://someone:@localhost:22)  -- 1.8 KiB/s
        sftp://someone:@localhost:22/remote/path
        Now executing: [1] mirror -c /remote/path/Space.Trek /local/path/ -- 3.1k/617M (0%) 1.8 KiB/s
        [1] mirror -c /remote/path/Space.Trek /local/path/  -- 3.1k/617M (0%) 1.8 KiB/s
        \\mirror `Space.Trek.S08E04' 
        chmod Space.Trek.S08E04.sfv 
            file:/local/path/Space.Trek/Space.Trek.S08E04
        \\mirror `Space.Trek.S08E05'  -- 605/51M (0%)
        \\transfer `Space.Trek.S08E05/space.trek.s08e05.r06' 
            `space.trek.s08e05.r06' at 0 (0%) [Waiting for response...]
        \\mirror `Space.Trek.S08E06'  -- 1.6k/517M (0%) 932 B/s
        \\transfer `Space.Trek.S08E06/space.trek.s08e06.nfo' 
            `space.trek.s08e06.nfo' at 932 (100%) [Receiving data]
        \\mirror `Space.Trek.S08E07'  -- 932/51M (0%) 932 B/s
        \\transfer `Space.Trek.S08E07/space.trek.s08e07.nfo' 
        `space.trek.s08e07.nfo' at 932 (100%) [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)

        golden_job1 = LftpJobStatus(
            job_id=1,
            job_type=LftpJobStatus.Type.MIRROR,
            state=LftpJobStatus.State.RUNNING,
            name="Space.Trek",
            flags="-c",
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(3174, 646971392, 0, 1843, None)
        golden_job1.add_active_file_transfer_state(
            "Space.Trek.S08E05/space.trek.s08e05.r06", LftpJobStatus.TransferState(None, None, None, None, None)
        )
        golden_job1.add_active_file_transfer_state(
            "Space.Trek.S08E06/space.trek.s08e06.nfo", LftpJobStatus.TransferState(None, None, None, None, None)
        )
        golden_job1.add_active_file_transfer_state(
            "Space.Trek.S08E07/space.trek.s08e07.nfo", LftpJobStatus.TransferState(None, None, None, None, None)
        )
        self.assertEqual(1, len(statuses))
        self.assertEqual(golden_job1, statuses[0])

    def test_jobs_chmod_2(self):
        output = """
        jobs -v
        [0] queue (sftp://someone:@localhost:22)  -- 3.45 MiB/s
        sftp://someone:@localhost:22/remote/path
        Now executing: [1] mirror -c /remote/path/Space.Trek /media/WD/Videos/temp/ -- 7.8M/429M (1%) 1.01 MiB/s (52%) 2.44 MiB/s
        [1] mirror -c /remote/path/Space.Trek /media/WD/Videos/temp/  -- 7.8M/429M (1%) 1.01 MiB/s
        \\transfer `Space.Trek.mkv' 
        `Space.Trek.mkv', got 7700480 of 425302375 (1%) 1.01M/s eta:7m 
        \\chunk 0-106325596
        `Space.Trek.mkv' at 1867776 (0%) 255.6K/s eta:7m [Receiving data]
        \\chunk 318976782-425302374 
        `Space.Trek.mkv' at 320910094 (1%) 257.6K/s eta:7m [Receiving data]
        \\chunk 212651189-318976781 
        `Space.Trek.mkv' at 214584501 (1%) 257.7K/s eta:7m [Receiving data]
        \\chunk 106325596-212651188 
        `Space.Trek.mkv' at 108291676 (1%) 259.4K/s eta:7m [Receiving data]
        \\mirror `Screens'  -- 0/2.8M (0%)
        chmod ./Space.Trek.Screen0001.png 
        file:/media/WD/Videos/temp/Space.Trek/Screens
        chmod ./Space.Trek.Screen0002.png 
        file:/media/WD/Videos/temp/Space.Trek/Screens
        chmod ./Space.Trek.Screen0003.png 
        file:/media/WD/Videos/temp/Space.Trek/Screens
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)

        golden_job1 = LftpJobStatus(
            job_id=1,
            job_type=LftpJobStatus.Type.MIRROR,
            state=LftpJobStatus.State.RUNNING,
            name="Space.Trek",
            flags="-c",
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(8178892, 449839104, 1, 1059061, None)
        golden_job1.add_active_file_transfer_state(
            "Space.Trek.mkv", LftpJobStatus.TransferState(7700480, 425302375, 1, 1059061, 420)
        )

        self.assertEqual(1, len(statuses))
        self.assertEqual(golden_job1, statuses[0])

    def test_removes_jobs_command(self):
        output = """
        jobs -v
        [0] queue (sftp://someone:@localhost)  -- 90 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp_rm_s6oau/remote/a /tmp/test_lftp_rm_s6oau/local/ -- 345/26M (0%) 90 B/s
        [1] mirror -c /tmp/test_lftp_rm_s6oau/remote/a /tmp/test_lftp_rm_s6oau/local/  -- 345/26M (0%) 90 B/s
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(345, 26 * 1024 * 1024, 0, 90, None)
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_removes_multiple_jobs_lines(self):
        output = """
        jobs -v
        jobs -v
        jobs -v
        [0] queue (sftp://someone:@localhost)  -- 90 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp_rm_s6oau/remote/a /tmp/test_lftp_rm_s6oau/local/ -- 345/26M (0%) 90 B/s
        [1] mirror -c /tmp/test_lftp_rm_s6oau/remote/a /tmp/test_lftp_rm_s6oau/local/  -- 345/26M (0%) 90 B/s
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(345, 26 * 1024 * 1024, 0, 90, None)
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_removes_log_line(self):
        output = """
        2020-06-09 04:25:46 sftp://user@example.com:22/path/on/server/file.nfo -> /path/on/local/file.nfo 0-1400 2.8 KiB/s
        [0] queue (sftp://someone:@localhost)  -- 90 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp_rm_s6oau/remote/a /tmp/test_lftp_rm_s6oau/local/ -- 345/26M (0%) 90 B/s
        [1] mirror -c /tmp/test_lftp_rm_s6oau/remote/a /tmp/test_lftp_rm_s6oau/local/  -- 345/26M (0%) 90 B/s
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(345, 26 * 1024 * 1024, 0, 90, None)
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_removes_lines_before_first_jobs(self):
        output = """
        /path/on/local/file.nfo.lftp 914457562-997590066 436.5 KiB/s
        jobs -v
        [0] queue (sftp://someone:@localhost)  -- 90 B/s
        sftp://someone:@localhost/home/someone
        Now executing: [1] mirror -c /tmp/test_lftp_rm_s6oau/remote/a /tmp/test_lftp_rm_s6oau/local/ -- 345/26M (0%) 90 B/s
        [1] mirror -c /tmp/test_lftp_rm_s6oau/remote/a /tmp/test_lftp_rm_s6oau/local/  -- 345/26M (0%) 90 B/s
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(345, 26 * 1024 * 1024, 0, 90, None)
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_jobs_removes_multiple_jobs_lines(self):
        output = """
        jobs -v
        [0] queue (sftp://user:password@server:22) -- 3.18 MiB/s
        sftp://user:password@server:22/home/someone
        Now executing: [1] mirror -c files/sync/movie /incoming// -- 628M/21G (3%) 3.18 MiB/s
        [1] mirror -c files/sync/movie /incoming// -- 628M/21G (3%) 3.18 MiB/s
        \\transfer `movie.mkv'
        `movie.mkv', got 627933184 of 20757383669 (3%) 3.18M/s eta:69m
        \\chunk 0-2594672963
        `movie.mkv' at 79953920 (0%) 407.2K/s eta:46m [Receiving data]
        \\chunk 18162710711-20757383668
        `movie.mkv' at 18251249847 (3%) 471.1K/s eta:42m [Receiving data]
        \\chunk 15568037753-18162710710
        `movie.mkv' at 15636785017 (2%) 341.4K/s eta:54m [Receiving data]
        \\chunk 12973364795-15568037752
        `movie.mkv' at 13027497531 (2%) 321.5K/s eta:69m [Receiving data]
        \\chunk 10378691837-12973364794
        `movie.mkv' at 10463528189 (3%) 419.7K/s eta:44m [Receiving data]
        \\chunk 7784018879-10378691836
        `movie.mkv' at 7865185215 (3%) 419.2K/s eta:46m [Receiving data]
        \\chunk 5189345921-7784018878
        `movie.mkv' at 5271265921 (3%) 426.4K/s eta:45m [Receiving data]
        jobs -v
        jobs -v
        \\chunk 2594672963-5189345920
        `movie.mkv' at 2683310403 (3%) 449.5K/s eta:42m [Receiving data]
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden_job1 = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="movie", flags="-c"
        )
        golden_job1.total_transfer_state = LftpJobStatus.TransferState(
            628 * 1024 * 1024, 21 * 1024 * 1024 * 1024, 3, 3334471, None
        )
        golden_job1.add_active_file_transfer_state(
            "movie.mkv", LftpJobStatus.TransferState(627933184, 20757383669, 3, 3334471, 69 * 60)
        )
        golden_jobs = [golden_job1]
        self.assertEqual(len(golden_jobs), len(statuses))
        statuses_jobs = [j for j in statuses if j.state == LftpJobStatus.State.RUNNING]
        self.assertEqual(golden_jobs, statuses_jobs)

    def test_long_path_single_line(self):
        # Verify the parser handles very long paths when they're on a single line
        # (as they should be with a wide pexpect terminal).
        # This is a regression test for a crash caused by terminal line wrapping
        # when pexpect used the default 80-column width.
        output = (
            "[1] mirror -c /remote/path/Terminator.2.Judgment.Day.1991.2160p.UHD.BluRay.x265-SURCODE"
            " /local/path/ -- 500M/1G (50%) 10M/s"
        )
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))
        self.assertEqual("Terminator.2.Judgment.Day.1991.2160p.UHD.BluRay.x265-SURCODE", statuses[0].name)
        self.assertEqual(LftpJobStatus.Type.MIRROR, statuses[0].type)
        self.assertEqual(LftpJobStatus.State.RUNNING, statuses[0].state)

    def test_orphan_progress_line_skipped_after_job(self):
        """Orphan progress lines after a valid job should be skipped.
        Regression test for issue #253: '3.0K/s eta:3m [Receiving data]' caused
        a ValueError that propagated as LftpJobStatusParserError and killed the container.
        """
        output = "[0] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s\n3.0K/s eta:3m [Receiving data]"
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        # The valid mirror job should still be parsed
        self.assertEqual(1, len(statuses))
        self.assertEqual("show", statuses[0].name)

    def test_bare_orphan_progress_line_skipped(self):
        """A bare orphan progress line with no valid jobs should be skipped."""
        output = "3.0K/s eta:3m [Receiving data]"
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(0, len(statuses))

    def test_partial_progress_fragment_skipped_after_job(self):
        """Line-wrap fragments like '/s eta:25m [Receiving data]' should be skipped.
        Regression test for issue #260: Unraid PTY wraps long progress lines,
        producing a tail fragment that starts with '/s'.
        """
        output = "[0] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s\n/s eta:25m [Receiving data]"
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))
        self.assertEqual("show", statuses[0].name)

    def test_bare_partial_progress_fragment_skipped(self):
        """A bare partial progress fragment with no valid jobs should be skipped."""
        output = "/s eta:25m [Receiving data]"
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(0, len(statuses))

    def test_partial_progress_fragment_various_etas(self):
        """Partial fragments with different eta formats should all be skipped."""
        for fragment in [
            "/s eta:5m [Receiving data]",
            "/s eta:1h2m [Making data connection]",
            "/s eta:3s [Receiving data]",
            "/s eta:1d2h [Receiving data]",
        ]:
            output = "[0] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s\n" + fragment
            parser = LftpJobStatusParser()
            statuses = parser.parse(output)
            self.assertEqual(1, len(statuses), f"Failed on fragment: {fragment}")

    def test_chunk_line_wrap_fragment_skipped_after_job(self):
        """Regression test: long filenames cause chunk progress lines to wrap,
        producing a tail fragment like:
            tmos.7.1.DV.HDR.H.265-TheFarm.mkv' at 22283455338 (0%) 427.6K/s eta:28m [Receiving data]
        The parser should skip these instead of crashing."""
        output = (
            "[0] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s\n"
            "tmos.7.1.DV.HDR.H.265-TheFarm.mkv' at 22283455338 (0%) 427.6K/s eta:28m [Receiving data]"
        )
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))

    def test_bare_chunk_line_wrap_fragment_skipped(self):
        """A bare chunk line-wrap fragment with no valid jobs should be skipped."""
        output = "tmos.7.1.DV.HDR.H.265-TheFarm.mkv' at 22283455338 (0%) 427.6K/s eta:28m [Receiving data]"
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(0, len(statuses))

    def test_chunk_line_wrap_fragment_connecting(self):
        """Chunk line-wrap fragment with [Connecting...] status should also be skipped."""
        output = (
            "[0] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s\n"
            "Some.Long.Name.mkv' at 2760950243 (0%) [Connecting...]"
        )
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))

    def test_chunk_line_wrap_fragment_starting_with_an_escaped_byte(self):
        """The wrap can land before a byte that isn't UTF-8, or inside a multi-byte
        character: the tail then starts with that byte, escaped (#963)."""
        for tail in (b"\xe9.mkv", b"\xa9.mkv"):
            with self.subTest(tail=tail):
                fragment = tail + b"' at 22283455338 (0%) 427.6K/s eta:28m [Receiving data]\n"
                output = fragment.decode("utf8", "backslashreplace") + "[1] mirror -c /remote/show /local/\n"
                statuses = LftpJobStatusParser().parse(output)
                self.assertEqual(["show"], [status.name for status in statuses])

    def test_chunk_line_wrap_at_quote_boundary(self):
        """Edge case: wrap lands exactly at the closing quote."""
        output = (
            "[0] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s\n"
            "' at 12345 (0%) 100K/s eta:5m [Receiving data]"
        )
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))

    def test_unrecognized_line_inside_job_is_skipped(self):
        """Unrecognized lines inside a job context are skipped (PTY wrap fragments)."""
        output = "[0] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s\ncompletely unexpected garbage"
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))

    def test_eta_fragment_inside_job_is_skipped(self):
        """Regression: 'eta:4m [Receiving data]' fragment from PTY wrap."""
        output = "[0] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s\neta:4m [Receiving data]"
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))

    def test_partial_eta_fragment_inside_job_is_skipped(self):
        """Regression: 'ta:4m [Receiving data]' fragment (mid-word wrap)."""
        output = "[0] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s\nta:4m [Receiving data]"
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))

    def test_truly_unrecognized_line_outside_job_raises(self):
        """A truly unrecognized line with no job context should still raise."""
        output = "completely unexpected garbage"
        parser = LftpJobStatusParser()
        with self.assertRaises(LftpJobStatusParserError):
            parser.parse(output)

    def test_filename_containing_jobs_v_literal(self):
        """A filename containing the literal 'jobs -v' must not be corrupted by echo stripping.

        Regression for #517 BUG 1: the unconditional global replace('jobs -v', '')
        deleted every 'jobs -v' substring, so a queued mirror of 'My.jobs -v.Release'
        parsed as 'My..Release' and never matched scanner entries.
        """
        output = (
            "jobs -v\n"
            "[0] queue (sftp://someone:@localhost)\n"
            "sftp://someone:@localhost/home/someone\n"
            "Queue is stopped.\n"
            "Commands queued:\n"
            " 1. mirror -c /tmp/test_lftp/remote/My.jobs -v.Release /tmp/test_lftp/local/\n"
        )
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))
        self.assertEqual("My.jobs -v.Release", statuses[0].name)
        self.assertEqual(LftpJobStatus.State.QUEUED, statuses[0].state)

    def test_eta_with_digitless_unit_does_not_raise(self):
        """A malformed ETA unit (e.g. 'eta:m') must not abort the whole status parse.

        Regression for #517 BUG 2: a digit-less ETA token previously raised
        ValueError -> LftpJobStatusParserError, suppressing all status.
        """
        output = (
            "jobs -v\n"
            "[1] pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/\n"
            "sftp://someone:@localhost/home/someone\n"
            "`/tmp/test_lftp/remote/c' at 4585 (3%) 1.2K/s eta:m [Receiving data]\n"
        )
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))
        self.assertEqual("c", statuses[0].name)

    def test_queue_header_immediately_followed_by_commands_queued(self):
        """'Commands queued:' directly after the second sftp header (no status line).

        Regression for #517 BUG 3: the unconditional pop consumed the
        'Commands queued:' line, the queued block was never parsed, and the
        leftover numbered lines raised 'First line is not a matching header'.
        """
        output = """
        [0] queue (sftp://someone:@localhost)
        sftp://someone:@localhost/home/someone
        Commands queued:
         1. mirror -c /tmp/test_lftp/remote/a /tmp/test_lftp/local/
         2. pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/
        """
        parser = LftpJobStatusParser()
        statuses = parser.parse(output)
        golden = [
            LftpJobStatus(
                job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.QUEUED, name="a", flags="-c"
            ),
            LftpJobStatus(
                job_id=2, job_type=LftpJobStatus.Type.PGET, state=LftpJobStatus.State.QUEUED, name="c", flags="-c"
            ),
        ]
        self.assertEqual(len(golden), len(statuses))
        self.assertEqual(golden, statuses)

    def test_pget_without_flags(self):
        """A fresh download is queued as a bare `pget` (no -c, #827). Output
        captured from lftp 4.9.2: one such job running, a `-c` one and a
        bare one queued behind it."""
        output = r"""
        [0] queue (sftp://foo:pass@sftp827)  -- 3.00 MiB/s
        sftp://foo:pass@sftp827/
        Now executing: [1] pget /upload/big.bin -o /tmp/dl/ -- 3.00 MiB/s
        Commands queued:
         1.  pget -c "/upload/big.bin" -o "/tmp/dl/"
         2.  pget  "/upload/sp ace.bin" -o "/tmp/d l/"
        [1] pget /upload/big.bin -o /tmp/dl/  -- 3.00 MiB/s
        sftp://foo:pass@sftp827/
        `/upload/big.bin', got 16651832 of 314572800 (5%) 3.00M/s eta:95s
        \chunk 0-104857600
        `/upload/big.bin' at 5850054 (1%) 1.00M/s eta:94s [Receiving data]
        \chunk 209715200-314572799
        `/upload/big.bin' at 215112784 (5%) 1.00M/s eta:95s [Receiving data]
        \chunk 104857600-209715199
        `/upload/big.bin' at 110261794 (5%) 1.00M/s eta:95s [Receiving data]
        """
        statuses = LftpJobStatusParser().parse(output)
        self.assertEqual(
            [(s.state, s.name, s.flags) for s in statuses],
            [
                (LftpJobStatus.State.QUEUED, "big.bin", "-c"),
                (LftpJobStatus.State.QUEUED, "sp ace.bin", ""),
                (LftpJobStatus.State.RUNNING, "big.bin", ""),
            ],
        )
        self.assertEqual(16651832, statuses[2].total_transfer_state.size_local)


# noinspection PyPep8
class TestLftpJobStatusParserHelpers(unittest.TestCase):
    """Focused unit tests for the helpers extracted from __parse_jobs (#523).

    These exercise each isolated lftp-format branch directly, without having to
    drive the whole dispatch loop, which is the point of the decomposition.
    """

    def setUp(self):
        self.maxDiff = None
        self.parser = LftpJobStatusParser()

    # --- module-level pre-compiled regex constants (compile once) -------------

    def test_module_regexes_are_compiled_once(self):
        """The hoisted _RE_* constants must be the same compiled object across
        two parse() calls (regression for the per-call recompile smell)."""
        import re as _re

        re_names = [
            "_RE_PGET_HEADER",
            "_RE_MIRROR_HEADER",
            "_RE_MIRROR_FL_HEADER",
            "_RE_FILENAME",
            "_RE_CHUNK_AT",
            "_RE_CHUNK_AT2",
            "_RE_CHUNK_GOT",
            "_RE_CHUNK_HEADER",
            "_RE_CHMOD_HEADER",
            "_RE_CHMOD",
            "_RE_MIRROR",
            "_RE_MIRROR_EMPTY",
            "_RE_QUEUE_DONE",
            "_RE_ORPHAN_PROGRESS",
            "_RE_PARTIAL_PROGRESS",
            "_RE_CHUNK_WRAP",
        ]
        for name in re_names:
            self.assertTrue(hasattr(jsp, name), f"missing module regex {name}")
            self.assertIsInstance(getattr(jsp, name), _re.Pattern, name)

        before = {name: id(getattr(jsp, name)) for name in re_names}
        self.parser.parse("[0] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s")
        self.parser.parse("3.0K/s eta:3m [Receiving data]")
        after = {name: id(getattr(jsp, name)) for name in re_names}
        self.assertEqual(before, after, "compiled regexes must not be re-created per parse()")

    # --- _parse_mirror_header -------------------------------------------------

    def test_parse_mirror_header(self):
        line = "[1] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s"
        result = jsp._RE_MIRROR_HEADER.search(line)
        status = self.parser._parse_mirror_header(result)
        self.assertEqual(1, status.id)
        self.assertEqual("show", status.name)
        self.assertEqual(LftpJobStatus.Type.MIRROR, status.type)
        self.assertEqual(LftpJobStatus.State.RUNNING, status.state)
        self.assertEqual(
            LftpJobStatus.TransferState(500 * 1024 * 1024, 1024 * 1024 * 1024, 50, 10 * 1024 * 1024, None),
            status.total_transfer_state,
        )

    def test_parse_mirror_header_no_speed(self):
        line = "[2] mirror -c /remote/path/abc /local/path/ -- 0/1.1k (0%)"
        result = jsp._RE_MIRROR_HEADER.search(line)
        status = self.parser._parse_mirror_header(result)
        self.assertEqual("abc", status.name)
        self.assertEqual(LftpJobStatus.TransferState(0, 1126, 0, None, None), status.total_transfer_state)

    # --- _parse_mirror_fl_header ----------------------------------------------

    def test_parse_mirror_fl_header_pops_getting_file_list(self):
        line = "[1] mirror -c /remote/path/show /local/path/"
        lines = ["Getting file list (25) [Receiving data]", "next"]
        result = jsp._RE_MIRROR_FL_HEADER.search(line)
        status = self.parser._parse_mirror_fl_header(result, lines)
        self.assertEqual("show", status.name)
        self.assertEqual(LftpJobStatus.Type.MIRROR, status.type)
        # The 'Getting file list' follow-up must be consumed
        self.assertEqual(["next"], lines)

    def test_parse_mirror_fl_header_pops_cd_line(self):
        line = "[2] mirror -c /remote/path/a /local/path/"
        lines = ["cd `/remote/path/a' [Connecting...]"]
        result = jsp._RE_MIRROR_FL_HEADER.search(line)
        self.parser._parse_mirror_fl_header(result, lines)
        self.assertEqual([], lines)

    def test_parse_mirror_fl_header_no_follow_up(self):
        line = "[2] mirror -c /remote/path/a /local/path/"
        lines = ["[3] mirror -c /remote/path/b /local/path/"]
        result = jsp._RE_MIRROR_FL_HEADER.search(line)
        self.parser._parse_mirror_fl_header(result, lines)
        # Unrelated next header must NOT be popped
        self.assertEqual(["[3] mirror -c /remote/path/b /local/path/"], lines)

    # --- _parse_pget_header_block ---------------------------------------------

    def test_parse_pget_header_block_with_at_line(self):
        line = "[1] pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/"
        lines = [
            "sftp://someone:@localhost/home/someone",
            "`/tmp/test_lftp/remote/c' at 4585 (3%) 1.2K/s eta:2m [Receiving data]",
        ]
        result = jsp._RE_PGET_HEADER.search(line)
        status = self.parser._parse_pget_header_block(result, lines)
        self.assertEqual("c", status.name)
        self.assertEqual(LftpJobStatus.Type.PGET, status.type)
        self.assertEqual(LftpJobStatus.TransferState(None, None, None, 1228, 120), status.total_transfer_state)
        self.assertEqual([], lines)

    def test_parse_pget_header_block_missing_connection_line_raises(self):
        """The block raises only when the line carries no scheme separator at
        all. The check is now ``"://" not in lines[0]`` (was ``"sftp" not
        in``), so a line that lacks ``://`` (regardless of containing 'sftp')
        is the failure case — 'sftp' is no longer the sole accepted token."""
        line = "[1] pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/"
        lines = ["this line lacks the connection separator"]
        result = jsp._RE_PGET_HEADER.search(line)
        with self.assertRaises(ValueError):
            self.parser._parse_pget_header_block(result, lines)

    def test_parse_pget_header_block_accepts_ftp_connection_line(self):
        """FTPS prints an ``ftp://`` connection line under the pget header; it
        must be accepted as the connection-URL line (not just ``sftp://``)."""
        line = "[1] pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/"
        lines = ["ftp://user:pass@host:21/home/user"]
        result = jsp._RE_PGET_HEADER.search(line)
        status = self.parser._parse_pget_header_block(result, lines)
        self.assertEqual("c", status.name)
        self.assertEqual(LftpJobStatus.TransferState(None, None, None, None, None), status.total_transfer_state)

    def test_parse_pget_header_block_no_data_line(self):
        line = "[4] pget -c /tmp/test_lftp/remote/d -o /tmp/test_lftp/local/"
        lines = ["sftp://someone:@localhost/home/someone"]
        result = jsp._RE_PGET_HEADER.search(line)
        status = self.parser._parse_pget_header_block(result, lines)
        self.assertEqual("d", status.name)
        self.assertEqual(LftpJobStatus.TransferState(None, None, None, None, None), status.total_transfer_state)

    def test_parse_pget_header_block_name_mismatch_raises(self):
        line = "[1] pget -c /tmp/test_lftp/remote/c -o /tmp/test_lftp/local/"
        lines = [
            "sftp://someone:@localhost/home/someone",
            "`/tmp/test_lftp/remote/WRONG' at 10 (0%) [Receiving data]",
        ]
        result = jsp._RE_PGET_HEADER.search(line)
        with self.assertRaises(ValueError):
            self.parser._parse_pget_header_block(result, lines)

    # --- _extract_name / nested navigation name preservation ------------------
    #
    # A standalone job queued on a file/folder nested inside an already-tracked
    # directory (e.g. "TopDir/leaf.rar") must report that full relative name,
    # not just its basename - ModelBuilder routes nested jobs to their matching
    # child by checking for "/" in the reported name (model_builder.py), so a
    # bare basename here silently misroutes every nested job as a spurious
    # top-level entry.

    def test_extract_name_falls_back_to_basename_when_base_not_set(self):
        self.assertEqual("leaf.rar", self.parser._extract_name("/remote/path/TopDir/leaf.rar"))

    def test_extract_name_preserves_nested_path_relative_to_base(self):
        self.parser.set_base_remote_dir_path("/remote/path")
        self.assertEqual("TopDir/leaf.rar", self.parser._extract_name("/remote/path/TopDir/leaf.rar"))

    def test_extract_name_with_a_current_directory_base(self):
        """normpath drops the "./", so a "." base leaves nothing to strip."""
        self.parser.set_base_remote_dir_path(".")
        self.assertEqual("TopDir/leaf.rar", self.parser._extract_name("./TopDir/leaf.rar"))
        self.assertEqual("leaf.rar", self.parser._extract_name("./leaf.rar"))

    def test_nested_mirror_keeps_its_name_when_exclude_patterns_are_set(self):
        """lftp echoes --exclude-glob and its pattern between -c and the remote
        path. Read as part of the path, they cost a nested job its parent
        directories ("sub" for "TC/sub"), and its staging move was dropped."""
        self.parser.set_base_remote_dir_path("~/seedsync-test")
        excludes = '--exclude-glob *.skip --exclude-glob "a b*"'
        output = f"""
        [1] queue (sftp://someone:@localhost)  -- 15.8 KiB/s
        sftp://someone:@localhost/home/someone
        Now executing: [2] mirror -c {excludes} ~/seedsync-test/TC/sub /staging/TC/ -- 17k/26M (0%) 5.0 KiB/s
        Commands queued:
         1. mirror -c {excludes} ~/seedsync-test/TD/sub /staging/TD/
        [2] mirror -c {excludes} ~/seedsync-test/TC/sub /staging/TC/  -- 17k/26M (0%) 5.0 KiB/s
        [3] mirror -c {excludes} ~/seedsync-test/TE/sub /staging/TE/
        """

        statuses = self.parser.parse(output)

        self.assertEqual(["TD/sub", "TC/sub", "TE/sub"], [s.name for s in statuses])

    def test_extract_name_returns_bare_name_for_top_level_job(self):
        self.parser.set_base_remote_dir_path("/remote/path")
        self.assertEqual("leaf.rar", self.parser._extract_name("/remote/path/leaf.rar"))

    def test_extract_name_falls_back_to_basename_when_base_does_not_match(self):
        """Defensive fallback: an echoed path that doesn't share the configured
        base (e.g. base not yet applied to this connection) still returns
        something usable rather than raising."""
        self.parser.set_base_remote_dir_path("/other/base")
        self.assertEqual("leaf.rar", self.parser._extract_name("/remote/path/TopDir/leaf.rar"))

    def test_extract_name_warns_when_base_set_but_does_not_match(self):
        """A mismatched base silently loses the nested subdirectory, so it
        must be logged - the operator needs to know nested names are
        collapsing to basenames."""
        self.parser.set_base_remote_dir_path("/other/base")
        with self.assertLogs("LftpJobStatusParser", level="WARNING") as log:
            self.parser._extract_name("/remote/path/TopDir/leaf.rar")
        self.assertEqual(1, len(log.records))
        message = log.records[0].getMessage()
        self.assertIn("/remote/path/TopDir/leaf.rar", message)
        self.assertIn("/other/base", message)

    def test_extract_name_does_not_warn_when_base_not_set(self):
        """No base configured is the expected pre-set_base_remote_dir_path
        state, not an error - must not warn."""
        with self.assertNoLogs("LftpJobStatusParser", level="WARNING"):
            self.parser._extract_name("/remote/path/TopDir/leaf.rar")

    def test_extract_name_does_not_warn_when_base_matches(self):
        self.parser.set_base_remote_dir_path("/remote/path")
        with self.assertNoLogs("LftpJobStatusParser", level="WARNING"):
            self.parser._extract_name("/remote/path/TopDir/leaf.rar")

    def test_parse_pget_header_block_preserves_nested_name(self):
        self.parser.set_base_remote_dir_path("/tmp/test_lftp/remote")
        line = "[1] pget -c /tmp/test_lftp/remote/TopDir/leaf.rar -o /tmp/test_lftp/local/"
        lines = ["sftp://someone:@localhost/home/someone"]
        result = jsp._RE_PGET_HEADER.search(line)
        status = self.parser._parse_pget_header_block(result, lines)
        self.assertEqual("TopDir/leaf.rar", status.name)

    def test_parse_mirror_header_preserves_nested_name(self):
        self.parser.set_base_remote_dir_path("/remote/path")
        line = "[1] mirror -c /remote/path/TopDir/Sub /local/path/ -- 500M/1G (50%) 10M/s"
        result = jsp._RE_MIRROR_HEADER.search(line)
        status = self.parser._parse_mirror_header(result)
        self.assertEqual("TopDir/Sub", status.name)

    def test_parse_queue_preserves_nested_name(self):
        output = """
        [0] queue (sftp://someone:@localhost)
        sftp://someone:@localhost/home/someone
        Queue is stopped.
        Commands queued:
         1. pget -c /tmp/test_lftp/remote/TopDir/leaf.rar -o /tmp/test_lftp/local/
        """
        parser = LftpJobStatusParser()
        parser.set_base_remote_dir_path("/tmp/test_lftp/remote")
        statuses = parser.parse(output)
        self.assertEqual(1, len(statuses))
        self.assertEqual("TopDir/leaf.rar", statuses[0].name)

    def test_parse_preserves_nested_names_under_a_tilde_base(self):
        """`jobs -v` output captured from lftp 4.9 on alpine:3.23 with a
        `~`-prefixed remote_path: lftp echoes `~` unexpanded, so the nested
        name is recovered relative to the configured base."""
        output = (
            "[0] queue (sftp://u:pw@localhost)  -- 293.5 KiB/s\n"
            "\tsftp://u:pw@localhost/home/u\n"
            "\tNow executing: [1] pget -c ~/dl/Top/leaf.rar -o /tmp/out/Top/ -- 195.7 KiB/s\n"
            "\t\t-[2] mirror -c ~/dl/Top/Sub /tmp/out/Top/ -- 469k/3.0M (15%) 97.8 KiB/s\n"
            " [1] pget -c ~/dl/Top/leaf.rar -o /tmp/out/Top/  -- 195.7 KiB/s\n"
            "\tsftp://u:pw@localhost/home/u\n"
            "\t`~/dl/Top/leaf.rar', got 915702 of 3000000 (30%) 195.7K/s eta:15s \n"
            "  \\chunk 0-1951424\n"
            "\t`~/dl/Top/leaf.rar' at 470410 (15%) 97.9K/s eta:15s [Receiving data]\n"
            "  \\chunk 1951424-2999999 \n"
            "\t`~/dl/Top/leaf.rar' at 2396716 (42%) 97.7K/s eta:6s [Receiving data]\n"
            " [2] mirror -c ~/dl/Top/Sub /tmp/out/Top/  -- 469k/3.0M (15%) 97.8 KiB/s\n"
            "  \\transfer `a.bin' \n"
            "\t`a.bin' at 462644 (15%) 97.8K/s eta:25s [Receiving data]\n"
        )
        parser = LftpJobStatusParser()
        parser.set_base_remote_dir_path("~/dl")
        statuses = parser.parse(output)
        self.assertEqual(["Top/leaf.rar", "Top/Sub"], [s.name for s in statuses])

    # --- _parse_filename_chunk ------------------------------------------------

    def test_parse_filename_chunk_registers_active_file(self):
        prev_job = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        line = "\\transfer `aa'"
        lines = ["`aa' at 315 (1%) 90b/s eta:4m [Receiving data]"]
        result = jsp._RE_FILENAME.search(line)
        self.parser._parse_filename_chunk(result, lines, prev_job)
        self.assertEqual(
            [("aa", LftpJobStatus.TransferState(None, None, None, 90, 240))],
            prev_job.get_active_file_transfer_states(),
        )
        self.assertEqual([], lines)

    def test_parse_filename_chunk_missing_data_raises(self):
        prev_job = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        line = "\\transfer `aa'"
        lines: list[str] = []
        result = jsp._RE_FILENAME.search(line)
        with self.assertRaises(ValueError):
            self.parser._parse_filename_chunk(result, lines, prev_job)

    def test_parse_filename_chunk_name_mismatch_raises(self):
        prev_job = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        line = "\\transfer `aa'"
        lines = ["`bb' at 10 (0%) [Receiving data]"]
        result = jsp._RE_FILENAME.search(line)
        with self.assertRaises(ValueError):
            self.parser._parse_filename_chunk(result, lines, prev_job)

    # --- _build_chunk_transfer_state ------------------------------------------

    def test_build_chunk_transfer_state_got(self):
        result_got = jsp._RE_CHUNK_GOT.search("`ab', got 13733 of 25165824 (0%) 4.0K/s eta:1h45m")
        state = LftpJobStatusParser._build_chunk_transfer_state(None, None, result_got)
        self.assertEqual(LftpJobStatus.TransferState(13733, 25165824, 0, 4096, 6300), state)

    def test_build_chunk_transfer_state_at2(self):
        result_at2 = jsp._RE_CHUNK_AT2.search("`aa' at 59 (59%)")
        state = LftpJobStatusParser._build_chunk_transfer_state(None, result_at2, None)
        self.assertEqual(LftpJobStatus.TransferState(None, None, None, None, None), state)

    # --- skip helpers ---------------------------------------------------------

    def test_skip_chmod_block_two_liner(self):
        line = "chmod Space.Trek.S08E04.sfv"
        lines = ["file:/local/path/Space.Trek/Space.Trek.S08E04", "next"]
        self.assertTrue(LftpJobStatusParser._skip_chmod_block(line, lines))
        self.assertEqual(["next"], lines)

    def test_skip_chmod_block_three_liner(self):
        line = "chmod Space.Trek.S23E03.720p.r06"
        lines = [
            "file:/local/path/Space.Trek.S23E03.720p",
            "`Space.Trek.S23E03.720p.r06' []",
            "next",
        ]
        self.assertTrue(LftpJobStatusParser._skip_chmod_block(line, lines))
        self.assertEqual(["next"], lines)

    def test_skip_chmod_block_missing_file_line_raises(self):
        line = "chmod something"
        lines = ["not a file line"]
        with self.assertRaises(ValueError):
            LftpJobStatusParser._skip_chmod_block(line, lines)

    def test_skip_chmod_block_not_a_chmod_line(self):
        line = "\\transfer `aa'"
        lines: list[str] = []
        self.assertFalse(LftpJobStatusParser._skip_chmod_block(line, lines))

    def test_skip_mirror_noise_empty_pops_follow_up(self):
        line = "\\mirror `Sample'"
        lines = ["Sample:", "next"]
        self.assertTrue(LftpJobStatusParser._skip_mirror_noise(line, lines))
        self.assertEqual(["next"], lines)

    def test_skip_mirror_noise_downloading_no_follow_up(self):
        line = "\\mirror `ba'  -- 23k/263k (8%) 6.9 KiB/s"
        lines = ["\\transfer `ba/baa'"]
        self.assertTrue(LftpJobStatusParser._skip_mirror_noise(line, lines))
        self.assertEqual(["\\transfer `ba/baa'"], lines)

    def test_skip_mirror_noise_not_a_mirror_line(self):
        self.assertFalse(LftpJobStatusParser._skip_mirror_noise("chmod foo", []))

    def test_skip_chunk_header_pops_backtick_line(self):
        line = "\\chunk 0-6291456"
        lines = ["`ab' at 4362 (0%) 1.1K/s eta:92m [Receiving data]", "next"]
        self.assertTrue(LftpJobStatusParser._skip_chunk_header(line, lines))
        self.assertEqual(["next"], lines)

    def test_skip_chunk_header_no_data_line(self):
        line = "\\chunk 5077"
        lines: list[str] = []
        self.assertTrue(LftpJobStatusParser._skip_chunk_header(line, lines))
        self.assertEqual([], lines)

    def test_skip_chunk_header_not_a_chunk_line(self):
        self.assertFalse(LftpJobStatusParser._skip_chunk_header("chmod foo", []))

    # --- _skip_noise_line -----------------------------------------------------

    def test_skip_noise_line_done_last(self):
        line = "[0] Done (queue (sftp://someone:@localhost))"
        self.assertTrue(self.parser._skip_noise_line(line, [], None))

    def test_skip_noise_line_done_not_last_raises(self):
        line = "[0] Done (queue (sftp://someone:@localhost))"
        with self.assertRaises(ValueError):
            self.parser._skip_noise_line(line, ["leftover"], None)

    def test_skip_noise_line_inside_job_skips_anything(self):
        prev_job = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        self.assertTrue(self.parser._skip_noise_line("completely unexpected garbage", [], prev_job))

    def test_skip_noise_line_orphan_outside_job_skips(self):
        self.assertTrue(self.parser._skip_noise_line("3.0K/s eta:3m [Receiving data]", [], None))

    def test_skip_noise_line_unrecognized_outside_job_raises(self):
        with self.assertRaises(ValueError):
            self.parser._skip_noise_line("completely unexpected garbage", [], None)

    # --- guard helpers --------------------------------------------------------

    def test_is_valid_first_line_header(self):
        self.assertTrue(
            LftpJobStatusParser._is_valid_first_line(
                "[1] mirror -c /remote/path/show /local/path/ -- 500M/1G (50%) 10M/s", None
            )
        )

    def test_is_valid_first_line_in_job_context(self):
        prev_job = LftpJobStatus(
            job_id=1, job_type=LftpJobStatus.Type.MIRROR, state=LftpJobStatus.State.RUNNING, name="a", flags="-c"
        )
        self.assertTrue(LftpJobStatusParser._is_valid_first_line("anything goes now", prev_job))

    def test_is_valid_first_line_bad_first_line(self):
        self.assertFalse(LftpJobStatusParser._is_valid_first_line("garbage", None))

    def test_is_orphan_progress_line(self):
        self.assertTrue(LftpJobStatusParser._is_orphan_progress_line("3.0K/s eta:3m [Receiving data]"))
        self.assertTrue(LftpJobStatusParser._is_orphan_progress_line("/s eta:25m [Receiving data]"))
        self.assertTrue(
            LftpJobStatusParser._is_orphan_progress_line(
                "tmos.7.1.DV.HDR.H.265-TheFarm.mkv' at 22283455338 (0%) 427.6K/s eta:28m [Receiving data]"
            )
        )
        self.assertFalse(LftpJobStatusParser._is_orphan_progress_line("garbage"))
