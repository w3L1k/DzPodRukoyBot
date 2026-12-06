import os
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse
from urllib.request import urlopen

from .http import request_json
from .tools import STRING, Tool


def tool(name, description, fields, required, handler):
    return Tool(name, description, {
        "type": "object", "properties": fields, "required": required, "additionalProperties": False,
    }, handler)


def configured_integrations(timezone):
    result = []
    search_key = os.environ.get("STUDY_BRAVE_API_KEY")
    calendar_id = os.environ.get("STUDY_GOOGLE_CALENDAR_ID", "primary")
    calendar_token = os.environ.get("STUDY_GOOGLE_ACCESS_TOKEN")
    google_refresh = [os.environ.get(f"STUDY_GOOGLE_{field}") for field in ("CLIENT_ID", "CLIENT_SECRET", "REFRESH_TOKEN")]
    external = os.environ.get("STUDY_EXTERNAL_ICS")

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
    if calendar_token or all(google_refresh):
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
            events = sorted(recurring_ical_events.of(calendar).between(start, end),
                            key=lambda event: event.decoded("DTSTART").isoformat())
            return [{
                "title": str(event.get("SUMMARY", "")),
                "start": event.decoded("DTSTART").isoformat(),
                "end": event.decoded("DTEND").isoformat() if "DTEND" in event else None,
            } for event in events[:30]]

        result.append(tool("external_calendar", "Читать события выбранного внешнего календаря .ics за период ISO 8601.",
                           dates, ["start", "end"], external_calendar))
    return result
