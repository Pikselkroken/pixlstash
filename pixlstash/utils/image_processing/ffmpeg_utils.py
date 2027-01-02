"""ffmpeg, run as a separate program: playable copies and audio peaks (#2807),
tone-mapped stills of HDR video (#4208), and the source's audio on a video an
image plugin filtered.

**ffmpeg only ever runs as a subprocess.** Never ``import`` or link it: no
PyAV, no ``ctypes`` into ``libav*``, in the core or in any plugin. PixlStash's
licence is its owner's to choose, ffmpeg's is not, and a program driven over
pipes and the command line stays a separate work. PyAV is ruled out on exactly
this ground: its wheels link GPL ``libx264``/``libx265`` into the process.

**PixlStash ships only an LGPL ffmpeg build, with openh264 (BSD) for H.264,
never a GPL build.** The desktop app and the Docker image put it where
:func:`ffmpeg_executable` looks, in this order:

1. the ``PIXLSTASH_FFMPEG`` environment variable, an absolute path (the desktop
   app sets it to its bundled binary); a path that does not exist is warned
   about once and skipped;
2. ``ffmpeg`` on ``PATH`` (``/usr/local/bin/ffmpeg`` in Docker, or the user's
   own).

The H.264 encoder is the first the binary lists of ``libopenh264``,
``h264_videotoolbox`` (macOS) and ``libx264``. Running a user's own GPL ffmpeg
with x264 is fine; PixlStash never ships one. With no H.264 encoder there are
no copies, but the waveform still works: it encodes nothing.
"""

import functools
import os
import re
import shutil
import subprocess
import tempfile
from typing import BinaryIO, Callable, Iterator, Optional, Sequence

import cv2
import numpy as np

from pixlstash.pixl_logging import get_logger
from pixlstash.utils.atomic_write import replace_file
from pixlstash.utils.image_processing.video_utils import VIDEO_EXTENSIONS, VideoUtils
from pixlstash.utils.path_utils import final_path_of_handle
from pixlstash.utils.system_utils import child_process_env

if os.name == "nt":
    import msvcrt

logger = get_logger(__name__)

#: An absolute path to the ffmpeg to run, ahead of ``PATH``.
FFMPEG_ENV = "PIXLSTASH_FFMPEG"
#: H.264 encoders, most preferred first, with their quality arguments.
# ponytail: openh264 and VideoToolbox take a bitrate, not a CRF; 6 Mb/s is
# plenty for at most 1080 lines and too much for small clips. Scale it with the
# frame size if copies of short low-res clips come out large.
H264_ENCODERS = {
    "libopenh264": ["-b:v", "6M"],
    "h264_videotoolbox": ["-b:v", "6M"],
    "libx264": ["-preset", "veryfast", "-crf", "23"],
}
#: Prefix of an unfinished copy; anything left with it is swept at start-up.
COPY_TMP_PREFIX = ".copy-tmp-"
COPY_TIMEOUT_SECONDS = 30 * 60
#: The waveform: this many peaks, from mono audio decoded at this rate.
WAVEFORM_BUCKETS = 512
_PEAK_SAMPLE_RATE = 8000
# ponytail: the waveform decodes at most this much audio (about 29 MB of
# samples); a longer clip's lane covers its start. Bucket in two streamed
# passes if hour-long recordings matter.
_PEAK_MAX_SECONDS = 30 * 60
_AUDIO_STREAM = re.compile(r"Stream #\d+:\d+.*: Audio: (\w+)")
# The first frame's time in seconds, as the ``showinfo`` filter prints it.
_FIRST_FRAME_TIME = re.compile(r"\] n: *0 .*?pts_time:(-?\d+(?:\.\d+)?(?:e-?\d+)?) ")
# The audio codecs each container a filtered video is written in takes as
# they are, and the encoder for any other track: AAC in an MP4, and ffmpeg's
# own Opus encoder in a WebM (``-strict -2``: it is in every build, libopus
# is not). MP3 is encoded again for an MP4: ffmpeg refuses to write one below
# 16 kHz there, the rate many old camera clips have.
_COPYABLE_AUDIO = {
    ".mp4": {"aac", "ac3", "eac3", "alac", "opus"},
    ".webm": {"opus", "vorbis"},
}
_AUDIO_ENCODER = {
    ".mp4": ["-c:a", "aac", "-b:a", "192k"],
    ".webm": ["-c:a", "opus", "-strict", "-2", "-b:a", "128k"],
}
_VIDEO_STREAM = re.compile(r"Stream #\d+:\d+.*: Video:.*")
#: The transfer names ffmpeg prints for HDR video: PQ (HDR10, the base layer of
#: Dolby Vision) and HLG. Immich and Jellyfin key HDR on the same two.
HDR_TRANSFERS = ("smpte2084", "arib-std-b67")
# Jellyfin's software tone map, ending in the BGR bytes an OpenCV frame holds.
# OpenCV's own FFmpeg converts HDR with a colorimetric intent, which clips the
# highlights and washes the colours out (#4208).
_TONE_MAP = (
    "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
    "tonemap=tonemap=hable:desat=0:peak=100,"
    "zscale=t=bt709:m=bt709:out_range=full,format=bgr24"
)
_STILL_TIMEOUT_SECONDS = 120
# The demuxers that read each video extension PixlStash accepts
# (``VIDEO_EXTENSIONS``). ffmpeg may open only these, and only local files, so
# a crafted file cannot make it fetch a URL or follow a playlist (HLS, concat)
# to other files, nor reach one of its many rarely used demuxers. A new
# accepted extension without an entry here fails at import, on purpose.
_DEMUXERS = {
    ".mp4": "mov,mp4,m4a,3gp,3g2,mj2",
    ".mov": "mov,mp4,m4a,3gp,3g2,mj2",
    ".mkv": "matroska,webm",
    ".webm": "matroska,webm",
    ".avi": "avi",
}
_FORMAT_WHITELIST = ",".join(
    sorted({name for ext in VIDEO_EXTENSIONS for name in _DEMUXERS[ext].split(",")})
)
# No console window flashes up on Windows when the desktop app runs ffmpeg.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# The one copy being made (the copy executor has one worker), so shutdown and a
# library switch can stop it.
_running: Optional[subprocess.Popen] = None


