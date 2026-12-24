"""The window where the start and end of a video are picked on a small preview copy of it."""
import collections
import concurrent.futures
import ctypes
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter

import customtkinter as tk
from PIL import Image, ImageTk

POPEN_FLAGS = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}

PREVIEW_BOX = (640, 360)
STRIP_HEIGHT = 56
STRIP_PICTURES = 12
HANDLE_WIDTH = 10
MAX_PLAY_FPS = 30
MIN_LENGTH = 0.1
# Seeking this much early keeps rounding from skipping the frame that starts exactly at the wanted time
SEEK_MARGIN = 0.001

SAMPLE_RATE = 44100
SAMPLE_BYTES = 4  # 16-bit stereo


def format_time(seconds):
    hundredths = round(seconds * 100)
    minutes, hundredths = divmod(hundredths, 6000)
    hours, minutes = divmod(minutes, 60)
    text = f"{minutes:02}:{hundredths / 100:05.2f}" if hours else f"{minutes}:{hundredths / 100:05.2f}"
    return f"{hours}:{text}" if hours else text


def parse_time(text):
    """Read "90", "1:30", "1:30.5" or "1:02:03" as seconds. Returns None if it's none of those."""
    text = text.strip().replace(",", ".")
    if not re.fullmatch(r"(\d+:){0,2}\d+(\.\d+)?", text):
        return None
    seconds = 0
    for part in text.split(":"):
        seconds = seconds * 60 + float(part)
    return seconds


def ffmpeg_command(path, start, *output, length=None):
    command = ["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{max(start - SEEK_MARGIN, 0):.4f}"]
    if length is not None:
        command += ["-t", f"{length:.4f}"]
    return [*command, "-i", path, *output, "-"]


def raw_video_args(size):
    return ["-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{size[0]}x{size[1]}"]


def grab_frame(path, seconds, size):
    result = subprocess.run(
        ffmpeg_command(path, seconds, "-frames:v", "1", *raw_video_args(size)),
        capture_output=True, **POPEN_FLAGS,
    )
    if len(result.stdout) != size[0] * size[1] * 3:
        return None
    return Image.frombytes("RGB", size, result.stdout)


class _WaveFormat(ctypes.Structure):
    _fields_ = [
        ("format_tag", ctypes.c_ushort), ("channels", ctypes.c_ushort), ("samples_per_sec", ctypes.c_uint32),
        ("bytes_per_sec", ctypes.c_uint32), ("block_align", ctypes.c_ushort), ("bits_per_sample", ctypes.c_ushort),
        ("extra_size", ctypes.c_ushort),
    ]


class _WaveHeader(ctypes.Structure):
    _fields_ = [
        ("data", ctypes.c_void_p), ("buffer_length", ctypes.c_uint32), ("bytes_recorded", ctypes.c_uint32),
        ("user", ctypes.c_void_p), ("flags", ctypes.c_uint32), ("loops", ctypes.c_uint32),
        ("next", ctypes.c_void_p), ("reserved", ctypes.c_void_p),
    ]


class _MmTime(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("value", ctypes.c_uint32), ("padding", ctypes.c_uint32)]


