"""Checks replay execution without starting an emulator or connector."""
import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import monkey


class DelegateRecovery(unittest.TestCase):
    def test_open_calls_are_answered_before_the_device_is_expected_back(self):
        run = monkey.Run.__new__(monkey.Run)
        run.server = Mock()
        run.server.attempts.return_value = [{"sessionId": "a", "status": "standard"},
                                            {"sessionId": "b", "status": "unresolved"}]
        run.check_alive = Mock()
        run.state = Mock(side_effect=[{"dhold": "3"}, {"dhold": "-1"}])
        with patch.object(monkey.time, "sleep"):
            run.answer_delegate()
        run.server.ctl.assert_called_once_with(cmd="resolve", sessionId="b", status="resolved",
                                               noCards=True)
        self.assertEqual(run.state.call_count, 2)


class StackmatPace(unittest.TestCase):
    def setUp(self):
        self.now, self.received = 0, 0
        self.listener = socket.create_server(("127.0.0.1", 0))
        threading.Thread(target=self.read, daemon=True).start()
        self.stackmat = monkey.Stackmat(self.listener.getsockname()[1], lambda: self.now)

    def tearDown(self):
        self.stackmat.alive = False
        self.listener.close()

    def read(self):
        conn, _ = self.listener.accept()
        with conn:
            while data := conn.recv(4096):
                self.received += len(data)

    def frames(self) -> int:
        time.sleep(0.1)  # longer than a frame takes at 1200 baud
        return self.received // 10

    def test_sends_no_more_than_the_emulated_line_carries(self):
        frame = monkey.Stackmat.FRAME_NS
        self.assertEqual(self.frames(), 0)  # the emulated clock stands still
        self.now = frame
        self.assertEqual(self.frames(), 1)
        self.now = 10 * frame  # a jump is not made up for, or the frames would queue up
        self.assertEqual(self.frames(), 2)
        self.now = 1  # the chip restarted
        self.assertEqual(self.frames(), 3)


class ReplayExecution(unittest.TestCase):
    def run_expired(self, replay_file):
        with tempfile.TemporaryDirectory() as directory:
            run = monkey.Run.__new__(monkey.Run)
            run.args = SimpleNamespace(replay_file=replay_file, hw="v4", chunk=100)
            run.dir = Path(directory)
            run.image = (Path("image.bin"), Path("firmware.elf"))
            run.ports = {"uart1": 1234}
            run.seed = 1
            run.actions = [[0, "wait", 0], [0, "expect", "err", 0]]
            run.executed = []
            run.server = Mock()
            for method in ("boot", "probe", "check_alive", "state", "check_server"):
                setattr(run, method, Mock())
            run.do = run.executed.append
            with patch.object(monkey, "Emu"), patch.object(monkey, "Stackmat"):
                self.assertIsNone(run.execute(deadline=-1))
            record = json.loads((run.dir / "actions.json").read_text())
            run.server.stop.assert_called_once()
            return record

    def test_replay_finishes_assertions_after_fuzz_deadline(self):
        record = self.run_expired("delegate-late.json")
        self.assertEqual(record["executed"], record["actions"])

    def test_fuzz_stops_at_deadline(self):
        self.assertEqual(self.run_expired(None)["executed"], [])

    def test_recovery_waits_for_connection_before_tapping_a_card(self):
        run = monkey.Run.__new__(monkey.Run)
        run.stackmat = Mock()
        run.wait_for = Mock()
        run.check_alive = Mock()
        run.press = Mock()
        ready = dict(monkey.IDLE, msg="0")
        run.state = Mock(side_effect=[dict(ready, srv="Some(false)"), ready, ready])
        with patch.object(monkey.time, "sleep"):
            self.assertEqual(run.recover(), ready)
        self.assertEqual(run.state.call_count, 3)
        run.press.assert_not_called()


if __name__ == "__main__":
    unittest.main()
