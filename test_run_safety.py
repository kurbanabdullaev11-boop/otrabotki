import fcntl
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from test_queue_rush import card, monitor


class RunSafetyTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(work.name)
        self.item = card("chosen")
        self.portal = MagicMock()
        settings = patch.multiple(
            monitor,
            MODE="check",
            LISTENER=True,
            now=lambda: datetime(2030, 12, 10, 9, tzinfo=monitor.MSK),
            sync_playwright=self.portal,
            login=Mock(),
            click_otrabotki=Mock(),
            wait_cards=Mock(return_value={}),
            collect=lambda page: {"chosen": self.item},
            tg=Mock(),
        )
        settings.start()
        self.addCleanup(settings.stop)

    def test_trial_keeps_state_and_queue_and_disables_real_click_for_manual_choice(self):
        Path(monitor.STATE_FILE).write_text('{"__tried__": []}\n')
        monitor.queue_update(lambda data: data["armed"].append("chosen"))
        before = {name: Path(name).read_bytes() for name in (monitor.STATE_FILE, monitor.QUEUE_FILE)}
        register = Mock(return_value=(False, "Пробная запись"))
        with patch.dict(os.environ, {"DRY_RUN": "1"}), patch.object(monitor, "try_register", register):
            monitor.main()
        self.assertIs(register.call_args.args[-1], False)
        monitor.tg.assert_not_called()
        for name, contents in before.items():
            self.assertEqual(Path(name).read_bytes(), contents)

    def test_check_does_not_run_during_another_state_writer(self):
        with Path("state.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            monitor.main()
        self.portal.assert_not_called()
        self.assertFalse(Path(monitor.STATE_FILE).exists())

    def test_invalid_trial_flag_does_not_default_to_live_booking(self):
        with patch.dict(os.environ, {"DRY_RUN": "true"}), self.assertRaises(SystemExit):
            monitor.main()
        self.portal.assert_not_called()

    def test_rush_trial_checks_manual_choice_without_real_click(self):
        monitor.queue_update(lambda data: data["armed"].append("chosen"))
        register = Mock(return_value=(True, "Запись уже существует"))
        start = datetime(2030, 12, 10, 8, tzinfo=monitor.MSK)
        ticks = iter(start + timedelta(seconds=i) for i in range(300))
        with patch.multiple(
            monitor,
            now=lambda: next(ticks),
            wait_until=Mock(),
            dismiss=Mock(),
            prepare_menu=Mock(return_value=True),
            wait_cards=Mock(return_value={"chosen": self.item}),
            try_register=register,
        ):
            monitor._rush(Mock(), [], False, ["chosen"], Mock())
        self.assertIs(register.call_args.args[-1], False)
        self.assertEqual(monitor.queue_update()["armed"], ["chosen"])


if __name__ == "__main__":
    unittest.main()