@functools.cache
def ffmpeg_executable() -> Optional[str]:
    """The ffmpeg to run, or ``None`` (warned once) when there is none."""
    configured = os.environ.get(FFMPEG_ENV)
    if configured:
        if os.path.isfile(configured):
            return configured
        logger.warning(
            "%s is %s, which does not exist; looking for ffmpeg on PATH instead.",
            FFMPEG_ENV,
            configured,
        )
    found = shutil.which("ffmpeg")
    if found and not _on_path(os.path.dirname(os.path.abspath(found))):
        # Windows searches the working directory before PATH, so a stray
        # ffmpeg.exe there (a Downloads folder) would run in place of the real one.
        logger.warning(
            "Ignoring %s: it was found in the working directory, not on PATH.",
            found,
        )
        found = None
    if not found:
        logger.warning(
            "No ffmpeg found (set %s or put ffmpeg on PATH); playable video "
            "copies and waveforms are unavailable on this install.",
            FFMPEG_ENV,
        )
    return found


def _on_path(folder: str) -> bool:
    """Whether ``folder`` is one of the PATH entries (not merely the cwd)."""
    entries = os.environ.get("PATH", "").split(os.pathsep)
    want = os.path.normcase(folder)
    return any(e and os.path.normcase(os.path.abspath(e)) == want for e in entries)


def pick_h264_encoder(listing: str) -> Optional[str]:
    """The preferred H.264 encoder in ``ffmpeg -encoders`` output, or ``None``."""
    names = {
        parts[1] for parts in map(str.split, listing.splitlines()) if len(parts) > 1
    }
    return next((name for name in H264_ENCODERS if name in names), None)


