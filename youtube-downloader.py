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
import tkinter
import urllib.parse
import urllib.request
from multiprocessing import Manager, freeze_support
from tkinter import filedialog

from CTkMessagebox import CTkMessagebox as messagebox
from PIL import Image

import theme
from trim_window import SEEK_MARGIN, TrimWindow, format_time

APP_NAME = "Video Downloader"
GUI_WIDTH, GUI_MAX_HEIGHT = 760, 560
THUMBNAIL_SIZE = (208, 117)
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
            option["dimensions"] = f"{width}x{height}"
        options.append(option)

    if videos and not options:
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
        return (errors or lines or ["yt-dlp failed."])[-1].removeprefix("ERROR: ")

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
                "site": "YouTube" if youtube else info.get("extractor_key") or "",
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
    """One window: the link on top, the folder at the bottom, and between them a card that shows the current step."""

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
        # The video on screen and everything chosen for it
        self.video = None

        self.root = root
        self.root.title(APP_NAME)
        self.root.configure(fg_color=theme.BACKGROUND)
        self._set_icon(self.root)
        self.root.protocol("WM_DELETE_WINDOW", self.close_gui)
        self.root.resizable(False, False)
        pos_left = (root.winfo_screenwidth() - GUI_WIDTH) // 2
        pos_top = max((root.winfo_screenheight() - GUI_MAX_HEIGHT) // 2, 0)
        self.root.geometry(f"+{pos_left}+{pos_top}")

        # The window is as tall as its contents, this only sets the width
        tk.CTkFrame(root, width=GUI_WIDTH, height=0, fg_color="transparent").pack()
        self._build_header()
        self.card = tk.CTkFrame(root, fg_color=theme.CARD, corner_radius=12)
        self.card.pack(fill="x", padx=20)
        self._build_footer()

        self._show_start()
        self._init_ytdlp()

    # --- The parts that are always there ---

    def _build_header(self):
        header = tk.CTkFrame(self.root, fg_color="transparent")
        header.pack(fill="x", padx=20, pady=(20, 14))
        header.grid_columnconfigure(0, weight=1)
        self.user_input = theme.entry(header, size=14, height=44, corner_radius=10, placeholder_text="Paste a video link")
        self.user_input.grid(row=0, column=0, sticky="ew")
        self.user_input.bind("<Return>", lambda event: self.start_extract())
        self.paste_button = theme.button(header, "Paste", self.paste_link, width=70, height=44)
        self.paste_button.grid(row=0, column=1, padx=8)
        self.find_button = theme.button(header, "Find video", self.start_extract, accent=True, width=110, height=44)
        self.find_button.grid(row=0, column=2)

    def _build_footer(self):
        footer = tk.CTkFrame(self.root, fg_color="transparent")
        footer.pack(fill="x", padx=20, pady=14)
        self.folder_label = theme.label(footer, size=12, color=theme.DIM_TEXT)
        self.folder_label.pack(side="left", padx=(2, 10))
        self.change_folder_button = theme.button(footer, "Change", self.change_folder, width=66, height=28)
        self.change_folder_button.pack(side="left")
        theme.button(footer, "Open", self.open_folder, width=56, height=28).pack(side="left", padx=6)
        self.cookies_switch = theme.switch(footer, "Firefox cookies (for private or 18+ videos)")
        self.cookies_switch.pack(side="right")
        self._show_folder()

    def _set_busy(self, busy, ready_for_link=True):
        """Lock the header while something runs. Find is only red when it's the obvious next step."""
        state = "disabled" if busy else "normal"
        for widget in (self.user_input, self.paste_button, self.find_button):
            widget.configure(state=state)
        self.find_button.configure(**theme.button_colors(ready_for_link and not busy), font=theme.font(13, ready_for_link and not busy))

    def _set_icon(self, window):
        if sys.platform != "win32":
            return
        try:
            window.iconbitmap(resource_path("icon.ico"))
        except Exception:
            pass  # a missing icon is no reason not to start

    def _shorten(self, text, limit):
        return text if len(text) <= limit else text[:limit - 3] + "..."

    def paste_link(self):
        try:
            text = self.root.clipboard_get().strip()
        except tkinter.TclError:
            return  # nothing in there that could be a link
        self.user_input.delete(0, "end")
        self.user_input.insert(0, text)
        self.user_input.focus_set()  # so Enter starts the search

    def _show_folder(self):
        path = self.download_path
        self.folder_label.configure(text=path if len(path) <= 34 else "..." + path[-31:])

    def change_folder(self):
        path = filedialog.askdirectory(parent=self.root, initialdir=self.download_path)
        if not path:
            return
        self.download_path = os.path.normpath(path)
        self._show_folder()
        try:
            save_download_path(self.download_path)
        except OSError:
            pass  # it still works for now, it just won't be remembered

    def open_folder(self):
        self._open(self.download_path)

    def _open(self, path):
        try:
            if sys.platform == "win32":
                os.startfile(path)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])
        except OSError as e:
            if self.note_label.winfo_exists():
                self.note_label.configure(text=self._shorten(f"Could not open it: {e.strerror or e}", 60))

    def _show_in_folder(self, path):
        if sys.platform == "win32" and os.path.exists(path):
            subprocess.Popen(f'explorer /select,"{os.path.normpath(path)}"')
        else:
            self._open(os.path.dirname(path))

    # --- What the card can show ---

    def _clear_card(self):
        for widget in self.card.winfo_children():
            widget.destroy()

    def _show_message(self, icon, title, text, color=theme.DIM_TEXT):
        self._clear_card()
        theme.icon(self.card, icon, 34, color).pack(pady=(44, 10))
        theme.label(self.card, title, 16, True).pack()
        self.note_label = theme.label(self.card, text, color=theme.DIM_TEXT, wraplength=GUI_WIDTH - 120)
        self.note_label.pack(padx=20, pady=(2, 44))

    def _show_start(self):
        self._show_message(theme.ICON_DOWNLOAD, "Paste a link to get started", "YouTube, X, Instagram and most other sites")

    def _show_error(self, title, error):
        self._show_message(theme.ICON_WARNING, title, self._shorten(error, 300), theme.ACCENT)

    def _show_working(self, title, cancel=None):
        self._clear_card()
        theme.label(self.card, title, 16, True).pack(pady=(60, 14))
        bar = theme.progress_bar(self.card, width=260, mode="indeterminate")
        bar.pack(pady=(0, 18 if cancel else 72))
        bar.start()
        if cancel:
            theme.button(self.card, "Cancel", cancel).pack(pady=(0, 40))

    def _show_heading(self):
        """The thumbnail, title and details that stay the same in every step. Returns a frame for what goes below them."""
        data = self.video["data"]
        frame = tk.CTkFrame(self.card, fg_color="transparent")
        frame.pack(fill="x", padx=16, pady=16)

        picture = tk.CTkFrame(frame, width=THUMBNAIL_SIZE[0], height=THUMBNAIL_SIZE[1], corner_radius=10, fg_color=theme.FIELD)
        picture.pack(side="left", anchor="n")
        picture.pack_propagate(False)
        if self.video["thumbnail"]:
            wide = self.video["thumbnail"].cget("size")[0] >= THUMBNAIL_SIZE[0] - 2
            if wide:
                picture.configure(fg_color="transparent")
            tk.CTkLabel(picture, text="", image=self.video["thumbnail"]).pack(expand=True)
        else:
            theme.icon(picture, theme.ICON_VIDEO, 30).pack(expand=True)

        text = tk.CTkFrame(frame, fg_color="transparent")
        text.pack(side="left", fill="both", expand=True, padx=(16, 0))
        theme.label(
            text, self._shorten(data["title"], 120), 16, True, wraplength=GUI_WIDTH - THUMBNAIL_SIZE[0] - 100, justify="left", anchor="w",
        ).pack(fill="x")
        details = [data["site"], format_duration(data["duration"])]
        if data["playlist_count"] > 1:
            details.append(f"First of {data['playlist_count']} videos at this link")
        self._add_details(text, details)
        return text

    def _add_details(self, master, details):
        theme.label(master, "   \u00b7   ".join(d for d in details if d), color=theme.DIM_TEXT, anchor="w").pack(fill="x", pady=(2, 0))

    def _show_video(self):
        """Pick a quality, and optionally a part of the video."""
        self._clear_card()
        video = self.video
        options = video["data"]["options"]
        text = self._show_heading()

        if any(option["kind"] == "video" for option in options):
            row = tk.CTkFrame(text, fg_color="transparent")
            row.pack(fill="x", pady=(8, 0))
            theme.button(row, "Trim...", self._open_trim, width=80, height=30).pack(side="left")
            theme.label(row, self._trim_text() or "Whole video", color=theme.DIM_TEXT).pack(side="left", padx=10)

        columns = 5 if len(options) in (5, 9, 10) else 4
        if len(options) > 4 * columns:
            tiles = tk.CTkScrollableFrame(self.card, fg_color="transparent", height=280)
        else:
            tiles = tk.CTkFrame(self.card, fg_color="transparent")
        tiles.pack(fill="x", padx=12)
        for column in range(columns):
            tiles.grid_columnconfigure(column, weight=1, uniform="tiles")
        self.tiles = []
        for index, option in enumerate(options):
            tile = self._make_tile(tiles, option)
            tile.grid(row=index // columns, column=index % columns, sticky="ew", padx=4, pady=4)
            self.tiles.append((tile, option))

        bottom = tk.CTkFrame(self.card, fg_color="transparent")
        bottom.pack(fill="x", padx=16, pady=(8, 16))
        self.download_button = theme.button(bottom, "Download", self._start_download, accent=True, width=170, height=42)
        self.download_button.pack(side="right")
        choices = tk.CTkFrame(bottom, fg_color="transparent")
        choices.pack(side="left", fill="x", expand=True, padx=(0, 12))
        self.container_choice = theme.segmented(choices, ["MP4", "MKV"], self._choose_container)
        self.fast_switch = theme.switch(choices, "Fast cut", self._choose_fast)
        self.note_label = theme.label(choices, color=theme.DIM_TEXT, anchor="w", justify="left", wraplength=GUI_WIDTH - 270)
        self.note_label.pack(fill="x")
        self._choose_option(video["option"])

    def _make_tile(self, master, option):
        tile = tk.CTkFrame(master, width=10, height=62, corner_radius=10, border_width=1, cursor="hand2")
        tile.pack_propagate(False)
        name = {"Audio only": "MP3  Audio", "2160p": "2160p  4K", "4320p": "4320p  8K"}.get(option["label"], option["label"])
        size = format_size(option["size"] and option["size"] * self._selected_share())
        details = "  ".join(d for d in (option.get("dimensions"), size) if d) or "Size unknown"
        labels = theme.label(tile, name, 14, True), theme.label(tile, details, 12, color=theme.DIM_TEXT, height=16)
        labels[0].pack(pady=(9, 0))
        labels[1].pack()
        for widget in (tile, *labels):
            widget.bind("<Button-1>", lambda event: self._choose_option(option))
        return tile

    def _choose_option(self, chosen):
        self.video["option"] = chosen
        for tile, option in self.tiles:
            selected = option is chosen
            tile.configure(
                fg_color=theme.ACCENT_SOFT if selected else theme.FIELD,
                border_color=theme.ACCENT if selected else theme.LINE,
                border_width=2 if selected else 1,
            )
        name = {"Audio only": "MP3", "Best available": ""}.get(chosen["label"], chosen["label"])
        self.download_button.configure(text=f"Download {name}".strip())
        self._show_choices()

    def _choose_container(self, value):
        self.video["container"] = value.lower()
        self._show_choices()

    def _choose_fast(self):
        self.video["fast_cut"] = bool(self.fast_switch.get())
        self._show_choices()

    def _show_choices(self):
        """Only show the choices that matter for the chosen quality, and explain them."""
        option, trimmed = self.video["option"], bool(self.video["trim"])
        self.container_choice.pack_forget()
        self.fast_switch.pack_forget()

        if option["kind"] == "audio":
            note = "Only the selected part, saved as an MP3" if trimmed else "Just the sound, saved as an MP3"
        elif option["needs_conversion"]:
            self.container_choice.set(self.video["container"].upper())
            self.container_choice.pack(anchor="w", pady=(0, 4), before=self.note_label)
            if self.video["container"] == "mp4":
                note = "Plays everywhere, but needs converting, which can take long"
            else:
                note = "Much faster, but some players may not open it" + (". Can start a few seconds early" if trimmed else "")
        elif trimmed:
            if self.video["fast_cut"]:
                self.fast_switch.select()
            else:
                self.fast_switch.deselect()
            self.fast_switch.pack(anchor="w", pady=(0, 2), before=self.note_label)
            note = ("No converting, but some players may show extra seconds at the start" if self.video["fast_cut"]
                    else "Exact cut, the selected part gets converted")
        else:
            note = "Ready-made MP4, no converting needed"
        self.note_label.configure(text=note)

    def _show_progress(self):
        self._clear_card()
        self._add_details(self._show_heading(), self._download_details())
        self.progress_bar = theme.progress_bar(self.card)
        self.progress_bar.set(0)
        self.progress_bar.pack(fill="x", padx=16, pady=(0, 8))
        row = tk.CTkFrame(self.card, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=(0, 16))
        self.status_label = theme.label(row, "Starting download")
        self.status_label.pack(side="left")
        self.percent_label = theme.label(row, bold=True)
        self.percent_label.pack(side="left", padx=10)
        self.cancel_button = theme.button(row, "Cancel", self.cancel_download)
        self.cancel_button.pack(side="right")

    def _show_done(self, path):
        self._clear_card()
        self._add_details(self._show_heading(), self._download_details(os.path.getsize(path)))
        row = tk.CTkFrame(self.card, fg_color="transparent")
        row.pack(fill="x", padx=16, pady=(0, 16))
        theme.icon(row, theme.ICON_CHECK, 16, theme.ACCENT).pack(side="left")
        folder = os.path.basename(os.path.dirname(path)) or os.path.dirname(path)
        self.note_label = theme.label(row, f"Saved to {self._shorten(folder, 40)}", 14, True)
        self.note_label.pack(side="left", padx=8)
        theme.button(row, "Play", lambda: self._open(path), accent=True).pack(side="right")
        theme.button(row, "Show in folder", lambda: self._show_in_folder(path), width=120).pack(side="right", padx=8)

    def _show_failed(self, error):
        self._show_error("The download didn't work", error)
        self.note_label.pack_configure(pady=(2, 14))
        theme.button(self.card, "Back", self._show_video).pack(pady=(0, 36))

    def _download_details(self, size=None):
        option = self.video["option"]
        if option["kind"] == "audio":
            details = ["MP3"]
        else:
            details = [option["label"], self.video["container"].upper() if option["needs_conversion"] else "MP4"]
        size_text = format_size(size or (option["size"] and option["size"] * self._selected_share()))
        return [*details, size_text.lstrip("~") if size else size_text, self._trim_text()]

    def _trim_text(self):
        trim = self.video["trim"]
        return f"{format_time(trim[0])} to {format_time(trim[1])}" if trim else ""

    def _selected_share(self):
        trim = self.video["trim"]
        return (trim[1] - trim[0]) / self.video["duration"] if trim else 1

    # --- Setting up yt-dlp ---

    def _init_ytdlp(self):
        if os.path.exists(YTDLP_EXE):
            threading.Thread(target=update_ytdlp, daemon=True).start()
            return

        self._set_busy(True)
        self._show_working("Setting up, this is only needed once")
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
            elif "error" in outcome:
                self._show_error("Setting up yt-dlp didn't work", f"{outcome['error']}\nRestart the app to try again.")
            else:
                self._set_busy(False)
                self._show_start()

        self.root.after(200, poll)

    # --- Finding a video ---

    def start_extract(self):
        if self.is_extracting or self.is_downloading or self.find_button.cget("state") == "disabled":
            return
        link = self.user_input.get().strip()
        if not link:
            self.user_input.focus_set()
            return
        self._discard_preview()
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self._show_error("FFmpeg was not found", "Install it and add it to your PATH (see the README), then restart the app.")
            return

        self.is_extracting = True
        self._set_busy(True)
        self._show_working("Looking up the video", self.cancel_event.set)
        self.use_cookies = bool(self.cookies_switch.get())
        future = self.executor.submit(self.downloader.extract_data, link, self.cancel_event, self.use_cookies)

        def check_future():
            if not future.done():
                self.root.after(100, check_future)
                return

            self.is_extracting = False
            cancelled = self.cancel_event.is_set()
            self.cancel_event.clear()
            if self.message:
                self.close_messagebox()
            try:
                data = future.result()
            except Exception as e:
                data = {"error": str(e)}
            self._set_busy(False, ready_for_link="error" in data)
            if cancelled and "error" in data:
                self._show_start()
            elif "error" in data:
                self._show_error("That link didn't work", data["error"])
            else:
                self._open_video(data)

        self.root.after(100, check_future)

    def _open_video(self, data):
        thumbnail = None
        if data["thumbnail"]:
            try:
                thumbnail = theme.rounded_image(Image.open(io.BytesIO(data["thumbnail"])), THUMBNAIL_SIZE)
            except Exception:
                pass  # not a picture we can show
        # Start with the best quality that doesn't need converting
        ready = [option for option in data["options"] if option["kind"] == "video" and not option["needs_conversion"]]
        self.video = {
            "data": data,
            "thumbnail": thumbnail,
            "option": (ready or data["options"])[0],
            "container": "mp4",
            "trim": None,
            "duration": data["duration"],
            "fast_cut": False,
        }
        self._show_video()

    # --- Trimming ---

    def _open_trim(self):
        if self.preview and self.preview["future"].done() and "error" in self._preview_state():
            self._discard_preview()
        if not self.preview:
            # Kept until another video or a download is started, so trimming again doesn't load it again
            preview = {
                "dir": tempfile.mkdtemp(prefix="video-downloader-preview-"),
                "queue": self.manager.Queue(),
                "cancel": self.manager.Event(),
                "progress": ("Loading preview...", 0),
            }
            preview["future"] = self.executor.submit(
                self.downloader.fetch_preview, self.video["data"], preview["dir"], preview["queue"], preview["cancel"], self.use_cookies,
            )
            self.preview = preview

        def on_done(trim, duration):
            self.video.update(trim=trim, duration=duration)
            self._show_video()

        title = self._shorten(self.video["data"]["title"], 60)
        TrimWindow(self.root, title, self._preview_state, self.video["trim"], on_done, self._set_icon)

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

    # --- Downloading ---

    def _start_download(self):
        video = self.video
        option = video["option"]
        self._discard_preview()
        self.root.focus_set()  # so the empty link field shows its hint again afterwards
        self.is_downloading = True
        self._set_busy(True)
        self.change_folder_button.configure(state="disabled")
        self._show_progress()
        future = self.executor.submit(
            self.downloader.download_stream,
            video["data"], option, video["container"] if option["needs_conversion"] else "mp4", self.download_path,
            self.progress_queue, self.cancel_event, self.use_cookies, video["trim"], video["fast_cut"],
        )
        self.root.after(100, lambda: self.update_progress(future))

    def cancel_download(self):
        self.cancel_event.set()
        self.status_label.configure(text="Cancelling")
        self.percent_label.configure(text="")
        self.cancel_button.configure(state="disabled")

    def update_progress(self, future):
        latest = None
        while not self.progress_queue.empty():
            latest = self.progress_queue.get_nowait()

        if not future.done():
            if latest and not self.cancel_event.is_set():
                stage, progress = latest
                self.status_label.configure(text=stage)
                self.percent_label.configure(text=f"{progress * 100:.0f}%")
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

        self.change_folder_button.configure(state="normal")
        self._set_busy(False, ready_for_link="path" in result)
        if "path" in result:
            self.user_input.delete(0, "end")
            self._show_done(result["path"])
        elif "cancelled" in result:
            self._show_video()
        else:
            self._show_failed(result["error"])

    # --- Closing ---

    def close_gui(self):
        active = "search" if self.is_extracting else "download" if self.is_downloading else None

        if active:
            self.message_closed = False
            mode = 1 if tk.get_appearance_mode() == "Dark" else 0
            self.message = messagebox(
                master=self.root,
                title="Are you sure?",
                message=f"Do you want to stop the {active} and close the app?",
                icon="question",
                option_1="No",
                option_2="Yes",
                sound=True,
                option_focus=1,
                font=("Segoe UI", 13),
                corner_radius=12,
                fg_color=theme.CARD[mode],
                bg_color=theme.BACKGROUND[mode],
                title_color=theme.TEXT[mode],
                text_color=theme.TEXT[mode],
                button_color=theme.ACCENT[mode],
                button_hover_color=theme.ACCENT_HOVER[mode],
                button_text_color=theme.WHITE,
            )
            self.message.button_1.configure(**theme.button_colors(accent=False))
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
