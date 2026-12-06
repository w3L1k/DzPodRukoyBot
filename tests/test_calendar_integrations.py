import unittest
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from study_assistant.integrations import configured_integrations


ZONE = ZoneInfo("Europe/Moscow")
ENV = {
    "STUDY_ICLOUD_USERNAME": "test@example.invalid",
    "STUDY_ICLOUD_APP_PASSWORD": "fixture-app-password",
    "STUDY_GOOGLE_ACCESS_TOKEN": "fixture-google-token",
}


@contextmanager
def apple_tool(extra=None):
    with patch.dict("os.environ", {**ENV, **(extra or {})}, clear=True):
        tool, = configured_integrations(ZONE)
        yield tool


def resource(title, date):
    return SimpleNamespace(data=(
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        f"UID:{title}\r\nDTSTAMP:20261205T120000Z\r\nDTSTART{date}\r\n"
        f"SUMMARY:{title}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    ))


class AppleCalendarTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import caldav
        except ModuleNotFoundError:
            raise unittest.SkipTest("Optional CalDAV dependency is not installed")

    def test_selects_apple_calendar_and_sorts_all_day_and_timed_events(self):
        with patch("caldav.DAVClient") as factory:
            home = Mock()
            home.name = "Home"
            home.search.return_value = [resource("Later", ":20261208T180000Z"), resource("Earlier", ";VALUE=DATE:20261208")]
            client = factory.return_value.__enter__.return_value
            client.principal.return_value.calendars.return_value = [home]
            with apple_tool({"STUDY_ICLOUD_CALENDAR_NAME": "Home"}) as tool:
                self.assertEqual(tool.name, "personal_calendar")
                rows = tool.run({"start": "2026-12-07T00:00", "end": "2026-12-10T00:00"})
        self.assertEqual([row["title"] for row in rows], ["Earlier", "Later"])
        self.assertEqual(rows[0]["start"], "2026-12-08")
        self.assertEqual(rows[1]["start"], "2026-12-08T18:00:00+00:00")
        self.assertEqual(rows[0]["calendar"], "Home")
        home.search.assert_called_once_with(
            start=datetime(2026, 12, 7, tzinfo=ZONE), end=datetime(2026, 12, 10, tzinfo=ZONE),
            event=True, expand=True,
        )
        self.assertNotIn("fixture", str(tool.definition()))
        factory.assert_called_once_with(url="https://caldav.icloud.com/", username=ENV["STUDY_ICLOUD_USERNAME"],
                                        password=ENV["STUDY_ICLOUD_APP_PASSWORD"], timeout=15)

    def test_auth_error_does_not_expose_credentials(self):
        from caldav.lib.error import AuthorizationError
        with patch("caldav.DAVClient", side_effect=AuthorizationError("fixture-app-password")):
            with apple_tool() as tool:
                with self.assertRaises(ValueError) as caught:
                    tool.run({"start": "2026-12-07T00:00", "end": "2026-12-10T00:00"})
        self.assertIn("iCloud Calendar", str(caught.exception))
        self.assertNotIn("fixture-app-password", str(caught.exception))
        self.assertNotIn("test@example.invalid", str(caught.exception))

    def test_invalid_interval_is_rejected_before_connection(self):
        with patch("caldav.DAVClient") as factory:
            with apple_tool() as tool:
                with self.assertRaises(ValueError):
                    tool.run({"start": "2026-12-10T00:00", "end": "2026-12-07T00:00"})
        factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
