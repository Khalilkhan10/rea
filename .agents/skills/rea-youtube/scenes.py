"""Optional REA shot analysis. All timestamps use seconds from playback start."""
import argparse
import html
import json
import math
import re
import subprocess
import sys
import tempfile
import wave
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from urllib.parse import parse_qs, urlsplit

import cv2
import numpy as np
import webrtcvad

RATE = 16000


def source_file(value, tmp):
    url = urlsplit(value)
    if not url.scheme or Path(value).is_absolute():
        return Path(value).resolve(strict=True), value
    host = url.netloc.lower()
    parts = url.path.strip("/").split("/")
    vid = ""
    if host == "youtu.be" and len(parts) == 1:
        vid = parts[0]
    elif host in ("youtube.com", "www.youtube.com", "m.youtube.com"):
        if url.path == "/watch":
            vid = parse_qs(url.query).get("v", [""])[0]
        elif len(parts) == 2 and parts[0] == "shorts":
            vid = parts[1]
    if url.scheme not in ("http", "https") or not re.fullmatch(r"[a-zA-Z0-9_-]{11}", vid):
        raise ValueError("Supply a local video or a single YouTube watch/Shorts URL.")
    link = "https://www.youtube.com/watch?v=" + vid
    result = subprocess.run(["yt-dlp", "--ignore-config", "--no-playlist", "--no-cache-dir",
                             "--match-filter", "!is_live", "--print", "after_move:filepath",
                             "-S", "res:720", "-o", str(tmp / "input.%(ext)s"), "--", link],
                            stdout=subprocess.PIPE, text=True, check=True)
    if not result.stdout.strip():
        raise ValueError("No playable video. Use a local file or a completed upload.")
    return Path(result.stdout.strip().splitlines()[-1]).resolve(strict=True), link


def camera(prev, gray):
    points = cv2.goodFeaturesToTrack(prev, 180, .015, 6)
    if points is None or len(points) < 8:
        return "still" if cv2.absdiff(prev, gray).mean() < 1 else "unclear"
    moved, valid, _ = cv2.calcOpticalFlowPyrLK(prev, gray, points, None)
    a, b = points[valid.ravel() == 1], moved[valid.ravel() == 1]
    if len(a) < 8:
        return "unclear"
    transform, mask = cv2.estimateAffinePartial2D(a, b, ransacReprojThreshold=1.8)
    if transform is None or mask.mean() < .60:
        return "local / mixed"
    h, w = gray.shape
    span = np.ptp(a[mask.ravel() == 1].reshape(-1, 2), axis=0)
    if max(span[0]/w, span[1]/h) < .35:
        return "unclear"
    center = np.array([w/2, h/2])
    dx, dy = transform @ np.append(center, 1) - center
    scale = math.hypot(*transform[0, :2])
    angle = math.degrees(math.atan2(transform[1, 0], transform[0, 0]))
    if abs(angle) > .6:
        return "roll-like"
    if abs(scale-1) > .006:
        return "zoom in" if scale > 1 else "zoom out"
    if max(abs(dx), abs(dy)) < .65:
        return "still"
    if abs(dx) > abs(dy):
        return "pan right" if dx < 0 else "pan left"
    return "tilt down" if dy < 0 else "tilt up"


def style(frame):
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 60, 140)
    smooth = cv2.absdiff(gray, cv2.GaussianBlur(gray, (5, 5), 0))
    return [gray.mean(), hsv[:, :, 1].mean(), 100 * (edges > 0).mean(),
            100 * (smooth <= 2).mean()]


def sound(track, start, end, folder, name):
    if track is None or int(start * RATE) >= track.getnframes():
        return None
    first = int(start * RATE)
    track.setpos(first)
    samples = track.readframes(int(end * RATE) - first)
    with wave.open(str(folder / (name + ".wav")), "wb") as part:
        part.setparams(track.getparams())
        part.writeframes(samples)
    pcm = np.frombuffer(samples, dtype="<i2").astype(np.float32) / 32768
    size = RATE // 50
    vad = webrtcvad.Vad(2)
    speech, quiet, peaks, levels = [], [], [], []
    for i in range(0, len(pcm)-size+1, size):
        t = round(start + i/RATE, 3)
        chunk = pcm[i:i+size]
        db = float(10*np.log10(1e-10 + np.mean(chunk**2)))
        levels.append(db)
        quiet.append(db < -45)
        speech.append(vad.is_speech(samples[i*2:(i+size)*2], RATE) and db > -45)
        if len(levels) > 4 and db > -32 and db - median(levels[-6:-1]) > 12:
            if not peaks or t-peaks[-1]["time"] > .18:
                spectrum = np.abs(np.fft.rfft(chunk * np.hanning(size)))**2
                centroid = np.average(np.fft.rfftfreq(size, 1/RATE), weights=spectrum)
                peaks.append(dict(time=t, dbfs=round(db, 1), centroid_hz=round(float(centroid)),
                                  recent_speech=any(speech[-6:-1])))
    def spans(flags, minimum):
        runs = []
        begin = None
        for i, active in enumerate(flags + [False]):
            if active and begin is None:
                begin = i
            if not active and begin is not None:
                if i-begin >= minimum:
                    runs.append([round(start+begin*.02, 3), round(start+i*.02, 3)])
                begin = None
        return runs
    return dict(file=name+".wav", coverage_s=round(len(pcm)/RATE, 3),
                speech_pct=round(100*sum(speech)/len(speech), 1) if speech else None,
                speech_windows=spans(speech, 5), quiet_windows=spans(quiet, 10),
                rms_dbfs=round(float(10*np.log10(1e-10+np.mean(pcm**2))), 1),
                transient_candidates=peaks)


