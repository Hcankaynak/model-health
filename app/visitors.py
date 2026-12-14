"""Counts visitors of the public pages, for the admin page.

Each browser gets a random id in a cookie, so nothing about the person is stored:
no IP address, no user agent. A browser that refuses cookies counts as a new visitor
on each page view.
"""

import datetime
import re
import secrets

COOKIE = "mh_visitor"
YEAR = 365 * 86400
PAGES = {"/", "/index.html", "/history.html", "/intelligence.html"}
BOTS = re.compile(r"bot|crawl|spider|slurp|preview|monitor|curl|wget|python|httpx|go-http", re.I)
VALID_ID = re.compile(r"^[0-9a-f]{32}$")
# Each period counts back from today: "week" is today and the 6 days before.
PERIODS = {"day": 1, "week": 7, "month": 30, "year": 365}


def today() -> datetime.date:
    return datetime.date.today()


class Visitors:
    def __init__(self, db):
        self.db = db
        self.pruned_on: datetime.date | None = None

    def record(self, request, response) -> None:
        """Count a page view, giving the browser an id if it has none."""
        if request.method != "GET" or request.url.path not in PAGES:
            return
        # 304: the browser reloaded a page it already had, which is still a view.
        if response.status_code not in (200, 304):
            return
        if BOTS.search(request.headers.get("user-agent", "")) or not request.headers.get("user-agent"):
            return
        visitor = request.cookies.get(COOKIE, "")
        if not VALID_ID.match(visitor):
            visitor = secrets.token_hex(16)
        # Renewed on each visit, so regular visitors keep the same id.
        response.set_cookie(COOKIE, visitor, max_age=YEAR, httponly=True, samesite="lax")
        day = today()
        self.db.add_visit(day.isoformat(), visitor)
        if self.pruned_on != day:
            self.pruned_on = day
            self.db.prune_visits((day - datetime.timedelta(days=max(PERIODS.values()))).isoformat())

    def totals(self) -> dict:
        day = today()
        return {
            name: self.db.visit_totals((day - datetime.timedelta(days=days - 1)).isoformat())
            for name, days in PERIODS.items()
        }
