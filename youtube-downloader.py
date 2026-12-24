import customtkinter as tk
import concurrent.futures
import ctypes
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from multiprocessing import Manager, freeze_support
from tkinter import filedialog

from CTkMessagebox import CTkMessagebox as messagebox
from PIL import Image

from trim_window import SEEK_MARGIN, TrimWindow, format_time

APP_NAME = "Video Downloader"
GUI_WIDTH, GUI_HEIGHT = 700, 340
PICKER_WIDTH = 600
THUMBNAIL_SIZE = (320, 180)
MAX_THUMBNAIL_BYTES = 10 * 1024 * 1024

# Share of the progress bar the download gets when the video has to be converted afterwards
DOWNLOAD_WEIGHT = 0.3
# Share of the download itself that belongs to the video stream, the rest is audio
VIDEO_SHARE = 0.9
MP3_KBPS = 192

# The trim preview only has to be good enough to recognize the frames
PREVIEW_PIXELS = 640 * 360
LONG_VIDEO_SECONDS = 30 * 60
LONG_PREVIEW_PIXELS = 426 * 240
# Give up on fetching just the selected part when nothing arrives for this many seconds
STALL_TIMEOUT = 30

# Original language first, then whatever plays everywhere without converting: H.264, no HDR, stereo AAC
FORMAT_SORT = "lang,vcodec:h264,hdr:sdr,channels:2,acodec:aac"

standard_resolutions = [144, 240, 360, 480, 720, 1080, 1440, 2160, 4320]

DEFAULT_DOWNLOAD_PATH = os.path.join(os.path.expanduser("~"), "Downloads")
APP_DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "youtube-downloader")
SETTINGS_FILE = os.path.join(APP_DATA_DIR, "settings.json")
YTDLP_EXE = os.path.join(APP_DATA_DIR, "yt-dlp.exe")
YTDLP_RELEASE_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp.exe"
YTDLP_SHA256SUMS_URL = "https://github.com/yt-dlp/yt-dlp/releases/latest/download/SHA2-256SUMS"

POPEN_FLAGS = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def _expected_ytdlp_sha256():
    with urllib.request.urlopen(YTDLP_SHA256SUMS_URL) as resp:
        sums = resp.read().decode("utf-8")
    for line in sums.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == "yt-dlp.exe":
            return parts[0]
    raise RuntimeError("Could not find yt-dlp.exe in the release checksum manifest.")


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ensure_ytdlp():
    if os.path.exists(YTDLP_EXE):
        return
    os.makedirs(APP_DATA_DIR, exist_ok=True)
    expected_sha256 = _expected_ytdlp_sha256()

    tmp_path = YTDLP_EXE + ".tmp"
    urllib.request.urlretrieve(YTDLP_RELEASE_URL, tmp_path)

    if _sha256_file(tmp_path) != expected_sha256:
        os.remove(tmp_path)
        raise RuntimeError("Downloaded yt-dlp.exe failed checksum verification.")

    os.replace(tmp_path, YTDLP_EXE)


def update_ytdlp():
    if not os.path.exists(YTDLP_EXE):
        return
    try:
        # yt-dlp's own -U updater verifies its release signature internally,
        # unlike the plain HTTP fetch in ensure_ytdlp().
        subprocess.run([YTDLP_EXE, "-U"], capture_output=True, timeout=60, **POPEN_FLAGS)
    except Exception:
        pass


class DownloadCancelled(Exception):
    pass


def resource_path(name):
    # PyInstaller unpacks bundled files into sys._MEIPASS
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def load_download_path():
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            path = json.load(f)["download_path"]
        if os.path.isdir(path):
            return path
    except (OSError, ValueError, KeyError, TypeError):
        pass
    os.makedirs(DEFAULT_DOWNLOAD_PATH, exist_ok=True)
    return DEFAULT_DOWNLOAD_PATH


def save_download_path(path):
    os.makedirs(APP_DATA_DIR, exist_ok=True)
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump({"download_path": path}, f)


def is_youtube_url(url):
    host = urllib.parse.urlparse(url if "://" in url else f"https://{url}").hostname or ""
    return host == "youtu.be" or host == "youtube.com" or host.endswith(".youtube.com")


def strip_playlist(url):
    """Reduce a YouTube link to just its video, or return None if there is nothing to cut."""
    if not is_youtube_url(url):
        return None
    parsed = urllib.parse.urlparse(url if "://" in url else f"https://{url}")
    video_id = urllib.parse.parse_qs(parsed.query).get("v", [None])[0]
    if not video_id and parsed.hostname == "youtu.be":
        video_id = parsed.path.strip("/")
    if not video_id:
        return None
    clean = f"https://www.youtube.com/watch?v={video_id}"
    return clean if clean != url else None


def resolution_tier(width, height):
    """The "1080p"-style name of a frame size, so 1920x800 and 1080x1920 both count as 1080p."""
    if not width:
        return height
    tier = max(min(width, height), max(width, height) * 9 / 16)
    for standard in standard_resolutions:
        if abs(tier - standard) <= standard * 0.03:
            return standard
    return round(tier)


def format_size(size):
    if not size:
        return ""
    if size >= 1000 ** 3:
        return f"~{size / 1000 ** 3:.1f} GB"
    return f"~{max(size / 1000 ** 2, 0.1):.{0 if size >= 10 ** 7 else 1}f} MB"


