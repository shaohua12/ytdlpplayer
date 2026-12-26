"""Download videos from yt-dlp-supported sites and optionally play them with mpv."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zlib
from multiprocessing.connection import Client, Listener
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen


YTDLP_DEFAULT = Path(r"D:\bin\yt-dlp\yt-dlp.exe")
MPV_DEFAULT = Path(r"D:\bin\mpv\mpv.exe")
FFMPEG_DEFAULT = Path(r"D:\bin\ffmpeg\bin")
NODE_DEFAULT = Path(r"D:\bin\nodejs\node.exe")
DEFAULT_MAX_ALLOWED_RESOLUTION = 1080
SETTINGS_PATH = Path(__file__).resolve().with_name("dlpplayer.json")
DEFAULT_RADIO_MIX_BATCH_SIZE = 68


YOUTUBE_COMMENT_FETCH_LIMIT = 100
YOUTUBE_COMMENT_FETCH_TIMEOUT = 120
DEFAULT_COOKIE_BROWSER = "chrome"
# Ordered by desktop browser market share (StatCounter, October 2026).
YTDLP_COOKIE_BROWSER_ORDER = ("chrome", "edge", "firefox", "brave")
CHROMIUM_USER_DATA_SUBDIRS = {
    "brave": ("BraveSoftware", "Brave-Browser", "User Data"),
    "chrome": ("Google", "Chrome", "User Data"),
    "chromium": ("Chromium", "User Data"),
    "edge": ("Microsoft", "Edge", "User Data"),
}
VIDEO_COMMENT_DISPLAY_LIMIT = 100
BILIBILI_COMMENT_PAGE_SIZE = 20
BILIBILI_COMMENT_TIMEOUT = 5
BILIBILI_WBI_MIXIN_KEY_ORDER = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)
BILIBILI_VIDEO_METADATA_TIMEOUT = 10
BILIBILI_MPV_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"
)
BILIBILI_MPV_REFERER = "https://www.bilibili.com/"
HLS_METADATA_TIMEOUT = 10
MPV_STARTUP_RETRY_LIMIT = 3
MPV_STARTUP_RETRY_INTERVAL_MS = 1000
MPV_STARTUP_RETRY_TIMEOUT_MS = 10_000
IDLE_WINDOW_MIN_HEIGHT = 150
EPISODE_DROPDOWN_MAX_ROWS = 30
OUTPUT_DEFAULT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class AppSettings:
    max_allowed_resolution: int | None = DEFAULT_MAX_ALLOWED_RESOLUTION
    yt_dlp_path: Path | None = YTDLP_DEFAULT
    mpv_path: Path | None = MPV_DEFAULT
    ffmpeg_path: Path | None = FFMPEG_DEFAULT
    node_path: Path | None = NODE_DEFAULT
    python_library_path: Path | None = None
    radio_mix_batch_size: int = DEFAULT_RADIO_MIX_BATCH_SIZE
    cookie_browser: str = DEFAULT_COOKIE_BROWSER
    last_successful_cookie_browser: str | None = None

    @property
    def video_format(self) -> str:
        if self.max_allowed_resolution is None:
            return "bv*+ba/b"
        return (
            f"bv*[height<={self.max_allowed_resolution}]+ba/"
            f"b[height<={self.max_allowed_resolution}]"
        )


def _settings_path_value(
    data: dict[str, object],
    key: str,
    default: Path | None,
    settings_path: Path,
) -> Path | None:
    if key not in data:
        return default
    value = data[key]
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        print(
            f"Warning: {key} in {settings_path} must be a path string or null. "
            "Using its default.",
            file=sys.stderr,
        )
        return default
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = settings_path.resolve().parent / candidate
    return candidate


def _cookie_browser_name(browser: str) -> str:
    return browser.split("+", 1)[0].split(":", 1)[0].casefold()


def load_settings(settings_path: Path = SETTINGS_PATH) -> AppSettings:
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return AppSettings()
    except (OSError, json.JSONDecodeError) as error:
        print(
            f"Warning: could not read {settings_path}: {error}. Using default settings.",
            file=sys.stderr,
        )
        return AppSettings()

    if not isinstance(data, dict):
        print(
            f"Warning: {settings_path} must contain a JSON object. Using default settings.",
            file=sys.stderr,
        )
        return AppSettings()

    max_resolution = data.get(
        "max_allowed_resolution", DEFAULT_MAX_ALLOWED_RESOLUTION
    )
    if max_resolution is not None and (
        type(max_resolution) is not int or max_resolution <= 0
    ):
        print(
            f"Warning: max_allowed_resolution in {settings_path} must be a positive integer or null. "
            "Using the default setting.",
            file=sys.stderr,
        )
        max_resolution = DEFAULT_MAX_ALLOWED_RESOLUTION

    radio_mix_batch_size = data.get(
        "radio_mix_batch_size", DEFAULT_RADIO_MIX_BATCH_SIZE
    )
    if type(radio_mix_batch_size) is not int or radio_mix_batch_size <= 0:
        print(
            f"Warning: radio_mix_batch_size in {settings_path} must be a positive integer. "
            "Using the default setting.",
            file=sys.stderr,
        )
        radio_mix_batch_size = DEFAULT_RADIO_MIX_BATCH_SIZE

    cookie_browser = data.get("cookie_browser", DEFAULT_COOKIE_BROWSER)
    if not isinstance(cookie_browser, str) or not cookie_browser.strip():
        print(
            f"Warning: cookie_browser in {settings_path} must be a non-empty string. "
            "Using the default setting.",
            file=sys.stderr,
        )
        cookie_browser = DEFAULT_COOKIE_BROWSER
    else:
        cookie_browser = cookie_browser.strip().casefold()

    last_successful_cookie_browser = data.get("last_successful_cookie_browser")
    if last_successful_cookie_browser is not None:
        if (
            not isinstance(last_successful_cookie_browser, str)
            or not last_successful_cookie_browser.strip()
        ):
            print(
                f"Warning: last_successful_cookie_browser in {settings_path} must be a non-empty string or null. "
                "Ignoring the cached browser.",
                file=sys.stderr,
            )
            last_successful_cookie_browser = None
        else:
            last_successful_cookie_browser = _cookie_browser_name(
                last_successful_cookie_browser.strip()
            )

    return AppSettings(
        max_allowed_resolution=max_resolution,
        radio_mix_batch_size=radio_mix_batch_size,
        cookie_browser=cookie_browser,
        last_successful_cookie_browser=last_successful_cookie_browser,
        yt_dlp_path=_settings_path_value(data, "yt_dlp_path", YTDLP_DEFAULT, settings_path),
        mpv_path=_settings_path_value(data, "mpv_path", MPV_DEFAULT, settings_path),
        ffmpeg_path=_settings_path_value(data, "ffmpeg_path", FFMPEG_DEFAULT, settings_path),
        node_path=_settings_path_value(data, "node_path", NODE_DEFAULT, settings_path),
        python_library_path=_settings_path_value(
            data, "python_library_path", None, settings_path
        ),
    )


def _add_python_library_path(path: Path | None) -> None:
    if path is None:
        return
    if not path.is_dir():
        print(
            f"Warning: Python library directory was not found: {path}",
            file=sys.stderr,
        )
        return
    resolved = str(path.resolve())
    if resolved not in sys.path:
        sys.path.insert(0, resolved)


SETTINGS = load_settings()
YTDLP_DEFAULT = SETTINGS.yt_dlp_path
MPV_DEFAULT = SETTINGS.mpv_path
FFMPEG_DEFAULT = SETTINGS.ffmpeg_path
NODE_DEFAULT = SETTINGS.node_path
RADIO_MIX_BATCH_SIZE = SETTINGS.radio_mix_batch_size
COOKIE_BROWSER = SETTINGS.cookie_browser
LAST_SUCCESSFUL_COOKIE_BROWSER = SETTINGS.last_successful_cookie_browser
_COOKIE_BROWSER_CACHE_LOCK = threading.Lock()
VIDEO_FORMAT_DEFAULT = SETTINGS.video_format
_add_python_library_path(SETTINGS.python_library_path)


def _cache_last_successful_cookie_browser(
    browser: str | None, *, expected_browser: str | None = None
) -> None:
    global LAST_SUCCESSFUL_COOKIE_BROWSER

    with _COOKIE_BROWSER_CACHE_LOCK:
        if (
            expected_browser is not None
            and LAST_SUCCESSFUL_COOKIE_BROWSER != expected_browser
        ):
            return
        LAST_SUCCESSFUL_COOKIE_BROWSER = (
            _cookie_browser_name(browser) if browser else None
        )
        settings_path = SETTINGS_PATH
        try:
            data = json.loads(settings_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        except (OSError, json.JSONDecodeError) as error:
            print(
                f"Warning: could not update {settings_path}: {error}.",
                file=sys.stderr,
            )
            return
        if not isinstance(data, dict):
            print(
                f"Warning: could not update {settings_path}: expected a JSON object.",
                file=sys.stderr,
            )
            return

        if browser:
            data["last_successful_cookie_browser"] = LAST_SUCCESSFUL_COOKIE_BROWSER
        else:
            if "last_successful_cookie_browser" not in data:
                return
            data.pop("last_successful_cookie_browser")

        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=settings_path.parent,
                prefix=f"{settings_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary_file:
                temporary_path = Path(temporary_file.name)
                json.dump(data, temporary_file, indent=2)
                temporary_file.write("\n")
            os.replace(temporary_path, settings_path)
            temporary_path = None
        except OSError as error:
            print(
                f"Warning: could not update {settings_path}: {error}.",
                file=sys.stderr,
            )
        finally:
            if temporary_path is not None:
                try:
                    temporary_path.unlink()
                except OSError:
                    pass


URL_PATTERN = re.compile(r"https?://[^\s{}<>\"']+", re.IGNORECASE)


def is_bilibili_url(url: str) -> bool:
    if not is_http_url(url):
        return False
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return (
        host == "bilibili.com"
        or host.endswith(".bilibili.com")
        or host in {"b23.tv", "bilibili.tv"}
        or host.endswith(".bilibili.tv")
    )


def _bilibili_mpv_referrer(url: str) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if host == "bilibili.com" or host.endswith(".bilibili.com"):
        netloc = "www.bilibili.com"
    elif host == "bilibili.tv" or host.endswith(".bilibili.tv"):
        netloc = "www.bilibili.tv"
    else:
        return BILIBILI_MPV_REFERER
    return urlunsplit(("https", netloc, parsed.path or "/", "", ""))


def is_http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname)
    except ValueError:
        return False


def is_youtube_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return (
        host == "youtu.be"
        or host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtube-nocookie.com"
        or host.endswith(".youtube-nocookie.com")
    )


def is_playlist_url_hint(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    query_keys = {key.lower() for key in parse_qs(parsed.query)}
    if query_keys & {"list", "playlist", "playlist_id", "playlistid"}:
        return True
    path = parsed.path.lower()
    return any(marker in path for marker in ("/playlist", "/medialist/", "/series/"))


def _should_inspect_playlist_first(url: str) -> bool:
    return is_bilibili_url(url) or is_playlist_url_hint(url)


def _youtube_playlist_url(url: str) -> str | None:
    if not is_youtube_url(url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    playlist_ids = parse_qs(parsed.query).get("list")
    if not playlist_ids or not playlist_ids[0]:
        return None
    return urlunsplit(
        (
            "https",
            "www.youtube.com",
            "/playlist",
            urlencode({"list": playlist_ids[0]}),
            "",
        )
    )

def _youtube_video_url(url: str) -> str | None:
    if not is_youtube_url(url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    video_ids = parse_qs(parsed.query).get("v")
    if not video_ids or not video_ids[0]:
        return None
    return urlunsplit(
        (
            "https",
            "www.youtube.com",
            "/watch",
            urlencode({"v": video_ids[0]}),
            "",
        )
    )


def _video_info_error_message(url: str | None, error: object) -> str:
    message = str(error).strip()
    if (
        url is not None
        and is_youtube_url(url)
        and "members-only content" in message.casefold()
    ):
        return (
            "YouTube reports this video is members-only. Check that the browser "
            "profile used by DLPPlayer is signed in to an account that has joined "
            "the channel."
        )
    if not message:
        return "Video details unavailable."
    return f"Video details unavailable: {message}"



def extract_http_url(text: str) -> str | None:
    for match in URL_PATTERN.finditer(text):
        candidate = match.group(0).rstrip(".,;:!?)]}")
        if is_http_url(candidate):
            return candidate
    return None


def extract_local_paths(
    payload: str, splitlist: Callable[[str], tuple[str, ...]]
) -> tuple[Path, ...]:
    if not payload:
        return ()
    direct_path = Path(payload).expanduser()
    if direct_path.is_file():
        return (direct_path,)
    return tuple(Path(item).expanduser() for item in splitlist(payload) if item)


_YTDLP_JS_RUNTIME_SUPPORT: dict[str, bool] = {}


def _probe_ytdlp_js_runtime_support(yt_dlp: str) -> None:
    if yt_dlp in _YTDLP_JS_RUNTIME_SUPPORT:
        return
    try:
        result = subprocess.run(
            [yt_dlp, "--help"],
            capture_output=True,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return
    help_text = f"{result.stdout or ''}\n{result.stderr or ''}"
    _YTDLP_JS_RUNTIME_SUPPORT[yt_dlp] = "--js-runtimes" in help_text


def _yt_dlp_supports_js_runtimes(yt_dlp: str) -> bool:
    return _YTDLP_JS_RUNTIME_SUPPORT.get(yt_dlp, True)


def _resolved_tool_path(path: str | Path, name: str) -> str:
    resolved = str(path)
    if name == "yt-dlp":
        _probe_ytdlp_js_runtime_support(resolved)
    return resolved


def resolve_tool(
    option: str | None,
    environment_name: str,
    default: Path | None,
    name: str,
    allow_directory: bool = False,
) -> str:
    configured = option or os.environ.get(environment_name)
    if configured:
        candidate = Path(configured)
        if candidate.is_file() or (allow_directory and candidate.is_dir()):
            return _resolved_tool_path(candidate, name)
        located = shutil.which(configured)
        if located:
            return _resolved_tool_path(located, name)
        raise FileNotFoundError(f"{name} was not found at {configured!r}.")

    if default is not None and (
        default.is_file() or (allow_directory and default.is_dir())
    ):
        return _resolved_tool_path(default, name)
    located = shutil.which(name)
    if located:
        return _resolved_tool_path(located, name)
    raise FileNotFoundError(
        f"{name} was not found. Install it or pass its path with --{name}."
    )


def _cookie_source(browser: str, profile: str | None = None) -> str:
    return f"{browser}:{profile}" if profile else browser


def build_download_command(
    yt_dlp: str,
    ffmpeg_location: str,
    output_dir: Path,
    url: str,
    cookie_profile: str | None = None,
    use_cookies: bool = True,
    result_file: str | None = None,
    video_format: str = VIDEO_FORMAT_DEFAULT,
    node_runtime: str | None = None,
    cookie_browser: str = COOKIE_BROWSER,
) -> list[str]:
    command = [
        yt_dlp,
        "--no-playlist",
        "--windows-filenames",
        "--ffmpeg-location",
        ffmpeg_location,
        "--paths",
        str(output_dir),
        "-o",
        "%(title)s [%(id)s].%(ext)s",
        "-f",
        video_format,
        "--merge-output-format",
        "mp4",
    ]
    if is_youtube_url(url) and _yt_dlp_supports_js_runtimes(yt_dlp):
        runtime = f"node:{node_runtime}" if node_runtime else "node"
        command.extend(["--js-runtimes", runtime])
    if use_cookies:
        command.extend(
            [
                "--cookies-from-browser",
                _cookie_source(cookie_browser, cookie_profile),
            ]
        )
    if result_file:
        command.extend(["--print-to-file", "after_move:filepath", result_file])
    command.append(url)
    return command


def _build_mpv_playlist_command(
    mpv: str,
    yt_dlp: str,
    urls: tuple[str, ...],
    node_runtime: str | None = None,
    cookie_profile: str | None = None,
    use_cookies: bool = True,
    playlist_file: str | None = None,
    ipc_server: str | None = None,
    keep_open: bool = True,
    cookie_browser: str = COOKIE_BROWSER,
) -> list[str]:
    if not urls:
        raise ValueError("At least one playlist item is required.")
    command = [
        mpv,
        "--pause=no",
        f"--script-opts=ytdl_hook-ytdl_path={yt_dlp}",
        f"--ytdl-format={VIDEO_FORMAT_DEFAULT}",
    ]
    if keep_open:
        command.extend(["--idle=yes", "--force-window=yes"])
    if ipc_server:
        command.append(f"--input-ipc-server={ipc_server}")
    raw_options = []
    if use_cookies:
        raw_options.append(
            "cookies-from-browser="
            + _cookie_source(cookie_browser, cookie_profile)
        )
    if any(is_youtube_url(url) for url in urls) and _yt_dlp_supports_js_runtimes(yt_dlp):
        runtime = f"node:{node_runtime}" if node_runtime else "node"
        raw_options.append(f"js-runtimes={runtime}")
    if raw_options:
        command.append(f"--ytdl-raw-options={','.join(raw_options)}")
    bilibili_url = next((url for url in urls if is_bilibili_url(url)), None)
    if bilibili_url is not None:
        command.extend(
            [
                "--hwdec=no",
                f"--user-agent={BILIBILI_MPV_USER_AGENT}",
                f"--referrer={_bilibili_mpv_referrer(bilibili_url)}",
            ]
        )
    if len(urls) > 1 or playlist_file is not None:
        command.append("--playlist-start=0")
    if playlist_file is None:
        command.extend(urls)
    else:
        command.append(f"--playlist={playlist_file}")
    return command


def build_mpv_url_command(
    mpv: str,
    yt_dlp: str,
    url: str,
    node_runtime: str | None = None,
    cookie_profile: str | None = None,
    use_cookies: bool = True,
    ipc_server: str | None = None,
    keep_open: bool = True,
    cookie_browser: str = COOKIE_BROWSER,
) -> list[str]:
    return _build_mpv_playlist_command(
        mpv,
        yt_dlp,
        (url,),
        node_runtime,
        cookie_profile,
        use_cookies,
        ipc_server=ipc_server,
        keep_open=keep_open,
        cookie_browser=cookie_browser,
    )

def _build_mpv_source_command(
    mpv: str,
    yt_dlp: str,
    urls: tuple[str, ...],
    node_runtime: str | None = None,
    cookie_profile: str | None = None,
    use_cookies: bool = True,
    playlist_file: str | None = None,
    ipc_server: str | None = None,
    keep_open: bool = True,
    cookie_browser: str = COOKIE_BROWSER,
) -> list[str]:
    if len(urls) == 1:
        return build_mpv_url_command(
            mpv,
            yt_dlp,
            urls[0],
            node_runtime,
            cookie_profile=cookie_profile,
            use_cookies=use_cookies,
            ipc_server=ipc_server,
            keep_open=keep_open,
            cookie_browser=cookie_browser,
        )
    return _build_mpv_playlist_command(
        mpv,
        yt_dlp,
        urls,
        node_runtime,
        cookie_profile,
        use_cookies,
        playlist_file=playlist_file,
        ipc_server=ipc_server,
        keep_open=keep_open,
        cookie_browser=cookie_browser,
    )


def _user_session_key() -> str:
    home = str(Path.home())
    if os.name == "nt":
        home = home.casefold()
    return uuid.uuid5(uuid.NAMESPACE_URL, home).hex[:16]


def _mpv_ipc_server_path() -> str:
    name = f"dlpplayer-{_user_session_key()}"
    if os.name == "nt":
        return rf"\\.\pipe\{name}"
    return str(Path(tempfile.gettempdir()) / f"{name}.sock")


RPC_MAX_MESSAGE_BYTES = 64 * 1024
RPC_MAX_SOURCES = 32
RPC_REQUEST_TIMEOUT = 10


def rpc_endpoint() -> tuple[str, str]:
    """Return this user's local RPC address and multiprocessing family."""
    name = f"dlpplayer-rpc-{_user_session_key()}"
    if os.name == "nt":
        return rf"\\.\pipe\{name}", "AF_PIPE"
    return str(Path(tempfile.gettempdir()) / f"{name}.sock"), "AF_UNIX"


