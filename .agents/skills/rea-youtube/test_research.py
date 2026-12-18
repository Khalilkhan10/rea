import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import research as app


def sample(views):
    return {"channel_id": "UC" + "a"*22, "entries": [
        dict(id=f"{n:011}", title=f"Clip {n}", view_count=v, timestamp=990000)
        for n, v in enumerate(views)]}


class Research(unittest.TestCase):
    def test_inputs(self):
        self.assertEqual(app.channel("@example"), app.channel("https://youtube.com/@example/videos?x=1"))
        for bad in ["https://youtube.com.example/@x", "file:///etc/passwd", "https://youtube.com/watch?v=x"]:
            with self.assertRaises(ValueError):
                app.channel(bad)

    def test_age_and_format(self):
        rows = list(app.inventory(sample([300, 100, 100, 100, 100, 900, 900, None]), "videos"))
        for row in rows[:5]:
            row["published"] = 990000
        for row in rows[5:]:
            row["published"] = 0
        rows.extend(app.inventory(sample([1, 2, 3]), "shorts"))
        app.score(rows, 1000000, {})
        self.assertEqual(rows[0]["ratio"], 3)
        self.assertTrue(rows[0]["matched"])
        self.assertFalse(rows[5]["matched"])
        self.assertIsNone(rows[7]["ratio"])
        self.assertIsNone(rows[-1]["ratio"])

    def test_zero_and_growth(self):
        rows = list(app.inventory(sample([150, 0, 0, 0, 0]), "videos"))
        before = list(app.inventory(sample([100, 0, 0]), "videos"))
        app.score(rows, 7200, dict(time=0, videos=before))
        self.assertIsNone(rows[0]["ratio"])
        self.assertEqual(rows[0]["growth_per_hour"], 25)
        self.assertIsNone(rows[-1]["growth_per_hour"])

    def test_public_cli_with_partial_tab(self):
        def lookup(url, *flags):
            if url.endswith("/videos"):
                return sample([None, 1, 1, 1, 1])
            if url.endswith("/shorts"):
                raise ValueError("no shorts")
            vid = url.split("=")[-1]
            return dict(id=vid, view_count=1 if int(vid) else 4,
                        timestamp=1700000000 + int(vid) * 86400)

        with tempfile.TemporaryDirectory() as out, patch("sys.argv", ["research.py", "@demo", "--out", out,
                "--fill", "1"]), patch.object(app, "extract", side_effect=lookup):
            self.assertEqual(app.main(), 0)
            path = next(Path(out).glob("*/*/snapshot.json"))
            data = json.loads(path.read_text())
            self.assertEqual(data["summary"]["videos"]["outliers"], 1)
            self.assertEqual(data["summary"]["videos"]["median_gap_days"], 1)
            self.assertEqual(data["summary"]["videos"]["timed"], 5)
            self.assertIn("2023-11-14", path.with_name("report.md").read_text())
            self.assertTrue(data["warnings"])
            self.assertIn("4.00×", path.with_name("report.md").read_text())

    def test_api(self):
        with patch.object(app, "urlopen") as request:
            request.return_value.__enter__.return_value.read.return_value = json.dumps({"items": [
                dict(id="0"*11, statistics=dict(viewCount="112"), snippet=dict(publishedAt="2026-01-01T00:00:00Z"))]})
            rows = list(app.inventory(sample([None]), "videos"))
            app.enrich(rows, "test")
            self.assertEqual(rows[0]["views"], 112)
            self.assertNotIn("test", request.call_args.args[0].full_url)

    def test_unverified_dates_never_enter_age_or_cadence(self):
        rows = list(app.inventory(sample([10, 20, 30, 40, 50]), "shorts"))
        self.assertTrue(all(r["published"] is None for r in rows))
        warnings = []

        def lookup(url, *flags):
            vid = url.split("=")[-1]
            if int(vid) == 0:
                raise ValueError("unavailable")
            if int(vid) == 1:
                return dict(id="wrong", timestamp=123, view_count=1000)
            if int(vid) == 2:
                return dict(id=vid, upload_date="20261201")
            if int(vid) == 3:
                return dict(id=vid, timestamp="invalid")
            return dict(id=vid, timestamp=990000)

        with patch.object(app, "extract", side_effect=lookup):
            app.resolve_dates(rows, 0, warnings)
        app.score(rows, 1000000, {})
        self.assertTrue(warnings)
        self.assertEqual(app.summary(rows)["timed"], 1)
        self.assertIsNone(app.summary(rows)["median_gap_days"])
        self.assertEqual(rows[2]["upload_date"], "2026-12-01")
        self.assertEqual(rows[1]["views"], 20)
        self.assertEqual(rows[0]["age"], "unknown")
        self.assertTrue(all(not r["matched"] for r in rows))

    def test_api_and_page_dates_independent_of_counts(self):
        rows = list(app.inventory(sample([11, 12, 13]), "videos"))
        with patch.object(app, "urlopen") as request, patch.object(app, "extract") as page:
            request.return_value.__enter__.return_value.read.return_value = json.dumps({"items": [
                dict(id=rows[0]["id"], snippet=dict(publishedAt="2026-11-03T00:05:00+02:00")),
                dict(id=rows[1]["id"], statistics=dict(viewCount="42")),
                dict(id=rows[2]["id"], snippet=dict(publishedAt="invalid"))]})
            page.side_effect = lambda url, *args: dict(id=url.split("=")[-1], timestamp=990000, view_count=9)
            app.enrich(rows, "test")
            app.resolve_dates(rows, 0, [])
            self.assertEqual(page.call_count, 2)
            self.assertEqual(rows[0]["upload_date"], "2026-11-02")
            self.assertEqual(rows[1]["views"], 42)
            self.assertEqual(rows[1]["date_source"], "yt-dlp video page")
            self.assertEqual(rows[2]["published"], 990000)

    def test_elapsed_age_boundaries(self):
        now = 1800000000
        for days, before, after in [(8, "0-7d", "8-30d"), (31, "8-30d", "31-90d"),
                                    (91, "31-90d", "91d+")]:
            boundary = now - days * 86400
            self.assertEqual(app.band(dict(published=boundary + 1), now), before)
            self.assertEqual(app.band(dict(published=boundary), now), after)
