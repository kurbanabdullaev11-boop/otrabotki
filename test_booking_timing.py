import io
import os
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from unittest.mock import Mock, patch

with patch.dict(os.environ, {
    "PORTFOLIO_LOGIN": "fixture",
    "PORTFOLIO_PASSWORD": "fixture",
    "TG_TOKEN": "fixture",
    "TG_CHAT_ID": "0",
}):
    import monitor


class BookingTimingTests(unittest.TestCase):
    def test_records_click_return_before_waiting_for_missing_confirmation(self):
        page = Mock()
        card = page.locator.return_value
        card.evaluate_all.return_value = {"text": "Записано 2 из 5", "options": [[1, "Тема"]]}
        card.locator.return_value.first.evaluate.return_value = {
            "label": "Тема", "text": "", "status": "ready",
        }
        output = io.StringIO()
        captured_at_wait = []
        clock = datetime(2030, 12, 10, 8, tzinfo=monitor.MSK)

        def finish_click(**kwargs):
            nonlocal clock
            clock = clock.replace(microsecond=842000)

        def timeout(*args):
            captured_at_wait.append(output.getvalue())
            return False

        booking_button = card.filter.return_value.locator.return_value.filter.return_value.first
        booking_button.click.side_effect = finish_click
        with patch.object(monitor, "MODE", "rush"), patch.object(monitor, "now", lambda: clock), \
                patch.object(monitor, "wait_booking_confirmation", side_effect=timeout):
            with redirect_stdout(output):
                done, note = monitor.try_register(page, {"idx": 0}, {}, True)

        self.assertFalse(done)
        self.assertIn("подтверждения", note)
        self.assertEqual(len(captured_at_wait), 1)
        self.assertIn("⏱ НАЖАТИЕ", captured_at_wait[0])
        self.assertIn("08:00:00.842 МСК", captured_at_wait[0])
        self.assertIn("0.842с", captured_at_wait[0])

    def test_records_time_confirmation_is_visible_before_reading_count(self):
        page = Mock()
        card = page.locator.return_value
        card.evaluate_all.return_value = {"text": "Записано 2 из 5", "options": [[1, "Тема"]]}
        card.locator.return_value.first.evaluate.return_value = {
            "label": "Тема", "text": "", "status": "ready",
        }
        clicked = datetime(2030, 12, 10, 8, 0, 0, 842000, tzinfo=monitor.MSK)
        confirmed = clicked.replace(second=1, microsecond=145000)
        output = io.StringIO()

        def read_count(**kwargs):
            self.assertIn("подтверждение видно в 08:00:01.145 МСК", output.getvalue())
            return "Записано 3 из 5"

        card.inner_text.side_effect = read_count
        with patch.object(monitor, "MODE", "rush"), patch.object(monitor, "at", return_value=clicked), \
                patch.object(monitor, "now", side_effect=[clicked, confirmed]), \
                patch.object(monitor, "wait_booking_confirmation", return_value=True), redirect_stdout(output):
            done, _ = monitor.try_register(page, {"idx": 0}, {}, True)
        self.assertTrue(done)


if __name__ == "__main__":
    unittest.main()
