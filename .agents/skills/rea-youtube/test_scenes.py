import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

try:
    import scenes
    import cv2
    import numpy as np
except ModuleNotFoundError as exc:
    if exc.name not in {"numpy", "cv2", "webrtcvad"}:
        raise
    raise unittest.SkipTest("Install requirements-scenes.txt to run scene tests")


class SceneTests(unittest.TestCase):
    def test_camera(self):
        frame = np.random.default_rng(7).integers(0, 255, (180, 320), dtype=np.uint8)
        for scale, dx, dy, expected in [(1, -4, 0, "pan right"), (1, 0, 4, "tilt up"),
                                         (1.03, 0, 0, "zoom in"), (.97, 0, 0, "zoom out")]:
            matrix = cv2.getRotationMatrix2D((160, 90), 0, scale)
            matrix[:, 2] += [dx, dy]
            moved = cv2.warpAffine(frame, matrix, (320, 180))
            self.assertEqual(scenes.camera(frame, moved), expected)

    def test_source_selection(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(scenes.subprocess, "run") as run:
            root = Path(temp)
            with self.assertRaises(ValueError):
                scenes.source_file("https://youtube.com.example/watch?v=abcdefghijk", root)
            run.assert_not_called()
            local = root / "input.mp4"
            local.touch()
            run.return_value.stdout = str(local)
            _, url = scenes.source_file("https://youtu.be/abcdefghijk?list=test", root)
            self.assertEqual(url, "https://www.youtube.com/watch?v=abcdefghijk")
            self.assertIn("--no-playlist", run.call_args.args[0])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
    def test_cli_with_and_without_sound(self):
        for audio in (True, False):
            with self.subTest(audio=audio), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                video = root / "test.mkv"
                cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                       "color=black:s=180x320:r=24:d=1[a];color=white:s=180x320:r=24:d=1[b];"
                       "[a][b]concat=n=2:v=1:a=0"]
                if audio:
                    cmd.extend(["-f", "lavfi", "-i", "sine=frequency=800:duration=0.25,"
                                "adelay=1500,apad=whole_dur=2", "-c:a", "pcm_s16le"])
                subprocess.run(cmd + ["-c:v", "ffv1", str(video)], check=True)
                with patch.object(sys, "argv", ["scenes.py", str(video), "--out", temp]):
                    scenes.main()
                path = next(root.glob("*/shots.json"))
                data = json.loads(path.read_text())
                self.assertEqual([s["start"] for s in data["shots"]], [0, 1])
                self.assertEqual(data["median_shot_s"], 1)
                self.assertEqual(data["cuts_per_min"], 30)
                self.assertEqual(data["shots"][-1]["end"], 2)
                self.assertTrue(path.with_name("index.html").is_file())
                for s in data["shots"]:
                    self.assertTrue(path.with_name(s["strip"]).is_file())
                    self.assertEqual(s["hold_pct"], 100)
                if audio:
                    self.assertEqual(data["shots"][0]["audio"]["speech_pct"], 0)
                    event = data["shots"][1]["audio"]["transient_candidates"][0]
                    self.assertAlmostEqual(event["time"], 1.5, delta=.02)
                    self.assertAlmostEqual(event["centroid_hz"], 800, delta=10)
                else:
                    self.assertTrue(all(s["audio"] is None for s in data["shots"]))
