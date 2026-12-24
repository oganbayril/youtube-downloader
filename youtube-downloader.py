import customtkinter as tk
import os
import tempfile
from multiprocessing import Manager, freeze_support
import re
import json
import hashlib
import subprocess
import urllib.request
import threading
from CTkMessagebox import CTkMessagebox as messagebox
import concurrent.futures
import sys

download_path = os.path.join(os.path.expanduser("~"), "Downloads")

GUI_WIDTH, GUI_HEIGHT = 700, 250
DOWNLOAD_WEIGHT = 0.3
MERGE_WEIGHT = 0.7

standard_resolutions = [144, 240, 360, 480, 720, 1080, 1440, 2160, 4320]

os.makedirs(download_path, exist_ok=True)

APP_DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "youtube-downloader")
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


class Downloader:
    _PROGRESS_RE = re.compile(r"\[download\]\s+([\d.]+)%")

    def get_unique_filename(self, filepath, ext):
        file = f"{filepath}.{ext}"
        counter = 1
        while os.path.exists(file):
            file = f"{filepath} ({counter}).{ext}"
            counter += 1
        return file

    def _detect_platform(self, url):
        if "youtube.com" in url or "youtu.be" in url:
            return "youtube"
        if "twitter.com" in url or "x.com" in url:
            return "x"
        if "instagram.com" in url:
            return "instagram"
        return "other"

    def _base_args(self, youtube=False):
        args = ["--no-warnings", "--geo-bypass", "--no-playlist"]
        if youtube:
            args += ["--remote-components", "ejs:github"]
        return args

    def _last_error_line(self, stderr):
        lines = [line.strip() for line in stderr.splitlines() if line.strip()]
        return lines[-1] if lines else "yt-dlp failed."

    def extract_data(self, url, cancel_event, use_cookies=False):
        platform = self._detect_platform(url)
        is_youtube = platform == "youtube"

        args = [YTDLP_EXE, "--dump-json", *self._base_args(youtube=is_youtube)]
        if use_cookies:
            args += ["--cookies-from-browser", "firefox"]
        args.append(url)

        try:
            result = subprocess.run(
                args, capture_output=True, encoding="utf-8", errors="replace", **POPEN_FLAGS
            )
            if result.returncode != 0:
                return self._last_error_line(result.stderr), None, None, None, platform

            video_info = json.loads(result.stdout)

            if video_info.get("is_live"):
                return "Live streams are not supported.", None, None, None, platform

            video_title = video_info["title"]
            formats = video_info.get("formats", [])
            duration = video_info.get("duration")

            allowed_chars = " _-().!,'&[]{}"
            title = "".join(c if c.isalnum() or c in allowed_chars else "_" for c in video_title)
            output = f"{download_path}/{title}"

            stream_map = {}
            resolutions = []

            for stream in formats:
                vcodec = stream.get("vcodec")
                acodec = stream.get("acodec")
                height = stream.get("height")

                if is_youtube:
                    if vcodec != "none" and acodec == "none" and height in standard_resolutions:
                        resolution = f"{height}p"
                        resolutions.append(resolution)
                        stream_map[resolution] = height
                else:
                    if vcodec not in (None, "none") and height:
                        resolution = f"{height}p"
                        resolutions.append(resolution)
                        stream_map[resolution] = height

            resolutions = sorted(set(resolutions), key=lambda x: int(x[:-1]), reverse=True)
            resolutions.append("Audio")
            stream_map["Audio"] = None

            return resolutions, stream_map, output, duration, platform

        except Exception as e:
            return str(e), None, None, None, platform

    def _run_download(self, args, cancel_event, on_progress):
        process = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            encoding="utf-8",
            errors="replace",
            **POPEN_FLAGS,
        )
        output_tail = []

        for line in process.stdout:
            if cancel_event.is_set():
                process.terminate()
                process.wait()
                raise DownloadCancelled("Download cancelled by user.")

            output_tail.append(line)
            if len(output_tail) > 20:
                output_tail.pop(0)

            match = self._PROGRESS_RE.search(line)
            if match:
                on_progress(float(match.group(1)))

        process.wait()
        if process.returncode != 0:
            raise RuntimeError("yt-dlp failed:\n" + "".join(output_tail))

    def download_stream(self, stream_map, stream, link, output, queue, cancel_event, duration, use_cookies=False, platform="youtube"):
        try:
            is_youtube = platform == "youtube"
            cookie_args = ["--cookies-from-browser", "firefox"] if use_cookies else []

            if stream == "Audio":
                output_file = self.get_unique_filename(output, "mp3")
                args = [
                    YTDLP_EXE, "-f", "bestaudio/best", "-o", output_file, "--newline",
                    *self._base_args(youtube=is_youtube), *cookie_args, link,
                ]
                self._run_download(args, cancel_event, lambda percent: queue.put(percent / 100))
                return "Download completed."

            elif is_youtube:
                download_progress = {"video": 0, "audio": 0, "merge": 0}
                with tempfile.TemporaryDirectory() as temp_dir:
                    video_temp = os.path.join(temp_dir, "temp_video.mp4")
                    audio_temp = os.path.join(temp_dir, "temp_audio.m4a")

                    def make_progress_cb(key):
                        def cb(percent):
                            download_progress[key] = percent
                            total_progress = (
                                DOWNLOAD_WEIGHT * ((download_progress["video"] + download_progress["audio"]) / 2)
                                + MERGE_WEIGHT * download_progress["merge"]
                            )
                            queue.put(total_progress / 100)
                        return cb

                    height = stream_map[stream]
                    base = self._base_args(youtube=True)

                    video_args = [
                        YTDLP_EXE, "-f", f"bestvideo[height={height}][ext=mp4]/bestvideo[height={height}]",
                        "-o", video_temp, "--newline", *base, *cookie_args, link,
                    ]
                    audio_args = [
                        YTDLP_EXE, "-f", "bestaudio[ext=m4a]/bestaudio",
                        "-o", audio_temp, "--newline", *base, *cookie_args, link,
                    ]

                    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
                        video_future = executor.submit(self._run_download, video_args, cancel_event, make_progress_cb("video"))
                        audio_future = executor.submit(self._run_download, audio_args, cancel_event, make_progress_cb("audio"))
                        concurrent.futures.wait([video_future, audio_future])
                        video_future.result()
                        audio_future.result()

                    self._merge_audio_video(audio_temp, video_temp, output, download_progress, queue, cancel_event, duration)
                    return "Download completed."

            else:
                output_file = self.get_unique_filename(output, "mp4")
                height = stream_map[stream]
                args = [
                    YTDLP_EXE, "-f", f"bestvideo[height={height}]+bestaudio/best[height={height}]/best",
                    "-o", output_file, "--newline", "--merge-output-format", "mp4",
                    *self._base_args(youtube=False), *cookie_args, link,
                ]
                self._run_download(args, cancel_event, lambda percent: queue.put(percent / 100))
                return "Download completed."

        except Exception as e:
            return e

    def _merge_audio_video(self, audio_path, video_path, output, download_progress, queue, cancel_event, duration):
        output = self.get_unique_filename(output, "mp4")
        command = ["ffmpeg", "-i", video_path, "-i", audio_path]
        if duration:
            command.extend(["-t", str(duration)])
        command.extend([
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", "23",
            "-c:a", "aac",
            "-b:a", "192k",
            "-movflags", "+faststart",
            "-y",
            output,
        ])

        popen_kwargs = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "universal_newlines": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        process = subprocess.Popen(command, **popen_kwargs)
        stderr_tail = []

        for line in process.stderr:
            if cancel_event.is_set():
                process.terminate()
                process.wait()
                if os.path.exists(output):
                    os.remove(output)
                raise DownloadCancelled("Download cancelled by user.")

            stderr_tail.append(line)
            if len(stderr_tail) > 20:
                stderr_tail.pop(0)

            if "time=" in line and duration:
                match = re.search(r"time=(\d+):(\d+):(\d+\.\d+)", line)
                if match:
                    hours, minutes, seconds = map(float, match.groups())
                    elapsed = hours * 3600 + minutes * 60 + seconds
                    download_progress["merge"] = (elapsed / duration) * 100
                    total_progress = (
                        DOWNLOAD_WEIGHT * ((download_progress["video"] + download_progress["audio"]) / 2)
                        + MERGE_WEIGHT * download_progress["merge"]
                    )
                    queue.put(total_progress / 100)

        process.wait()
        if process.returncode != 0:
            if os.path.exists(output):
                os.remove(output)
            raise RuntimeError("ffmpeg failed to merge audio/video:\n" + "".join(stderr_tail))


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
        self.link = None
        self.use_cookies = False
        self.platform = "youtube"

        self.root = root
        self.root.title("Youtube downloader")
        root.protocol("WM_DELETE_WINDOW", self.close_gui)

        self.screen_width = root.winfo_screenwidth()
        self.screen_height = root.winfo_screenheight()

        pos_left = (self.screen_width - GUI_WIDTH) // 2
        pos_top = (self.screen_height - GUI_HEIGHT) // 2
        self.root.geometry(f"{GUI_WIDTH}x{GUI_HEIGHT}+{pos_left}+{pos_top}")
        self.root.resizable(False, False)

        self.info_label = tk.CTkLabel(master=root, text="YouTube, X or Instagram link:")
        self.user_input = tk.CTkEntry(master=root, placeholder_text="Insert link here", width=300)
        self.use_cookies_checkbox = tk.CTkCheckBox(
            master=root,
            text="Use Firefox cookies (for age-restricted or private content)",
        )
        self.download_button = tk.CTkButton(master=root, text="Download", command=self.start_extract)
        self.progress_bar = tk.CTkProgressBar(master=root, width=250, height=20)
        self.progress_bar.set(0)
        self.status_label = tk.CTkLabel(master=root, text="")

        self.info_label.pack(pady=5)
        self.user_input.pack(pady=5)
        self.use_cookies_checkbox.pack(pady=6)
        self.download_button.pack(pady=10)
        self.progress_bar.pack(pady=6)
        self.status_label.pack(pady=4)

        self._init_ytdlp()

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
        if not self.user_input.get():
            self.status_label.configure(text="Please insert a link")
            return

        self.progress_bar.set(0)
        self.download_button.configure(state="disabled")
        self.downloader = Downloader()
        self.link = self.user_input.get()
        self.use_cookies = bool(self.use_cookies_checkbox.get())
        future = self.executor.submit(self.downloader.extract_data, self.link, self.cancel_event, self.use_cookies)
        self.is_extracting = True

        dots = 0
        def check_future(dots):
            dots = (dots + 1) % 4
            self.status_label.configure(text=f"Extracting data{'.' * dots}")
            if future.done():
                self.is_extracting = False
                if self.cancel_event.is_set():
                    self.cancel_event.clear()
                if self.message:
                    self.close_messagebox()
                try:
                    resolutions, stream_map, output_path, duration, platform = future.result()
                    self.platform = platform
                    self.status_label.configure(text="")
                    self.download_window(resolutions, stream_map, output_path, duration)
                except Exception as e:
                    self.status_label.configure(text=str(e))
                    self.download_button.configure(state="normal")
            else:
                self.root.after(500, lambda: check_future(dots))

        self.root.after(500, lambda: check_future(dots))

    def download_window(self, resolutions, stream_map, output_path, duration):
        if not resolutions or not stream_map or not output_path:
            self.status_label.configure(text=resolutions)
            self.download_button.configure(state="normal")
            return

        video_title = os.path.basename(output_path)
        toplevel_width = 200
        toplevel_height = len(resolutions) * 70 + 20
        left = (self.screen_width - toplevel_width) // 2
        top = (self.screen_height - toplevel_height) // 2

        download_toplevel = tk.CTkToplevel()
        download_toplevel.title("Download")
        download_toplevel.geometry(f"{toplevel_width}x{toplevel_height}+{left}+{top}")
        download_toplevel.resizable(False, False)
        download_toplevel.grab_set()
        download_toplevel.protocol(
            "WM_DELETE_WINDOW",
            lambda: (download_toplevel.destroy(), self.download_button.configure(state="normal")),
        )

        for i, stream in enumerate(resolutions):
            tk.CTkLabel(master=download_toplevel, text=stream).grid(row=i, column=0, padx=5, pady=20)
            tk.CTkButton(
                master=download_toplevel,
                text="Download",
                command=lambda s=stream: (
                    download_toplevel.destroy(),
                    self.status_label.configure(text=f"Starting to download {video_title}..."),
                    self._start_download(stream_map, s, output_path, duration),
                )
            ).grid(row=i, column=1, padx=5, pady=20)

    def _start_download(self, stream_map, stream, output_path, duration):
        self.is_downloading = True
        self.download_button.configure(text="Cancel download", state="normal", command=lambda: self.cancel_download(self.cancel_event))
        future = self.executor.submit(
            self.downloader.download_stream,
            stream_map, stream, self.link, output_path,
            self.progress_queue, self.cancel_event, duration, self.use_cookies, self.platform,
        )
        self.root.after(100, lambda: self.update_progress(future, self.progress_queue, stream, output_path))

    def cancel_download(self, cancel_event):
        cancel_event.set()
        self.status_label.configure(text="Cancelling download...")

    def update_progress(self, future, queue, stream, output_path):
        if future.done():
            self.is_downloading = False
            if self.message:
                self.close_messagebox()
            try:
                result = future.result()
                if isinstance(result, DownloadCancelled):
                    self.cancel_event.clear()
                    self.status_label.configure(text="Download cancelled by user.")
                    part_file = self.downloader.get_unique_filename(output_path, "mp3") + ".part"
                    if os.path.exists(part_file):
                        os.remove(part_file)
                elif result == "Download completed.":
                    self.status_label.configure(text="Download completed.")
                    self.progress_bar.set(1)
                else:
                    self.status_label.configure(text=f"Error: {result}")
            except Exception as e:
                self.status_label.configure(text=f"Error: {e}")
            self.download_button.configure(text="Download", state="normal", command=self.start_extract)
            while not self.progress_queue.empty():
                self.progress_queue.get()
        else:
            try:
                while not queue.empty():
                    progress = queue.get_nowait()
                    if stream == "Audio":
                        self.status_label.configure(text=f"Downloading audio...    {progress * 100:.2f}%")
                    elif self.platform != "youtube":
                        self.status_label.configure(text=f"Downloading...    {progress * 100:.2f}%")
                    elif progress < DOWNLOAD_WEIGHT:
                        self.status_label.configure(text=f"Downloading streams separately...    {progress * 100:.2f}%")
                    elif progress == DOWNLOAD_WEIGHT:
                        self.status_label.configure(text=f"Streams downloaded, waiting to merge...    {progress * 100:.2f}%")
                    else:
                        self.status_label.configure(text=f"Merging streams...    {progress * 100:.2f}%")
                    self.progress_bar.set(progress)
            except Exception as e:
                print("Queue error:", e)
            self.root.after(100, lambda: self.update_progress(future, queue, stream, output_path))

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
                    self.cancel_download(self.cancel_event)
                    self.root.destroy()
        else:
            self.root.destroy()

    def close_messagebox(self):
        if self.message.winfo_exists():
            self.message.event_generate("<Escape>")
            self.message_closed = True
            self.message = None


if __name__ == "__main__":
    freeze_support()
    root = tk.CTk()
    gui = Gui(root)
    root.mainloop()