class AudioPlayer:
    """Plays raw sound from an ffmpeg command through Windows' own waveOut functions, and knows how far it got."""

    _BLOCK = SAMPLE_RATE * SAMPLE_BYTES // 20  # 50 ms
    _BLOCKS_AHEAD = 8
    _DONE = 1
    _TIME_BYTES = 4

    def __init__(self, command):
        self._winmm = ctypes.WinDLL("winmm")
        self._handle = ctypes.c_void_p()
        wave_format = _WaveFormat(1, 2, SAMPLE_RATE, SAMPLE_RATE * SAMPLE_BYTES, SAMPLE_BYTES, 16, 0)
        default_device = ctypes.c_uint32(0xFFFFFFFF)
        if self._winmm.waveOutOpen(ctypes.byref(self._handle), default_device, ctypes.byref(wave_format), None, None, 0):
            raise OSError("No sound device is available.")
        self._winmm.waveOutPause(self._handle)

        self.ready = threading.Event()
        self._lock = threading.Lock()
        self._stopped = False
        self._closed_at = None
        self._played = 0
        self._process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **POPEN_FLAGS)
        threading.Thread(target=self._feed, daemon=True).start()

    def _feed(self):
        blocks = collections.deque()
        header_size = ctypes.sizeof(_WaveHeader)
        ended = False
        while not self._stopped:
            while blocks and blocks[0][0].flags & self._DONE:
                self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(blocks.popleft()[0]), header_size)
            if not ended and len(blocks) < self._BLOCKS_AHEAD:
                data = self._process.stdout.read(self._BLOCK)
                if data:
                    buffer = ctypes.create_string_buffer(data, len(data))
                    header = _WaveHeader(data=ctypes.addressof(buffer), buffer_length=len(data))
                    self._winmm.waveOutPrepareHeader(self._handle, ctypes.byref(header), header_size)
                    self._winmm.waveOutWrite(self._handle, ctypes.byref(header), header_size)
                    blocks.append((header, buffer))
                else:
                    ended = True
                continue
            self.ready.set()
            if ended and not blocks:
                break
            time.sleep(0.01)

        self.ready.set()
        with self._lock:
            self._played = self._device_position()
            self._closed_at = time.perf_counter()
            self._winmm.waveOutReset(self._handle)
            for header, _ in blocks:
                self._winmm.waveOutUnprepareHeader(self._handle, ctypes.byref(header), header_size)
            self._winmm.waveOutClose(self._handle)
        self._process.kill()
        self._process.wait()
        self._process.stdout.close()

    def _device_position(self):
        position = _MmTime(type=self._TIME_BYTES)
        self._winmm.waveOutGetPosition(self._handle, ctypes.byref(position), ctypes.sizeof(position))
        # The device may answer in samples (2) if it doesn't count bytes
        unit = SAMPLE_BYTES if position.type == self._TIME_BYTES else 1
        return position.value / unit / SAMPLE_RATE

    def start(self):
        with self._lock:
            if self._closed_at is None:
                self._winmm.waveOutRestart(self._handle)

    def position(self):
        """Seconds played so far. Keeps counting after the sound ran out, as the video may be longer."""
        with self._lock:
            if self._closed_at is None:
                return self._device_position()
            return self._played + time.perf_counter() - self._closed_at

    def stop(self):
        self._stopped = True
        self._process.kill()


class Playback:
    """Decodes a part of the preview and hands out the picture that belongs to the current moment of the sound."""

    def __init__(self, preview, start, end, size):
        self.start = start
        self.fps = min(preview["fps"], MAX_PLAY_FPS)
        self._size = size
        self._frames = queue.Queue(maxsize=15)
        self._ended = False
        self._stopped = False
        self._next_index = 0
        self._started_at = None

        self._process = subprocess.Popen(
            ffmpeg_command(preview["path"], start, *raw_video_args(size), "-r", str(self.fps), length=end - start),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **POPEN_FLAGS,
        )
        threading.Thread(target=self._decode, daemon=True).start()

        self._audio = None
        if preview["has_audio"] and sys.platform == "win32":
            try:
                self._audio = AudioPlayer(ffmpeg_command(
                    preview["path"], start, "-vn", "-f", "s16le", "-ac", "2", "-ar", str(SAMPLE_RATE), length=end - start,
                ))
            except OSError:
                pass  # no speakers, so play it silently

    def _decode(self):
        length = self._size[0] * self._size[1] * 3
        while not self._stopped:
            data = self._process.stdout.read(length)
            if len(data) < length:
                break
            while not self._stopped:
                try:
                    self._frames.put(data, timeout=0.1)
                    break
                except queue.Full:
                    pass
        self._ended = True
        self._process.kill()
        self._process.wait()
        self._process.stdout.close()

    def elapsed(self):
        if self._started_at is None:
            return 0
        return self._audio.position() if self._audio else time.perf_counter() - self._started_at

    def poll(self):
        """Return (new picture or None, whether playback is over)."""
        if self._started_at is None:
            if (self._frames.empty() and not self._ended) or (self._audio and not self._audio.ready.is_set()):
                return None, False
            self._started_at = time.perf_counter()
            if self._audio:
                self._audio.start()

        elapsed = self.elapsed()
        data = None
        while self._next_index <= elapsed * self.fps:
            try:
                data = self._frames.get_nowait()
            except queue.Empty:
                break
            self._next_index += 1
        over = self._ended and self._frames.empty() and elapsed >= self._next_index / self.fps
        return Image.frombytes("RGB", self._size, data) if data else None, over

    def stop(self):
        self._stopped = True
        self._process.kill()
        if self._audio:
            self._audio.stop()