def format_duration(seconds):
    if not seconds:
        return ""
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def build_options(info, youtube):
    """Turn yt-dlp's format list into the rows of the download window.

    yt-dlp sorts formats from worst to best (following FORMAT_SORT), so the last match wins.
    """
    formats = [f for f in info.get("formats") or [] if not f.get("has_drm")]
    duration = info.get("duration")

    def size_of(fmt):
        size = fmt.get("filesize") or fmt.get("filesize_approx")
        return size or (fmt["tbr"] * 125 * duration if fmt.get("tbr") and duration else None)

    def is_h264(fmt):
        # Some sites don't report a codec; an mp4 is then most likely H.264, and it's checked after the download
        codec = fmt.get("vcodec")
        return codec.startswith(("avc", "h264")) if codec else fmt.get("ext") == "mp4"

    # A codec of None means "unknown", only "none" means the stream isn't there
    videos = [f for f in formats if f.get("vcodec") != "none"]
    audios = [f for f in formats if f.get("vcodec") == "none" and f.get("acodec") != "none"]
    best_audio = audios[-1] if audios else None

    def rank(indexed):
        index, fmt = indexed
        # YouTube's only combined format is a low quality one
        return is_h264(fmt), youtube and fmt.get("acodec") == "none", index

    def make_option(label, candidates):
        video = max(enumerate(candidates), key=rank)[1]
        audio = best_audio if video.get("acodec") == "none" else None
        sizes = [size_of(f) for f in (video, audio) if f]
        return {
            "kind": "video",
            "label": label,
            "video_id": video["format_id"],
            "audio_id": audio["format_id"] if audio else None,
            "width": video.get("width"),
            "height": video.get("height"),
            "size": sum(sizes) if all(sizes) else None,
            "needs_conversion": not is_h264(video),
        }

    tiers = {}
    for fmt in videos:
        if fmt.get("height"):
            tiers.setdefault(resolution_tier(fmt.get("width"), fmt["height"]), []).append(fmt)

    options = []
    for tier in sorted(tiers, reverse=True):
        option = make_option(f"{tier}p", tiers[tier])
        width, height = option["width"], option["height"]
        if width and abs(width / height - 16 / 9) > 0.03:
            option["label"] += f" ({width}x{height})"
        options.append(option)

    if options:
        options.insert(0, {**options[0], "label": f"Best available - {options[0]['label']}"})
    elif videos:
        options.append(make_option("Best available", videos))

    audio_source = best_audio or next((f for f in reversed(videos) if f.get("acodec") != "none"), None)
    if audio_source:
        options.append({
            "kind": "audio",
            "label": "Audio only",
            "audio_id": audio_source["format_id"],
            "size": duration * MP3_KBPS * 125 if duration else None,
            "needs_conversion": False,
        })
    return options


def pick_preview_option(data):
    """The row to use for the trim preview: the best one that's small enough, or else the smallest."""
    limit = LONG_PREVIEW_PIXELS if (data["duration"] or 0) > LONG_VIDEO_SECONDS else PREVIEW_PIXELS
    videos = [o for o in data["options"] if o["kind"] == "video"]
    pixels = lambda o: (o["width"] or 0) * (o["height"] or 0) or float("inf")
    small = [o for o in videos if pixels(o) <= limit * 1.1]
    return max(small, key=pixels) if small else min(videos, key=pixels)


