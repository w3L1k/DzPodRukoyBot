import os
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse
from urllib.request import urlopen

from .http import request_json
from .telemetry import log
from .tools import STRING, Tool


def tool(name, description, fields, required, handler):
    return Tool(name, description, {
        "type": "object", "properties": fields, "required": required, "additionalProperties": False,
    }, handler)


def calendar_rows(events, timezone, calendar_name=None):
    rows = []
    for event in events:
        if "DTSTART" not in event or str(event.get("STATUS", "")).upper() == "CANCELLED":
            continue
        start = event.decoded("DTSTART")
        if isinstance(start, datetime):
            ordered_start = start if start.tzinfo else start.replace(tzinfo=timezone)
        else:
            ordered_start = datetime.combine(start, datetime.min.time(), timezone)
        row = {
            "title": str(event.get("SUMMARY", "")),
            "start": start.isoformat(),
            "end": event.decoded("DTEND").isoformat() if "DTEND" in event else None,
        }
        if calendar_name is not None:
            row["calendar"] = calendar_name
        rows.append((ordered_start.timestamp(), row))
    return [row for _, row in sorted(rows, key=lambda item: item[0])]


def icloud_events(username, password, calendar_name, start, end, timezone):
    try:
        import caldav
        import icalendar
        from caldav.lib.error import DAVError
        from niquests.exceptions import RequestException
    except ModuleNotFoundError as exc:
        raise ValueError("Установите зависимости iCloud из requirements-integrations.txt") from exc
    try:
        with caldav.DAVClient(
            url="https://caldav.icloud.com/", username=username, password=password, timeout=15,
        ) as client:
            calendars = client.principal().calendars()
            if calendar_name:
                calendars = [calendar for calendar in calendars if calendar.name == calendar_name]
            if not calendars:
                raise ValueError("Календарь не найден")
            rows = []
            for calendar in calendars:
                events = []
                for resource in calendar.search(start=start, end=end, event=True, expand=True):
                    events.extend(icalendar.Calendar.from_ical(resource.data).walk("VEVENT"))
                rows.extend(calendar_rows(events, timezone, calendar.name))
    except (DAVError, RequestException, OSError, ValueError) as exc:
        log("icloud_read_failed", error=type(exc).__name__)
        raise ValueError(
            "iCloud Calendar: не удалось прочитать события. Проверьте Apple Account, "
            "пароль приложения, доступность iCloud и имя выбранного календаря."
        ) from None
    def ordering(row):
        date = datetime.fromisoformat(row["start"])
        return (date if date.tzinfo else date.replace(tzinfo=timezone)).timestamp()
    return sorted(rows, key=ordering)[:30]


def configured_integrations(timezone):
    result = []
    search_key = os.environ.get("STUDY_BRAVE_API_KEY")
    calendar_id = os.environ.get("STUDY_GOOGLE_CALENDAR_ID", "primary")
    calendar_token = os.environ.get("STUDY_GOOGLE_ACCESS_TOKEN")
    google_refresh = [os.environ.get(f"STUDY_GOOGLE_{field}") for field in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN")]
    external = os.environ.get("STUDY_EXTERNAL_ICS")
    icloud_user = os.environ.get("STUDY_ICLOUD_USERNAME")
    icloud_password = os.environ.get("STUDY_ICLOUD_APP_PASSWORD")
    icloud_calendar = os.environ.get("STUDY_ICLOUD_CALENDAR_NAME", "")

    if search_key:
        def web_search(query):
            data, _ = request_json(
                "https://api.search.brave.com/res/v1/web/search?" + urlencode({"q": query, "count": 5}),
                headers={"X-Subscription-Token": search_key}, service="Brave Search",
            )
            return [{key: item.get(key) for key in ("title", "url", "description")}
                    for item in data.get("web", {}).get("results", [])[:5]]

        result.append(tool("web_search", "Поиск открытой информации в интернете с URL источников.",
                           {"query": STRING}, ["query"], web_search))

    def interval(start, end):
        dates = [datetime.fromisoformat(value) for value in (start, end)]
        start, end = [date if date.tzinfo else date.replace(tzinfo=timezone) for date in dates]
        if not 0 < (end - start).total_seconds() <= 31 * 86400:
            raise ValueError("Задайте период от положительного интервала до 31 дня")
        return start, end

    dates = {"start": STRING, "end": STRING}
    if icloud_user and icloud_password:
        def personal_calendar(start, end):
            start, end = interval(start, end)
            return icloud_events(icloud_user, icloud_password, icloud_calendar, start, end, timezone)

        result.append(tool("personal_calendar", "Читать события личных календарей Apple iCloud за период ISO 8601.",
                           dates, ["start", "end"], personal_calendar))
    elif calendar_token or all(google_refresh):
        def personal_calendar(start, end):
            start, end = interval(start, end)
            token = calendar_token
            if all(google_refresh):
                from urllib.request import Request

                body = urlencode(dict(zip(("client_id", "client_secret", "refresh_token"), google_refresh)))
                request = Request("https://oauth2.googleapis.com/token", data=(body + "&grant_type=refresh_token").encode())
                try:
                    import json
                    with urlopen(request, timeout=15) as response:
                        token = json.load(response)["access_token"]
                except (OSError, ValueError, KeyError):
                    raise ValueError("Google Calendar: не удалось обновить OAuth-токен") from None
            query = urlencode({
                "timeMin": start.isoformat(), "timeMax": end.isoformat(), "singleEvents": "true",
                "orderBy": "startTime", "maxResults": 25,
            })
            data, _ = request_json(
                f"https://www.googleapis.com/calendar/v3/calendars/{quote(calendar_id, safe='')}/events?{query}",
                headers={"Authorization": "Bearer " + token}, service="Google Calendar",
            )
            return [{key: item.get(key) for key in ("summary", "start", "end", "htmlLink")}
                    for item in data.get("items", [])]

        result.append(tool("personal_calendar", "Читать события личного Google Calendar за период ISO 8601.",
                           dates, ["start", "end"], personal_calendar))

    if external:
        def external_calendar(start, end):
            try:
                import icalendar
                import recurring_ical_events
            except ModuleNotFoundError as exc:
                raise ValueError("Установите зависимости календаря из requirements-integrations.txt") from exc
            start, end = interval(start, end)
            if urlparse(external).scheme == "https":
                with urlopen(external, timeout=15) as response:
                    data = response.read(2_000_001)
            else:
                with Path(external).open("rb") as file:
                    data = file.read(2_000_001)
            if len(data) > 2_000_000:
                raise ValueError("Календарь превышает лимит 2 МБ")
            calendar = icalendar.Calendar.from_ical(data)
            events = recurring_ical_events.of(calendar).between(start, end)
            return calendar_rows(events, timezone)[:30]

        result.append(tool("external_calendar", "Читать события выбранного внешнего календаря .ics за период ISO 8601.",
                           dates, ["start", "end"], external_calendar))
    return result