def _normalize_open_sources(sources: object) -> tuple[str, ...]:
    if not isinstance(sources, (list, tuple)) or not sources:
        raise ValueError("Provide one or more HTTP(S) URLs or existing local files.")
    if len(sources) > RPC_MAX_SOURCES:
        raise ValueError(f"A request may contain at most {RPC_MAX_SOURCES} sources.")

    normalized: list[str] = []
    for source in sources:
        if not isinstance(source, str) or not source.strip():
            raise ValueError("Each source must be a non-empty URL or file path.")
        source = source.strip()
        if len(source) > RPC_MAX_MESSAGE_BYTES or "\0" in source:
            raise ValueError("A source is invalid or too long.")
        if is_http_url(source):
            normalized.append(source)
            continue
        try:
            path = Path(source).expanduser()
            if not path.is_file():
                raise ValueError(f"Local media file was not found: {path}")
            normalized.append(str(path.resolve()))
        except OSError as error:
            raise ValueError(f"Could not access local media file: {source}") from error

    urls = tuple(source for source in normalized if is_http_url(source))
    if urls and len(normalized) != 1:
        raise ValueError("Open a URL by itself; URLs cannot be mixed with local files.")
    playlists = tuple(
        source
        for source in normalized
        if Path(source).suffix.casefold() in {".m3u", ".m3u8"}
    )
    if playlists and len(normalized) != 1:
        raise ValueError("Open a playlist file by itself.")
    return tuple(normalized)


def _dispatch_open_sources(
    sources: tuple[str, ...],
    play_url: Callable[[str], None],
    play_local_files: Callable[[tuple[Path, ...]], None],
) -> None:
    if is_http_url(sources[0]):
        play_url(sources[0])
    else:
        play_local_files(tuple(Path(source) for source in sources))


@dataclass
class _RpcOpenRequest:
    sources: tuple[str, ...]
    completed: threading.Event = field(default_factory=threading.Event)
    response: dict[str, object] = field(default_factory=dict)


def _handle_rpc_connection(connection, requests: queue.Queue[_RpcOpenRequest]) -> None:
    response: dict[str, object]
    try:
        payload = json.loads(connection.recv_bytes(maxlength=RPC_MAX_MESSAGE_BYTES))
        if not isinstance(payload, dict):
            raise ValueError("RPC request must be a JSON object.")
        method = payload.get("method")
        if method == "ping":
            response = {"ok": True}
        elif method == "open":
            request = _RpcOpenRequest(_normalize_open_sources(payload.get("sources")))
            requests.put(request)
            if request.completed.wait(RPC_REQUEST_TIMEOUT):
                response = request.response or {"ok": True}
            else:
                response = {"ok": False, "error": "DLPPlayer did not process the request."}
        else:
            raise ValueError("RPC method must be 'open' or 'ping'.")
    except (UnicodeDecodeError, ValueError, TypeError) as error:
        response = {"ok": False, "error": str(error)}
    except (EOFError, OSError):
        response = {"ok": False, "error": "Invalid or incomplete RPC request."}
    try:
        connection.send_bytes(json.dumps(response, ensure_ascii=False).encode("utf-8"))
    except (EOFError, OSError):
        pass
    finally:
        connection.close()


def _serve_rpc(listener, requests: queue.Queue[_RpcOpenRequest]) -> None:
    while True:
        try:
            connection = listener.accept()
        except (EOFError, OSError):
            return
        threading.Thread(
            target=_handle_rpc_connection,
            args=(connection, requests),
            daemon=True,
        ).start()

def _start_rpc_poller(
    root,
    requests: queue.Queue[_RpcOpenRequest],
    play_url: Callable[[str], None],
    play_local_files: Callable[[tuple[Path, ...]], None],
) -> None:
    def poll_rpc_requests() -> None:
        while True:
            try:
                request = requests.get_nowait()
            except queue.Empty:
                break
            try:
                _dispatch_open_sources(request.sources, play_url, play_local_files)
                request.response = {"ok": True}
            except Exception as error:
                request.response = {"ok": False, "error": str(error)}
            finally:
                request.completed.set()
        root.after(50, poll_rpc_requests)

    root.after(50, poll_rpc_requests)