class Downloader:
    _PROGRESS_RE = re.compile(r"\[download\]\s+([\d.]+)%")
    _FFMPEG_TIME_RE = re.compile(r"out_time_us=(\d+)")

    def get_unique_filename(self, filepath, ext):
        file = f"{filepath}.{ext}"
        counter = 1
        while os.path.exists(file):
            file = f"{filepath} ({counter}).{ext}"
            counter += 1
        return file

    def _base_args(self, youtube=False, use_cookies=False):
        args = ["--no-warnings", "--geo-bypass", "--no-playlist", "--playlist-items", "1", "-S", FORMAT_SORT]
        if youtube:
            args += ["--remote-components", "ejs:github"]
        if use_cookies:
            args += ["--cookies-from-browser", "firefox"]
        return args

    def _error_message(self, output):
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        errors = [line for line in lines if line.startswith("ERROR:")]
        return (errors or lines or ["yt-dlp failed."])[-1]

    def _kill(self, process):
        # yt-dlp.exe runs as a parent and a child process, and terminate() would only stop the parent
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True, **POPEN_FLAGS)
        else:
            process.terminate()

    def _run(self, args, cancel_event, on_line=None, stall_timeout=None):
        """Run a command to the end and return (returncode, stdout, stderr), killing it on cancel.

        With stall_timeout, an ffmpeg that makes no progress for that many seconds is killed too.
        """
        process = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace", **POPEN_FLAGS,
        )
        output = {}
        progress = {"line": None, "time": time.monotonic()}

        def read_stdout():
            lines = []
            for line in process.stdout:
                if line.startswith("out_time_us=") and line != progress["line"]:
                    progress.update(line=line, time=time.monotonic())
                if on_line:
                    on_line(line)
                else:
                    lines.append(line)
            output["stdout"] = "".join(lines)

        def read_stderr():
            output["stderr"] = process.stderr.read()

        readers = [threading.Thread(target=target, daemon=True) for target in (read_stdout, read_stderr)]
        for reader in readers:
            reader.start()

        cancelled = stalled = False
        while process.poll() is None:
            cancelled = cancel_event.wait(0.2)
            stalled = bool(stall_timeout) and time.monotonic() - progress["time"] > stall_timeout
            if cancelled or stalled:
                self._kill(process)
                process.wait()
        for reader in readers:
            reader.join(timeout=5)
        if cancelled:
            raise DownloadCancelled("Download cancelled by user.")
        if stalled:
            raise RuntimeError("The download stalled.")
        return process.returncode, output.get("stdout", ""), output.get("stderr", "")

    def _fetch_thumbnail(self, url):
        if not url or not url.startswith(("http://", "https://")):
            return None
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=5) as resp:
                return resp.read(MAX_THUMBNAIL_BYTES)
        except Exception:
            return None

    def extract_data(self, url, cancel_event, use_cookies=False):
        """Return a dict describing the video, or {"error": message}."""
        try:
            youtube = is_youtube_url(url)
            args = [YTDLP_EXE, "--dump-json", *self._base_args(youtube, use_cookies), "--"]

            code, stdout, stderr = self._run([*args, url], cancel_event)
            single_video = strip_playlist(url)
            if (code != 0 or not stdout.strip()) and single_video:
                url = single_video
                code, stdout, stderr = self._run([*args, url], cancel_event)
            if code != 0:
                return {"error": self._error_message(stderr)}
            if not stdout.strip():
                return {"error": "No video was found at this link."}

            info_json = stdout.splitlines()[0]
            info = json.loads(info_json)

            if youtube and info.get("playlist_id"):
                return {"error": "This link is a whole playlist or channel. Open one of its videos and use that link."}
            if info.get("is_live"):
                return {"error": "Live streams are not supported."}

            options = build_options(info, youtube)
            if not options:
                return {"error": "No downloadable video or audio was found at this link."}

            return {
                "url": url,
                "youtube": youtube,
                "title": info.get("title") or "video",
                "site": info.get("extractor_key") or "",
                "duration": info.get("duration"),
                "playlist_count": info.get("playlist_count") or 1,
                "thumbnail": self._fetch_thumbnail(info.get("thumbnail")),
                "options": options,
                "info_json": info_json,
            }
        except DownloadCancelled:
            return {"error": "Cancelled."}
        except Exception as e:
            return {"error": str(e)}

    def _safe_title(self, title):
        allowed_chars = " _-().!,'&[]{}"
        safe = "".join(c if c.isalnum() or c in allowed_chars else "_" for c in title)
        return safe[:150].strip(" .") or "video"

    def _ytdlp_download(self, args, work_dir, name, cancel_event, on_progress):
        """Run a yt-dlp download and return the path of the finished file."""
        def on_line(line):
            match = self._PROGRESS_RE.search(line)
            if match:
                on_progress(float(match.group(1)) / 100)

        template = os.path.join(work_dir, name).replace("%", "%%") + ".%(ext)s"
        code, _, stderr = self._run([YTDLP_EXE, "--newline", "-o", template, *args], cancel_event, on_line)
        if code != 0:
            raise RuntimeError(self._error_message(stderr))
        files = [f for f in os.listdir(work_dir) if os.path.splitext(f)[0] == name]
        if not files:
            raise RuntimeError("yt-dlp finished without producing a file.")
        return os.path.join(work_dir, files[0])

    def _download_native(self, data, option, container, work_dir, cancel_event, report, use_cookies, info_file, trimming=False):
        """Default method: yt-dlp downloads the streams and joins them itself."""
        source = ["--load-info-json", info_file] if info_file else ["--", data["url"]]
        base = self._base_args(data["youtube"], use_cookies)

        if option["kind"] == "audio" and trimming:
            # Left as it is, because it gets converted when it's cut
            return [self._ytdlp_download(
                ["-f", option["audio_id"], *base, *source], work_dir, "audio", cancel_event,
                lambda p: report("Downloading audio", p),
            )]
        if option["kind"] == "audio":
            args = ["-f", option["audio_id"], "-x", "--audio-format", "mp3", "--audio-quality", f"{MP3_KBPS}K"]
            return [self._ytdlp_download(
                [*args, *base, *source], work_dir, "audio", cancel_event,
                lambda p: report("Downloading audio" if p < 1 else "Converting to MP3", p),
            )]

        selector = option["video_id"]
        if option["audio_id"]:
            selector += f"+{option['audio_id']}"
        # Only an H.264 stream is safe to put in an mp4 as it is. Everything else goes through mkv.
        merge_format = "mp4" if container == "mp4" and not option["needs_conversion"] else "mkv"

        progress = {"last": 0, "part": 0}

        def on_progress(p):
            # The video comes first, then the audio starts over from 0%
            if option["audio_id"] and p < progress["last"] - 0.5:
                progress["part"] = 1
            progress["last"] = p
            if not option["audio_id"]:
                report("Downloading", p)
            elif progress["part"] == 0:
                report("Downloading video", p * VIDEO_SHARE)
            else:
                report("Downloading audio", VIDEO_SHARE + p * (1 - VIDEO_SHARE))

        return [self._ytdlp_download(
            ["-f", selector, "--merge-output-format", merge_format, *base, *source],
            work_dir, "video", cancel_event, on_progress,
        )]

    def _download_separately(self, data, option, work_dir, cancel_event, report, use_cookies):
        """Backup method: two parallel yt-dlp downloads that we join with ffmpeg ourselves."""
        base = self._base_args(data["youtube"], use_cookies)
        size = f"[height={option['height']}]" if option["height"] else ""
        if size and option["width"]:
            size += f"[width={option['width']}]"
        progress = {"video": 0, "audio": 0}

        def download(name, selector):
            def on_progress(p):
                progress[name] = p
                report("Downloading streams separately", progress["video"] * VIDEO_SHARE + progress["audio"] * (1 - VIDEO_SHARE))
            return self._ytdlp_download(["-f", selector, *base, "--", data["url"]], work_dir, name, cancel_event, on_progress)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            video = executor.submit(download, "video", f"{option['video_id']}/bv{size}")
            audio = executor.submit(download, "audio", f"{option['audio_id']}/ba")
            return [video.result(), audio.result()]

    def _download_whole(self, data, option, container, work_dir, cancel_event, report, use_cookies, info_file, trimming):
        """Download with the default method, or with the backup method if that fails."""
        try:
            return self._download_native(data, option, container, work_dir, cancel_event, report, use_cookies, info_file, trimming)
        except DownloadCancelled:
            raise
        except Exception:
            report("Retrying with the backup method", 0)
            backup_dir = os.path.join(work_dir, "backup")
            os.mkdir(backup_dir)
            if option["kind"] == "video" and option["audio_id"]:
                return self._download_separately(data, option, backup_dir, cancel_event, report, use_cookies)
            # A single stream can't be split, so start over with fresh links instead
            return self._download_native(data, option, container, backup_dir, cancel_event, report, use_cookies, None, trimming)

    def _probe(self, input_args):
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "format=duration:stream=codec_type,codec_name,width,height,avg_frame_rate:stream_disposition=attached_pic",
             "-of", "json", *input_args],
            capture_output=True, encoding="utf-8", errors="replace", timeout=60, **POPEN_FLAGS,
        )
        info = json.loads(result.stdout or "{}")
        streams = {}
        for stream in info.get("streams", []):
            if not stream.get("disposition", {}).get("attached_pic"):
                streams.setdefault(stream["codec_type"], stream)
        return streams, float(info.get("format", {}).get("duration") or 0)

    def _stream_inputs(self, data, option):
        """ffmpeg inputs for reading just a part of the video from the site, or None if it has no streams that allow it.

        Only HLS streams work for this. YouTube throttles its normal ones when they aren't read from start to end.
        """
        formats = [f for f in json.loads(data["info_json"]).get("formats") or [] if not f.get("has_drm")]
        by_id = {f["format_id"]: f for f in formats}
        hls = [f for f in formats if (f.get("protocol") or "").startswith("m3u8") and f.get("url", "").startswith("http")]

        def find_audio():
            language = by_id[option["audio_id"]].get("language")
            audios = [f for f in hls if f.get("vcodec") == "none" and f.get("acodec") != "none" and f.get("language") == language]
            return audios[-1] if audios else None

        if option["kind"] == "audio":
            chosen = by_id[option["audio_id"]]
            streams = [chosen if chosen in hls else find_audio()]
        else:
            video = by_id[option["video_id"]]
            if video not in hls:
                same_size = [f for f in hls if f.get("vcodec") != "none"
                             and (f.get("width"), f.get("height")) == (option["width"], option["height"])]
                h264 = [f for f in same_size if (f.get("vcodec") or "").startswith("avc")]
                video = (h264 or same_size or [None])[-1]
            streams = [video]
            if video and video.get("acodec") == "none" and option["audio_id"]:
                streams.append(find_audio())
        if None in streams:
            return None

        inputs = []
        for stream in streams:
            headers = "".join(f"{key}: {value}\r\n" for key, value in (stream.get("http_headers") or {}).items())
            inputs.append([*(["-headers", headers] if headers else []), "-i", stream["url"]])
        return inputs

    def _finalize(self, inputs, container, work_dir, duration, cancel_event, report, trim=None, fast_cut=False, stall_timeout=None):
        """Turn the downloaded file(s) into one file of the wanted type, re-encoding only when there's no way around it.

        Cutting at an exact frame is one of those cases, since a copied stream can only start at a keyframe.
        """
        exact = bool(trim) and container == "mp4" and not fast_cut
        codecs = {}
        if container == "mp4" and not exact:
            for input_args in inputs:
                codecs.update({kind: stream["codec_name"] for kind, stream in self._probe(input_args)[0].items()})
        copy_video = container == "mkv" or (not exact and codecs.get("video") in (None, "h264"))
        copy_audio = container == "mkv" or (not exact and codecs.get("audio") in (None, "aac", "mp3"))

        if len(inputs) == 1 and not trim and copy_video and copy_audio and inputs[0][-1].endswith(f".{container}"):
            return inputs[0][-1]

        output = os.path.join(work_dir, f"final.{container}")
        command = ["ffmpeg", "-y", "-nostdin", "-v", "error", "-nostats", "-progress", "pipe:1"]
        for input_args in inputs:
            if trim:
                duration = trim[1] - trim[0]
                command += ["-ss", f"{max(trim[0] - SEEK_MARGIN, 0):.4f}", "-t", f"{duration:.4f}"]
            command += input_args
        if container == "mp3":
            command += ["-map", f"{len(inputs) - 1}:a:0", "-c:a", "libmp3lame", "-b:a", f"{MP3_KBPS}k"]
            stage = "Converting to MP3"
        else:
            for index in range(len(inputs)):
                command += ["-map", f"{index}:V?", "-map", f"{index}:a?"]
            # yuv420p because most players can't show 10-bit H.264, and the filter because it needs even dimensions
            command += ["-c:v", "copy"] if copy_video else [
                "-c:v", "libx264", "-preset", "fast", "-crf", "23", "-pix_fmt", "yuv420p", "-vf", "crop=trunc(iw/2)*2:trunc(ih/2)*2",
            ]
            command += ["-c:a", "copy"] if copy_audio else ["-c:a", "aac", "-b:a", "192k"]
            stage = "Converting to MP4" if not copy_video else "Cutting" if trim else "Merging streams"
        if container == "mp4":
            command += ["-movflags", "+faststart"]
        command.append(output)

        def on_line(line):
            match = self._FFMPEG_TIME_RE.search(line)
            if match and duration:
                report(stage, min(int(match.group(1)) / 1e6 / duration, 1), finalizing=True)

        report(stage, 0, finalizing=True)
        code, _, stderr = self._run(command, cancel_event, on_line, stall_timeout)
        if code != 0:
            raise RuntimeError(f"ffmpeg failed: {self._error_message(stderr)}")
        return output

    def _download_selection(self, data, option, container, work_dir, queue, cancel_event, trim, fast_cut):
        """Fetch only the selected part. Returns None if that isn't possible, so the whole video is needed."""
        try:
            inputs = self._stream_inputs(data, option)
            if not inputs:
                return None

            def report(stage, fraction, finalizing=False):
                queue.put(("Downloading selection", fraction))

            result = self._finalize(inputs, container, work_dir, None, cancel_event, report, trim, fast_cut, STALL_TIMEOUT)
            # ffmpeg skips pieces it can't download without calling it a failure
            if self._probe([result])[1] < trim[1] - trim[0] - 1:
                return None
            return result
        except DownloadCancelled:
            raise
        except Exception:
            return None

    def fetch_preview(self, data, work_dir, queue, cancel_event, use_cookies=False):
        """Download a small copy of the video for the trim window."""
        try:
            option = pick_preview_option(data)
            info_file = os.path.join(work_dir, "info.json")
            with open(info_file, "w", encoding="utf-8") as f:
                f.write(data["info_json"])

            def report(stage, fraction):
                queue.put(("Loading preview...", fraction))

            try:
                path = self._download_native(data, option, "mp4", work_dir, cancel_event, report, use_cookies, info_file)[0]
            except DownloadCancelled:
                raise
            except Exception:
                retry_dir = os.path.join(work_dir, "retry")
                os.mkdir(retry_dir)
                path = self._download_native(data, option, "mp4", retry_dir, cancel_event, report, use_cookies, None)[0]

            streams, duration = self._probe([path])
            video = streams.get("video")
            if not video or not duration:
                return {"error": "This video can't be previewed."}
            numerator, denominator = (int(n) for n in video["avg_frame_rate"].split("/"))
            return {
                "path": path,
                "width": video["width"],
                "height": video["height"],
                "fps": numerator / denominator if numerator and denominator else 30,
                "duration": duration,
                "has_audio": "audio" in streams,
            }
        except DownloadCancelled:
            return {"error": "Cancelled."}
        except Exception as e:
            return {"error": str(e)}

    def remove_dir(self, path):
        # Windows can hold on to files for a moment after their process was killed
        for _ in range(10):
            shutil.rmtree(path, ignore_errors=True)
            if not os.path.exists(path):
                return
            time.sleep(0.3)

    def download_stream(self, data, option, container, target_dir, queue, cancel_event, use_cookies=False, trim=None, fast_cut=False):
        """Return {"path": file}, {"cancelled": True} or {"error": message}."""
        work_dir = None
        # Converting takes far longer than downloading, so it gets most of the progress bar
        converting = option["kind"] == "video" and container == "mp4" and (option["needs_conversion"] or (trim and not fast_cut))
        download_share = DOWNLOAD_WEIGHT if converting else 1

        def report(stage, fraction, finalizing=False):
            if converting:
                fraction = download_share + (1 - download_share) * fraction if finalizing else fraction * download_share
            queue.put((stage, fraction))

        try:
            # Everything happens in a temporary folder, so a failed or cancelled download leaves nothing behind
            work_dir = tempfile.mkdtemp(prefix=".video-downloader-", dir=target_dir)
            info_file = os.path.join(work_dir, "info.json")
            with open(info_file, "w", encoding="utf-8") as f:
                f.write(data["info_json"])

            ext = "mp3" if option["kind"] == "audio" else container
            result = None
            if trim:
                result = self._download_selection(data, option, ext, work_dir, queue, cancel_event, trim, fast_cut)
            if not result:
                files = self._download_whole(data, option, container, work_dir, cancel_event, report, use_cookies, info_file, bool(trim))
                if ext == "mp3" and not trim:
                    result = files[0]
                else:
                    inputs = [["-i", file] for file in files]
                    result = self._finalize(inputs, ext, work_dir, data["duration"], cancel_event, report, trim, fast_cut)

            title = self._safe_title(data["title"]) + (" (clip)" if trim else "")
            path = self.get_unique_filename(os.path.join(target_dir, title), ext)
            os.rename(result, path)
            return {"path": path}
        except DownloadCancelled:
            return {"cancelled": True}
        except Exception as e:
            return {"error": str(e)}
        finally:
            if work_dir:
                self.remove_dir(work_dir)


