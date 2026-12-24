# Video Downloader

A user-friendly video downloader with a modern GUI. It's built around YouTube, but works with X, Instagram and most other sites that [yt-dlp supports](https://github.com/yt-dlp/yt-dlp/blob/master/supportedsites.md). Videos are saved as MP4 and audio as MP3.

## Features

- **Modern GUI**: Built with CustomTkinter for a clean, intuitive interface that follows the light or dark mode of Windows
- **Multiple Quality Options**: Choose from every resolution the video has, up to 4320p (8K), with estimated file sizes
- **Video Preview**: See the title, thumbnail and duration before you download
- **Fast Downloads**: Videos are only converted when there's no ready-made MP4, and you can skip that by choosing MKV
- **Audio Downloads**: Download audio-only files in MP3 format
- **Trimming**: Pick the start and end on a preview with sound, and download only that part
- **Choose Your Folder**: Save to any folder, and the app remembers it
- **Real-time Progress Tracking**: Visual progress bar with detailed status updates
- **Safe Operation**: Confirmation dialogs prevent accidental interruption during downloads
- **Process Transparency**: Clear status messages showing current operation (extracting, downloading, converting, etc.)

## How It Works

1. **Paste URL**: Simply paste a video URL into the input field
2. **Find the Video**: Click **Find video** to see its title, thumbnail and available qualities
3. **Choose Quality**: Click the resolution you want, or MP3 for just the sound
4. **Download**: Click the download button
5. **Monitor Progress**: Watch the progress bar and status updates as your file downloads

## System Requirements

- Windows (the app downloads and uses yt-dlp.exe)
- Python 3.11+
- FFmpeg (required for video/audio processing)
- [Deno](https://deno.com/) (recommended, yt-dlp needs it for YouTube)
- Internet connection

## Installation

### Step 1: Install FFmpeg

**IMPORTANT**: You must manually install FFmpeg on your computer before using this downloader.

#### Windows:
1. Visit the official FFmpeg website: https://ffmpeg.org/download.html
2. Download the appropriate version for Windows
3. Extract the downloaded zip file
4. Move the extracted folder to a desired location (e.g., `C:\ffmpeg`)
5. Add FFmpeg to your system PATH:
   - Right-click on "This PC" (or "Computer"), then click "Properties"
   - Click "Advanced system settings", then "Environment Variables"
   - Under "System variables", find and select the "Path" variable, then click "Edit"
   - Click "New" and add the path to the bin folder (e.g., `C:\ffmpeg\bin`)
   - Click "OK" to save changes
6. Verify installation by opening Command Prompt and typing:
   ```
   ffmpeg -version
   ```

### Step 2: Run the Application

#### Using uv (Recommended)
1. Make sure you have Python installed on your system
2. Download or clone this repository to a folder
3. Install uv if you haven't already:
   - Visit [uv's official website](https://docs.astral.sh/uv/)
   - Or use the quick install script:
     ```bash
     powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
     ```
4. Install dependencies:
   ```bash
   uv sync
   ```
5. Run the application:
   ```bash
   uv run youtube-downloader.py
   ```

#### Alternative Installation
1. Make sure you have Python installed on your system
2. Download or clone this repository to a folder
3. Install dependencies manually:
   ```bash
   pip install "customtkinter>=5.2.2" "ctkmessagebox>=2.7" "pillow>=11.2.1"
   ```
4. Run the application:
   ```bash
   python youtube-downloader.py
   ```

yt-dlp itself is downloaded the first time you start the app, and kept up to date after that.

### Building the exe (optional)
```bash
uv run pyinstaller youtube-downloader.spec
```
The result is `dist/youtube-downloader.exe`.

## Usage

1. **Launch** the application
2. **Paste** the video URL in the input field
3. **Click Find video** (or press Enter)
4. **Select a quality**. The best one that needs no converting is already selected. Some resolutions, usually 1440p and above on YouTube, have no ready-made MP4. For those you can choose:
   - **MP4** (default): converted after downloading, plays everywhere but can take long
   - **MKV**: much faster because there's no conversion, but some players may not open it
5. **Monitor Progress** through the progress bar and status messages. If the normal download method fails, the app automatically tries again with a backup method.

### Trimming

Click **Trim...** next to the video to load a small preview of the video. Then:
- Drag the blue handles, or type the times (`90`, `1:30` and `1:30.5` all work)
- Fine-tune with the **-** / **+** buttons, one frame at a time. The arrow keys do the same for the handle you moved last, and jump a whole second with Shift
- Click anywhere else on the timeline to look at that moment
- Click **Play selection** to check it, then **Done**

Trimmed videos start and end on the exact frame, which means converting the selected part. **Fast cut** skips that, but some players may show a few extra seconds at the start. Trimmed MKV files can also start a few seconds early.

If a link points to a video inside a playlist, only that video is downloaded. Links to a whole playlist aren't supported.

## Safety Features

- **Download Protection**: Confirmation dialog appears if you try to close the application during an active download
- **Error Handling**: Clear error messages for common issues
- **Process Monitoring**: Real-time status updates keep you informed of the current operation

## Troubleshooting

**FFmpeg not found error:**
- Ensure FFmpeg is properly installed and added to your system PATH
- Restart your terminal/command prompt after installation
- Verify with `ffmpeg -version`

**Download fails:**
- Check your internet connection
- Verify the URL is correct and the video is publicly available
- For age-restricted or private videos, sign in with Firefox and turn on "Firefox cookies"
- Some videos may have restrictions that prevent downloading

**Application won't start:**
- Ensure all Python dependencies are installed
- Check that you're using a compatible Python version (3.11+)

## Notes

- Download speeds depend on your internet connection and video file size
- Higher quality videos (1440p, 2160p, 4320p) will take longer to download and require more storage space
- Only download content you have permission to download

## Support

If you encounter issues, please check that:
1. FFmpeg is properly installed and accessible
2. Your internet connection is stable
3. The URL is valid and accessible

## License

This project is licensed under the [MIT License](https://opensource.org/licenses/MIT) - see the [LICENSE](LICENSE) file for details.
You are free to use, modify, and distribute this code for personal and commercial purposes.

---

*This tool is for personal use only. Please respect copyright laws and the terms of service of the sites you use.*