def _send_rpc_request(payload: dict[str, object]) -> dict[str, object]:
    address, family = rpc_endpoint()
    with Client(address, family=family) as connection:
        connection.send_bytes(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        response = json.loads(connection.recv_bytes(maxlength=RPC_MAX_MESSAGE_BYTES))
    if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
        raise ValueError("DLPPlayer returned an invalid RPC response.")
    return response


def open_media(args: argparse.Namespace) -> int:
    try:
        sources = _normalize_open_sources(args.sources)
    except ValueError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 2

    request = {"method": "open", "sources": list(sources)}
    try:
        response = _send_rpc_request(request)
    except (EOFError, OSError):
        command = [
            sys.executable,
            str(Path(__file__).resolve()),
            "gui",
            "--open",
            *sources,
        ]
        try:
            process = subprocess.Popen(
                command, cwd=str(Path(__file__).resolve().parent)
            )
        except OSError as error:
            print(f"Error: could not start DLPPlayer: {error}", file=sys.stderr)
            return 1
        deadline = time.monotonic() + RPC_REQUEST_TIMEOUT
        while time.monotonic() < deadline and process.poll() is None:
            try:
                if _send_rpc_request({"method": "ping"})["ok"]:
                    return 0
            except (EOFError, OSError):
                pass
            time.sleep(0.1)
        print("Error: DLPPlayer RPC server did not start.", file=sys.stderr)
        return 1

    if response["ok"]:
        return 0
    print(
        f"Error: {response.get('error', 'DLPPlayer rejected the request.')}",
        file=sys.stderr,
    )
    return 1



def _send_mpv_ipc_command(server: str, command: list[object]) -> bool:
    message = json.dumps(
        {"command": command}, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8") + b"\n"
    try:
        if os.name == "nt":
            with open(server, "r+b", buffering=0) as connection:
                return connection.write(message) == len(message)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(1.0)
            connection.connect(server)
            connection.sendall(message)
        return True
    except OSError:
        return False


def _build_mpv_load_command(
    targets: tuple[str, ...], playlist_file: Path
) -> list[object]:
    if len(targets) == 1:
        return ["loadfile", targets[0], "replace"]
    return ["loadlist", str(playlist_file), "replace"]


def _send_mpv_ipc_command_retry(
    server: str,
    command: list[object],
    attempts: int = 6,
    retry_delay: float = 0.1,
) -> bool:
    for attempt in range(attempts):
        if _send_mpv_ipc_command(server, command):
            return True
        if attempt + 1 < attempts:
            time.sleep(retry_delay)
    return False


def _load_mpv_content(server: str, command: list[object]) -> bool:
    response = _mpv_ipc_request(server, command)
    if response is None or response.get("error") != "success":
        return False
    if command and command[0] == "loadlist":
        response = _mpv_ipc_request(server, ["set_property", "playlist-pos", 0])
        if response is None or response.get("error") != "success":
            return False
    response = _mpv_ipc_request(server, ["set_property", "pause", False])
    return response is not None and response.get("error") == "success"



def _schedule_mpv_startup_retry(
    schedule_after: Callable[[int, Callable[[], None]], object],
    server: str,
    command: list[object],
    is_current: Callable[[], bool],
    retry_attempt: int = 0,
) -> None:
    elapsed_ms = 0

    def check_startup() -> None:
        nonlocal elapsed_ms
        if not is_current():
            return
        position = _mpv_property_value(server, "time-pos")
        if (
            isinstance(position, (int, float))
            and not isinstance(position, bool)
            and math.isfinite(position)
            and position > 0
        ):
            return

        elapsed_ms += MPV_STARTUP_RETRY_INTERVAL_MS
        if elapsed_ms < MPV_STARTUP_RETRY_TIMEOUT_MS:
            schedule_after(MPV_STARTUP_RETRY_INTERVAL_MS, check_startup)
            return
        if retry_attempt >= MPV_STARTUP_RETRY_LIMIT:
            return

        _load_mpv_content(server, command)
        _schedule_mpv_startup_retry(
            schedule_after,
            server,
            command,
            is_current,
            retry_attempt + 1,
        )

    schedule_after(MPV_STARTUP_RETRY_INTERVAL_MS, check_startup)



def _mpv_ipc_request(server: str, command: list[object]) -> dict[str, object] | None:
    request_id = uuid.uuid4().int & ((1 << 63) - 1)
    message = json.dumps(
        {"command": command, "request_id": request_id},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8") + b"\n"
    try:
        if os.name == "nt":
            with open(server, "r+b", buffering=0) as connection:
                connection.write(message)
                while line := connection.readline():
                    response = json.loads(line)
                    if response.get("request_id") == request_id:
                        return response
            return None
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(1.0)
            connection.connect(server)
            connection.sendall(message)
            with connection.makefile("rb") as stream:
                while line := stream.readline():
                    response = json.loads(line)
                    if response.get("request_id") == request_id:
                        return response
        return None
    except (OSError, ValueError):
        return None


def _open_mpv_media(media_file: Path, mpv_option: str | None = None) -> int:
    ipc_server = _mpv_ipc_server_path()
    media_path = str(media_file.resolve())
    command = ["loadfile", media_path, "replace"]
    if _load_mpv_content(ipc_server, command):
        return 0

    mpv = resolve_tool(mpv_option, "DLPPLAYER_MPV", MPV_DEFAULT, "mpv")
    launch_command = [
        mpv,
        "--pause=no",
        "--idle=yes",
        "--force-window=yes",
        f"--input-ipc-server={ipc_server}",
        media_path,
    ]
    try:
        subprocess.Popen(launch_command)
    except OSError:
        if _load_mpv_content(ipc_server, command):
            return 0
        raise
    return 0


def _mpv_property_value(server: str, property_name: str) -> object | None:
    response = _mpv_ipc_request(server, ["get_property", property_name])
    if response is None or response.get("error") != "success":
        return None
    return response.get("data")


def _chromium_user_data_root(browser: str) -> Path | None:
    if os.name != "nt":
        return None
    parts = CHROMIUM_USER_DATA_SUBDIRS.get(browser)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not parts or not local_app_data:
        return None
    return Path(local_app_data).joinpath(*parts)


def _chromium_cookie_database(root: Path) -> Path | None:
    for profile in (root / "Default", *_sorted_profiles(root)):
        database = profile / "Network" / "Cookies"
        if database.is_file():
            return database
    return None


def _sorted_profiles(root: Path) -> list[Path]:
    try:
        return sorted(
            path for path in root.glob("Profile *") if path.is_dir()
        )
    except OSError:
        return []


def _chromium_uses_app_bound_encryption(root: Path) -> bool:
    # yt-dlp cannot decrypt cookies using Chromium's app-bound encryption,
    # which stores v20 cookies (yt-dlp issue 10927).
    try:
        data = json.loads((root / "Local State").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    os_crypt = data.get("os_crypt") if isinstance(data, dict) else None
    return isinstance(os_crypt, dict) and "app_bound_encrypted_key" in os_crypt


def _cookie_browser_usable(browser: str) -> bool:
    name = _cookie_browser_name(browser)
    if os.name != "nt":
        return True
    if name == "firefox":
        root = Path(os.environ.get("APPDATA", "")) / "Mozilla" / "Firefox" / "Profiles"
        try:
            return any(
                (profile / "cookies.sqlite").is_file()
                for profile in root.glob("*")
            )
        except OSError:
            return False

    root = _chromium_user_data_root(name)
    if root is None:
        return True
    database = _chromium_cookie_database(root)
    if database is None or _chromium_uses_app_bound_encryption(root):
        return False
    try:
        # Chromium locks the cookie database exclusively while it runs.
        with database.open("rb"):
            pass
    except OSError:
        return False
    return True


def _usable_cookie_browser(preferred: str | None = None) -> str | None:
    candidates = []
    seen = set()
    for browser in (
        preferred,
        LAST_SUCCESSFUL_COOKIE_BROWSER,
        COOKIE_BROWSER,
        *YTDLP_COOKIE_BROWSER_ORDER,
    ):
        if browser is None:
            continue
        browser_name = _cookie_browser_name(browser)
        if browser_name not in seen:
            candidates.append(browser)
            seen.add(browser_name)
    for browser in candidates:
        if _cookie_browser_usable(browser):
            return browser
    return None


def _configure_mpv_for_url(
    server: str,
    yt_dlp: str | None,
    node_runtime: str | None = None,
    cookie_browser: str | None = COOKIE_BROWSER,
    bilibili_url: str | None = None,
) -> bool:
    if not yt_dlp:
        return False

    script_options = _mpv_property_value(server, "options/script-opts")
    script_options = dict(script_options) if isinstance(script_options, dict) else {}
    script_options["ytdl_hook-ytdl_path"] = yt_dlp

    raw_options = _mpv_property_value(server, "options/ytdl-raw-options")
    raw_options = dict(raw_options) if isinstance(raw_options, dict) else {}
    if cookie_browser:
        raw_options["cookies-from-browser"] = cookie_browser
    else:
        raw_options.pop("cookies-from-browser", None)
    raw_options.pop("js-runtimes", None)
    if node_runtime and _yt_dlp_supports_js_runtimes(yt_dlp):
        raw_options["js-runtimes"] = f"node:{node_runtime}"

    for property_name, value in (
        ("options/script-opts", script_options),
        ("options/ytdl-format", VIDEO_FORMAT_DEFAULT),
        ("options/ytdl-raw-options", raw_options),
        (
            "options/user-agent",
            BILIBILI_MPV_USER_AGENT if bilibili_url else "",
        ),
        (
            "options/referrer",
            _bilibili_mpv_referrer(bilibili_url) if bilibili_url else "",
        ),
    ):
        response = _mpv_ipc_request(
            server, ["set_property", property_name, value]
        )
        if response is None or response.get("error") != "success":
            return False
    return True




def _mpv_seconds(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _format_mpv_time(value: object) -> str | None:
    seconds = _mpv_seconds(value)
    if seconds is None:
        return None
    total_seconds = int(seconds)
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds_part = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds_part:02d}"
    return f"{minutes}:{seconds_part:02d}"


def _format_mpv_progress(
    time_position: object, duration: object, paused: bool = False
) -> str:
    state = "Paused" if paused else "Playing"
    position_text = _format_mpv_time(time_position)
    if position_text is None:
        return f"{state} | loading media..."

    duration_text = _format_mpv_time(duration)
    duration_seconds = _mpv_seconds(duration)
    position_seconds = _mpv_seconds(time_position)
    if duration_text is None or duration_seconds is None or duration_seconds == 0:
        return f"{state} | {position_text}"

    progress = round(min(position_seconds / duration_seconds, 1) * 100)
    return f"{state} | {position_text} / {duration_text} ({progress}%)"


def _meaningful_mpv_title(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    title = " ".join(value.split())
    if not title or title.casefold() in {"mpv", "unknown"} or is_http_url(title):
        return None
    return title[:100].rstrip()


def _mpv_status_text(server: str, fallback_title: str | None = None) -> str | None:
    idle_active = _mpv_property_value(server, "idle-active")
    if idle_active is True:
        return "MPV is ready."
    if idle_active is None:
        # MPV can be starting or stopping while its IPC endpoint is available.
        time_position = _mpv_property_value(server, "time-pos")
        duration = _mpv_property_value(server, "duration")
        if time_position is None and duration is None:
            return None
    else:
        time_position = _mpv_property_value(server, "time-pos")
        duration = _mpv_property_value(server, "duration")
    paused = _mpv_property_value(server, "pause") is True
    title = _meaningful_mpv_title(
        _mpv_property_value(server, "media-title")
    ) or _meaningful_mpv_title(fallback_title)
    progress = _format_mpv_progress(time_position, duration, paused)
    return f"{title} | {progress}" if title else progress


def _toggle_mpv_pause(server: str) -> str | None:
    if _mpv_property_value(server, "idle-active") is not False:
        return None
    paused = _mpv_property_value(server, "pause") is True
    if not _send_mpv_ipc_command(server, ["cycle", "pause"]):
        return None
    return "playing" if paused else "paused"


def _mpv_lamp_state(status: str | None) -> str:
    if status == "MPV is ready.":
        return "stopped"
    if status is not None:
        parts = status.split(" | ")
        if len(parts) >= 2 and parts[-2] == "Paused":
            return "paused"
    return "playing"


def _playback_progress_display(status: str) -> tuple[str, int] | None:
    percent_start = status.rfind(" (")
    if percent_start < 0 or not status.endswith("%)"):
        return None
    percent_text = status[percent_start + 2 : -2]
    if not percent_text.isdecimal():
        return None
    percentage = int(percent_text)
    if not 0 <= percentage <= 100:
        return None

    playback_status = status[:percent_start]
    separator = playback_status.rfind(" | ")
    if separator < 0 or " / " not in playback_status[separator + 3 :]:
        return None
    return playback_status[:separator].strip(), percentage


def _playback_duration(status: str) -> str | None:
    if _playback_progress_display(status) is None:
        return None
    time_range = status.rsplit(" (", 1)[0].rsplit(" | ", 1)[-1]
    _, separator, duration = time_range.partition(" / ")
    return duration if separator and duration else None


def _is_playback_status_text(status: str) -> bool:
    """True when status is a formatted mpv playback line (title and/or state)."""
    return (
        " | Playing | " in status
        or " | Paused | " in status
        or status.startswith("Playing | ")
        or status.startswith("Paused | ")
    )

def _preferred_playback_status(
    playback_status: str, pending_message: str | None
) -> str:
    return pending_message if pending_message is not None else playback_status



def _status_label_text(status: str) -> str:
    """Playback title/state text is not shown; only real messages are displayed."""
    if _playback_progress_display(status) is not None or _is_playback_status_text(
        status
    ):
        return ""
    return status




def build_video_info_command(
    yt_dlp: str,
    url: str,
    node_runtime: str | None = None,
    include_comments: bool = False,
    cookie_browser: str = COOKIE_BROWSER,
) -> list[str]:
    command = [
        yt_dlp,
        "--no-warnings",
        "--dump-single-json",
        "--no-write-comments",
        "--skip-download",
        "--playlist-items",
        "1",
        "--format",
        VIDEO_FORMAT_DEFAULT,
        "--cookies-from-browser",
        cookie_browser,
    ]
    if is_youtube_url(url) and _yt_dlp_supports_js_runtimes(yt_dlp):
        runtime = f"node:{node_runtime}" if node_runtime else "node"
        command.extend(["--js-runtimes", runtime])
        if include_comments:
            command.append("--write-comments")
            command.extend(
                [
                    "--extractor-args",
                    f"youtube:comment_sort=top;max_comments={YOUTUBE_COMMENT_FETCH_LIMIT}",
                ]
            )
    command.append(url)
    return command


def _build_playlist_command(
    yt_dlp: str,
    url: str,
    node_runtime: str | None = None,
    playlist_items: tuple[int, int] | None = None,
    cookie_browser: str = COOKIE_BROWSER,
) -> list[str]:
    command = [
        yt_dlp,
        "--no-warnings",
        "--dump-single-json",
        "--skip-download",
        "--flat-playlist",
        "--no-write-comments",
        "--cookies-from-browser",
        cookie_browser,
    ]
    if playlist_items is not None:
        start, end = playlist_items
        command.extend(
            ["--yes-playlist", "--playlist-items", f"{start}-{end}"]
        )
    if is_youtube_url(url) and _yt_dlp_supports_js_runtimes(yt_dlp):
        runtime = f"node:{node_runtime}" if node_runtime else "node"
        command.extend(["--js-runtimes", runtime])
    command.append(url)
    return command


def build_playlist_command(
    yt_dlp: str,
    url: str,
    node_runtime: str | None = None,
    cookie_browser: str = COOKIE_BROWSER,
) -> list[str]:
    return _build_playlist_command(
        yt_dlp, url, node_runtime, cookie_browser=cookie_browser
    )


def build_episode_metadata_command(
    yt_dlp: str,
    url: str,
    node_runtime: str | None = None,
    cookie_browser: str = COOKIE_BROWSER,
) -> list[str]:
    command = [
        yt_dlp,
        "--no-warnings",
        "--dump-single-json",
        "--skip-download",
        "--no-write-comments",
        "--no-playlist",
    ]
    if is_http_url(url):
        command.extend(["--cookies-from-browser", cookie_browser])
    if is_youtube_url(url) and _yt_dlp_supports_js_runtimes(yt_dlp):
        runtime = f"node:{node_runtime}" if node_runtime else "node"
        command.extend(["--js-runtimes", runtime])
    command.append(url)
    return command


def _run_ytdlp_with_browser_fallback(
    command: list[str],
    *,
    preferred_browser: str | None = None,
    on_browser_success: Callable[[str], None] | None = None,
    **run_options: object,
) -> subprocess.CompletedProcess:
    try:
        cookie_index = command.index("--cookies-from-browser")
    except ValueError:
        return subprocess.run(command, **run_options)

    requested_browser = command[cookie_index + 1]
    requested_browser_name = _cookie_browser_name(requested_browser)
    cached_browser = LAST_SUCCESSFUL_COOKIE_BROWSER
    cached_browser_name = (
        _cookie_browser_name(cached_browser) if cached_browser is not None else None
    )
    if preferred_browser is not None:
        first_browser = (
            requested_browser
            if requested_browser_name == _cookie_browser_name(preferred_browser)
            else preferred_browser
        )
    elif cached_browser is not None:
        first_browser = (
            requested_browser
            if requested_browser_name == cached_browser_name
            else cached_browser
        )
    else:
        first_browser = requested_browser

    browser_sources = [first_browser]
    seen_browser_names = {_cookie_browser_name(first_browser)}
    for browser in YTDLP_COOKIE_BROWSER_ORDER:
        browser_name = _cookie_browser_name(browser)
        if browser_name in seen_browser_names:
            continue
        browser_sources.append(
            requested_browser if browser_name == requested_browser_name else browser
        )
        seen_browser_names.add(browser_name)
    if requested_browser_name not in seen_browser_names:
        browser_sources.append(requested_browser)

    first_result = None
    for browser in browser_sources:
        attempt = command.copy()
        attempt[cookie_index + 1] = browser
        result = subprocess.run(attempt, **run_options)
        if first_result is None:
            first_result = result
        if result.returncode == 0:
            _cache_last_successful_cookie_browser(browser)
            if on_browser_success is not None:
                on_browser_success(browser)
            return result
        if (
            cached_browser_name is not None
            and _cookie_browser_name(browser) == cached_browser_name
        ):
            _cache_last_successful_cookie_browser(
                None, expected_browser=cached_browser_name
            )
            cached_browser_name = None
    assert first_result is not None
    return first_result


def _youtube_playback_cookie_browser(
    yt_dlp: str, url: str, node_runtime: str | None
) -> str | None:
    command = build_video_info_command(yt_dlp, url, node_runtime)
    run_options = {
        "capture_output": True,
        "check": False,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 45,
    }
    selected_browser: str | None = None

    def remember_browser(browser: str) -> None:
        nonlocal selected_browser
        selected_browser = browser

    result = _run_ytdlp_with_browser_fallback(
        command,
        on_browser_success=remember_browser,
        **run_options,
    )
    if result.returncode == 0:
        return selected_browser

    cookie_index = command.index("--cookies-from-browser")
    without_cookies = command[:cookie_index] + command[cookie_index + 2 :]
    result = subprocess.run(without_cookies, **run_options)
    if result.returncode == 0:
        return None
    raise RuntimeError(
        result.stderr.strip()
        or "yt-dlp could not resolve the YouTube video with available browser cookies."
    )


@dataclass(frozen=True)
class VideoComment:
    text: str
    like_count: int
    author: str | None
    reply_count: int = 0
    created_at: int = 0


@dataclass(frozen=True)
class BilibiliCommentSource:
    url: str
    video_id: str
    archive_aid: str | None
    referer: str


@dataclass(frozen=True)
class VideoInfo:
    title: str
    details: tuple[str, ...]
    comments: tuple[VideoComment, ...] = ()
    comment_source: BilibiliCommentSource | None = field(
        default=None, compare=False, repr=False
    )


@dataclass(frozen=True)
class PlaylistEpisode:
    title: str
    target: str
    duration_seconds: int | None = None


def _write_mpv_playlist(
    path: Path, episodes: tuple[PlaylistEpisode, ...]
) -> None:
    lines = ["#EXTM3U"]
    for episode in episodes:
        duration = episode.duration_seconds
        title = " ".join(episode.title.split())
        formatted_duration = _format_duration(duration)
        if formatted_duration:
            title = f"{title} ({formatted_duration})"
        lines.extend(
            (
                f"#EXTINF:{duration if duration is not None else -1},{title}",
                episode.target,
            )
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _suggest_playlist_filename(
    episodes: tuple[PlaylistEpisode, ...], source_path: Path | None = None
) -> str:
    source_stem = source_path.stem if source_path is not None else ""
    if source_stem.casefold() in {"playlist", "new playlist", "episodes", "list"}:
        source_stem = ""
    if source_stem:
        name = source_stem
    elif episodes:
        first_title = " ".join(episodes[0].title.split()) or "Saved playlist"
        count_suffix = f" - {len(episodes)} episodes" if len(episodes) > 1 else ""
        name = f"{first_title}{count_suffix}"
    else:
        name = "Saved playlist"

    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "-", name)
    name = re.sub(r"\s+", " ", name).strip(" .")[:100].rstrip(" .")
    if not name:
        name = "Saved playlist"
    if name.upper() in {"CON", "PRN", "AUX", "NUL"} or re.fullmatch(
        r"(?:COM|LPT)[1-9]", name, re.IGNORECASE
    ):
        name = f"_{name}"
    return f"{name}.m3u8"


def _write_local_m3u_playlist(
    path: Path, episodes: tuple[PlaylistEpisode, ...]
) -> None:
    if not episodes:
        raise ValueError("Cannot save an empty playlist.")
    lines = ["#EXTM3U"]
    for episode in episodes:
        if "\n" in episode.target or "\r" in episode.target:
            raise ValueError("Playlist targets cannot contain line breaks.")
        title = " ".join(episode.title.split()) or "Untitled"
        duration = episode.duration_seconds
        if duration is None or duration < 0:
            duration = -1
        lines.extend((f"#EXTINF:{duration},{title}", episode.target))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def format_video_info(
    title: str | None,
    width: object,
    height: object,
    duration: object,
    additional_details: tuple[str, ...] = (),
    comments: tuple[VideoComment, ...] = (),
) -> VideoInfo:
    display_title = title.strip() if isinstance(title, str) else ""
    display_title = display_title or "Unknown"
    summary = []

    try:
        video_width = int(width)
        video_height = int(height)
    except (TypeError, ValueError, OverflowError):
        pass
    else:
        if video_width > 0 and video_height > 0:
            summary.append(f"{video_width} × {video_height}")

    duration_text = _format_duration(duration)
    if duration_text is not None:
        summary.append(duration_text)

    details = ([" · ".join(summary)] if summary else []) + list(additional_details)
    return VideoInfo(display_title, tuple(details), comments)


def _duration_seconds(value: object) -> int | None:
    try:
        seconds = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if seconds >= 0 else None


def _format_duration(value: object) -> str | None:
    seconds = _duration_seconds(value)
    if seconds is None:
        return None
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return (
        f"{hours}:{minutes:02}:{seconds:02}"
        if hours
        else f"{minutes}:{seconds:02}"
    )


def _hls_duration_seconds(url: str) -> int | None:
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        return None
    if not path.endswith((".m3u", ".m3u8")):
        return None
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(request, timeout=HLS_METADATA_TIMEOUT) as response:
            manifest = response.read().decode("utf-8-sig", errors="replace")
    except (OSError, ValueError):
        return None
    if "#EXT-X-ENDLIST" not in manifest.upper():
        return None

    durations = []
    for line in manifest.splitlines():
        line = line.strip()
        if not line.upper().startswith("#EXTINF:"):
            continue
        raw_duration = line[len("#EXTINF:") :].partition(",")[0].strip()
        try:
            duration = float(raw_duration)
        except ValueError:
            return None
        if not math.isfinite(duration) or duration < 0:
            return None
        durations.append(duration)
    total_duration = sum(durations)
    if not durations or not math.isfinite(total_duration):
        return None
    return int(round(total_duration))


def _playlist_episode_label(index: int, episode: PlaylistEpisode) -> str:
    label = f"{index}. {episode.title}"
    duration = _format_duration(episode.duration_seconds)
    return f"{label}  {duration}" if duration else label


def _episode_dropdown_height(episode_count: int) -> int:
    if episode_count <= 0:
        return 1
    return min(episode_count, EPISODE_DROPDOWN_MAX_ROWS)


def _bilibili_ugc_season_episodes(
    video_data: dict[str, object],
) -> tuple[PlaylistEpisode, ...] | None:
    season = video_data.get("ugc_season")
    sections = season.get("sections") if isinstance(season, dict) else None
    if not isinstance(sections, list):
        return None

    episodes = []
    seen_targets = set()
    for section in sections:
        section_episodes = section.get("episodes") if isinstance(section, dict) else None
        if not isinstance(section_episodes, list):
            continue
        for item in section_episodes:
            if not isinstance(item, dict):
                continue
            bvid = item.get("bvid")
            aid = item.get("aid")
            if isinstance(bvid, str) and re.fullmatch(
                r"BV[A-Za-z0-9]+", bvid.strip(), re.IGNORECASE
            ):
                video_id = bvid.strip()
            elif isinstance(aid, (int, str)) and str(aid).isdecimal():
                video_id = f"av{aid}"
            else:
                continue
            target = f"https://www.bilibili.com/video/{video_id}"
            if target.casefold() in seen_targets:
                continue
            seen_targets.add(target.casefold())

            arc = item.get("arc") if isinstance(item.get("arc"), dict) else {}
            page = item.get("page") if isinstance(item.get("page"), dict) else {}
            title = item.get("title") or arc.get("title") or page.get("part")
            if not isinstance(title, str) or not title.strip():
                title = f"Episode {len(episodes) + 1}"
            duration = arc.get("duration") or page.get("duration")
            episodes.append(
                PlaylistEpisode(
                    title.strip(), target, _duration_seconds(duration)
                )
            )
    return tuple(episodes) if episodes else None


def _playlist_start_index(
    url: str, episodes: tuple[PlaylistEpisode, ...]
) -> int:
    try:
        parsed_url = urlsplit(url)
    except ValueError:
        return 0
    video_match = re.fullmatch(
        r"/video/(BV[A-Za-z0-9]+|av\d+)/?", parsed_url.path, re.IGNORECASE
    )
    if video_match is None:
        return 0
    video_id = video_match.group(1).casefold()
    requested_page = parse_qs(parsed_url.query).get("p", [None])[0]
    first_match = None
    for index, episode in enumerate(episodes):
        try:
            episode_url = urlsplit(episode.target)
        except ValueError:
            continue
        episode_match = re.fullmatch(
            r"/video/(BV[A-Za-z0-9]+|av\d+)/?", episode_url.path, re.IGNORECASE
        )
        if episode_match is None or episode_match.group(1).casefold() != video_id:
            continue
        if first_match is None:
            first_match = index
        if requested_page is None:
            return index
        episode_page = parse_qs(episode_url.query).get("p", [None])[0]
        if episode_page == requested_page:
            return index
    return first_match if first_match is not None else 0


def _fetch_bilibili_video_episodes(
    url: str,
) -> tuple[PlaylistEpisode, ...] | None:
    try:
        parsed_url = urlsplit(url)
    except ValueError:
        return None
    host = (parsed_url.hostname or "").lower().rstrip(".")
    if host != "bilibili.com" and not host.endswith(".bilibili.com"):
        return None
    video_match = re.fullmatch(
        r"/video/(BV[A-Za-z0-9]+|av\d+)/?", parsed_url.path, re.IGNORECASE
    )
    if video_match is None:
        return None

    video_id = video_match.group(1)
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.bilibili.com/",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with urlopen(request, timeout=BILIBILI_VIDEO_METADATA_TIMEOUT) as response:
            page = response.read()
            content_encoding = response.headers.get("Content-Encoding", "").lower()
        if content_encoding == "gzip":
            page = gzip.decompress(page)
        html = page.decode("utf-8-sig", errors="replace")
        state_marker = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
        if state_marker is None:
            return None
        state, _ = json.JSONDecoder().raw_decode(html[state_marker.end() :])
    except (OSError, EOFError, ValueError, zlib.error):
        return None

    video_data = state.get("videoData") if isinstance(state, dict) else None
    if isinstance(video_data, dict):
        season_episodes = _bilibili_ugc_season_episodes(video_data)
        if season_episodes:
            return season_episodes
    pages = video_data.get("pages") if isinstance(video_data, dict) else None
    if not isinstance(pages, list) or not pages:
        return None

    episodes = []
    for index, page_data in enumerate(pages, start=1):
        if not isinstance(page_data, dict):
            continue
        raw_page_number = page_data.get("page")
        page_number = (
            raw_page_number
            if isinstance(raw_page_number, int) and raw_page_number > 0
            else index
        )
        title = page_data.get("part")
        if not isinstance(title, str) or not title.strip():
            title = f"Episode {page_number}"
        episodes.append(
            PlaylistEpisode(
                title.strip(),
                f"https://www.bilibili.com/video/{video_id}?{urlencode({'p': page_number})}",
                _duration_seconds(page_data.get("duration")),
            )
        )
    return tuple(episodes) if episodes else None




def _metadata_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text or None


def _bilibili_api_data(
    endpoint: str,
    query: dict[str, str | int],
    referer: str,
    allow_login_required: bool = False,
) -> dict[str, object] | None:
    query_string = urlencode(query)
    request_url = f"{endpoint}?{query_string}" if query_string else endpoint
    request = Request(
        request_url,
        headers={"Referer": referer, "User-Agent": "Mozilla/5.0"},
    )
    try:
        with urlopen(request, timeout=BILIBILI_COMMENT_TIMEOUT) as response:
            payload = json.load(response)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    code = payload.get("code")
    if code not in (None, 0, "0") and not (allow_login_required and code == -101):
        return None
    data = payload.get("data")
    return data if isinstance(data, dict) else None




def _bilibili_wbi_mixin_key(referer: str) -> str | None:
    wbi_data = _bilibili_api_data(
        "https://api.bilibili.com/x/web-interface/nav",
        {},
        referer,
        allow_login_required=True,
    )
    wbi_img = wbi_data.get("wbi_img") if wbi_data else None
    if not isinstance(wbi_img, dict):
        return None
    img_url = wbi_img.get("img_url")
    sub_url = wbi_img.get("sub_url")
    if not isinstance(img_url, str) or not isinstance(sub_url, str):
        return None
    img_name = urlsplit(img_url).path.rsplit("/", 1)[-1].split(".", 1)[0]
    sub_name = urlsplit(sub_url).path.rsplit("/", 1)[-1].split(".", 1)[0]
    original_key = img_name + sub_name
    if len(original_key) <= max(BILIBILI_WBI_MIXIN_KEY_ORDER):
        return None
    return "".join(original_key[index] for index in BILIBILI_WBI_MIXIN_KEY_ORDER)[:32]


def _bilibili_wbi_query(
    query: dict[str, str | int], mixin_key: str
) -> dict[str, str]:
    parameters = {key: str(value) for key, value in query.items()}
    parameters["wts"] = str(int(time.time()))
    canonical_query = re.sub(r"[!'()*]", "", urlencode(sorted(parameters.items())))
    parameters["w_rid"] = hashlib.md5(
        (canonical_query + mixin_key).encode("utf-8")
    ).hexdigest()
    return parameters


def _bilibili_wbi_api_data(
    endpoint: str,
    query: dict[str, str | int],
    referer: str,
    mixin_key: str,
) -> dict[str, object] | None:
    return _bilibili_api_data(endpoint, _bilibili_wbi_query(query, mixin_key), referer)



def _bilibili_archive_aid(metadata: dict[str, object]) -> str | None:
    archive_ids = metadata.get("_old_archive_ids")
    if not isinstance(archive_ids, list):
        return None
    for archive_id in archive_ids:
        if not isinstance(archive_id, str):
            continue
        match = re.fullmatch(
            r"bilibili\s+(\d+)(?:_part\d+)?", archive_id, re.IGNORECASE
        )
        if match:
            return match.group(1)
    return None


def _bilibili_comment_source(
    url: str, metadata: dict[str, object]
) -> BilibiliCommentSource | None:
    video_id = _metadata_text(metadata.get("id"))
    if video_id is None:
        return None
    return BilibiliCommentSource(
        url,
        video_id,
        _bilibili_archive_aid(metadata),
        _metadata_text(metadata.get("webpage_url")) or url,
    )


def _fetch_bilibili_comments(
    url: str, metadata: dict[str, object]
) -> list[dict[str, object]]:
    video_id = _metadata_text(metadata.get("id"))
    if video_id is None:
        return []
    try:
        parsed_url = urlsplit(url)
    except ValueError:
        return []

    host = (parsed_url.hostname or "").lower().rstrip(".")
    referer = _metadata_text(metadata.get("webpage_url")) or url
    is_bilibili_tv = host == "bilibili.tv" or host.endswith(".bilibili.tv")
    comments: list[dict[str, object]] = []

    def append_replies(replies: list[object]) -> None:
        pending = list(reversed(replies))
        while pending and len(comments) < VIDEO_COMMENT_DISPLAY_LIMIT:
            reply = pending.pop()
            if not isinstance(reply, dict):
                continue
            content = reply.get("content")
            text = content.get("message") if isinstance(content, dict) else None
            if isinstance(text, str) and text.strip():
                member = reply.get("member")
                like_count = reply.get("like_count")
                if like_count is None:
                    like_count = reply.get("like")
                reply_count = reply.get("rcount")
                if reply_count is None:
                    reply_count = reply.get("count")
                comments.append(
                    {
                        "text": text,
                        "like_count": like_count,
                        "reply_count": reply_count,
                        "timestamp": reply.get("ctime"),
                        "author": (
                            member.get("name" if is_bilibili_tv else "uname")
                            if isinstance(member, dict)
                            else None
                        ),
                    }
                )
            children = reply.get("replies")
            if isinstance(children, list):
                remaining = VIDEO_COMMENT_DISPLAY_LIMIT - len(comments)
                pending.extend(reversed(children[:remaining]))

    page_count = (
        VIDEO_COMMENT_DISPLAY_LIMIT + BILIBILI_COMMENT_PAGE_SIZE - 1
    ) // BILIBILI_COMMENT_PAGE_SIZE
    if is_bilibili_tv:
        endpoint = "https://api.bilibili.tv/reply/web/root"
        video_type = 3 if "/play/" in parsed_url.path.lower() else 1
        for page in range(page_count):
            query = {
                "platform": "web",
                "pn": page,
                "ps": BILIBILI_COMMENT_PAGE_SIZE,
                "oid": video_id,
                "type": video_type,
                "sort_type": 1,
            }
            page_data = _bilibili_api_data(endpoint, query, referer)
            replies = page_data.get("replies") if page_data else None
            if not isinstance(replies, list) or not replies:
                break
            append_replies(replies)
            if len(comments) >= VIDEO_COMMENT_DISPLAY_LIMIT:
                break
        return comments

    video_id = re.sub(r"_p\d+$", "", video_id)
    video_query = (
        {"aid": video_id[2:]}
        if video_id.lower().startswith("av") and video_id[2:].isdigit()
        else {"bvid": video_id}
    )
    aid = _bilibili_archive_aid(metadata)
    if aid is None:
        video_data = _bilibili_api_data(
            "https://api.bilibili.com/x/web-interface/view", video_query, referer
        )
        aid = video_data.get("aid") if video_data else None
    if aid is None:
        return []

    def fetch_legacy_comments() -> list[dict[str, object]]:
        legacy_endpoint = "https://api.bilibili.com/x/v2/reply"
        for page in range(1, page_count + 1):
            query = {
                "pn": page,
                "ps": BILIBILI_COMMENT_PAGE_SIZE,
                "oid": aid,
                "type": 1,
                "jsonp": "jsonp",
                "sort": 2,
            }
            page_data = _bilibili_api_data(legacy_endpoint, query, referer)
            replies = page_data.get("replies") if page_data else None
            if not isinstance(replies, list) or not replies:
                break
            append_replies(replies)
            if len(comments) >= VIDEO_COMMENT_DISPLAY_LIMIT:
                break
        return comments

    endpoint = "https://api.bilibili.com/x/v2/reply/wbi/main"
    mixin_key = _bilibili_wbi_mixin_key(referer)
    if mixin_key is None:
        return fetch_legacy_comments()
    offset = ""
    for _ in range(page_count):
        query = {
            "oid": aid,
            "type": 1,
            "mode": 3,
            "pagination_str": json.dumps({"offset": offset}, separators=(",", ":")),
            "plat": 1,
            "seek_rpid": "",
            "web_location": 1315873,
            "ps": BILIBILI_COMMENT_PAGE_SIZE,
        }
        page_data = _bilibili_wbi_api_data(endpoint, query, referer, mixin_key)
        replies = page_data.get("replies") if page_data else None
        if not isinstance(replies, list) or not replies:
            break
        append_replies(replies)
        if len(comments) >= VIDEO_COMMENT_DISPLAY_LIMIT:
            break
        cursor = page_data.get("cursor") if page_data else None
        if not isinstance(cursor, dict) or cursor.get("is_end") is True:
            break
        pagination_reply = cursor.get("pagination_reply")
        next_offset = (
            pagination_reply.get("next_offset")
            if isinstance(pagination_reply, dict)
            else None
        )
        if not isinstance(next_offset, str) or not next_offset or next_offset == offset:
            break
        offset = next_offset

    return comments if comments else fetch_legacy_comments()


def _fetch_bilibili_comments_from_source(
    source: BilibiliCommentSource,
) -> list[dict[str, object]]:
    metadata: dict[str, object] = {
        "id": source.video_id,
        "webpage_url": source.referer,
    }
    if source.archive_aid is not None:
        metadata["_old_archive_ids"] = [f"bilibili {source.archive_aid}"]
    return _fetch_bilibili_comments(source.url, metadata)


def _comment_count(value: object) -> int:
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0

def _format_comment_posted_at(timestamp: int) -> str | None:
    if timestamp <= 0:
        return None
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(timestamp))
    except (OSError, OverflowError, ValueError):
        return None


def _comment_details_line(comment: VideoComment) -> str:
    details = []
    posted_at = _format_comment_posted_at(comment.created_at)
    if posted_at:
        details.append(posted_at)
    if comment.reply_count > 0:
        details.append(f"💬 {comment.reply_count:,}")
    if comment.like_count > 0:
        details.append(f"♥ {comment.like_count:,}")
    return " · ".join(details)


def _format_comment_display(comment: VideoComment) -> str:
    details = _comment_details_line(comment)
    header = " · ".join(part for part in (comment.author, details) if part)
    return (
        f"{header}\n" if header else ""
    ) + f"{comment.text}\n\n"


def _ytdlp_comments(metadata: dict[str, object]) -> tuple[VideoComment, ...]:
    raw_comments = metadata.get("comments")
    if not isinstance(raw_comments, list):
        return ()

    comments = []
    for item in raw_comments:
        if not isinstance(item, dict):
            continue
        text = _metadata_text(item.get("text"))
        if text is None:
            continue
        comments.append(
            VideoComment(
                text,
                _comment_count(item.get("like_count")),
                _metadata_text(item.get("author")),
                _comment_count(item.get("reply_count")),
                _comment_count(item.get("timestamp")),
            )
        )

    comments.sort(
        key=lambda comment: (
            comment.reply_count,
            comment.like_count,
            comment.created_at,
        ),
        reverse=True,
    )
    return tuple(comments[:VIDEO_COMMENT_DISPLAY_LIMIT])



def _format_file_size(value: object) -> str | None:
    try:
        size = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not 0 <= size < 1e18:
        return None
    if size < 1000:
        return f"{int(size):,} B"
    for unit in ("KB", "MB", "GB", "TB"):
        size /= 1000
        if size < 1000 or unit == "TB":
            return f"{size:.1f} {unit}"
    return None


def _format_frame_rate(value: object) -> str | None:
    try:
        if isinstance(value, str) and "/" in value:
            numerator, denominator = value.split("/", 1)
            frames_per_second = float(numerator) / float(denominator)
        else:
            frames_per_second = float(value)
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    if not 0 < frames_per_second < 10000:
        return None
    return f"{frames_per_second:g} fps"


def _format_metric_rate(value: object, divisor: float = 1) -> str | None:
    try:
        rate = float(value) / divisor
    except (TypeError, ValueError, ZeroDivisionError, OverflowError):
        return None
    if not 0 < rate < 1e9:
        return None
    return f"{rate:,.0f} kb/s"


def _format_count(value: object, label: str) -> str | None:
    try:
        count = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if count < 0:
        return None
    return f"{count:,} {label}"


def _format_upload_date(value: object) -> str | None:
    date = _metadata_text(value)
    if date and len(date) == 8 and date.isdigit():
        return f"{date[:4]}-{date[4:6]}-{date[6:]}"
    return date


def _ytdlp_detail_lines(
    metadata: dict[str, object],
    video_format: dict[str, object] | None,
    audio_format: dict[str, object] | None,
    selected_formats: list[dict[str, object]],
) -> tuple[str, ...]:
    details = []
    format_id = _metadata_text(metadata.get("format_id"))
    if format_id is None:
        format_ids = [
            _metadata_text(selected.get("format_id"))
            for selected in (video_format, audio_format)
            if selected is not None
        ]
        format_id = "+".join(item for item in format_ids if item) or None

    format_line = [f"Format {format_id}"] if format_id else []
    format_note = _metadata_text(metadata.get("format_note"))
    if format_note and format_note != format_id:
        format_line.append(format_note)
    elif not format_note:
        format_text = _metadata_text(metadata.get("format"))
        if format_text and format_text != format_id and len(format_text) <= 80:
            format_line.append(format_text)
    extension = _metadata_text(
        metadata.get("ext") or (video_format or {}).get("ext")
    )
    if extension:
        format_line.append(extension.upper())
    frame_rate = _format_frame_rate(
        metadata.get("fps") or (video_format or {}).get("fps")
    )
    if frame_rate:
        format_line.append(frame_rate)
    if format_line:
        details.append(" · ".join(format_line))

    video_codec = _metadata_text(metadata.get("vcodec"))
    if video_codec in (None, "none"):
        video_codec = _metadata_text((video_format or {}).get("vcodec"))
    audio_codec = _metadata_text(metadata.get("acodec"))
    if audio_codec in (None, "none"):
        audio_codec = _metadata_text((audio_format or {}).get("acodec"))
    codec_line = [codec for codec in (video_codec, audio_codec) if codec]
    file_size = metadata.get("filesize")
    if file_size is None:
        file_size = metadata.get("filesize_approx")
    if file_size is None:
        sizes = [
            selected.get("filesize") or selected.get("filesize_approx")
            for selected in selected_formats
        ]
        known_sizes = [size for size in sizes if size is not None]
        if known_sizes:
            try:
                file_size = sum(float(size) for size in known_sizes)
            except (TypeError, ValueError, OverflowError):
                file_size = None
    size_text = _format_file_size(file_size)
    if size_text:
        codec_line.append(size_text)
    bitrate = _format_metric_rate(metadata.get("tbr"))
    if bitrate:
        codec_line.append(bitrate)
    if codec_line:
        details.append(" · ".join(codec_line))

    is_bilibili = is_bilibili_url(
        _metadata_text(metadata.get("webpage_url")) or ""
    )
    if not is_bilibili:
        uploader = _metadata_text(metadata.get("uploader")) or _metadata_text(
            metadata.get("channel")
        )
        creator_line = [uploader] if uploader else []
        upload_date = _format_upload_date(
            metadata.get("upload_date") or metadata.get("release_date")
        )
        if upload_date:
            creator_line.append(upload_date)
        metrics = [
            _format_count(metadata.get("view_count"), "views"),
            _format_count(metadata.get("like_count"), "likes"),
            _format_count(metadata.get("comment_count"), "comments"),
        ]
        creator_line.extend(metric for metric in metrics if metric)
        if creator_line:
            details.append(" · ".join(creator_line))

    categories = metadata.get("categories")
    if isinstance(categories, list):
        category_names = [name for item in categories if (name := _metadata_text(item))]
        if category_names:
            details.append("Categories: " + " · ".join(category_names))
    tags = metadata.get("tags")
    if isinstance(tags, list):
        tag_names = [name for item in tags if (name := _metadata_text(item))]
        if tag_names:
            extra_count = max(0, len(tag_names) - 8)
            visible_tags = " · ".join(tag_names[:8])
            if extra_count:
                visible_tags += f" · +{extra_count} more"
            details.append("Tags: " + visible_tags)
    description = _metadata_text(metadata.get("description"))
    if description:
        if len(description) > 320:
            description = description[:317].rsplit(" ", 1)[0] + "…"
        details.append(description)
    if metadata.get("live_status") == "is_live":
        details.insert(0, "LIVE")
    elif metadata.get("live_status") == "is_upcoming":
        details.insert(0, "Upcoming live stream")
    return tuple(details)


def video_info_from_ytdlp(metadata: dict[str, object]) -> VideoInfo:
    raw_formats = metadata.get("requested_formats") or metadata.get("formats")
    selected_formats = (
        [item for item in raw_formats if isinstance(item, dict)]
        if isinstance(raw_formats, list)
        else []
    )
    video_formats = [
        item for item in selected_formats if item.get("vcodec") != "none"
    ]
    video_format = max(
        video_formats,
        key=lambda item: int(item.get("height") or 0),
        default=None,
    )
    audio_format = next(
        (
            item
            for item in selected_formats
            if item.get("vcodec") == "none" and item.get("acodec") != "none"
        ),
        None,
    )
    if video_format is None and metadata.get("vcodec") == "none":
        raise ValueError("No video stream found.")
    if video_format is None and metadata.get("vcodec") not in (None, "none"):
        video_format = metadata
    width = metadata.get("width") or (video_format or {}).get("width")
    height = metadata.get("height") or (video_format or {}).get("height")
    return format_video_info(
        _metadata_text(metadata.get("title")),
        width,
        height,
        metadata.get("duration"),
        _ytdlp_detail_lines(
            metadata, video_format, audio_format, selected_formats
        ),
        _ytdlp_comments(metadata),
    )


def video_info_from_ffprobe(
    metadata: dict[str, object], fallback_title: str
) -> VideoInfo:
    streams = metadata.get("streams")
    video_stream = {}
    audio_stream = {}
    if isinstance(streams, list):
        video_stream = next(
            (
                stream
                for stream in streams
                if isinstance(stream, dict) and stream.get("codec_type") == "video"
            ),
            {},
        )
        audio_stream = next(
            (
                stream
                for stream in streams
                if isinstance(stream, dict) and stream.get("codec_type") == "audio"
            ),
            {},
        )
    if not video_stream:
        raise ValueError("No video stream found.")

    media_format = metadata.get("format")
    if not isinstance(media_format, dict):
        media_format = {}
    tags = media_format.get("tags")
    title = tags.get("title") if isinstance(tags, dict) else None
    display_title = (
        title if isinstance(title, str) and title.strip() else fallback_title
    )
    details = []

    format_details = []
    container = _metadata_text(media_format.get("format_name"))
    if container:
        format_details.append(container.split(",", 1)[0].upper())
    frame_rate = _format_frame_rate(
        video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate")
    )
    if frame_rate:
        format_details.append(frame_rate)
    if format_details:
        details.append(" · ".join(format_details))
    codecs = [
        codec
        for codec in (
            _metadata_text(video_stream.get("codec_name")),
            _metadata_text(audio_stream.get("codec_name")),
        )
        if codec
    ]
    file_size = _format_file_size(media_format.get("size"))
    if file_size:
        codecs.append(file_size)
    bitrate = _format_metric_rate(media_format.get("bit_rate"), divisor=1000)
    if bitrate:
        codecs.append(bitrate)
    if codecs:
        details.append(" · ".join(codecs))

    return format_video_info(
        display_title,
        video_stream.get("width"),
        video_stream.get("height"),
        media_format.get("duration"),
        tuple(details),
    )


def fetch_url_video_info(
    yt_dlp: str, url: str, node_runtime: str | None = None
) -> VideoInfo:
    result = _run_ytdlp_with_browser_fallback(
        build_video_info_command(yt_dlp, url, node_runtime),
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    if result.returncode:
        raise RuntimeError(
            result.stderr.strip() or "yt-dlp could not read video information."
        )
    metadata = json.loads(result.stdout)
    entries = metadata.get("entries") if isinstance(metadata, dict) else None
    if isinstance(entries, list):
        video_entry = next(
            (entry for entry in entries if isinstance(entry, dict)), None
        )
        if video_entry is None:
            raise ValueError("No video found in the playlist.")
        metadata = video_entry
    if not isinstance(metadata, dict):
        raise ValueError("yt-dlp returned invalid video information.")
    comment_source = None
    if is_bilibili_url(url):
        metadata["webpage_url"] = (
            _metadata_text(metadata.get("webpage_url")) or url
        )
        comment_source = _bilibili_comment_source(url, metadata)
        metadata.pop("comments", None)
    info = video_info_from_ytdlp(metadata)
    if comment_source is None:
        return info
    return VideoInfo(info.title, info.details, info.comments, comment_source)


def fetch_youtube_video_comments(
    yt_dlp: str, url: str, node_runtime: str | None = None
) -> tuple[VideoComment, ...]:
    result = _run_ytdlp_with_browser_fallback(
        build_video_info_command(
            yt_dlp, url, node_runtime, include_comments=True
        ),
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=YOUTUBE_COMMENT_FETCH_TIMEOUT,
    )
    if result.returncode:
        raise RuntimeError(
            result.stderr.strip() or "yt-dlp could not read video comments."
        )
    metadata = json.loads(result.stdout)
    entries = metadata.get("entries") if isinstance(metadata, dict) else None
    if isinstance(entries, list):
        metadata = next(
            (entry for entry in entries if isinstance(entry, dict)), {}
        )
    if not isinstance(metadata, dict):
        return ()
    return _ytdlp_comments(metadata)


def _load_video_info(
    request_id: int,
    loader: Callable[[], VideoInfo],
    url: str | None,
    comments_loader: Callable[[], tuple[VideoComment, ...]] | None,
    results: queue.Queue[tuple[int, VideoInfo | None, str | None]],
) -> None:
    try:
        info = loader()
    except Exception as error:
        results.put((request_id, None, _video_info_error_message(url, error)))
        return
    results.put((request_id, info, None))
    if comments_loader is None and info.comment_source is None:
        return
    try:
        if comments_loader is not None:
            comments = comments_loader()
        elif info.comment_source is not None:
            raw_comments = _fetch_bilibili_comments_from_source(info.comment_source)
            comments = _ytdlp_comments({"comments": raw_comments})
        else:
            return
    except Exception:
        return
    if comments:
        results.put((request_id, VideoInfo(info.title, info.details, comments), None))


def _fetch_playlist_episodes(
    yt_dlp: str,
    url: str,
    node_runtime: str | None = None,
    playlist_items: tuple[int, int] | None = None,
) -> tuple[PlaylistEpisode, ...] | None:
    result = _run_ytdlp_with_browser_fallback(
        _build_playlist_command(yt_dlp, url, node_runtime, playlist_items),
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "yt-dlp could not read the playlist.")
    metadata = json.loads(result.stdout)
    if not isinstance(metadata, dict):
        raise ValueError("yt-dlp returned invalid playlist information.")
    entries = metadata.get("entries")
    if not isinstance(entries, list):
        return None

    episodes = []
    for index, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict):
            continue
        availability = entry.get("availability")
        if isinstance(availability, str) and availability.lower() in {
            "needs_auth",
            "unavailable",
        }:
            continue
        episode_url = None
        for key in ("webpage_url", "original_url", "url"):
            candidate = entry.get(key)
            if isinstance(candidate, str) and is_http_url(candidate):
                episode_url = candidate
                break
        identifier = entry.get("id")
        if episode_url is None and isinstance(identifier, str):
            if is_youtube_url(url):
                episode_url = (
                    f"https://www.youtube.com/watch?{urlencode({'v': identifier})}"
                )
            elif is_bilibili_url(url):
                video_id = identifier
                if video_id.isdecimal():
                    video_id = f"av{video_id}"
                if video_id.lower().startswith("bv") and video_id[2:].isalnum():
                    episode_url = f"https://www.bilibili.com/video/{video_id}"
                elif video_id.lower().startswith("av") and video_id[2:].isdecimal():
                    episode_url = f"https://www.bilibili.com/video/{video_id}"
        if episode_url is None:
            continue
        title = entry.get("title")
        if not isinstance(title, str) or not title.strip():
            title = str(identifier) if identifier else f"Episode {index}"
        episodes.append(
            PlaylistEpisode(
                title.strip(), episode_url, _duration_seconds(entry.get("duration"))
            )
        )
    return tuple(episodes)


def fetch_playlist_episodes(
    yt_dlp: str, url: str, node_runtime: str | None = None
) -> tuple[PlaylistEpisode, ...] | None:
    bilibili_episodes = _fetch_bilibili_video_episodes(url)
    if bilibili_episodes is not None:
        return bilibili_episodes
    return _fetch_playlist_episodes(yt_dlp, url, node_runtime)


def _playlist_episode_at_position(
    episodes: tuple[PlaylistEpisode, ...], position: object
) -> PlaylistEpisode | None:
    if type(position) is not int or not 0 <= position < len(episodes):
        return None
    return episodes[position]


def read_local_playlist_episodes(
    playlist_file: Path,
) -> tuple[PlaylistEpisode, ...] | None:
    if playlist_file.suffix.lower() not in {".m3u", ".m3u8"}:
        return None
    lines = playlist_file.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    first_line = next((line.strip() for line in lines if line.strip()), "")
    if first_line.upper() != "#EXTM3U":
        return None

    episodes = []
    pending_title: str | None = None
    pending_duration: int | None = None
    for line in lines:
        line = line.strip()
        if line.upper().startswith("#EXTINF:"):
            raw_duration, separator, title = line[len("#EXTINF:") :].partition(",")
            pending_title = title.strip() if separator else None
            pending_title = pending_title or None
            pending_duration = (
                _duration_seconds(raw_duration) if separator else None
            )
            continue
        if not line or line.startswith("#") or pending_title is None:
            continue
        if is_http_url(line):
            target = line
        elif "://" in line:
            pending_title = None
            pending_duration = None
            continue
        else:
            target_path = Path(line).expanduser()
            if not target_path.is_absolute():
                target_path = playlist_file.resolve().parent / target_path
            target = str(target_path.resolve())
        episodes.append(PlaylistEpisode(pending_title, target, pending_duration))
        pending_title = None
        pending_duration = None
    return tuple(episodes) if episodes else None



def fetch_episode_metadata(
    yt_dlp: str | None, episode: PlaylistEpisode, node_runtime: str | None = None
) -> PlaylistEpisode:
    if not is_http_url(episode.target):
        return episode
    hls_duration = _hls_duration_seconds(episode.target)
    if hls_duration is not None:
        return PlaylistEpisode(episode.title, episode.target, hls_duration)
    if yt_dlp is None:
        return episode
    result = _run_ytdlp_with_browser_fallback(
        build_episode_metadata_command(yt_dlp, episode.target, node_runtime),
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if result.returncode:
        return episode
    metadata = json.loads(result.stdout)
    if not isinstance(metadata, dict):
        return episode
    entries = metadata.get("entries")
    if isinstance(entries, list):
        metadata = next((entry for entry in entries if isinstance(entry, dict)), {})
    if not isinstance(metadata, dict):
        return episode

    title = episode.title
    metadata_title = metadata.get("title")
    if isinstance(metadata_title, str) and metadata_title.strip():
        path = Path(urlsplit(episode.target).path)
        generic_titles = {
            path.name.casefold(),
            path.stem.casefold(),
            path.parent.name.casefold(),
            "remote clip",
        }
        if metadata_title.strip().casefold() not in generic_titles:
            title = metadata_title.strip()
    duration = _duration_seconds(metadata.get("duration"))
    if duration is None:
        duration = episode.duration_seconds
    return PlaylistEpisode(title, episode.target, duration)


def resolve_ffprobe_tool() -> str:
    try:
        ffmpeg = resolve_tool(
            None, "DLPPLAYER_FFMPEG", FFMPEG_DEFAULT, "ffmpeg", allow_directory=True
        )
    except FileNotFoundError:
        ffprobe = shutil.which("ffprobe")
        if ffprobe:
            return ffprobe
        raise

    ffmpeg_path = Path(ffmpeg)
    executable_name = "ffprobe.exe" if os.name == "nt" else "ffprobe"
    if ffmpeg_path.is_dir():
        sibling = ffmpeg_path / executable_name
    else:
        sibling = ffmpeg_path.with_name(executable_name)
    if sibling.is_file():
        return str(sibling)
    ffprobe = shutil.which("ffprobe")
    if ffprobe:
        return ffprobe
    raise FileNotFoundError("ffprobe was not found next to ffmpeg or on PATH.")


def fetch_local_video_info(ffprobe: str, media_file: Path) -> VideoInfo:
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration,format_name,size,bit_rate:"
            "format_tags=title:"
            "stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,bit_rate",
            "-of",
            "json",
            str(media_file),
        ],
        capture_output=True,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "ffprobe could not read video information.")
    metadata = json.loads(result.stdout)
    if not isinstance(metadata, dict):
        raise ValueError("ffprobe returned invalid video information.")
    return video_info_from_ffprobe(metadata, media_file.stem)


def download(args: argparse.Namespace) -> int:
    if not is_http_url(args.url):
        print("Error: URL must use HTTP or HTTPS.", file=sys.stderr)
        return 2

    try:
        yt_dlp = resolve_tool(args.yt_dlp, "DLPPLAYER_YTDLP", YTDLP_DEFAULT, "yt-dlp")
        node_runtime = None
        if is_youtube_url(args.url):
            node_runtime = resolve_tool(
                args.node, "DLPPLAYER_NODE", NODE_DEFAULT, "node"
            )
        ffmpeg = resolve_tool(
            args.ffmpeg, "DLPPLAYER_FFMPEG", FFMPEG_DEFAULT, "ffmpeg", allow_directory=True
        )
        args.output_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="dlpplayer-") as temporary_directory:
            result_file = str(Path(temporary_directory) / "downloaded-path.txt")
            command = build_download_command(
                yt_dlp,
                ffmpeg,
                args.output_dir,
                args.url,
                args.cookie_profile,
                not args.no_cookies,
                result_file,
                args.video_format,
                node_runtime,
                args.cookie_browser or COOKIE_BROWSER,
            )
            result = _run_ytdlp_with_browser_fallback(
                command,
                preferred_browser=args.cookie_browser,
                check=False,
            )
            if result.returncode:
                return result.returncode

            if args.play:
                result_path = Path(result_file)
                if not result_path.is_file():
                    print("Error: yt-dlp completed but did not report the downloaded file.", file=sys.stderr)
                    return 1
                downloaded_file = Path(result_path.read_text(encoding="utf-8").strip())
                if not downloaded_file.is_file():
                    print(f"Error: downloaded file was not found: {downloaded_file}", file=sys.stderr)
                    return 1
                return _open_mpv_media(downloaded_file, args.mpv)

        return 0
    except (FileNotFoundError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


def play(args: argparse.Namespace) -> int:
    media_file = Path(args.file).expanduser()
    if not media_file.is_file():
        print(f"Error: media file was not found: {media_file}", file=sys.stderr)
        return 2
    try:
        return _open_mpv_media(media_file, args.mpv)
    except (FileNotFoundError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


def launch_gui(_args: argparse.Namespace | None = None) -> int:
    initial_sources: tuple[str, ...] = ()
    raw_initial_sources = getattr(_args, "open_sources", None)
    if raw_initial_sources:
        try:
            initial_sources = _normalize_open_sources(raw_initial_sources)
        except ValueError as error:
            print(f"Error: {error}", file=sys.stderr)
            return 2
    rpc_requests: queue.Queue[_RpcOpenRequest] = queue.Queue()
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk

        from tkinterdnd2 import DND_ALL, TkinterDnD
    except ImportError as error:
        print(
            "The drag-and-drop GUI needs its dependencies. Install them with "
            "`python -m pip install -r requirements.txt`.",
            file=sys.stderr,
        )
        print(f"Error: {error}", file=sys.stderr)
        return 1

    address, family = rpc_endpoint()
    rpc_listener = None
    try:
        rpc_listener = Listener(address=address, family=family)
        if family == "AF_UNIX":
            os.chmod(address, 0o600)
    except OSError as error:
        if rpc_listener is not None:
            rpc_listener.close()
        try:
            _send_rpc_request({"method": "ping"})
        except (EOFError, OSError, ValueError):
            print(f"Error: could not start DLPPlayer RPC server: {error}", file=sys.stderr)
            return 1
        if initial_sources:
            response = _send_rpc_request(
                {"method": "open", "sources": list(initial_sources)}
            )
            if not response["ok"]:
                print(
                    f"Error: {response.get('error', 'DLPPlayer rejected the request.')}",
                    file=sys.stderr,
                )
                return 1
        return 0

    threading.Thread(
        target=_serve_rpc,
        args=(rpc_listener, rpc_requests),
        daemon=True,
    ).start()

    root = TkinterDnD.Tk()

    playlist_tempdir = tempfile.TemporaryDirectory(prefix="dlpplayer-mpv-")
    playlist_manifest_path = Path(playlist_tempdir.name) / "playlist.m3u"
    root.title("DLPPlayer — Drop a video, playlist, or link")
    window_width = 600
    screen_width = root.winfo_screenwidth()
    window_margin = 20
    window_x = max(0, screen_width - window_width - window_margin)
    root.geometry(
        f"{window_width}x{IDLE_WINDOW_MIN_HEIGHT}+{window_x}+{window_margin}"
    )
    root.minsize(460, IDLE_WINDOW_MIN_HEIGHT)

    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)

    def add_button_tooltip(button: ttk.Button, text: str) -> None:
        tooltip: tk.Toplevel | None = None
        pending_id: str | None = None

        def show_tooltip() -> None:
            nonlocal pending_id, tooltip
            pending_id = None
            if not button.winfo_exists() or not button.winfo_ismapped():
                return
            tooltip = tk.Toplevel(root)
            tooltip.wm_overrideredirect(True)
            border = ttk.Frame(
                tooltip,
                borderwidth=1,
                relief="solid",
                padding=(6, 3),
            )
            border.pack()
            ttk.Label(border, text=text).pack()
            tooltip.update_idletasks()
            x = min(
                button.winfo_rootx(),
                button.winfo_screenwidth() - tooltip.winfo_width(),
            )
            y = button.winfo_rooty() + button.winfo_height() + 4
            tooltip.wm_geometry(f"+{max(0, x)}+{y}")

        def schedule_tooltip(_event: object) -> None:
            nonlocal pending_id
            if pending_id is None and tooltip is None:
                pending_id = button.after(500, show_tooltip)

        def hide_tooltip(_event: object) -> None:
            nonlocal pending_id, tooltip
            if pending_id is not None:
                try:
                    button.after_cancel(pending_id)
                except tk.TclError:
                    pass
                pending_id = None
            if tooltip is not None:
                try:
                    tooltip.destroy()
                except tk.TclError:
                    pass
                tooltip = None

        button.bind("<Enter>", schedule_tooltip, add="+")
        button.bind("<Leave>", hide_tooltip, add="+")
        button.bind("<FocusIn>", schedule_tooltip, add="+")
        button.bind("<FocusOut>", hide_tooltip, add="+")
        button.bind("<ButtonPress>", hide_tooltip, add="+")


    drop_area = tk.Label(
        frame,
        text="Drop local video, playlist, or URL anywhere in this window",
        relief="groove",
        borderwidth=2,
        font=("Segoe UI", 11),
        height=2,
    )
    drop_area.pack(fill="x", pady=(0, 10))

    url_row = ttk.Frame(frame)
    url_row.pack(fill="x")
    url_entry = ttk.Entry(url_row)
    url_entry.pack(side="left", fill="x", expand=True)
    stop_button = ttk.Button(url_row, text="■", state="disabled", width=0)
    add_button_tooltip(stop_button, "Stop playback")
    stop_button.pack(side="right", padx=(8, 0))
    play_button = ttk.Button(url_row, text="▶", width=0)
    add_button_tooltip(play_button, "Play the entered URL or local media path")
    play_button.pack(side="right")

    episode_row = ttk.Frame(frame)
    ttk.Label(episode_row, text="Episode:").pack(side="left", padx=(0, 8))
    episode_selection = tk.StringVar(value="")
    episode_combo = ttk.Combobox(
        episode_row,
        textvariable=episode_selection,
        state="readonly",
        height=12,
    )
    episode_combo.pack(side="left", fill="x", expand=True)
    save_playlist_button = ttk.Button(
        episode_row,
        text="💾",
        state="disabled",
        width=0,
        padding=(4, 2),
    )
    save_playlist_button.pack(side="right", padx=(12, 0))
    add_button_tooltip(save_playlist_button, "Save the loaded playlist as an M3U file")

    info_frame = ttk.LabelFrame(frame, text="Video information", padding=8)
    video_issue = tk.StringVar(value="")
    info_label_style = ttk.Style(root)
    info_background = (
        info_label_style.lookup("TLabel", "background")
        or root.cget("background")
    )
    info_foreground = info_label_style.lookup("TLabel", "foreground") or "black"
    info_font = info_label_style.lookup("TLabel", "font") or "TkDefaultFont"
    video_title_text = tk.Text(
        info_frame,
        height=1,
        wrap="word",
        font=("Segoe UI", 20, "bold"),
        relief="flat",
        borderwidth=0,
        highlightthickness=0,
        padx=0,
        pady=0,
        background=info_background,
        foreground=info_foreground,
        state="disabled",
        takefocus=True,
    )
    video_title_text.pack(fill="x", pady=(0, 6))
    video_details_text = tk.Text(
        info_frame,
        height=1,
        wrap="word",
        font=info_font,
        relief="flat",
        borderwidth=0,
        highlightthickness=0,
        padx=0,
        pady=0,
        background=info_background,
        foreground=info_foreground,
        state="disabled",
        takefocus=True,
    )
    video_details_text.pack(fill="x", pady=(6, 0))
    video_issue_label = ttk.Label(
        info_frame,
        textvariable=video_issue,
        wraplength=520,
        justify="left",
    )
    comments_frame = ttk.LabelFrame(info_frame, text="Popular comments", padding=4)
    comments_text = scrolledtext.ScrolledText(
        comments_frame,
        height=20,
        wrap="word",
        font=("Segoe UI", 11),
        state="disabled",
    )
    comments_text.pack(fill="both", expand=True)
    comments_text.tag_configure(
        "comment_like",
        foreground="#d32f2f",
        font=("Segoe UI Symbol", 14),
    )
    metadata_results: queue.Queue[
        tuple[int, VideoInfo | None, str | None]
    ] = queue.Queue()
    metadata_request = 0
    youtube_playback_results: queue.Queue[
        tuple[int, str, str, str | None, str | None]
    ] = queue.Queue()
    youtube_playback_request = 0
    youtube_playback_message: str | None = None
    playlist_results: queue.Queue[
        tuple[int, str, tuple[PlaylistEpisode, ...] | None, str | None]
    ] = queue.Queue()
    playlist_request = 0
    radio_mix_results: queue.Queue[
        tuple[int, int, tuple[PlaylistEpisode, ...] | None, str | None]
    ] = queue.Queue()
    radio_mix_request = 0
    radio_mix_url: str | None = None
    radio_mix_next_start = 1
    radio_mix_loading = False
    radio_mix_active = False
    radio_mix_yt_dlp: str | None = None
    radio_mix_node_runtime: str | None = None
    episode_metadata_results: queue.Queue[
        tuple[int, int, PlaylistEpisode]
    ] = queue.Queue()
    pending_playlist_url: str | None = None
    playlist_playing_url: str | None = None
    loaded_playlist_url: str | None = None
    loaded_playlist_path: Path | None = None
    playlist_episodes: tuple[PlaylistEpisode, ...] = ()

    def display_comments(comments: tuple[VideoComment, ...]) -> None:
        comments_text.configure(state="normal")
        comments_text.delete("1.0", tk.END)
        for comment in comments:
            display = _format_comment_display(comment)
            start = comments_text.index("end-1c")
            comments_text.insert("end-1c", display)
            if comment.like_count > 0:
                header_end = display.index("\n")
                heart_start = display.index("♥", 0, header_end)
                comments_text.tag_add(
                    "comment_like",
                    f"{start}+{heart_start}c",
                    f"{start}+{heart_start + len('♥')}c",
                )
        comments_text.configure(state="disabled")
        if comments:
            comments_frame.pack(fill="x", pady=(8, 0))
        else:
            comments_frame.pack_forget()

    def set_selectable_text(widget: tk.Text, value: str) -> None:
        widget.configure(state="normal", height=1)
        widget.delete("1.0", tk.END)
        if value:
            widget.insert("1.0", value)
        widget.configure(state="disabled")

    def fit_selectable_text(widget: tk.Text) -> None:
        if not widget.winfo_ismapped() or widget.winfo_width() <= 1:
            return
        display_lines = widget.count("1.0", "end-1c", "displaylines")
        height = max(1, display_lines[0] if display_lines else 1)
        if int(widget.cget("height")) != height:
            widget.configure(height=height)
            root.after_idle(fit_window_height)

    video_title_text.bind(
        "<Configure>",
        lambda _event: fit_selectable_text(video_title_text),
    )
    video_details_text.bind(
        "<Configure>",
        lambda _event: fit_selectable_text(video_details_text),
    )
    video_title_text.bind(
        "<Map>",
        lambda _event: fit_selectable_text(video_title_text),
    )
    video_details_text.bind(
        "<Map>",
        lambda _event: fit_selectable_text(video_details_text),
    )


    def fit_window_height() -> None:
        root.update_idletasks()
        height = max(root.winfo_reqheight(), IDLE_WINDOW_MIN_HEIGHT)
        root.geometry(f"{root.winfo_width()}x{height}")

    def clear_playlist_selection() -> None:
        nonlocal playlist_request, pending_playlist_url
        nonlocal loaded_playlist_url, loaded_playlist_path, playlist_episodes
        nonlocal playlist_playing_url, radio_mix_request, radio_mix_url
        nonlocal radio_mix_loading, radio_mix_active
        playlist_request += 1
        radio_mix_request += 1
        radio_mix_url = None
        radio_mix_loading = False
        radio_mix_active = False
        pending_playlist_url = None
        playlist_playing_url = None
        loaded_playlist_url = None
        loaded_playlist_path = None
        playlist_episodes = ()
        episode_combo.configure(values=())
        episode_combo.set("")
        episode_row.pack_forget()
        save_playlist_button.configure(state="disabled")
        play_button.configure(state="normal")
        stop_button.configure(
            state="normal" if current_player is not None else "disabled"
        )
        fit_window_height()

    def show_playlist_episodes(episodes: tuple[PlaylistEpisode, ...]) -> None:
        nonlocal playlist_episodes
        playlist_episodes = episodes
        if not episodes:
            save_playlist_button.configure(state="disabled")
            status.set("No playable episodes were found in this playlist.")
            return
        save_playlist_button.configure(state="normal")
        episode_combo.configure(
            height=_episode_dropdown_height(len(episodes)),
            values=tuple(
                _playlist_episode_label(index, episode)
                for index, episode in enumerate(episodes, start=1)
            ),
        )
        episode_combo.current(0)
        episode_row.pack(after=url_row, fill="x", pady=(8, 0))
        fit_window_height()
        status.set(f"Found {len(episodes)} episodes. Playing from episode 1.")

    def save_current_playlist() -> None:
        if not playlist_episodes:
            status.set("No playlist is loaded to save.")
            return
        initial_name = _suggest_playlist_filename(
            playlist_episodes, loaded_playlist_path
        )
        options = {
            "parent": root,
            "title": "Save playlist",
            "initialfile": initial_name,
            "defaultextension": ".m3u8",
            "filetypes": (("M3U playlists", "*.m3u8 *.m3u"), ("All files", "*.*")),
        }
        if loaded_playlist_path is not None:
            options["initialdir"] = str(loaded_playlist_path.parent)
        destination = filedialog.asksaveasfilename(**options)
        if not destination:
            return
        playlist_path = Path(destination)
        try:
            _write_local_m3u_playlist(playlist_path, playlist_episodes)
        except (OSError, ValueError) as error:
            status.set(f"Could not save playlist: {error}")
            messagebox.showerror("Could not save playlist", str(error), parent=root)
            return
        status.set(f"Saved {len(playlist_episodes)} episodes to {playlist_path}.")

    save_playlist_button.configure(command=save_current_playlist)

    def request_episode_metadata(
        episodes: tuple[PlaylistEpisode, ...], request_id: int
    ) -> None:
        targets = tuple(
            (index, episode)
            for index, episode in enumerate(episodes)
            if is_http_url(episode.target)
        )
        if not targets:
            return
        try:
            yt_dlp = resolve_tool(None, "DLPPLAYER_YTDLP", YTDLP_DEFAULT, "yt-dlp")
        except FileNotFoundError:
            yt_dlp = None
        node_runtime = None
        if yt_dlp is not None and any(
            is_youtube_url(episode.target) for _, episode in targets
        ):
            try:
                node_runtime = resolve_tool(
                    None, "DLPPLAYER_NODE", NODE_DEFAULT, "node"
                )
            except FileNotFoundError:
                pass

        pending = queue.Queue()
        for item in targets:
            pending.put(item)

        def enrich_episodes() -> None:
            while True:
                try:
                    index, episode = pending.get_nowait()
                except queue.Empty:
                    return
                try:
                    updated_episode = fetch_episode_metadata(
                        yt_dlp, episode, node_runtime
                    )
                except Exception:
                    continue
                if updated_episode != episode:
                    episode_metadata_results.put(
                        (request_id, index, updated_episode)
                    )

        for _ in range(min(4, len(targets))):
            threading.Thread(target=enrich_episodes, daemon=True).start()

    def clear_video_info() -> None:
        nonlocal metadata_request
        metadata_request += 1
        info_frame.pack_forget()
        set_selectable_text(video_title_text, "")
        set_selectable_text(video_details_text, "")
        video_issue.set("")
        display_comments(())
        fit_window_height()

    def request_video_info(
        loader: Callable[[], VideoInfo],
        url: str | None = None,
        comments_loader: Callable[[], tuple[VideoComment, ...]] | None = None,
    ) -> None:
        nonlocal metadata_request
        metadata_request += 1
        request_id = metadata_request
        threading.Thread(
            target=_load_video_info,
            args=(request_id, loader, url, comments_loader, metadata_results),
            daemon=True,
        ).start()

    def request_playlist_episode_info(
        episode: PlaylistEpisode,
        yt_dlp: str | None = None,
        node_runtime: str | None = None,
    ) -> None:
        if is_http_url(episode.target):
            try:
                if yt_dlp is None:
                    yt_dlp = resolve_tool(
                        None, "DLPPLAYER_YTDLP", YTDLP_DEFAULT, "yt-dlp"
                    )
                if is_youtube_url(episode.target) and node_runtime is None:
                    try:
                        node_runtime = resolve_tool(
                            None, "DLPPLAYER_NODE", NODE_DEFAULT, "node"
                        )
                    except FileNotFoundError:
                        pass
            except FileNotFoundError:
                return
            comments_loader = (
                (
                    lambda: fetch_youtube_video_comments(
                        yt_dlp, episode.target, node_runtime
                    )
                )
                if is_youtube_url(episode.target)
                else None
            )
            request_video_info(
                lambda: fetch_url_video_info(yt_dlp, episode.target, node_runtime),
                episode.target,
                comments_loader,
            )
            return

        first_file = Path(episode.target).resolve()
        request_video_info(
            lambda: fetch_local_video_info(resolve_ffprobe_tool(), first_file)
        )

    def poll_video_info() -> None:
        while True:
            try:
                request_id, info, error_message = metadata_results.get_nowait()
            except queue.Empty:
                break
            if request_id != metadata_request:
                continue
            if info is None:
                if error_message is None:
                    continue
                set_selectable_text(video_title_text, "")
                set_selectable_text(video_details_text, "")
                video_title_text.pack_forget()
                video_details_text.pack_forget()
                video_issue.set(error_message)
                if not video_issue_label.winfo_manager():
                    video_issue_label.pack(fill="x", pady=(6, 0))
                display_comments(())
            else:
                set_selectable_text(video_title_text, info.title)
                set_selectable_text(video_details_text, "\n".join(info.details))
                video_issue.set("")
                video_issue_label.pack_forget()
                if not video_title_text.winfo_manager():
                    video_title_text.pack(fill="x", pady=(0, 6))
                if not video_details_text.winfo_manager():
                    video_details_text.pack(fill="x", pady=(6, 0))
                display_comments(info.comments)
            info_frame.pack(before=status_row, fill="x", pady=(10, 0))
            if info is not None:
                root.update_idletasks()
                fit_selectable_text(video_title_text)
                fit_selectable_text(video_details_text)
            fit_window_height()
        root.after(100, poll_video_info)

    root.after(100, poll_video_info)
    status = tk.StringVar(value="Ready.")
    current_player: subprocess.Popen | None = None
    current_player_ipc_server: str | None = _mpv_ipc_server_path()
    active_playing_episodes: tuple[PlaylistEpisode, ...] = ()
    active_playlist_position: int | None = None
    active_playlist_offset = 0
    startup_retry_generation = 0

    def cancel_startup_retry() -> None:
        nonlocal startup_retry_generation
        startup_retry_generation += 1

    def cancel_pending_youtube_playback() -> None:
        nonlocal youtube_playback_request, youtube_playback_message
        youtube_playback_request += 1
        youtube_playback_message = None

    def watch_mpv_startup(server: str, command: list[object]) -> None:
        generation = startup_retry_generation
        player = current_player

        def is_current() -> bool:
            return (
                generation == startup_retry_generation
                and current_player_ipc_server == server
                and current_player is player
                and (player is None or player.poll() is None)
            )

        _schedule_mpv_startup_retry(
            root.after,
            server,
            command,
            is_current,
        )

    def stop_current_player() -> None:
        nonlocal current_player, current_player_ipc_server
        player = current_player
        current_player = None
        current_player_ipc_server = None
        if player is not None and player.poll() is None:
            try:
                player.terminate()
            except OSError:
                pass
        stop_button.configure(state="disabled")

    def stop_playback() -> None:
        nonlocal radio_mix_request, radio_mix_url, radio_mix_loading, radio_mix_active
        cancel_startup_retry()
        cancel_pending_youtube_playback()
        had_playback = current_player is not None or radio_mix_active
        radio_mix_request += 1
        radio_mix_url = None
        radio_mix_loading = False
        radio_mix_active = False
        stopped = False
        if (
            current_player_ipc_server is not None
            and (current_player is None or current_player.poll() is None)
        ):
            stopped = _send_mpv_ipc_command_retry(
                current_player_ipc_server, ["stop"]
            )
        had_playback = had_playback or stopped
        if not stopped and current_player is not None and current_player.poll() is None:
            play_button.configure(state="normal")
            stop_button.configure(state="normal")
            set_playback_lamp("playing")
            status.set("Could not reach MPV; it was left open. Try Stop again.")
            return
        if not stopped:
            stop_current_player()
        play_button.configure(state="normal")
        stop_button.configure(state="disabled")
        if had_playback:
            set_playback_lamp(
                "stopped" if current_player is not None or stopped else None
            )
            clear_video_info()
            status.set(
                "Playback stopped; MPV remains open."
                if stopped
                else "Playback stopped."
            )
            if stopped and current_player is None:
                root.after(2000, check_player, None)

    def set_playback_lamp(state: str | None) -> None:
        available = state is not None
        playing = state in ("playing", "paused")
        transport_state = "normal" if available and playing else "disabled"
        for button in (
            rewind_button,
            play_pause_button,
            forward_button,
            scale_50_button,
            scale_100_button,
            scale_150_button,
            fullscreen_button,
            speed_1_button,
            speed_125_button,
            speed_150_button,
            speed_200_button,
            mute_button,
            volume_down_button,
            volume_up_button,
        ):
            button.configure(state=transport_state)
        transport_stop_button.configure(
            state="normal" if available and (playing or radio_mix_active) else "disabled"
        )

    def update_play_pause_label(server: str | None) -> None:
        paused = server is not None and _mpv_property_value(server, "pause") is True
        play_pause_button.configure(text="▶" if paused else "⏸")

    def track_active_playlist(
        episodes: tuple[PlaylistEpisode, ...],
        position: int = 0,
        offset: int = 0,
        request_info: bool = True,
    ) -> None:
        nonlocal active_playing_episodes, active_playlist_position
        nonlocal active_playlist_offset
        active_playing_episodes = episodes
        active_playlist_offset = offset
        active_playlist_position = (
            position if _playlist_episode_at_position(episodes, position) else None
        )
        if request_info and active_playlist_position is not None:
            request_playlist_episode_info(episodes[active_playlist_position])

    def update_current_episode_info() -> None:
        nonlocal active_playlist_position
        if current_player_ipc_server is None or not active_playing_episodes:
            return
        position = _mpv_property_value(current_player_ipc_server, "playlist-pos")
        episode = _playlist_episode_at_position(active_playing_episodes, position)
        if episode is None or position == active_playlist_position:
            return
        active_playlist_position = position
        display_position = active_playlist_offset + position
        if 0 <= display_position < len(playlist_episodes):
            episode_combo.current(display_position)
        request_playlist_episode_info(episode)

    def check_player(player: subprocess.Popen | None) -> None:
        nonlocal current_player, current_player_ipc_server, radio_mix_active
        if player is not current_player:
            return
        if player is None:
            update_current_episode_info()
            ipc_server = current_player_ipc_server
            playback_status = (
                _mpv_status_text(
                    ipc_server, video_title_text.get("1.0", "end-1c").strip()
                )
                if ipc_server is not None
                else None
            )
            if playback_status is not None:
                lamp_state = _mpv_lamp_state(playback_status)
                idle = lamp_state == "stopped"
                set_playback_lamp(lamp_state)
                stop_button.configure(state="disabled" if idle else "normal")
                play_button.configure(state="normal")
                if not idle:
                    update_play_pause_label(ipc_server)
                status.set(
                    _preferred_playback_status(
                        "Checking URL for playlist episodes..."
                        if idle and pending_playlist_url is not None
                        else playback_status,
                        youtube_playback_message,
                    )
                )
                root.after(2000, check_player, None)
                return
            if (
                ipc_server is not None
                and _mpv_property_value(ipc_server, "pid") is not None
            ):
                # MPV is alive but has no playback status yet.
                set_playback_lamp(None)
                stop_button.configure(state="disabled")
                play_button.configure(state="normal")
                root.after(2000, check_player, None)
                return
            current_player_ipc_server = None
            radio_mix_active = False
            set_playback_lamp("stopped")
            clear_video_info()
            stop_button.configure(state="disabled")
            play_button.configure(state="normal")
            status.set(
                _preferred_playback_status("mpv closed.", youtube_playback_message)
            )
            return
        if player.poll() is None:
            update_current_episode_info()
            playback_status = (
                _mpv_status_text(
                    current_player_ipc_server,
                    video_title_text.get("1.0", "end-1c").strip(),
                )
                if current_player_ipc_server is not None
                else None
            )
            lamp_state = _mpv_lamp_state(playback_status)
            idle = lamp_state == "stopped"
            set_playback_lamp(lamp_state)
            stop_button.configure(
                state="normal" if radio_mix_active else ("disabled" if idle else "normal")
            )
            play_button.configure(state="normal")
            if not idle:
                update_play_pause_label(current_player_ipc_server)
            if youtube_playback_message is not None:
                status.set(youtube_playback_message)
            elif idle and pending_playlist_url is not None:
                status.set("Checking URL for playlist episodes...")
            elif radio_mix_active and idle:
                status.set("Mix batch finished; loading the next batch...")
                request_radio_mix_batch(radio_mix_next_start)
            elif radio_mix_active:
                status.set(
                    f"YouTube radio mix | {playback_status}"
                    if playback_status is not None
                    else "YouTube radio mix is playing. Use Stop to end it."
                )
            else:
                status.set(
                    playback_status or "MPV is running; waiting for playback status..."
                )
            root.after(2000, check_player, player)
            return

        current_player = None
        current_player_ipc_server = None
        set_playback_lamp("stopped")
        clear_video_info()
        if radio_mix_active and player.returncode == 0:
            status.set("Mix batch finished; loading the next batch...")
            request_radio_mix_batch(radio_mix_next_start)
            return
        if radio_mix_active:
            radio_mix_active = False
        stop_button.configure(state="disabled")
        play_button.configure(state="normal")
        if player.returncode == 0:
            status.set("mpv finished playback.")
        else:
            status.set(
                f"mpv exited with code {player.returncode}; check its window for details."
            )

    def start_playback(
        url: str,
        display_url: str,
        prepared_cookie_browser: str | None = None,
        browser_prepared: bool = False,
    ) -> bool:
        nonlocal current_player, current_player_ipc_server, playlist_playing_url
        nonlocal youtube_playback_message
        cancel_startup_retry()
        if not browser_prepared:
            cancel_pending_youtube_playback()
        playlist_playing_url = None
        set_playback_lamp(None)
        clear_video_info()
        if not is_http_url(url):
            status.set("Please use a valid HTTP(S) URL.")
            return False
        is_youtube = is_youtube_url(url)
        node_runtime = None
        try:
            yt_dlp = resolve_tool(
                None, "DLPPLAYER_YTDLP", YTDLP_DEFAULT, "yt-dlp"
            )
            if is_youtube:
                node_runtime = resolve_tool(
                    None, "DLPPLAYER_NODE", NODE_DEFAULT, "node"
                )
        except (FileNotFoundError, OSError) as error:
            status.set(f"Could not play URL: {error}")
            messagebox.showerror("Could not play URL", str(error), parent=root)
            return False
        if is_youtube:
            if _youtube_playlist_url(url) is None and not browser_prepared:
                request_id = youtube_playback_request
                youtube_playback_message = "Checking YouTube browser cookies..."
                status.set(youtube_playback_message)
                root.update_idletasks()

                def prepare_youtube_playback() -> None:
                    try:
                        browser = _youtube_playback_cookie_browser(
                            yt_dlp, url, node_runtime
                        )
                        error_message = None
                    except Exception as error:
                        browser = None
                        error_message = (
                            str(error)
                            or "yt-dlp could not resolve the YouTube video."
                        )
                    youtube_playback_results.put(
                        (request_id, url, display_url, browser, error_message)
                    )

                threading.Thread(
                    target=prepare_youtube_playback, daemon=True
                ).start()
                return True
        cookie_browser = (
            prepared_cookie_browser
            if browser_prepared
            else _usable_cookie_browser()
        )
        if (
            (current_player is None or current_player.poll() is None)
            and current_player_ipc_server is not None
        ):
            mpv_available = (
                _mpv_property_value(
                    current_player_ipc_server, "idle-active"
                )
                is not None
            )
            mpv_configured = mpv_available and _configure_mpv_for_url(
                current_player_ipc_server,
                yt_dlp,
                node_runtime,
                cookie_browser,
                bilibili_url=url if is_bilibili_url(url) else None,
            )
            if mpv_available and not mpv_configured:
                status.set(
                    "Could not configure the existing MPV for URL playback."
                )
                return False
            if mpv_configured and _load_mpv_content(
                current_player_ipc_server, ["loadfile", url, "replace"]
            ):
                watch_mpv_startup(
                    current_player_ipc_server, ["loadfile", url, "replace"]
                )
                stop_button.configure(state="normal")
                set_playback_lamp("playing")
                if _youtube_playlist_url(url) is None:
                    track_active_playlist(
                        (PlaylistEpisode("Video", url),), request_info=False
                    )
                    request_playlist_episode_info(PlaylistEpisode("Video", url))
                else:
                    track_active_playlist((), request_info=False)
                url_entry.delete(0, tk.END)
                url_entry.insert(0, display_url)
                status.set("MPV switched to the requested video.")
                if current_player is None:
                    root.after(2000, check_player, None)
                return True
        if current_player is not None and current_player.poll() is None:
            set_playback_lamp("playing")
            status.set("Could not reach the current MPV player; leaving it open.")
            return False
        stop_current_player()
        status.set("URL validated. Starting mpv...")
        root.update_idletasks()
        try:
            mpv = resolve_tool(None, "DLPPLAYER_MPV", MPV_DEFAULT, "mpv")
            if yt_dlp is None:
                yt_dlp = resolve_tool(
                    None, "DLPPLAYER_YTDLP", YTDLP_DEFAULT, "yt-dlp"
                )
            if is_youtube and node_runtime is None:
                node_runtime = resolve_tool(
                    None, "DLPPLAYER_NODE", NODE_DEFAULT, "node"
                )
            ipc_server = _mpv_ipc_server_path()
            command = build_mpv_url_command(
                mpv,
                yt_dlp,
                url,
                node_runtime,
                ipc_server=ipc_server,
                use_cookies=cookie_browser is not None,
                cookie_browser=cookie_browser or COOKIE_BROWSER,
            )
            player = subprocess.Popen(command)
        except (FileNotFoundError, OSError) as error:
            status.set(f"Could not start mpv: {error}")
            messagebox.showerror("Could not play URL", str(error), parent=root)
            return False
        current_player = player
        current_player_ipc_server = ipc_server
        watch_mpv_startup(ipc_server, ["loadfile", url, "replace"])
        stop_button.configure(state="normal")
        set_playback_lamp("playing" if player.poll() is None else "stopped")
        if _youtube_playlist_url(url) is None:
            track_active_playlist(
                (PlaylistEpisode("Video", url),), request_info=False
            )
            comments_loader = (
                (
                    lambda: fetch_youtube_video_comments(
                        yt_dlp, url, node_runtime
                    )
                )
                if is_youtube_url(url)
                else None
            )
            request_video_info(
                lambda: fetch_url_video_info(yt_dlp, url, node_runtime),
                url,
                comments_loader,
            )
        else:
            track_active_playlist((), request_info=False)
        url_entry.delete(0, tk.END)
        url_entry.insert(0, display_url)
        status.set("mpv started successfully; yt-dlp is resolving the stream.")
        root.after(2000, check_player, player)
        return True

    def poll_youtube_playback_results() -> None:
        nonlocal youtube_playback_message
        while True:
            try:
                request_id, url, display_url, browser, error_message = (
                    youtube_playback_results.get_nowait()
                )
            except queue.Empty:
                break
            if request_id != youtube_playback_request:
                continue
            youtube_playback_message = None
            if extract_http_url(url_entry.get()) != url:
                continue
            if error_message is not None:
                youtube_playback_message = f"Could not play URL: {error_message}"
                status.set(youtube_playback_message)
                continue
            start_playback(
                url,
                display_url,
                prepared_cookie_browser=browser,
                browser_prepared=True,
            )
        root.after(100, poll_youtube_playback_results)

    root.after(100, poll_youtube_playback_results)

    def start_playlist_playback(display_url: str, start_index: int = 0) -> None:
        nonlocal current_player, current_player_ipc_server, playlist_playing_url
        cancel_pending_youtube_playback()
        cancel_startup_retry()
        if not 0 <= start_index < len(playlist_episodes):
            status.set("Choose an episode from the list.")
            return
        episodes = playlist_episodes[start_index:]
        targets = tuple(episode.target for episode in episodes)
        first_episode = episodes[0]
        missing_path = next(
            (
                Path(target)
                for target in targets
                if not is_http_url(target) and not Path(target).is_file()
            ),
            None,
        )
        if missing_path is not None:
            status.set(f"Local media file was not found: {missing_path}")
            return

        has_youtube_targets = any(is_youtube_url(target) for target in targets)
        has_http_targets = any(is_http_url(target) for target in targets)
        yt_dlp = None
        node_runtime = None
        if has_http_targets:
            try:
                yt_dlp = resolve_tool(
                    None, "DLPPLAYER_YTDLP", YTDLP_DEFAULT, "yt-dlp"
                )
                if has_youtube_targets:
                    node_runtime = resolve_tool(
                        None, "DLPPLAYER_NODE", NODE_DEFAULT, "node"
                    )
            except (FileNotFoundError, OSError) as error:
                status.set(f"Could not play playlist: {error}")
                messagebox.showerror(
                    "Could not play playlist", str(error), parent=root
                )
                return

        if (
            (current_player is None or current_player.poll() is None)
            and current_player_ipc_server is not None
        ):
            mpv_configured = True
            if has_http_targets:
                mpv_available = (
                    _mpv_property_value(
                        current_player_ipc_server, "idle-active"
                    )
                    is not None
                )
                mpv_configured = mpv_available and _configure_mpv_for_url(
                    current_player_ipc_server,
                    yt_dlp,
                    node_runtime if has_youtube_targets else None,
                    _usable_cookie_browser(),
                    bilibili_url=next(
                        (target for target in targets if is_bilibili_url(target)),
                        None,
                    ),
                )
                if mpv_available and not mpv_configured:
                    status.set(
                        "Could not configure the existing MPV for URL playback."
                    )
                    return
            try:
                load_command = _build_mpv_load_command(
                    targets, playlist_manifest_path
                )
                if len(targets) > 1:
                    _write_mpv_playlist(playlist_manifest_path, episodes)
                jumped = mpv_configured and _load_mpv_content(
                    current_player_ipc_server, load_command
                )
            except OSError:
                jumped = False
            if jumped:
                if is_http_url(first_episode.target):
                    watch_mpv_startup(current_player_ipc_server, load_command)
                playlist_playing_url = (
                    display_url if is_http_url(display_url) else None
                )
                episode_combo.current(start_index)
                set_playback_lamp("playing")
                url_entry.delete(0, tk.END)
                url_entry.insert(0, display_url)
                clear_video_info()
                track_active_playlist(episodes, offset=start_index)
                if current_player is None:
                    root.after(2000, check_player, None)
                status.set(
                    f"MPV jumped to {first_episode.title}; "
                    f"{len(targets)} episodes queued."
                )
                return

        if current_player is not None and current_player.poll() is None:
            set_playback_lamp("playing")
            status.set("Could not switch episodes; the current MPV player was left open.")
            return
        stop_current_player()
        playlist_playing_url = None
        set_playback_lamp(None)
        clear_video_info()
        status.set("Starting playlist in mpv...")
        root.update_idletasks()
        try:
            mpv = resolve_tool(None, "DLPPLAYER_MPV", MPV_DEFAULT, "mpv")
            ipc_server = _mpv_ipc_server_path()
            if has_http_targets:
                if yt_dlp is None:
                    yt_dlp = resolve_tool(
                        None, "DLPPLAYER_YTDLP", YTDLP_DEFAULT, "yt-dlp"
                    )
                cookie_browser = _usable_cookie_browser()
                if len(targets) > 1:
                    _write_mpv_playlist(playlist_manifest_path, episodes)
                command = _build_mpv_source_command(
                    mpv,
                    yt_dlp,
                    targets,
                    node_runtime,
                    playlist_file=str(playlist_manifest_path),
                    ipc_server=ipc_server,
                    keep_open=True,
                    use_cookies=cookie_browser is not None,
                    cookie_browser=cookie_browser or COOKIE_BROWSER,
                )
            else:
                _write_mpv_playlist(playlist_manifest_path, episodes)
                command = [
                    mpv,
                    "--pause=no",
                    "--playlist-start=0",
                    f"--input-ipc-server={ipc_server}",
                    "--idle=yes",
                    "--force-window=yes",
                    f"--playlist={playlist_manifest_path}",
                ]
            player = subprocess.Popen(command)
        except (FileNotFoundError, OSError) as error:
            status.set(f"Could not start playlist: {error}")
            messagebox.showerror("Could not play playlist", str(error), parent=root)
            return

        current_player = player
        current_player_ipc_server = ipc_server
        if is_http_url(first_episode.target):
            watch_mpv_startup(
                ipc_server,
                _build_mpv_load_command(targets, playlist_manifest_path),
            )
        stop_button.configure(state="normal")
        playlist_playing_url = (
            display_url if is_http_url(display_url) else None
        )
        episode_combo.current(start_index)
        set_playback_lamp("playing" if player.poll() is None else "stopped")
        url_entry.delete(0, tk.END)
        url_entry.insert(0, display_url)
        track_active_playlist(episodes, offset=start_index, request_info=False)
        request_playlist_episode_info(first_episode, yt_dlp, node_runtime)
        status.set(
            f"mpv started; playing {first_episode.title}; "
            f"{len(targets)} episodes queued in order."
        )
        root.after(2000, check_player, player)

    def play_selected_episode(display_url: str) -> None:
        nonlocal radio_mix_request, radio_mix_url, radio_mix_loading, radio_mix_active
        episode_index = episode_combo.current()
        if not 0 <= episode_index < len(playlist_episodes):
            status.set("Choose an episode from the list.")
            return
        if radio_mix_active:
            radio_mix_request += 1
            radio_mix_url = None
            radio_mix_loading = False
            radio_mix_active = False
        start_playlist_playback(display_url, episode_index)

    def on_episode_selected(_event: object) -> None:
        display_url = loaded_playlist_url
        if display_url is None and loaded_playlist_path is not None:
            display_url = str(loaded_playlist_path)
        if display_url is not None:
            play_selected_episode(display_url)

    def request_radio_mix_batch(start: int) -> None:
        nonlocal radio_mix_loading
        if not radio_mix_active or radio_mix_url is None or radio_mix_loading:
            return
        radio_mix_loading = True
        request_id = radio_mix_request
        url = radio_mix_url
        yt_dlp = radio_mix_yt_dlp
        node_runtime = radio_mix_node_runtime

        def inspect_batch() -> None:
            try:
                if yt_dlp is None:
                    raise FileNotFoundError("yt-dlp was not found.")
                episodes = _fetch_playlist_episodes(
                    yt_dlp,
                    url,
                    node_runtime,
                    (start, start + RADIO_MIX_BATCH_SIZE - 1),
                )
                error_message = None
            except Exception as error:
                episodes = None
                error_message = str(error) or "yt-dlp could not read the mix."
            radio_mix_results.put((request_id, start, episodes, error_message))

        threading.Thread(target=inspect_batch, daemon=True).start()

    def start_radio_mix(url: str, yt_dlp: str, node_runtime: str | None) -> None:
        nonlocal radio_mix_request, radio_mix_url, radio_mix_next_start
        nonlocal radio_mix_loading, radio_mix_active, radio_mix_yt_dlp
        nonlocal radio_mix_node_runtime, pending_playlist_url
        radio_mix_request += 1
        radio_mix_url = url
        radio_mix_next_start = 1
        radio_mix_loading = False
        radio_mix_active = True
        radio_mix_yt_dlp = yt_dlp
        radio_mix_node_runtime = node_runtime
        pending_playlist_url = None
        play_button.configure(state="disabled")
        stop_button.configure(state="normal")
        status.set("Loading the first YouTube radio mix batch...")
        request_radio_mix_batch(1)


    def play_url(url: str) -> None:
        nonlocal pending_playlist_url, playlist_playing_url
        cancel_pending_youtube_playback()
        if not is_http_url(url):
            clear_playlist_selection()
            status.set("Please use a valid HTTP(S) URL.")
            return
        youtube_playlist = _youtube_playlist_url(url)
        playlist_id = (
            parse_qs(urlsplit(youtube_playlist).query).get("list", [""])[0]
            if youtube_playlist is not None
            else ""
        )
        is_radio_mix = playlist_id.startswith("RD")
        if is_radio_mix and radio_mix_active and radio_mix_url == url:
            return
        if not is_radio_mix and loaded_playlist_url == url and playlist_episodes:
            play_selected_episode(url)
            return
        if pending_playlist_url == url:
            return

        cancel_startup_retry()
        clear_playlist_selection()
        request_id = playlist_request
        pending_playlist_url = url
        set_playback_lamp(None)
        clear_video_info()
        url_entry.delete(0, tk.END)
        url_entry.insert(0, url)
        status.set("Checking URL for playlist episodes...")
        root.update_idletasks()
        if is_radio_mix:
            if _youtube_video_url(url) is None:
                pending_playlist_url = None
                status.set("This YouTube mix URL has no selected video to play.")
                return
            try:
                yt_dlp = resolve_tool(
                    None, "DLPPLAYER_YTDLP", YTDLP_DEFAULT, "yt-dlp"
                )
                node_runtime = resolve_tool(
                    None, "DLPPLAYER_NODE", NODE_DEFAULT, "node"
                )
            except FileNotFoundError as error:
                pending_playlist_url = None
                status.set(f"Could not inspect URL: {error}")
                messagebox.showerror("Could not inspect URL", str(error), parent=root)
                return
            start_radio_mix(url, yt_dlp, node_runtime)
            return
        if youtube_playlist is not None:
            if not start_playback(youtube_playlist, url):
                pending_playlist_url = None
                play_button.configure(state="normal")
                return
            playlist_playing_url = url
            status.set("mpv is playing the YouTube playlist while loading its episodes.")
        elif is_youtube_url(url):
            pending_playlist_url = None
            start_playback(url, url)
            return
        elif not _should_inspect_playlist_first(url):
            pending_playlist_url = None
            start_playback(url, url)
            return
        try:
            yt_dlp = resolve_tool(None, "DLPPLAYER_YTDLP", YTDLP_DEFAULT, "yt-dlp")
            node_runtime = None
            if is_youtube_url(url):
                node_runtime = resolve_tool(
                    None, "DLPPLAYER_NODE", NODE_DEFAULT, "node"
                )
        except FileNotFoundError as error:
            pending_playlist_url = None
            if playlist_playing_url == url:
                status.set("mpv started; episode details are unavailable.")
            else:
                status.set(f"Could not inspect URL: {error}")
                messagebox.showerror("Could not inspect URL", str(error), parent=root)
            return
        if playlist_playing_url != url:
            play_button.configure(state="disabled")

        def inspect_playlist() -> None:
            try:
                episodes = fetch_playlist_episodes(
                    yt_dlp, youtube_playlist or url, node_runtime
                )
                error_message = None
            except Exception as error:
                episodes = None
                error_message = str(error) or "yt-dlp could not inspect the URL."
            playlist_results.put((request_id, url, episodes, error_message))

        threading.Thread(target=inspect_playlist, daemon=True).start()



    def poll_playlist_results() -> None:
        nonlocal pending_playlist_url, loaded_playlist_url, playlist_playing_url
        nonlocal loaded_playlist_path, playlist_episodes
        while True:
            try:
                request_id, url, episodes, error_message = playlist_results.get_nowait()
            except queue.Empty:
                break
            if request_id != playlist_request:
                continue
            pending_playlist_url = None
            play_button.configure(state="normal")
            if extract_http_url(url_entry.get()) != url:
                clear_playlist_selection()
                status.set("URL changed. Press the play button to inspect it.")
                continue
            if error_message is not None:
                if playlist_playing_url == url:
                    status.set("Episode list unavailable; mpv playback was started.")
                else:
                    playback_url = _youtube_playlist_url(url) or url
                    if start_playback(playback_url, url):
                        playlist_playing_url = url
                continue
            if episodes is None or not episodes:
                if playlist_playing_url != url:
                    playback_url = _youtube_playlist_url(url) or url
                    if start_playback(playback_url, url):
                        playlist_playing_url = url
                elif not episodes:
                    status.set("No episode list was returned; mpv playback continues.")
                continue
            loaded_playlist_url = url
            loaded_playlist_path = None
            show_playlist_episodes(episodes)
            if playlist_playing_url != url:
                start_playlist_playback(url, _playlist_start_index(url, episodes))
            else:
                current_position = (
                    _mpv_property_value(current_player_ipc_server, "playlist-pos")
                    if current_player_ipc_server is not None
                    else None
                )
                if _playlist_episode_at_position(episodes, current_position) is None:
                    current_position = 0
                track_active_playlist(episodes, position=current_position)


        while True:
            try:
                request_id, index, episode = episode_metadata_results.get_nowait()
            except queue.Empty:
                break
            if request_id != playlist_request or loaded_playlist_path is None:
                continue
            if index >= len(playlist_episodes):
                continue
            if playlist_episodes[index].target != episode.target:
                continue
            selected_index = episode_combo.current()
            updated_episodes = list(playlist_episodes)
            updated_episodes[index] = episode
            playlist_episodes = tuple(updated_episodes)
            episode_combo.configure(
                values=tuple(
                    _playlist_episode_label(item_index, item)
                    for item_index, item in enumerate(playlist_episodes, start=1)
                )
            )
            if selected_index >= 0:
                episode_combo.current(selected_index)
        root.after(100, poll_playlist_results)

    def poll_radio_mix_results() -> None:
        nonlocal radio_mix_loading, radio_mix_active, radio_mix_next_start
        nonlocal loaded_playlist_url, loaded_playlist_path
        while True:
            try:
                request_id, start, episodes, error_message = radio_mix_results.get_nowait()
            except queue.Empty:
                break
            if request_id != radio_mix_request or not radio_mix_active:
                continue
            radio_mix_loading = False
            end = start + RADIO_MIX_BATCH_SIZE - 1
            if error_message is not None:
                radio_mix_active = False
                stop_button.configure(state="disabled")
                play_button.configure(state="normal")
                status.set(
                    f"Could not load YouTube mix items {start}-{end}: "
                    f"{error_message}"
                )
                continue
            if not episodes:
                radio_mix_active = False
                stop_button.configure(state="disabled")
                play_button.configure(state="normal")
                status.set("No more items are available in this YouTube radio mix.")
                continue
            radio_mix_next_start = start + RADIO_MIX_BATCH_SIZE
            loaded_playlist_url = radio_mix_url
            loaded_playlist_path = None
            show_playlist_episodes(episodes)
            if radio_mix_url is not None:
                start_playlist_playback(radio_mix_url)
            if current_player is None:
                radio_mix_active = False
                stop_button.configure(state="disabled")
                play_button.configure(state="normal")
        root.after(100, poll_radio_mix_results)

    def play_local_files(paths: tuple[Path, ...]) -> None:
        nonlocal current_player, current_player_ipc_server, loaded_playlist_path
        cancel_pending_youtube_playback()
        cancel_startup_retry()
        clear_playlist_selection()
        set_playback_lamp(None)
        clear_video_info()
        missing_path = next((path for path in paths if not path.is_file()), None)
        if missing_path is not None:
            status.set(f"Local media file was not found: {missing_path}")
            return
        if not paths:
            status.set("Drop a local media file, playlist, or HTTP(S) URL.")
            return
        if len(paths) == 1:
            playlist_file = paths[0]
            try:
                episodes = read_local_playlist_episodes(playlist_file)
            except OSError as error:
                status.set(f"Could not read local playlist: {error}")
                return
            if episodes is not None:
                loaded_playlist_path = playlist_file.resolve()
                url_entry.delete(0, tk.END)
                url_entry.insert(0, str(loaded_playlist_path))
                show_playlist_episodes(episodes)
                request_episode_metadata(episodes, playlist_request)
                start_playlist_playback(str(loaded_playlist_path))
                return
        status.set("Starting local media in mpv...")
        root.update_idletasks()

        local_episodes = tuple(
            PlaylistEpisode(path.stem, str(path.resolve())) for path in paths
        )
        if (
            (current_player is None or current_player.poll() is None)
            and current_player_ipc_server is not None
        ):
            try:
                _write_mpv_playlist(playlist_manifest_path, local_episodes)
                reused = _load_mpv_content(
                    current_player_ipc_server,
                    ["loadlist", str(playlist_manifest_path), "replace"],
                )
            except OSError:
                reused = False
            if reused:
                stop_button.configure(state="normal")
                set_playback_lamp("playing")
                track_active_playlist(local_episodes, request_info=False)
                first_file = paths[0].resolve()
                request_video_info(
                    lambda: fetch_local_video_info(
                        resolve_ffprobe_tool(), first_file
                    )
                )
                status.set("MPV switched to local media.")
                if current_player is None:
                    root.after(2000, check_player, None)
                return
        if current_player is not None and current_player.poll() is None:
            set_playback_lamp("playing")
            status.set("Could not reach the current MPV player; leaving it open.")
            return
        stop_current_player()
        try:
            mpv = resolve_tool(None, "DLPPLAYER_MPV", MPV_DEFAULT, "mpv")
            ipc_server = _mpv_ipc_server_path()
            _write_mpv_playlist(playlist_manifest_path, local_episodes)
            command = [
                mpv,
                "--pause=no",
                "--playlist-start=0",
                "--idle=yes",
                "--force-window=yes",
                f"--input-ipc-server={ipc_server}",
                f"--playlist={playlist_manifest_path}",
            ]
            player = subprocess.Popen(command)
        except (FileNotFoundError, OSError) as error:
            status.set(f"Could not start mpv: {error}")
            messagebox.showerror("Could not play local media", str(error), parent=root)
            return
        current_player = player
        current_player_ipc_server = ipc_server
        stop_button.configure(state="normal")
        set_playback_lamp("playing" if player.poll() is None else "stopped")
        track_active_playlist(local_episodes, request_info=False)
        first_file = paths[0].resolve()
        request_video_info(
            lambda: fetch_local_video_info(resolve_ffprobe_tool(), first_file)
        )
        status.set("mpv started successfully; local media playback is starting.")
        root.after(2000, check_player, player)

    def on_drop(event: object) -> str:
        payload = str(getattr(event, "data", ""))
        dropped_url = extract_http_url(payload)
        if dropped_url is not None:
            play_url(dropped_url)
        else:
            try:
                paths = extract_local_paths(payload, root.tk.splitlist)
            except tk.TclError:
                paths = ()
            play_local_files(paths)
        return "break"

    def register_drop_targets(widget: object) -> None:
        widget.drop_target_register(DND_ALL)
        widget.dnd_bind("<<Drop>>", on_drop)
        for child in widget.winfo_children():
            register_drop_targets(child)

    def play_entry() -> None:
        text = url_entry.get().strip()
        url = extract_http_url(text)
        if url is not None:
            play_url(url)
            return
        if loaded_playlist_path is not None and text == str(loaded_playlist_path):
            play_selected_episode(text)
            return
        local_path = Path(text).expanduser()
        if local_path.is_file():
            play_local_files((local_path,))
            return
        clear_playlist_selection()
        status.set("Enter a valid HTTP(S) URL or local media path.")

    episode_combo.bind("<<ComboboxSelected>>", on_episode_selected)
    play_button.configure(command=play_entry)
    stop_button.configure(command=stop_playback)

    def play_pasted_entry(_event: object) -> None:
        root.after_idle(play_entry)

    url_entry.bind("<<Paste>>", play_pasted_entry, add="+")
    status_row = ttk.Frame(frame)
    status_row.pack(fill="x", pady=(10, 0))
    status_label = ttk.Label(status_row, anchor="w", justify="left")
    status_label.pack(side="left", fill="x", expand=True)

    def seek_playback(offset_seconds: int) -> None:
        server = current_player_ipc_server
        if server is None:
            return
        if not _send_mpv_ipc_command_retry(
            server, ["seek", offset_seconds, "relative"]
        ):
            status.set("Could not reach MPV to seek.")

    def toggle_playback_pause() -> None:
        server = current_player_ipc_server
        if server is None:
            return
        state = _toggle_mpv_pause(server)
        if state is None:
            status.set("Could not reach MPV to pause or resume playback.")
            return
        play_pause_button.configure(text="▶" if state == "paused" else "⏸")

    def set_playback_scale(scale: float) -> None:
        server = current_player_ipc_server
        if server is None:
            return
        if not _send_mpv_ipc_command_retry(
            server, ["set_property", "window-scale", scale]
        ):
            status.set("Could not reach MPV to change the window scale.")
            return
        highlight_button(scale_frames, scale)

    def toggle_fullscreen() -> None:
        server = current_player_ipc_server
        if server is None:
            return
        if not _send_mpv_ipc_command_retry(server, ["cycle", "fullscreen"]):
            status.set("Could not reach MPV to toggle fullscreen.")

    def set_playback_speed(speed: float) -> None:
        server = current_player_ipc_server
        if server is None:
            return
        if not _send_mpv_ipc_command_retry(
            server, ["set_property", "speed", speed]
        ):
            status.set("Could not reach MPV to change the playback speed.")
            return
        highlight_button(speed_frames, speed)

    def toggle_mute() -> None:
        server = current_player_ipc_server
        if server is None:
            return
        if not _send_mpv_ipc_command_retry(server, ["cycle", "mute"]):
            status.set("Could not reach MPV to toggle mute.")

    def change_volume(step: int) -> None:
        server = current_player_ipc_server
        if server is None:
            return
        if not _send_mpv_ipc_command_retry(server, ["add", "volume", step]):
            status.set("Could not reach MPV to change the volume.")

    transport_row = ttk.Frame(frame)
    row_background = (
        ttk.Style(root).lookup("TFrame", "background") or root.cget("background")
    )

    def set_frame_active(holder: tk.Frame, active: bool) -> None:
        holder.configure(
            highlightthickness=1 if active else 0,
            highlightbackground="#000000",
            highlightcolor="#000000",
        )

    def make_framed_button(
        text: str,
        command: Callable[[], None],
        padx: tuple[int, int],
        tooltip: str,
    ) -> tuple[ttk.Button, tk.Frame]:
        holder = tk.Frame(
            transport_row, bd=0, highlightthickness=0, background=row_background
        )
        button = ttk.Button(
            holder, text=text, state="disabled", width=0, command=command
        )
        button.pack(fill="both", expand=True)
        add_button_tooltip(button, tooltip)
        holder.pack(side="left", padx=padx)
        return button, holder

    def add_separator() -> None:
        ttk.Separator(transport_row, orient="vertical").pack(
            side="left", fill="y", padx=(8, 8)
        )

    rewind_button = ttk.Button(
        transport_row,
        text="«",
        state="disabled",
        width=0,
        command=lambda: seek_playback(-15),
    )
    rewind_button.pack(side="left")
    add_button_tooltip(rewind_button, "Seek backward 15 seconds")
    play_pause_button, play_pause_holder = make_framed_button(
        "⏸", toggle_playback_pause, (4, 0), "Pause or resume playback"
    )
    forward_button = ttk.Button(
        transport_row,
        text="»",
        state="disabled",
        width=0,
        command=lambda: seek_playback(15),
    )
    forward_button.pack(side="left", padx=(4, 0))
    add_button_tooltip(forward_button, "Seek forward 15 seconds")
    transport_stop_button = ttk.Button(
        transport_row,
        text="■",
        state="disabled",
        width=0,
        command=stop_playback,
    )
    transport_stop_button.pack(side="left", padx=(4, 0))
    add_button_tooltip(transport_stop_button, "Stop playback")
    add_separator()
    scale_50_button, scale_50_holder = make_framed_button(
        "½",
        lambda: set_playback_scale(0.5),
        (6, 0),
        "Set player window scale to 50%",
    )
    scale_100_button, scale_100_holder = make_framed_button(
        "1",
        lambda: set_playback_scale(1.0),
        (4, 0),
        "Set player window scale to 100%",
    )
    scale_150_button, scale_150_holder = make_framed_button(
        "1½",
        lambda: set_playback_scale(1.5),
        (4, 0),
        "Set player window scale to 150%",
    )
    fullscreen_button = ttk.Button(
        transport_row,
        text="⛶",
        state="disabled",
        width=0,
        command=toggle_fullscreen,
    )
    fullscreen_button.pack(side="left", padx=(4, 0))
    add_button_tooltip(fullscreen_button, "Toggle fullscreen")
    add_separator()
    speed_1_button, speed_1_holder = make_framed_button(
        "1",
        lambda: set_playback_speed(1.0),
        (6, 0),
        "Set playback speed to 1× (normal)",
    )
    speed_125_button, speed_125_holder = make_framed_button(
        "1.25",
        lambda: set_playback_speed(1.25),
        (4, 0),
        "Set playback speed to 1.25×",
    )
    speed_150_button, speed_150_holder = make_framed_button(
        "1.5",
        lambda: set_playback_speed(1.5),
        (4, 0),
        "Set playback speed to 1.5×",
    )
    speed_200_button, speed_200_holder = make_framed_button(
        "2",
        lambda: set_playback_speed(2.0),
        (4, 0),
        "Set playback speed to 2×",
    )

    scale_frames = {
        0.5: scale_50_holder,
        1.0: scale_100_holder,
        1.5: scale_150_holder,
    }
    speed_frames = {
        1.0: speed_1_holder,
        1.25: speed_125_holder,
        1.5: speed_150_holder,
        2.0: speed_200_holder,
    }

    def highlight_button(group: dict[float, tk.Frame], active: float) -> None:
        for value, holder in group.items():
            set_frame_active(holder, value == active)

    highlight_button(scale_frames, 1.0)
    highlight_button(speed_frames, 1.0)
    set_frame_active(play_pause_holder, True)

    add_separator()
    ttk.Style(root).configure(
        "VolumeGlyph.TButton", font=("Segoe UI Emoji", 12)
    )
    mute_button = ttk.Button(
        transport_row,
        text="🔇",
        state="disabled",
        width=0,
        style="VolumeGlyph.TButton",
        command=toggle_mute,
    )
    mute_button.pack(side="left", padx=(6, 0))
    add_button_tooltip(mute_button, "Toggle mute")
    volume_down_button = ttk.Button(
        transport_row,
        text="🔉",
        state="disabled",
        width=0,
        style="VolumeGlyph.TButton",
        command=lambda: change_volume(-5),
    )
    volume_down_button.pack(side="left", padx=(4, 0))
    add_button_tooltip(volume_down_button, "Decrease volume by 5")
    volume_up_button = ttk.Button(
        transport_row,
        text="🔊",
        state="disabled",
        width=0,
        style="VolumeGlyph.TButton",
        command=lambda: change_volume(5),
    )
    volume_up_button.pack(side="left", padx=(4, 0))
    add_button_tooltip(volume_up_button, "Increase volume by 5")

    transport_row.pack(fill="x", pady=(6, 0))


    status_full_text = ""
    status_display_text = ""
    status_wraplength = 0

    def fit_status_text() -> None:
        nonlocal status_display_text, status_wraplength
        row_width = status_row.winfo_width()
        if row_width <= 1:
            return
        reserved_width = sum(
            widget.winfo_reqwidth() + 8
            for widget in (progress_frame, duration_label)
            if widget.winfo_manager()
        )
        available_width = min(
            status_label.winfo_width(), row_width - reserved_width
        ) - 4
        if available_width <= 1:
            return
        if (
            status_display_text == status_full_text
            and status_wraplength == available_width
        ):
            return
        status_display_text = status_full_text
        status_wraplength = available_width
        status_label.configure(
            text=status_display_text, wraplength=status_wraplength
        )
        root.after_idle(fit_window_height)

    def set_status_text(text: str) -> None:
        nonlocal status_full_text
        status_full_text = text
        fit_status_text()

    status_label.bind("<Configure>", lambda _event: fit_status_text())
    status_label.bind("<Map>", lambda _event: fit_status_text())
    progress_frame = ttk.Frame(status_row)
    progress_bar = ttk.Progressbar(
        progress_frame,
        orient="horizontal",
        mode="determinate",
        maximum=100,
    )
    progress_bar.pack(fill="both", expand=True)
    progress_percentage = ttk.Label(progress_frame, text="", anchor="center")
    progress_percentage.place(relx=0.5, rely=0.5, anchor="center")
    duration_label = ttk.Label(progress_frame, text="", anchor="e")
    duration_label.place(relx=1.0, rely=0.5, anchor="e", x=-6)

    def update_status_display(*_args: str) -> None:
        current_status = status.get()
        progress = _playback_progress_display(current_status)
        if progress is None:
            if not status_label.winfo_manager():
                status_label.pack(side="left", fill="x", expand=True)
            set_status_text(_status_label_text(current_status))
            progress_frame.pack_forget()
            return
        _, percentage = progress
        status_label.pack_forget()
        progress_bar.configure(value=percentage)
        progress_percentage.configure(text=f"{percentage}%")
        duration_label.configure(text=_playback_duration(current_status) or "")
        if not progress_frame.winfo_manager():
            progress_frame.pack(side="left", fill="x", expand=True)

    status.trace_add("write", update_status_display)
    update_status_display()

    fit_window_height()
    root.after(100, poll_playlist_results)
    root.after(100, poll_radio_mix_results)

    _start_rpc_poller(root, rpc_requests, play_url, play_local_files)
    if initial_sources:
        root.after(0, _dispatch_open_sources, initial_sources, play_url, play_local_files)
    register_drop_targets(root)
    root.mainloop()
    rpc_listener.close()
    if family == "AF_UNIX":
        Path(address).unlink(missing_ok=True)
    playlist_tempdir.cleanup()
    return 0


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="DLPPlayer: download videos and play them with mpv.")
    commands = parser.add_subparsers(dest="command", required=True)

    gui_parser = commands.add_parser("gui", help="Open the drag-and-drop player window.")
    gui_parser.add_argument(
        "--open",
        nargs="+",
        dest="open_sources",
        metavar="SOURCE",
        help="open URLs or local files/playlists as the GUI starts",
    )
    gui_parser.set_defaults(handler=launch_gui)

    open_parser = commands.add_parser(
        "open", help="Open URLs or local files/playlists in DLPPlayer."
    )
    open_parser.add_argument(
        "sources",
        nargs="+",
        metavar="SOURCE",
        help="HTTP(S) URL, local media file, or local playlist",
    )
    open_parser.set_defaults(handler=open_media)


    download_parser = commands.add_parser(
        "download", help="Download one video URL supported by yt-dlp."
    )
    download_parser.add_argument("url", help="HTTP(S) video URL supported by yt-dlp")
    download_parser.add_argument(
        "-o", "--output-dir", type=Path, default=OUTPUT_DEFAULT, help="download folder"
    )
    download_parser.add_argument(
        "--cookie-browser",
        help=(
            "browser to read cookies from (default: cached success or the "
            "cookie_browser setting)"
        ),
    )
    download_parser.add_argument(
        "--cookie-profile",
        help="profile name or path for the cookie browser (default: its default profile)",
    )
    download_parser.add_argument(
        "--no-cookies", action="store_true", help="do not read browser cookies"
    )
    download_parser.add_argument("--play", action="store_true", help="play the downloaded video in mpv")
    download_parser.add_argument("--yt-dlp", help="path to yt-dlp executable")
    download_parser.add_argument("--ffmpeg", help="path to ffmpeg executable or its directory")
    download_parser.add_argument("--mpv", help="path to mpv executable")
    download_parser.add_argument("--node", help="path to Node.js executable for YouTube")
    download_parser.add_argument(
        "-f",
        "--format",
        dest="video_format",
        default=VIDEO_FORMAT_DEFAULT,
        help="yt-dlp format selector (default: configured maximum resolution plus audio)",
    )
    download_parser.set_defaults(handler=download)

    play_parser = commands.add_parser("play", help="Play a downloaded media file with mpv.")
    play_parser.add_argument("file", help="path to a local media file")
    play_parser.add_argument("--mpv", help="path to mpv executable")
    play_parser.set_defaults(handler=play)

    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if not arguments:
        return launch_gui()
    args = create_parser().parse_args(arguments)
    return args.handler(args)


if __name__ == "__main__":
    raise SystemExit(main())
