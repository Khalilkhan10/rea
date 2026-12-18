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
        with tempfile.TemporaryDirectory() as out, patch("sys.argv", ["research.py", "@demo", "--out", out,
                "--fill", "1"]), patch.object(app, "extract", side_effect=[
                    sample([None, 1, 1, 1, 1]), ValueError("no shorts"), dict(id="0"*11, view_count=4)]):
            self.assertEqual(app.main(), 0)
            path = next(Path(out).glob("*/*/snapshot.json"))
            data = json.loads(path.read_text())
            self.assertEqual(data["summary"]["videos"]["outliers"], 1)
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