def analyze(path, folder, tmp, fps, threshold):
    probe = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams",
                                               "-of", "json", str(path)]))
    streams = probe["streams"]
    video = next((s for s in streams if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if not video:
        raise ValueError("No video stream")
    audio = next((s for s in streams if s["codec_type"] == "audio"), None)
    command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(path)]
    track = None
    if audio:
        offset = float(audio.get("start_time", 0)) - float(video.get("start_time", 0))
        wav = tmp / "mix.wav"
        subprocess.run(command + ["-map", f"0:{audio['index']}", "-ac", "1", "-ar", str(RATE),
                                  "-af", f"asetpts=PTS-STARTPTS+({offset})/TB,aresample=async=1:first_pts=0",
                                  "-c:a", "pcm_s16le", str(wav)], check=True)
        track = wave.open(str(wav), "rb")
    w, h = (180, 320) if video["height"] > video["width"] else (320, 180)
    filt = f"setpts=PTS-STARTPTS,fps={fps}:round=up,scale={w}:{h}:force_original_aspect_ratio=decrease,pad={w}:{h}:(ow-iw)/2:(oh-ih)/2"
    shots, motions, styles = [], Counter(), []
    index = begin = holds = 0
    timeline = []
    prev = last = first = middle = None
    boundary = 0.0

    def finish():
        name = f"shot-{len(shots)+1:04d}"
        start, end = begin/fps, index/fps
        if not cv2.imwrite(str(folder / (name+".jpg")), np.hstack([first, middle, last])):
            raise OSError("Cannot write shot strip")
        values = np.mean(styles, axis=0).round(2).tolist()
        colors = cv2.resize(middle, (64, 36)).reshape(-1, 3)[:, ::-1] // 32
        palette = ["#%02x%02x%02x" % tuple(32*int(c)+16 for c in rgb)
                   for rgb, _ in Counter(map(tuple, colors)).most_common(5)]
        shots.append(dict(start=round(start, 3), end=round(end, 3), strip=name+".jpg",
                          cut_score=round(boundary, 3), motion=dict(motions),
                          motion_timeline=list(timeline), palette=palette,
                          hold_pct=round(100*holds/max(1, index-begin-1), 1) if index-begin > 1 else None,
                          visual=dict(zip(["luma", "saturation", "edges_pct", "smooth_pct"], values)),
                          audio=sound(track, start, end, folder, name)))

    try:
        with subprocess.Popen(command + ["-map", f"0:{video['index']}", "-vf", filt, "-pix_fmt",
                                         "bgr24", "-f", "rawvideo", "pipe:1"], stdout=subprocess.PIPE) as proc:
            try:
                while True:
                    raw = proc.stdout.read(w*h*3)
                    if not raw:
                        break
                    frame = np.frombuffer(raw, np.uint8).reshape(h, w, 3)
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    change = float(cv2.absdiff(frame, last).mean()/255) if last is not None else 0
                    if change >= threshold:
                        finish()
                        begin, boundary = index, change
                        holds = 0
                        timeline.clear()
                        motions.clear()
                        styles.clear()
                    if index == begin:
                        first = middle = frame
                    else:
                        move = camera(prev, gray)
                        motions[move] += 1
                        holds += int(change < .004)
                        if not timeline or timeline[-1]["move"] != move:
                            timeline.append(dict(start=round((index-1)/fps, 3), move=move))
                        timeline[-1]["end"] = round(index/fps, 3)
                        # Keep one interior sample without buffering the entire shot.
                        if ((index-begin) & (index-begin-1)) == 0:
                            middle = last
                    if (index-begin) % max(1, fps//2) == 0:
                        styles.append(style(frame))
                    last, prev = frame, gray
                    index += 1
                if proc.wait():
                    raise ValueError("Video decoding failed")
                if not index:
                    raise ValueError("No frames decoded")
                finish()
            finally:
                if proc.poll() is None:
                    proc.kill()
    finally:
        if track:
            track.close()
    return shots


def render(data):
    shots = data["shots"]
    lines = ["<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>",
             "<title>REA · Shot analysis</title><style>body{background:#10191f;color:#ebf2ef;font:16px/1.55 system-ui;max-width:1000px;margin:auto;padding:24px}article{padding:18px;background:#1a2a33;margin:20px 0}img{width:100%}h2,b{color:#8fdfc6}audio{max-width:100%}</style>",
             "<h1>REA · Shot analysis</h1>", html.escape(data["source"]),
             f"<p>{len(shots)} shots · {shots[-1]['end']} seconds · {data['median_shot_s']}s median · {data['cuts_per_min']} cuts/min</p>",
             "<p>Optional playback: choose the matching local video. It stays in this browser.</p>",
             "<input type=file accept='video/*'><video controls style='display:block;max-width:100%;max-height:45vh'></video>",
             "<p>First, interior sample and last frame. Motion votes estimate camera-like movement. "
             "Speech detection can include singing or music. Sudden rises may be speech or effects. "
             "Confirm by listening. Times are absolute seconds.</p>"]
    for n, shot in enumerate(shots, 1):
        v, a = shot["visual"], shot["audio"]
        votes = ", ".join(f"{k} ({v})" for k, v in Counter(shot["motion"]).most_common())
        palette = " ".join(f"<span style='border-left:20px solid {c}'>{c}</span>" for c in shot["palette"])
        lines += [f"<article><h2>{n:03d} &nbsp; {shot['start']}–{shot['end']} s</h2>",
                  f"<img loading=lazy src='{shot['strip']}' alt='Shot {n}'>",
                  f"<button data-start='{shot['start']}' data-end='{shot['end']}'>Replay local shot</button>",
                  f"<p>{palette}</p><p>Near-identical frame pairs: {shot['hold_pct'] if shot['hold_pct'] is not None else '—'}%</p>",
                  f"<p><b>Motion</b> {votes or 'Too short'} · entry change {shot['cut_score']}</p>",
                  f"<p><b>Visual profile</b> luma {v['luma']}/255 · saturation {v['saturation']}/255 · "
                  f"edges {v['edges_pct']}% · smooth pixels {v['smooth_pct']}%</p>"]
        if a:
            events = ", ".join(f"{p['time']}s ({p['centroid_hz']} Hz centroid"
                               + (", recent speech)" if p['recent_speech'] else ")")
                               for p in a["transient_candidates"])
            lines += [f"<audio controls preload=none src='{a['file']}'></audio>",
                      f"<p><b>Speech-like</b> {a['speech_pct']}% · {a['rms_dbfs']} dBFS · "
                      f"possible effects at {events or '—'} · quiet intervals {a['quiet_windows'] or '—'}</p>"]
        else:
            lines.append("<p>No audio coverage</p>")
        lines.append("</article>")
    lines.append("""<script>
const player=document.querySelector('video');
let end=Infinity;
document.querySelector('input').onchange=e=>{
  if(!e.target.files.length)return;
  if(player.src)URL.revokeObjectURL(player.src);
  end=Infinity;
  player.src=URL.createObjectURL(e.target.files[0]);
};
player.ontimeupdate=()=>{if(player.currentTime>=end){player.pause();end=Infinity;}};
document.querySelectorAll('button').forEach(b=>b.onclick=()=>{
  if(!player.readyState){alert('Choose the matching playable video first.');return;}
  end=Number(b.dataset.end);
  b.after(player);
  player.currentTime=Number(b.dataset.start);
  player.play();
});
</script>""")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source")
    parser.add_argument("--out", type=Path, default=Path("youtube-research/scenes"))
    parser.add_argument("--fps", type=int, default=8)
    parser.add_argument("--threshold", type=float, default=.22)
    args = parser.parse_args()
    if args.fps < 1 or not 0 < args.threshold <= 1:
        parser.error("Use positive fps and a threshold in (0,1].")
    with tempfile.TemporaryDirectory() as temp:
        tmp = Path(temp)
        path, source = source_file(args.source, tmp)
        folder = args.out / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        folder.mkdir(parents=True)
        shots = analyze(path, folder, tmp, args.fps, args.threshold)
    data = dict(source=source, fps=args.fps, threshold=args.threshold, shots=shots,
                median_shot_s=round(median(s["end"]-s["start"] for s in shots), 3),
                cuts_per_min=round(60*(len(shots)-1)/shots[-1]["end"], 2))
    (folder / "shots.json").write_text(json.dumps(data, indent=2), encoding="utf8")
    (folder / "index.html").write_text(render(data), encoding="utf8")
    print(folder / "index.html")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError, cv2.error, wave.Error) as exc:
        sys.exit(f"Scene analysis failed: {exc}")