class FrameGrabber:
    """Fetches single frames in the background. Only the latest request counts, so dragging never lags behind."""

    def __init__(self, path, size):
        self._path, self._size = path, size
        self._wanted = None
        self._condition = threading.Condition()
        self._stopped = False
        self.results = queue.Queue()
        threading.Thread(target=self._work, daemon=True).start()

    def request(self, seconds):
        with self._condition:
            self._wanted = seconds
            self._condition.notify()

    def _work(self):
        while True:
            with self._condition:
                while self._wanted is None and not self._stopped:
                    self._condition.wait()
                if self._stopped:
                    return
                seconds, self._wanted = self._wanted, None
            image = grab_frame(self._path, seconds, self._size)
            if image:
                self.results.put(image)

    def stop(self):
        with self._condition:
            self._stopped = True
            self._condition.notify()


class TrimWindow(tk.CTkToplevel):
    """poll_preview() returns {"loading": (text, fraction)}, {"error": message} or a preview:
    {"path", "width", "height", "fps", "duration", "has_audio"}.

    on_done(trim, duration) gets (start, end) in seconds, or None when the whole video is selected.
    """

    def __init__(self, parent, title, poll_preview, trim, on_done, set_icon):
        super().__init__(parent)
        self.title(f"Trim - {title}")
        self.resizable(False, False)
        self.after(300, lambda: set_icon(self))
        self.protocol("WM_DELETE_WINDOW", self.close)

        self._parent = parent
        self._poll_preview = poll_preview
        self._trim = trim
        self._on_done = on_done
        self._preview = None
        self._playback = None
        self._grabber = None
        self._strip_queue = queue.Queue()
        self._strip_images = []
        self._dragging = None
        self._active = "start"
        self._closed = False

        self._loading_label = tk.CTkLabel(master=self, text="Loading preview...", width=440, wraplength=420)
        self._loading_label.pack(padx=20, pady=(20, 8))
        self._loading_bar = tk.CTkProgressBar(master=self, width=400, height=16)
        self._loading_bar.set(0)
        self._loading_bar.pack(padx=20, pady=(0, 20))
        self._center()
        self.transient(parent)
        self.grab_set()
        self._load()

    def _center(self):
        self.update_idletasks()
        left = (self.winfo_screenwidth() - self.winfo_reqwidth()) // 2
        top = max((self.winfo_screenheight() - self.winfo_reqheight()) // 2 - 30, 0)
        self.geometry(f"+{left}+{top}")

    def _load(self):
        if self._closed:
            return
        state = self._poll_preview()
        if "error" in state:
            self._loading_label.configure(text=f"The preview could not be loaded.\n{state['error'][:250]}")
            self._loading_bar.pack_forget()
        elif "loading" in state:
            text, fraction = state["loading"]
            self._loading_label.configure(text=text)
            self._loading_bar.set(fraction)
            self.after(100, self._load)
        else:
            self._loading_label.destroy()
            self._loading_bar.destroy()
            self._build(state)

    # --- Layout ---

    def _build(self, preview):
        self._preview = preview
        self._duration = preview["duration"]
        self._frame = 1 / preview["fps"]
        self._start, self._end = self._trim or (0, self._duration)

        # Pictures and the timeline are drawn in real pixels, so they have to follow the display scaling themselves
        scaling = tk.ScalingTracker.get_window_scaling(self)
        box = [side * scaling for side in PREVIEW_BOX]
        fit = min(box[0] / preview["width"], box[1] / preview["height"])
        self._size = tuple(max(round(side * fit / 2) * 2, 2) for side in (preview["width"], preview["height"]))
        self._strip_width = round(box[0])
        self._strip_height = round(STRIP_HEIGHT * scaling)
        self._handle_width = round(HANDLE_WIDTH * scaling)

        holder = tkinter.Frame(self, width=round(box[0]), height=round(box[1]), bg="black")
        holder.pack_propagate(False)
        holder.pack(padx=self._handle_width + 12, pady=(12, 8))
        self._photo = ImageTk.PhotoImage("RGB", self._size)
        tkinter.Label(holder, image=self._photo, bd=0, bg="black").pack(expand=True)

        self._canvas = tkinter.Canvas(
            self, width=self._strip_width + 2 * self._handle_width, height=self._strip_height,
            bg="#1a1a1a", highlightthickness=0, cursor="hand2",
        )
        self._canvas.pack()
        self._canvas.bind("<Button-1>", self._press)
        self._canvas.bind("<B1-Motion>", self._drag)
        self._canvas.bind("<ButtonRelease-1>", self._release)

        times = tk.CTkFrame(master=self, fg_color="transparent")
        times.pack(fill="x", padx=16, pady=(10, 4))
        times.grid_columnconfigure(1, weight=1)
        self._entries = {}
        for column, which in ((0, "start"), (2, "end")):
            self._make_time_controls(times, which).grid(row=0, column=column)

        self._length_label = tk.CTkLabel(master=self, text="")
        self._length_label.pack()

        buttons = tk.CTkFrame(master=self, fg_color="transparent")
        buttons.pack(fill="x", padx=16, pady=(4, 14))
        self._play_button = tk.CTkButton(master=buttons, text="Play selection", width=130, command=self._toggle_play)
        self._play_button.pack(side="left")
        tk.CTkButton(master=buttons, text="Done", width=90, command=self._done).pack(side="right")
        tk.CTkButton(
            master=buttons, text="Cancel", width=90, command=self.close, fg_color="gray40", hover_color="gray30",
        ).pack(side="right", padx=8)
        tk.CTkButton(
            master=buttons, text="Whole video", width=100, command=self._reset, fg_color="gray40", hover_color="gray30",
        ).pack(side="right")

        self.bind("<Left>", lambda event: self._key_step(-self._frame))
        self.bind("<Right>", lambda event: self._key_step(self._frame))
        self.bind("<Shift-Left>", lambda event: self._key_step(-1))
        self.bind("<Shift-Right>", lambda event: self._key_step(1))

        self._grabber = FrameGrabber(preview["path"], self._size)
        threading.Thread(target=self._make_strip, daemon=True).start()
        self._show_selection()
        self._grabber.request(self._start)
        self._center()
        self._tick()

    def _make_time_controls(self, master, which):
        frame = tk.CTkFrame(master=master, fg_color="transparent")
        tk.CTkLabel(master=frame, text=which.capitalize()).pack(side="left", padx=(0, 6))

        def step_button(text, seconds, width):
            tk.CTkButton(master=frame, text=text, width=width, command=lambda: self._step(which, seconds)).pack(side="left", padx=2)

        step_button("-1s", -1, 36)
        step_button("-", -self._frame, 28)
        entry = tk.CTkEntry(master=frame, width=88, justify="center")
        entry.pack(side="left", padx=2)
        entry.bind("<Return>", lambda event: (self._read_entry(which), self.focus_set()))
        entry.bind("<FocusOut>", lambda event: self._read_entry(which))
        self._entries[which] = entry
        step_button("+", self._frame, 28)
        step_button("+1s", 1, 36)
        return frame

    # --- Selection ---

    def _snap(self, seconds):
        return round(seconds / self._frame) * self._frame

    def _move(self, which, seconds):
        self._stop_playback()
        self._active = which
        if which == "start":
            self._start = min(max(self._snap(seconds), 0), max(self._end - MIN_LENGTH, 0))
            self._grabber.request(self._start)
        else:
            self._end = max(min(self._snap(seconds), self._duration), min(self._start + MIN_LENGTH, self._duration))
            self._request_end()
        self._show_selection()

    def _request_end(self):
        # The end itself isn't part of the selection, so show the last frame that is
        self._grabber.request(max(self._end - self._frame, 0))

    def _step(self, which, seconds):
        self._move(which, (self._start if which == "start" else self._end) + seconds)

    def _key_step(self, seconds):
        if not isinstance(self.focus_get(), tkinter.Entry):
            self._step(self._active, seconds)

    def _read_entry(self, which):
        current = self._start if which == "start" else self._end
        text = self._entries[which].get()
        if text == format_time(current):
            return
        seconds = parse_time(text)
        if seconds is None:
            self._show_selection()
        else:
            self._move(which, seconds)

    def _reset(self):
        self._stop_playback()
        self._start, self._end = 0, self._duration
        self._show_selection()
        self._grabber.request(0)

    # --- Timeline ---

    def _x(self, seconds):
        return self._handle_width + seconds / self._duration * self._strip_width

    def _seconds(self, x):
        return (x - self._handle_width) / self._strip_width * self._duration

    def _make_strip(self):
        width = self._strip_width / STRIP_PICTURES
        size = (max(round(width), 2), self._strip_height)
        aspect = self._preview["width"] / self._preview["height"]

        def make(index):
            if self._closed:
                return
            # Fill the slot without distorting the picture
            full = (max(round(size[1] * aspect / 2) * 2, 2), size[1] // 2 * 2)
            if full[0] < size[0]:
                full = (size[0] // 2 * 2 + 2, max(round(size[0] / aspect / 2) * 2, size[1]))
            image = grab_frame(self._preview["path"], self._duration * (index + 0.5) / STRIP_PICTURES, full)
            if image:
                left, top = (full[0] - size[0]) // 2, (full[1] - size[1]) // 2
                self._strip_queue.put((index, image.crop((left, top, left + size[0], top + size[1]))))

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(make, range(STRIP_PICTURES)))

    def _show_selection(self):
        canvas, height, handle = self._canvas, self._strip_height, self._handle_width
        start, end = self._x(self._start), self._x(self._end)
        canvas.delete("selection")
        canvas.create_rectangle(handle, 0, start, height, fill="black", stipple="gray75", width=0, tags="selection")
        canvas.create_rectangle(end, 0, self._x(self._duration), height, fill="black", stipple="gray75", width=0, tags="selection")
        canvas.create_rectangle(start, 1, end, height - 2, outline="#1f6aa5", width=3, tags="selection")
        for left in (start - handle, end):
            canvas.create_rectangle(left, 0, left + handle, height, fill="#1f6aa5", width=0, tags="selection")
            canvas.create_line(left + handle / 2, height * 0.3, left + handle / 2, height * 0.7, fill="white", width=2, tags="selection")

        for which, seconds in (("start", self._start), ("end", self._end)):
            entry = self._entries[which]
            entry.delete(0, "end")
            entry.insert(0, format_time(seconds))
        self._length_label.configure(text=f"Length  {format_time(self._end - self._start)}")

    def _press(self, event):
        self.focus_set()
        start, end = self._x(self._start) - self._handle_width / 2, self._x(self._end) + self._handle_width / 2
        reach = self._handle_width * 1.5
        near_start, near_end = abs(event.x - start), abs(event.x - end)
        if min(near_start, near_end) <= reach:
            which = "start" if near_start < near_end else "end"
            # Remember where the handle was grabbed, so it doesn't jump
            self._dragging = which, self._x(self._start if which == "start" else self._end) - event.x
            self._active = which
        else:
            self._dragging = "look", 0
            self._look(event.x)

    def _drag(self, event):
        if not self._dragging:
            return
        which, offset = self._dragging
        if which == "look":
            self._look(event.x)
        else:
            self._move(which, self._seconds(event.x + offset))

    def _release(self, event):
        self._dragging = None

    def _look(self, x):
        """Show a moment without changing the selection."""
        self._stop_playback()
        seconds = min(max(self._seconds(x), 0), max(self._duration - self._frame, 0))
        self._grabber.request(seconds)
        self._show_playhead(seconds)

    def _show_playhead(self, seconds):
        self._canvas.delete("playhead")
        if seconds is not None:
            x = self._x(seconds)
            self._canvas.create_line(x, 0, x, self._strip_height, fill="white", width=2, tags="playhead")

    # --- Playback ---

    def _toggle_play(self):
        if self._playback:
            self._stop_playback()
            self._grabber.request(self._start)
            return
        self.focus_set()  # takes over a time that's still being typed
        self.update_idletasks()
        for which in self._entries:
            self._read_entry(which)
        self._playback = Playback(self._preview, self._start, self._end, self._size)
        self._play_button.configure(text="Stop")

    def _stop_playback(self):
        self._show_playhead(None)
        if self._playback:
            self._playback.stop()
            self._playback = None
            self._play_button.configure(text="Play selection")

    def _tick(self):
        if self._closed:
            return
        image = None
        while not self._grabber.results.empty():
            image = self._grabber.results.get_nowait()
        if self._playback:
            image, over = self._playback.poll()
            if image:
                self._show_playhead(min(self._playback.start + self._playback.elapsed(), self._end))
            if over:
                self._stop_playback()
        if image:
            self._photo.paste(image)

        while not self._strip_queue.empty():
            index, picture = self._strip_queue.get_nowait()
            photo = ImageTk.PhotoImage(picture)
            self._strip_images.append(photo)
            left = self._handle_width + round(index * self._strip_width / STRIP_PICTURES)
            self._canvas.tag_lower(self._canvas.create_image(left, 0, image=photo, anchor="nw"))
        self.after(8, self._tick)

    # --- Closing ---

    def _done(self):
        for which in self._entries:
            self._read_entry(which)
        whole = self._start < self._frame and self._end > self._duration - self._frame
        trim = None if whole else (self._start, self._end)
        self.close()
        self._on_done(trim, self._duration)

    def close(self):
        self._closed = True
        if self._playback:
            self._playback.stop()
        if self._grabber:
            self._grabber.stop()
        self.grab_release()
        self.destroy()
        if self._parent.winfo_exists():
            self._parent.grab_set()
            self._parent.focus_set()