class Gui:
    def __init__(self, root):
        self.executor = concurrent.futures.ProcessPoolExecutor(max_workers=2)
        self.is_extracting = False
        self.is_downloading = False
        self.message = None
        self.message_closed = False
        self.manager = Manager()
        self.progress_queue = self.manager.Queue()
        self.cancel_event = self.manager.Event()
        self.downloader = Downloader()
        self.use_cookies = False
        self.download_path = load_download_path()
        self.preview = None

        self.root = root
        self.root.title(APP_NAME)
        self._set_icon(self.root)
        root.protocol("WM_DELETE_WINDOW", self.close_gui)

        self.screen_width = root.winfo_screenwidth()
        self.screen_height = root.winfo_screenheight()

        pos_left = (self.screen_width - GUI_WIDTH) // 2
        pos_top = (self.screen_height - GUI_HEIGHT) // 2
        self.root.geometry(f"{GUI_WIDTH}x{GUI_HEIGHT}+{pos_left}+{pos_top}")
        self.root.resizable(False, False)

        self.info_label = tk.CTkLabel(master=root, text="Video link (YouTube, X, Instagram and most other sites):")
        self.user_input = tk.CTkEntry(master=root, placeholder_text="Insert link here", width=400)
        self.use_cookies_checkbox = tk.CTkCheckBox(
            master=root,
            text="Use Firefox cookies (for age-restricted or private content)",
        )
        self.folder_frame = tk.CTkFrame(master=root, fg_color="transparent")
        self.folder_label = tk.CTkLabel(master=self.folder_frame, text="")
        self.change_folder_button = tk.CTkButton(master=self.folder_frame, text="Change", width=70, command=self.change_folder)
        self.open_folder_button = tk.CTkButton(master=self.folder_frame, text="Open folder", width=90, command=self.open_folder)
        self.download_button = tk.CTkButton(master=root, text="Download", command=self.start_extract)
        self.title_label = tk.CTkLabel(master=root, text="", font=tk.CTkFont(weight="bold"))
        self.progress_bar = tk.CTkProgressBar(master=root, width=400, height=20)
        self.progress_bar.set(0)
        self.status_label = tk.CTkLabel(master=root, text="", wraplength=GUI_WIDTH - 40)

        self.info_label.pack(pady=5)
        self.user_input.pack(pady=5)
        self.use_cookies_checkbox.pack(pady=6)
        self.folder_frame.pack(pady=4)
        self.folder_label.pack(side="left", padx=5)
        self.change_folder_button.pack(side="left", padx=5)
        self.open_folder_button.pack(side="left", padx=5)
        self.download_button.pack(pady=8)
        self.title_label.pack(pady=2)
        self.progress_bar.pack(pady=4)
        self.status_label.pack(pady=4)

        self._show_folder()
        self._init_ytdlp()

    def _set_icon(self, window):
        if sys.platform != "win32":
            return
        try:
            window.iconbitmap(resource_path("icon.ico"))
        except Exception:
            pass  # a missing icon is no reason not to start

    def _shorten(self, text, limit):
        return text if len(text) <= limit else text[:limit - 3] + "..."

    def _show_folder(self):
        path = self.download_path
        self.folder_label.configure(text="Save to: " + (path if len(path) <= 60 else "..." + path[-57:]))

    def change_folder(self):
        path = filedialog.askdirectory(parent=self.root, initialdir=self.download_path)
        if not path:
            return
        self.download_path = os.path.normpath(path)
        self._show_folder()
        try:
            save_download_path(self.download_path)
        except OSError as e:
            self.status_label.configure(text=f"Could not remember this folder: {e}")

    def open_folder(self):
        try:
            if sys.platform == "win32":
                os.startfile(self.download_path)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", self.download_path])
        except OSError as e:
            self.status_label.configure(text=f"Could not open the folder: {e}")

    def _init_ytdlp(self):
        if os.path.exists(YTDLP_EXE):
            threading.Thread(target=update_ytdlp, daemon=True).start()
            return

        self.download_button.configure(state="disabled")
        self.status_label.configure(text="Setting up yt-dlp...")
        outcome = {}

        def worker():
            try:
                ensure_ytdlp()
            except Exception as e:
                outcome["error"] = e

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        def poll():
            if thread.is_alive():
                self.root.after(200, poll)
                return
            if "error" in outcome:
                self.status_label.configure(text=f"Failed to set up yt-dlp: {outcome['error']}")
            else:
                self.status_label.configure(text="")
                self.download_button.configure(state="normal")

        self.root.after(200, poll)

    def start_extract(self):
        link = self.user_input.get().strip()
        if not link:
            self.status_label.configure(text="Please insert a link")
            return
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.status_label.configure(text="FFmpeg was not found. Install it and add it to your PATH (see the README), then restart the app.")
            return

        self.progress_bar.set(0)
        self.title_label.configure(text="")
        self.download_button.configure(state="disabled")
        self.use_cookies = bool(self.use_cookies_checkbox.get())
        future = self.executor.submit(self.downloader.extract_data, link, self.cancel_event, self.use_cookies)
        self.is_extracting = True

        def check_future(dots):
            dots = (dots + 1) % 4
            self.status_label.configure(text=f"Extracting data{'.' * dots}")
            if not future.done():
                self.root.after(500, lambda: check_future(dots))
                return

            self.is_extracting = False
            self.cancel_event.clear()
            if self.message:
                self.close_messagebox()
            try:
                data = future.result()
            except Exception as e:
                data = {"error": str(e)}
            if "error" in data:
                self.status_label.configure(text=self._shorten(data["error"], 250))
                self.download_button.configure(state="normal")
            else:
                self.status_label.configure(text="")
                self.download_window(data)

        self.root.after(500, lambda: check_future(0))

    def _thumbnail_image(self, data):
        if not data["thumbnail"]:
            return None
        try:
            image = Image.open(io.BytesIO(data["thumbnail"]))
            image.load()
            scale = min(THUMBNAIL_SIZE[0] / image.width, THUMBNAIL_SIZE[1] / image.height)
            size = (max(round(image.width * scale), 1), max(round(image.height * scale), 1))
            return tk.CTkImage(light_image=image, size=size)
        except Exception:
            return None

    def download_window(self, data):
        options = data["options"]
        any_conversion = any(option["needs_conversion"] for option in options)

        window = tk.CTkToplevel()
        window.title("Download")
        window.resizable(False, False)
        # customtkinter puts its own icon on new windows after 200 ms, so ours has to come later
        window.after(300, lambda: self._set_icon(window))
        window.protocol(
            "WM_DELETE_WINDOW",
            lambda: (window.destroy(), self._discard_preview(), self.download_button.configure(state="normal")),
        )

        thumbnail = self._thumbnail_image(data)
        if thumbnail:
            tk.CTkLabel(master=window, text="", image=thumbnail).pack(pady=(12, 4))
        tk.CTkLabel(
            master=window, text=self._shorten(data["title"], 150),
            font=tk.CTkFont(size=15, weight="bold"), wraplength=PICKER_WIDTH - 40,
        ).pack(padx=20, pady=(8, 0))

        details = [data["site"], format_duration(data["duration"])]
        if data["playlist_count"] > 1:
            details.append(f"first of {data['playlist_count']} videos at this link")
        tk.CTkLabel(master=window, text="  |  ".join(d for d in details if d)).pack()

        format_note = ("Resolutions with a format menu have no ready-made MP4. Converting to MP4 plays everywhere but can take "
                       "long. MKV skips the conversion and is much faster, but some players may not open it.")
        if any_conversion:
            format_label = tk.CTkLabel(
                master=window, wraplength=PICKER_WIDTH - 40, text_color=("gray35", "gray70"), text=format_note,
            )
            format_label.pack(padx=20, pady=(4, 0))

        selection = {"trim": None}
        size_labels = []
        fast_cut = tk.CTkCheckBox(master=window, text="Fast cut (no converting, but may show a few extra seconds at the start)")

        def show_trim(trim, duration):
            selection["trim"] = trim
            share = (trim[1] - trim[0]) / duration if trim else 1
            for label, option in size_labels:
                label.configure(text=format_size(option["size"] and option["size"] * share))
            if any_conversion:
                format_label.configure(text=format_note + (" Trimmed MKVs can start a few seconds early." if trim else ""))
            if trim:
                trim_label.configure(text=f"{format_time(trim[0])}  to  {format_time(trim[1])}")
                fast_cut.pack(pady=(6, 0), after=trim_frame)
            else:
                trim_label.configure(text="Whole video")
                fast_cut.pack_forget()

        if any(option["kind"] == "video" for option in options):
            trim_frame = tk.CTkFrame(master=window, fg_color="transparent")
            trim_frame.pack(pady=(8, 0))
            trim_label = tk.CTkLabel(master=trim_frame, text="Whole video")
            trim_label.pack(side="left", padx=8)
            tk.CTkButton(
                master=trim_frame, text="Trim...", width=80,
                command=lambda: self._open_trim(window, data, selection["trim"], show_trim),
            ).pack(side="left")

        rows = tk.CTkScrollableFrame(master=window, width=PICKER_WIDTH - 50, height=min(len(options) * 40, 280))
        rows.pack(padx=12, pady=12)
        rows.grid_columnconfigure(0, weight=1)

        def choose(option, container):
            fast = bool(fast_cut.get())
            window.destroy()
            self._discard_preview()
            self._start_download(data, option, container, selection["trim"], fast)

        for i, option in enumerate(options):
            tk.CTkLabel(master=rows, text=option["label"]).grid(row=i, column=0, padx=5, pady=6, sticky="w")
            size_label = tk.CTkLabel(master=rows, text=format_size(option["size"]))
            size_label.grid(row=i, column=1, padx=5)
            size_labels.append((size_label, option))

            containers = {"MP4": "mp4", "MKV (faster)": "mkv"}
            if option["needs_conversion"]:
                menu = tk.CTkOptionMenu(master=rows, values=list(containers), width=120)
                menu.set("MP4")
                menu.grid(row=i, column=2, padx=5)
                command = lambda o=option, m=menu: choose(o, containers[m.get()])
            else:
                tk.CTkLabel(master=rows, text="MP3" if option["kind"] == "audio" else "MP4", width=120).grid(row=i, column=2, padx=5)
                command = lambda o=option: choose(o, "mp4")
            tk.CTkButton(master=rows, text="Download", width=90, command=command).grid(row=i, column=3, padx=5)

        window.update_idletasks()
        left = (self.screen_width - window.winfo_reqwidth()) // 2
        top = max((self.screen_height - window.winfo_reqheight()) // 2 - 30, 0)
        window.geometry(f"+{left}+{top}")
        window.grab_set()

    def _open_trim(self, window, data, trim, on_done):
        if self.preview and self.preview["future"].done() and "error" in self._preview_state():
            self._discard_preview()
        if not self.preview:
            # Kept until the download window closes, so trimming again doesn't load it again
            preview = {
                "dir": tempfile.mkdtemp(prefix="video-downloader-preview-"),
                "queue": self.manager.Queue(),
                "cancel": self.manager.Event(),
                "progress": ("Loading preview...", 0),
            }
            preview["future"] = self.executor.submit(
                self.downloader.fetch_preview, data, preview["dir"], preview["queue"], preview["cancel"], self.use_cookies,
            )
            self.preview = preview
        TrimWindow(window, self._shorten(data["title"], 60), self._preview_state, trim, on_done, self._set_icon)

    def _preview_state(self):
        preview = self.preview
        if preview["future"].done():
            try:
                return preview["future"].result()
            except Exception as e:
                return {"error": str(e)}
        while not preview["queue"].empty():
            preview["progress"] = preview["queue"].get_nowait()
        return {"loading": preview["progress"]}

    def _discard_preview(self):
        preview, self.preview = self.preview, None
        if not preview:
            return
        preview["cancel"].set()

        def clean_up():
            concurrent.futures.wait([preview["future"]])
            self.downloader.remove_dir(preview["dir"])

        threading.Thread(target=clean_up).start()

    def _start_download(self, data, option, container, trim=None, fast_cut=False):
        self.is_downloading = True
        self.title_label.configure(text=self._shorten(data["title"], 85))
        self.status_label.configure(text="Starting download...")
        self.download_button.configure(text="Cancel download", state="normal", command=self.cancel_download)
        self.change_folder_button.configure(state="disabled")
        future = self.executor.submit(
            self.downloader.download_stream,
            data, option, container, self.download_path,
            self.progress_queue, self.cancel_event, self.use_cookies, trim, fast_cut,
        )
        self.root.after(100, lambda: self.update_progress(future))

    def cancel_download(self):
        self.cancel_event.set()
        self.status_label.configure(text="Cancelling download...")
        self.download_button.configure(state="disabled")

    def update_progress(self, future):
        latest = None
        while not self.progress_queue.empty():
            latest = self.progress_queue.get_nowait()

        if not future.done():
            if latest and not self.cancel_event.is_set():
                stage, progress = latest
                self.status_label.configure(text=f"{stage}...    {progress * 100:.1f}%")
                self.progress_bar.set(progress)
            self.root.after(100, lambda: self.update_progress(future))
            return

        self.is_downloading = False
        # Also covers a cancel that came too late, which would otherwise stop the next download
        self.cancel_event.clear()
        if self.message:
            self.close_messagebox()
        try:
            result = future.result()
        except Exception as e:
            result = {"error": str(e)}

        if result.get("path"):
            self.status_label.configure(text=f"Download completed: {self._shorten(os.path.basename(result['path']), 90)}")
            self.progress_bar.set(1)
        elif result.get("cancelled"):
            self.status_label.configure(text="Download cancelled.")
            self.progress_bar.set(0)
        else:
            self.status_label.configure(text=self._shorten(f"Error: {result['error']}", 250))
        self.download_button.configure(text="Download", state="normal", command=self.start_extract)
        self.change_folder_button.configure(state="normal")

    def close_gui(self):
        active = [key for key, value in {"extraction": self.is_extracting, "download": self.is_downloading}.items() if value]

        if active:
            self.message_closed = False
            self.message = messagebox(
                title="Are you sure?",
                message=f"Do you want to stop the {active[0]} and close the application?",
                icon="question",
                option_1="No",
                option_2="Yes",
                sound=True,
                option_focus=1,
            )
            if not self.message_closed:
                if self.message.get() == "Yes":
                    self.cancel_event.set()
                    self.root.destroy()
        else:
            self._discard_preview()
            self.root.destroy()

    def close_messagebox(self):
        if self.message.winfo_exists():
            self.message.event_generate("<Escape>")
            self.message_closed = True
            self.message = None


if __name__ == "__main__":
    freeze_support()
    if sys.platform == "win32" and not getattr(sys, "frozen", False):
        # Otherwise the taskbar shows Python's icon when running from source
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("video-downloader")
    root = tk.CTk()
    gui = Gui(root)
    root.mainloop()