@functools.cache
def h264_encoder() -> Optional[str]:
    """The H.264 encoder this install's ffmpeg has, or ``None`` (warned once)."""
    exe = ffmpeg_executable()
    if not exe:
        return None
    try:
        listing = subprocess.run(
            [exe, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=_NO_WINDOW,
            env=child_process_env(),
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not list the encoders of %s: %s", exe, exc)
        return None
    encoder = pick_h264_encoder(listing)
    if encoder is None:
        logger.warning(
            "%s has none of the H.264 encoders %s; playable video copies are "
            "unavailable (waveforms still work).",
            exe,
            ", ".join(H264_ENCODERS),
        )
    return encoder


@functools.cache
def has_zscale() -> bool:
    """Whether this install's ffmpeg has the ``zscale`` filter, read once.

    It comes with ``--enable-libzimg``; the HDR tone map needs it.
    """
    exe = ffmpeg_executable()
    if not exe:
        return False
    try:
        listing = subprocess.run(
            [exe, "-hide_banner", "-filters"],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=_NO_WINDOW,
            env=child_process_env(),
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not list the filters of %s: %s", exe, exc)
        return False
    return any(
        len(parts) > 1 and parts[1] == "zscale"
        for parts in map(str.split, listing.splitlines())
    )


def _input(source: str, handle: Optional[BinaryIO] = None) -> list[str]:
    """``-i source`` behind the protocol and demuxer whitelists and the frame
    pixel limit.

    With *handle*, ffmpeg reads the file the caller opened, whatever is at
    *source* by now:

    - POSIX: that file is ffmpeg's standard input (:func:`_stdin`), which it
      opens by name because it must seek.
    - Windows: ffmpeg opens the path the handle resolves to. That is still the
      same file: while the caller holds the handle, neither the file nor a
      folder above it can be renamed, removed or replaced.
    """
    if handle is not None:
        if os.name == "nt":
            source = final_path_of_handle(msvcrt.get_osfhandle(handle.fileno()))
        else:
            source = "/dev/stdin"
    # ffmpeg takes a max_pixels of at most INT_MAX, which is its default.
    max_pixels = min(VideoUtils.frame_pixel_limit(), 2**31 - 1)
    return [
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        _FORMAT_WHITELIST,
        "-max_pixels",
        str(max_pixels),
        "-i",
        source,
    ]


def _stdin(handle: Optional[BinaryIO]) -> Optional[BinaryIO]:
    """The standard input for one ffmpeg run that reads *handle*'s file."""
    if handle is None or os.name == "nt":
        return None
    # On macOS opening ``/dev/stdin`` shares the handle's position, which the
    # run before this one moved.
    os.lseek(handle.fileno(), 0, os.SEEK_SET)
    return handle


def stop_running_copy() -> None:
    """Terminate the copy being made, if any. Its job then fails and cleans up."""
    proc = _running
    if proc is not None and proc.poll() is None:
        logger.info("Stopping the playable copy in progress (pid %s)", proc.pid)
        proc.terminate()


def make_playable_copy(
    source: str,
    dest: str,
    on_start: Optional[Callable[[], None]] = None,
    handle: Optional[BinaryIO] = None,
) -> None:
    """Write an H.264/AAC MP4 of *source* to *dest*, or raise.

    Written to a temp file beside *dest* and renamed onto it, so *dest* is
    either absent or whole. *on_start* is called once ffmpeg is running. With
    *handle*, the file the caller opened is read (:func:`_input`).

    Raises:
        RuntimeError: ffmpeg is missing, failed, or ran past the timeout. The
            temp file is gone and the reason is logged.
    """
    global _running
    exe = ffmpeg_executable()
    encoder = h264_encoder()
    if not exe or not encoder:
        raise RuntimeError("no ffmpeg with an H.264 encoder")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=os.path.dirname(dest), prefix=COPY_TMP_PREFIX, suffix=".mp4"
    )
    os.close(fd)
    cmd = [
        exe,
        "-nostdin",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        *_input(source, handle),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        # At most 1080 lines, both sides even (yuv420p needs that).
        "-vf",
        "scale=-2:'trunc(min(1080,ih)/2)*2'",
        "-c:v",
        encoder,
        *H264_ENCODERS[encoder],
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        tmp,
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=_stdin(handle),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=_NO_WINDOW,
            env=child_process_env(),
        )
        _running = proc
        if on_start:
            on_start()
        try:
            _, stderr = proc.communicate(timeout=COPY_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            proc.kill()
            _, stderr = proc.communicate()
            stderr += b"\n(timed out)"
        if proc.returncode != 0:
            tail = stderr[-2048:].decode("utf-8", "replace")
            logger.warning(
                "ffmpeg could not make a playable copy of %s into %s (exit %s): %s",
                source,
                dest,
                proc.returncode,
                tail,
            )
            raise RuntimeError(f"ffmpeg exited with {proc.returncode}")
        replace_file(tmp, dest)
    finally:
        _running = None
        if os.path.exists(tmp):
            os.remove(tmp)


def _first_frame(
    source: str, handle: Optional[BinaryIO] = None
) -> tuple[subprocess.CompletedProcess, Optional[float]]:
    """ffmpeg's run over *source*'s first video frame, and that frame's time.

    The run's messages hold the stream list. The time is in seconds from the
    start of the file, as an input ``-ss`` counts it, and ``None`` when the
    frame could not be read. *handle* as for :func:`_input`.
    """
    args = [*_input(source, handle), "-map", "0:v:0", "-frames:v", "1"]
    args += ["-vf", "showinfo", "-f", "null", "-"]
    probe = _run(args, timeout=60, handle=handle)
    found = _FIRST_FRAME_TIME.search(probe.stderr.decode("utf-8", "replace"))
    return probe, float(found.group(1)) if found else None


def add_source_audio(video: str, source: str, seconds: float) -> Optional[str]:
    """Write *video* with *source*'s first audio track to a new file beside it.

    *video* is a re-encode of *source*'s frames, one for one at the same frame
    rate, but its first frame is at 0 s. So the track is read from *source*'s
    first frame on: each frame keeps the sound it had in *source*, and sound
    from before that frame is dropped. Sound from after the last frame is
    dropped too: the track is read for *seconds*, the length of *video*. The
    frames are copied, not encoded again; the track is copied too when
    *video*'s container takes its codec, and encoded again otherwise
    (``_AUDIO_ENCODER``).

    Returns:
        The new file's path, which the caller removes, or ``None`` when
        *source* has no audio track.

    Raises:
        RuntimeError: ffmpeg is missing, cannot open *source*, failed, or ran
            past the timeout. No new file is left and the reason is logged.
    """
    if not ffmpeg_executable():
        raise RuntimeError("no ffmpeg")
    try:
        probe, start = _first_frame(source)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("ffmpeg could not read the streams of %s: %s", source, exc)
        raise RuntimeError(f"ffmpeg could not run: {exc}") from exc
    listing = probe.stderr.decode("utf-8", "replace")
    if "Stream #" not in listing:
        # Not the same as a source without sound, which has a stream list.
        logger.warning(
            "ffmpeg could not open %s, so its audio is unknown (exit %s): %s",
            source,
            probe.returncode,
            listing[-2048:],
        )
        raise RuntimeError("ffmpeg could not open the source video")
    found = _AUDIO_STREAM.search(listing)
    if not found:
        return None
    if start is None:
        logger.warning(
            "ffmpeg could not read the first frame of %s (exit %s): %s",
            source,
            probe.returncode,
            listing[-2048:],
        )
        raise RuntimeError("ffmpeg could not read the first frame")
    # The audio input is read from the first frame on (-ss), so it starts
    # with the frames, which start at 0 s in *video*, and for their length
    # (-t). Not -shortest: that cuts the frames too when the sound ends first.
    span = ["-ss", f"{start:.6f}"] if start > 0 else []
    span += ["-t", f"{seconds:.6f}"]
    ext = os.path.splitext(video)[1].lower()
    if found.group(1) in _COPYABLE_AUDIO[ext]:
        audio_codec = ["-c:a", "copy"]
    else:
        audio_codec = _AUDIO_ENCODER[ext]
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(video), suffix=ext)
    os.close(fd)
    args = [
        "-y",
        "-loglevel",
        "error",
        *_input(video),
        *span,
        *_input(source),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        *audio_codec,
        tmp,
    ]
    try:
        done = _run(args, timeout=COPY_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        os.remove(tmp)
        logger.warning("ffmpeg could not add the audio of %s: %s", source, exc)
        raise RuntimeError(f"ffmpeg could not run: {exc}") from exc
    if done.returncode != 0:
        os.remove(tmp)
        tail = done.stderr[-2048:].decode("utf-8", "replace")
        logger.warning(
            "ffmpeg could not add the audio of %s to %s (exit %s): %s",
            source,
            video,
            done.returncode,
            tail,
        )
        raise RuntimeError(f"ffmpeg exited with {done.returncode}")
    return tmp


def _run(
    args: list, timeout: float, handle: Optional[BinaryIO] = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        [ffmpeg_executable(), "-nostdin", "-hide_banner", *args],
        stdin=_stdin(handle),
        capture_output=True,
        timeout=timeout,
        creationflags=_NO_WINDOW,
        env=child_process_env(),
    )


def audio_peaks(
    source: str,
    buckets: int = WAVEFORM_BUCKETS,
    handle: Optional[BinaryIO] = None,
) -> Optional[tuple[float, list[float]]]:
    """``(audio seconds, peaks in [0, 1])`` of *source*'s first audio track.

    ``None`` when the file has no audio track. Only ffmpeg is shipped, not
    ffprobe, so the probe reads the stream list ffmpeg prints for a bare
    ``-i`` (which exits non-zero by design). With *handle*, the file the caller
    opened is read (:func:`_input`).

    Raises:
        RuntimeError: the audio track exists but could not be decoded.
    """
    probe = _run(_input(source, handle), timeout=60, handle=handle)
    if not _AUDIO_STREAM.search(probe.stderr.decode("utf-8", "replace")):
        return None
    decoded = _run(
        [
            "-loglevel",
            "error",
            *_input(source, handle),
            "-t",
            str(_PEAK_MAX_SECONDS),
            "-map",
            "0:a:0",
            "-ac",
            "1",
            "-ar",
            str(_PEAK_SAMPLE_RATE),
            "-f",
            "s16le",
            "-",
        ],
        timeout=600,
        handle=handle,
    )
    if decoded.returncode != 0:
        tail = decoded.stderr[-2048:].decode("utf-8", "replace")
        logger.warning("ffmpeg could not decode the audio of %s: %s", source, tail)
        raise RuntimeError(f"ffmpeg exited with {decoded.returncode}")
    # int32, so abs(-32768) does not wrap; half the memory of float.
    samples = np.abs(np.frombuffer(decoded.stdout, np.int16).astype(np.int32))
    if not samples.size:
        return None
    peaks = np.array(
        [part.max() if part.size else 0 for part in np.array_split(samples, buckets)],
        dtype=np.float64,
    )
    top = peaks.max()
    if top > 0:
        peaks = peaks / top
    return samples.size / _PEAK_SAMPLE_RATE, [round(float(p), 4) for p in peaks]


def hdr_transfer(source: str, handle: Optional[BinaryIO] = None) -> Optional[str]:
    """The HDR transfer of *source*'s first video stream, or ``None``.

    One of ``HDR_TRANSFERS``; ``None`` for SDR, an unknown transfer or no
    video. Read off the stream list ffmpeg prints for a bare ``-i``, as
    :func:`audio_peaks` does: ``yuv420p10le(tv, bt2020nc/bt2020/smpte2084)``.
    With *handle*, the file the caller opened is read (:func:`_input`).
    """
    probe = _run(_input(source, handle), timeout=60, handle=handle)
    match = _VIDEO_STREAM.search(probe.stderr.decode("utf-8", "replace"))
    if not match:
        return None
    words = set(re.split(r"[\s(),/]+", match.group()))
    return next((name for name in HDR_TRANSFERS if name in words), None)


@functools.cache
def _keep_opencv_colours(reason: str) -> None:
    """Say, once per reason, why HDR stills keep OpenCV's colours."""
    logger.info(
        "HDR video stills keep OpenCV's washed-out colours on this install: %s",
        reason,
    )


def _seek_offset(source: str, handle: Optional[BinaryIO] = None) -> float:
    """Seconds to add to a frame time of OpenCV's for ffmpeg's input ``-ss``.

    OpenCV counts from the start of the video stream and ffmpeg from the start
    of the file, which is earlier when the sound starts first. The difference
    is read off the first frame, whose time is not always 0 in OpenCV either: a
    clip cut between two keyframes can start with a frame that is not shown.

    Raises:
        RuntimeError: one of the two could not read the first frame.
    """
    probe, start = _first_frame(source, handle)
    if start is None:
        tail = probe.stderr[-2048:].decode("utf-8", "replace")
        raise RuntimeError(
            f"ffmpeg could not read the first frame (exit {probe.returncode}): {tail}"
        )
    cap = VideoUtils.open_capture(source, handle, [cv2.CAP_PROP_N_THREADS, 1])
    grabbed = cap.grab()
    first = cap.get(cv2.CAP_PROP_POS_MSEC) / 1000
    cap.release()
    if not grabbed:
        raise RuntimeError("OpenCV could not read the first frame")
    return start - first


def tone_mapped_stills(
    source: str,
    moments: Sequence[float],
    width: int,
    height: int,
    handle: Optional[BinaryIO] = None,
    max_height: Optional[int] = None,
) -> Optional[list[np.ndarray]]:
    """The frames of an HDR *source* at *moments*, tone-mapped to SDR, as BGR.

    ``None`` when the clip is not HDR or the tone map cannot run: the caller
    then keeps its own OpenCV frames, the reason logged (once per process for
    a missing ffmpeg or ``zscale``, each time for a failed run). One failed
    frame gives ``None`` too, so the frames of a clip never mix two looks.

    A moment is the time in seconds OpenCV reports for the frame it read
    (``CAP_PROP_POS_MSEC``), so the frame stays the one OpenCV chose: an input
    ``-ss`` gives the first frame at or after its time, which is that frame.
    It is passed a millisecond early so a rounded time cannot step past it, and
    moved by :func:`_seek_offset` when the clip's sound starts before its
    video. That is read once, and only when a moment is not 0: 0 is always the
    first frame.

    *width* and *height* are the size of the caller's frames. A clip taller
    than *max_height* gives stills of that height, which cost less: the tone
    map then runs on the smaller frame. With *handle*, the file the caller
    opened is read (:func:`_input`).
    """
    if os.path.splitext(source)[1].lower() not in VIDEO_EXTENSIONS:
        return None
    exe = ffmpeg_executable()
    if not exe:
        _keep_opencv_colours("no ffmpeg was found")
        return None
    try:
        transfer = hdr_transfer(source, handle)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning(
            "Could not read the streams of %s, so its stills keep OpenCV's colours: %s",
            source,
            exc,
        )
        return None
    if transfer is None:
        return None
    if not has_zscale():
        _keep_opencv_colours(f"{exe} has no zscale filter (built without libzimg)")
        return None
    offset = 0.0
    if any(moments):
        try:
            offset = _seek_offset(source, handle)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            logger.warning(
                "Could not read when the first frame of %s shows, so its stills "
                "keep OpenCV's washed-out colours: %s",
                source,
                exc,
            )
            return None
    chain = _TONE_MAP
    if max_height and height > max_height:
        # Even, because the frame still has its half-width colour planes here.
        width = max(2, round(width * max_height / height / 2) * 2)
        height = max_height
        chain = f"zscale=w={width}:h={height},{_TONE_MAP}"
    stills = []
    for seconds in moments:
        args = [
            "-loglevel",
            "error",
            "-ss",
            f"{max(0.0, seconds + offset - 0.001):.6f}",
            *_input(source, handle),
            "-map",
            "0:v:0",
            "-frames:v",
            "1",
            "-vf",
            chain,
            "-f",
            "rawvideo",
            "-",
        ]
        try:
            done = _run(args, timeout=_STILL_TIMEOUT_SECONDS, handle=handle)
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(
                "Could not run ffmpeg to tone-map the %s still of %s, so it keeps "
                "OpenCV's washed-out colours: %s",
                transfer,
                source,
                exc,
            )
            return None
        expected = width * height * 3
        if done.returncode != 0 or len(done.stdout) != expected:
            logger.warning(
                "ffmpeg could not tone-map the %s still of %s at %.3f s (exit %s, "
                "%d of %d bytes), so it keeps OpenCV's washed-out colours: %s",
                transfer,
                source,
                seconds,
                done.returncode,
                len(done.stdout),
                expected,
                done.stderr[-2048:].decode("utf-8", "replace"),
            )
            return None
        still = np.frombuffer(done.stdout, np.uint8)
        stills.append(still.reshape(height, width, 3).copy())
    return stills


def tone_mapped_frames(source: str, width: int, height: int) -> Iterator[np.ndarray]:
    """Every frame of an HDR *source*, in order, tone-mapped to SDR, as BGR.

    For a clip whose first frame :func:`tone_mapped_stills` could tone-map.
    Close the iterator to stop ffmpeg before the last frame.

    Raises:
        RuntimeError: ffmpeg failed before the end of the clip.
    """
    # One output frame per source frame, however long each is shown: counted in
    # steps of 1000 seconds, every duration rounds to nothing.
    one_for_one = ["-vf", f"{_TONE_MAP},settb=1000,setpts=N", "-r", "1/1000"]
    size = width * height * 3
    # A file, not a pipe: nothing reads the messages while the frames are read.
    with tempfile.TemporaryFile() as messages:
        proc = subprocess.Popen(
            [ffmpeg_executable(), "-nostdin", "-hide_banner", "-loglevel", "error"]
            + [*_input(source), "-map", "0:v:0", *one_for_one]
            + ["-f", "rawvideo", "-"],
            stdout=subprocess.PIPE,
            stderr=messages,
            creationflags=_NO_WINDOW,
            env=child_process_env(),
        )
        try:
            while len(frame := proc.stdout.read(size)) == size:
                yield np.frombuffer(frame, np.uint8).reshape(height, width, 3)
            if proc.wait() != 0 or frame:
                messages.seek(0)
                logger.warning(
                    "ffmpeg could not tone-map every frame of %s (exit %s): %s",
                    source,
                    proc.returncode,
                    messages.read()[-2048:].decode("utf-8", "replace"),
                )
                raise RuntimeError(f"ffmpeg exited with {proc.returncode}")
        finally:
            proc.kill()
            proc.stdout.close()
            proc.wait()
