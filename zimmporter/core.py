"""Core download and search logic.

Provides the :class:`Zimmporter` class which orchestrates YouTube Music
searches, parallel song downloads via yt-dlp, AAC conversion, metadata
enrichment, and MinIO upload.  ``billiard.Pool`` forks are used for
per-album concurrency.

Module-level :data:`YTDL_OPTS` holds the global yt-dlp configuration.
Because state is lost after a ``billiard.Pool`` fork, ``logger`` and
``progress_hooks`` are re-initialized in each worker via
:meth:`Zimmporter.init_logger`.
"""

import logging
import os
import re
import shutil
import threading
import time

import requests
from ytmusicapi import YTMusic

from zimmporter.cert import get_ca_cert
from zimmporter.cookie_health import is_stale
from zimmporter.cookie_store import get_content
from zimmporter.ytdlp_logger import YTDLPLogger

#: Temporary working directory for intermediate downloads and thumbnails.
temp_dir = "/data/zimmer/importer/"

#: URL of the BgUtils POT provider HTTP server (e.g. ``http://bgutil-provider:4416``).
#: When set, yt-dlp is configured to request PO tokens from it via the
#: ``youtubepot-bgutilhttp`` provider. Empty disables the integration.
POT_PROVIDER_URL = os.getenv("POT_PROVIDER_URL", "").strip()

#: Global yt-dlp options dict.
#:
#: Mutated per-call (``outtmpl``), shared across the main process and
#: forked workers.  The ``FFmpegExtractAudio`` postprocessor converts
#: to AAC at highest quality.
YTDL_OPTS = {
    "format": "bestaudio",
    # "extractor_args": {"youtube": ["player-client=web_embedded,web,tv"]},
    "addmetadata": True,
    "writethumbnail": True,
    "js_runtimes": {"deno": {"path": "/usr/bin/deno"}},
    "cachedir": "/tmp/yt-dlp-cache",
    # Skip any downloads that resulted in incomplete files.  With concurrent threads
    # writing to the same temp_dir this prevents a thread from trying to postprocess
    # a .webm file that another thread has already deleted or overwritten.
    "skip_download_incomplete_files": True,
    "postprocessors": [
        {"key": "FFmpegExtractAudio", "preferredcodec": "aac", "preferredquality": "best"},
        {"key": "FFmpegMetadata", "add_metadata": True},
        {"key": "EmbedThumbnail", "already_have_thumbnail": False},
    ],
}

if POT_PROVIDER_URL:
    YTDL_OPTS["extractor_args"] = {"youtubepot-bgutilhttp": {"base_url": [POT_PROVIDER_URL]}}


def apply_cookie_config(opts: dict) -> None:
    """Add a ``cookiefile`` to yt-dlp opts from the Valkey cookie store.

    Pulls the uploaded cookies file from Valkey and writes it into the
    yt-dlp cache directory so yt-dlp works on a writable copy (it may
    rewrite the file to persist refreshed cookies).  No shared file volume
    is required — the API and the worker both read the same Valkey store.

    When the cookies have been flagged stale (rejected by YouTube), they
    are skipped entirely so yt-dlp runs anonymously instead of failing
    every download with the bot check.  A fresh upload clears the flag and
    re-enables cookies on the next call.

    If the cookie file cannot be written (e.g. an API pod whose root
    filesystem is read-only and has no writable cache mount), the call
    degrades gracefully: ``cookiefile`` is left unset and a warning is
    logged, rather than crashing the importing process.

    Args:
        opts: yt-dlp options dict to mutate in place.
    """
    if is_stale():
        opts.pop("cookiefile", None)
        logging.getLogger("Zimmporter").warning("Cookies are flagged stale; continuing without cookies.")
        return
    content = get_content()
    if not content:
        return
    cookie_dir = os.path.join(opts.get("cachedir", "/tmp/yt-dlp-cache"), "cookies")
    writable_copy = os.path.join(cookie_dir, "cookies.txt")
    try:
        os.makedirs(cookie_dir, exist_ok=True)
        with open(writable_copy, "wb") as f:
            f.write(content)
    except OSError:
        logging.getLogger("Zimmporter").warning(
            "Could not write cookies to %s; continuing without cookies.", writable_copy
        )
        return
    opts["cookiefile"] = writable_copy


apply_cookie_config(YTDL_OPTS)


# How many times to retry a song if download or conversion fails due to race conditions.
MAX_RETRIES = 5

# Base seconds to wait between retry attempts (e.g. race-condition recovery).
RETRY_DELAY = 10

# Backoff multiplier for HTTP 403 errors — exponential delay per attempt.
BACKOFF_MULTIPLIER = 2

# Cap on backoff-delayed retries (skip backoff after this many attempts).
BACKOFF_MAX_ATTEMPTS = 2

#: Substrings in yt-dlp error messages that indicate the account cookies are
#: stale/rotated rather than a transient download failure.
COOKIE_STALE_MARKERS = (
    "Sign in to confirm you're not a bot",
    "cookies are no longer valid",
    "rotated in the browser",
    "account cookies are no longer valid",
)


def _flag_stale_cookies(err: Exception) -> None:
    """Record stale cookies in Valkey and drop them from future downloads.

    Called from the per-song retry loops.  Besides flagging the cookies, the
    ``cookiefile`` is removed from the shared :data:`YTDL_OPTS` so the
    remaining retries (and any other songs in the job) run without cookies
    instead of repeating the bot check.  Idempotent; failures are swallowed
    so a flaky Valkey never breaks a download.
    """
    if not any(marker in str(err) for marker in COOKIE_STALE_MARKERS):
        return
    try:
        from zimmporter.cookie_health import mark_stale

        mark_stale()
    except Exception:
        pass
    if "cookiefile" in YTDL_OPTS:
        YTDL_OPTS.pop("cookiefile", None)
        logging.getLogger("Zimmporter").warning(
            "Cookies rejected by YouTube; removing them so retries run without cookies."
        )


#: Patterns for raw YouTube Music IDs that can be resolved directly instead of
#: running a text search.
_ALBUM_ID_RE = re.compile(r"^MPREb_[A-Za-z0-9_-]+$")
_PLAYLIST_BROWSE_ID_RE = re.compile(r"^VL[A-Za-z0-9_-]{6,}$")
_PLAYLIST_ID_RE = re.compile(r"^PL[A-Za-z0-9_-]{6,}$")
_ALBUM_PLAYLIST_ID_RE = re.compile(r"^OLAK5uy_[A-Za-z0-9_-]+$")


def _classify_direct_id(value: str) -> tuple[str, str] | None:
    """Classify a raw YouTube Music album/playlist ID.

    Args:
        value: Search box contents.

    Returns:
        ``(kind, id)`` where ``kind`` is ``"album"``, ``"playlist"``, or
        ``"album_playlist"``; or ``None`` when ``value`` is not an ID.
        Playlist browse IDs are normalized to the ``VL``-prefixed form.
    """
    query = value.strip()
    if _ALBUM_ID_RE.fullmatch(query):
        return "album", query
    if _ALBUM_PLAYLIST_ID_RE.fullmatch(query):
        return "album_playlist", query
    if _PLAYLIST_BROWSE_ID_RE.fullmatch(query):
        return "playlist", query
    if _PLAYLIST_ID_RE.fullmatch(query):
        return "playlist", f"VL{query}"
    return None


def _largest_thumbnail_url(item: dict) -> str | None:
    """Return the URL of the largest thumbnail in a ytmusicapi item."""
    thumbnails = item.get("thumbnails") or []
    if not thumbnails:
        return None
    return max(thumbnails, key=lambda t: t.get("width", 0) * t.get("height", 0)).get("url")


def _album_result(browse_id: str, data: dict) -> dict:
    """Build a search-compatible album result from ``get_album`` data."""
    tracks = data.get("tracks") or []
    track_count = data.get("trackCount")
    if track_count is None:
        track_count = len(tracks)
    year = data.get("year")
    return {
        "resultType": "album",
        "browseId": browse_id,
        "title": data.get("title", ""),
        "year": "" if year is None else str(year),
        "type": data.get("type") or "Album",
        "artist": [a.get("name", "") for a in data.get("artists", []) if a.get("name")],
        "thumbnail": _largest_thumbnail_url(data),
        "trackCount": track_count,
    }


def _playlist_result(browse_id: str, data: dict) -> dict:
    """Build a search-compatible playlist result from ``get_playlist`` data."""
    author = data.get("author")
    author_name = author.get("name", "") if isinstance(author, dict) else author or ""
    if not author_name:
        collaborators = data.get("collaborators")
        if isinstance(collaborators, dict):
            author_name = collaborators.get("text", "")
    tracks = data.get("tracks") or []
    track_count = data.get("trackCount")
    if track_count is None:
        track_count = len(tracks)
    return {
        "resultType": "playlist",
        "browseId": browse_id,
        "title": data.get("title", ""),
        "author": author_name,
        "thumbnail": _largest_thumbnail_url(data),
        "trackCount": track_count,
    }


class Zimmporter:
    """Orchestrates YouTube Music search, download, conversion, and upload.

    On instantiation a :class:`ytmusicapi.YTMusic` client and a configured
    :class:`logging.Logger` are created.  Set ``self.yt = None`` before
    passing work to ``billiard.Pool`` to avoid pickling the HTTP client
    across forks.
    """

    def __init__(self):
        """Initialize YTMusic client and logging infrastructure."""
        self.yt = YTMusic()
        self.logger = self.init_logger()

    def init_logger(self) -> logging.Logger:
        """Initialize logging infrastructure.

        Creates a UTC-formatted console logger named ``Zimmporter`` and a
        custom :class:`YTDLPLogger` for yt-dlp output.  Mutates the global
        :data:`YTDL_OPTS` to inject logger and progress hook references.

        Returns:
            Configured logger instance.
        """
        logger = logging.getLogger("Zimmporter")
        logger.handlers.clear()
        logger.setLevel(logging.INFO)
        logger.propagate = False

        formatter = logging.Formatter(
            fmt="[%(asctime)s,%(msecs)03dZ] [%(levelname)s/%(name)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
        )
        formatter.converter = time.gmtime

        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)
        logger.setLevel(logging.INFO)

        self.ytdlp_logger = YTDLPLogger()
        YTDL_OPTS["logger"] = self.ytdlp_logger
        YTDL_OPTS["progress_hooks"] = [self._my_hook]

        return logger

    def search(self, string: str, filter: str = "albums", limit: int = 10) -> list[dict]:
        """Search YouTube Music and return structured result dicts.

        Args:
            string: Search query text.
            filter: Result type filter.  Pass ``"albums"``, ``"community_playlists"``,
                ``"songs"``, or ``"artists"``.
            limit: Maximum number of results to return.

        Returns:
            List of dicts keyed by ``resultType``. All results include ``thumbnail``:

            * ``"song"`` / ``"video"`` — ``videoId``, ``title``, ``artist``, ``album``, ``duration``
            * ``"album"`` — ``browseId``, ``title``, ``year``, ``type``, ``artist``
            * ``"artist"`` — ``name``, ``subscribers``
            * ``"playlist"`` / ``"featured_playlists"`` — ``browseId``, ``title``, ``author``
        """
        direct = _classify_direct_id(string)
        if direct is not None:
            return self._lookup_direct_id(*direct)

        results = []
        for item_count, result in enumerate(self.yt.search(string, filter=filter, limit=limit)):
            thumbnails = result.get("thumbnails", [])
            thumbnail_url = (
                max(thumbnails, key=lambda t: t.get("width", 0) * t.get("height", 0))["url"] if thumbnails else None
            )
            if result["resultType"] in ["song", "video"]:
                album = result.get("album")
                album_name = album.get("name") if isinstance(album, dict) else album
                results.append(
                    {
                        "resultType": result["resultType"],
                        "videoId": result["videoId"],
                        "title": result["title"],
                        "artist": [a["name"] for a in result["artists"]] if "artists" in result else [result["artist"]],
                        "album": album_name,
                        "duration": result.get("duration", ""),
                        "thumbnail": thumbnail_url,
                    }
                )
            elif result["resultType"] in ["album"]:
                results.append(
                    {
                        "resultType": result["resultType"],
                        "browseId": result["browseId"],
                        "title": result["title"],
                        "year": result.get("year", ""),
                        "type": result.get("type", ""),
                        "artist": [a["name"] for a in result["artists"]],
                        "thumbnail": thumbnail_url,
                    }
                )
            elif result["resultType"] == "artist":
                results.append(
                    {
                        "resultType": "artist",
                        "name": [a["name"] for a in result["artists"]]
                        if "artists" in result
                        else [result.get("artist", "")],
                        "subscribers": result.get("subscribers", "N/A"),
                        "thumbnail": thumbnail_url,
                    }
                )
            elif result["resultType"] in ["featured_playlists", "playlist"]:
                results.append(
                    {
                        "resultType": result["resultType"],
                        "browseId": result["browseId"],
                        "title": result["title"],
                        "author": result.get("author", ""),
                        "thumbnail": thumbnail_url,
                        "trackCount": result.get("itemCount"),
                    }
                )

            item_count += 1
            if item_count >= limit:
                break
        return results

    def _lookup_direct_id(self, kind: str, identifier: str) -> list[dict]:
        """Resolve a raw album/playlist ID to a single search result.

        Args:
            kind: ``"album"``, ``"playlist"``, or ``"album_playlist"``.
            identifier: Raw ID from the search box (playlist IDs start with
                ``VL``).

        Returns:
            A one-item list with the normalized result, or ``[]`` when the ID
            cannot be resolved.
        """
        try:
            if kind == "playlist":
                data = self.yt.get_playlist(identifier)
                if not isinstance(data, dict) or not data.get("title"):
                    return []
                return [_playlist_result(identifier, data)]

            album_id = identifier
            if kind == "album_playlist":
                album_id = self.yt.get_album_browse_id(identifier)
                if not album_id:
                    return []
            data = self.yt.get_album(album_id)
            if not isinstance(data, dict) or not data.get("title"):
                return []
            return [_album_result(album_id, data)]
        except Exception as exc:
            self.logger.warning("Direct lookup failed for %s: %s", identifier, exc)
            return []

    def download_bulk(self, ids: str, album: bool = True, playlist: bool = False, concurrent: int = 4) -> None:
        """Download one or more albums or playlists using parallel workers.

        Splits ``ids`` on commas to support batch downloads.  For each item
        the ytmusicapi client fetches metadata, thumbnails are downloaded
        to :data:`temp_dir`, then ``billiard.Pool`` processes songs in
        parallel via :meth:`download_album_song` or
        :meth:`download_playlist_song`.

        Args:
            ids: Comma-separated browse IDs (e.g. ``"MPREb_xxx,MPREb_yyy"``).
            album: If ``True``, process IDs as albums.
            playlist: If ``True``, process IDs as playlists.
            concurrent: Number of parallel download workers per album/playlist.

        Note:
            Sets ``self.yt = None`` before each pool spawn to avoid
            pickling the YTMusic HTTP client across forks.
        """
        from billiard import Pool

        if not album and not playlist:
            return

        if playlist:
            for id in ids.split(","):
                id = id.strip()
                playlist_data = self.yt.get_playlist(id)
                album_name = playlist_data["title"]
                to_download = list()

                for song in playlist_data["tracks"]:
                    title = song["title"]
                    artist = "playlists"
                    thumnail_url = song["thumbnails"][-1]["url"]
                    thumbnail_path = f"{temp_dir}playlists/{album_name}/{title}/cover.jpg"
                    os.makedirs(f"{temp_dir}playlists/{album_name}/{title}", exist_ok=True)

                    with open(thumbnail_path, "wb") as f:
                        f.write(requests.get(thumnail_url, verify=get_ca_cert()).content)

                    to_download.append((song, playlist_data, artist, thumbnail_path))

                self.yt = None
                with Pool(concurrent) as p:
                    p.starmap(self.download_playlist_song, to_download)

                shutil.rmtree(f"{temp_dir}playlists/{album_name}", ignore_errors=True)

        if album:
            for id in ids.split(","):
                id = id.strip()
                album_data = self.yt.get_album(id)
                artist = album_data["artists"][0]["name"]
                album_name = album_data["title"]
                genre = _lookup_genre(artist, album_name)
                album_data["genre"] = genre
                if genre:
                    self.logger.info(f"Genre lookup: {artist} - {album_name} -> {genre}")
                else:
                    self.logger.info(f"Genre lookup: no genre found for {artist} - {album_name}")
                thumnail_url = album_data["thumbnails"][-1]["url"]
                thumbnail_path = f"{temp_dir}{artist}/{album_name}/cover.jpg"
                os.makedirs(f"{temp_dir}{artist}/{album_name}", exist_ok=True)

                with open(thumbnail_path, "wb") as f:
                    f.write(requests.get(thumnail_url, verify=get_ca_cert()).content)

                to_download = list()
                for song in album_data["tracks"]:
                    to_download.append((song, album_data, artist, thumbnail_path))

                self.yt = None

                with Pool(concurrent) as p:
                    p.starmap(self.download_album_song, to_download)

                shutil.rmtree(f"{temp_dir}{artist}/{album_name}", ignore_errors=True)

    @staticmethod
    def _build_s3_path(artist: str, album: str, title: str, track_number: int | None = None, ext: str = "m4a") -> str:
        a = artist.replace("/", "-")
        al = album.replace("/", "-")
        s = f"{track_number:02d} - {title}" if track_number is not None else title
        s = s.replace("/", "-")
        return f"{a}/{al}/{s}.{ext}"

    @staticmethod
    def download_playlist_song(
        song: dict,
        album: dict,
        artist: str,
        thumbnail_path: str,
        thread_id: int = None,
    ) -> dict:
        """Download, convert, and upload a single playlist song.

        Each call runs in its own thread with an isolated temp subdirectory so
        concurrent downloads never share output paths or interfere with each
        other's postprocessing (FFmpeg can delete one thread's .webm while
        another is still converting it).

        Args:
            song: Track dict from ytmusicapi (must contain ``title``, ``videoId``).
            album: Playlist metadata dict (must contain ``title``, ``year``).
            artist: Unused (always ``"playlists"`` for playlist downloads).
            thumbnail_path: Local path to the cover image.
            thread_id: Thread identifier used for temp dir isolation.

        Returns:
            Dict with keys ``title``, ``artist``, ``album``, ``track_number``,
            ``status``, ``s3_path``, ``error``.
        """
        import yt_dlp

        from zimmporter.postprocessors import EnrichMeta, UploadToS3

        title = song["title"]
        zimm = Zimmporter()
        tid = thread_id or os.getpid()
        sid = f"worker_{tid}"

        # Isolated temp dir per thread — prevents cross-thread file races
        work_dir = f"{temp_dir}playlists/{album['title']}/{sid}/songs"
        os.makedirs(work_dir, exist_ok=True)
        song_dir = f"{work_dir}{title}"
        zimm.logger.info(f"[{sid}] [STARTING] {album['title']} - {title} (dir: {song_dir.replace(temp_dir, '')})")
        zimm.ytdlp_logger.set_song(title)
        zimm.ytdlp_logger.set_album(album["title"])

        YTDL_OPTS["outtmpl"] = f"{song_dir}/%(id)s.%(ext)s"
        s3_path = Zimmporter._build_s3_path("playlists", album["title"], title)
        err_msg = None

        with yt_dlp.YoutubeDL(YTDL_OPTS) as ydl:
            metadata = {
                "title": title,
                "artist": "playlists",
                "album": album["title"],
                "date": str(album.get("year", "")),
            }
            ydl.add_post_processor(EnrichMeta(metadata, thumbnail_path), when="post_process")
            ydl.add_post_processor(UploadToS3(metadata), when="post_process")

            for attempt in range(MAX_RETRIES):
                try:
                    ydl.download([f"https://music.youtube.com/watch?v={song['videoId']}"])
                    break
                except Exception as err:
                    is_403 = getattr(err, "response", None) is not None and err.response.status_code == 403
                    _flag_stale_cookies(err)
                    zimm.logger.warning(f"[{sid}] Attempt {attempt + 1}/{MAX_RETRIES} failed for {title}: {err}")
                    if attempt < MAX_RETRIES - 1:
                        delay = (
                            RETRY_DELAY * (BACKOFF_MULTIPLIER**attempt)
                            if is_403 and attempt < BACKOFF_MAX_ATTEMPTS
                            else RETRY_DELAY
                        )
                        time.sleep(delay)
                    else:
                        err_msg = str(err)

        # Clean up isolated temp dir regardless of success/failure
        shutil.rmtree(work_dir, ignore_errors=True)

        zimm.logger.info(f"[{sid}] [FINISHED] {album['title']} - {title}")

        return {
            "title": title,
            "artist": "playlists",
            "album": album["title"],
            "track_number": None,
            "status": "success" if err_msg is None else "failed",
            "s3_path": s3_path,
            "error": err_msg,
        }

    @staticmethod
    def download_album_song(
        song: dict,
        album: dict,
        artist: str,
        thumbnail_path: str,
        thread_id: int = None,
    ) -> dict:
        """Download, convert, and upload a single album song.

        Each call runs in its own thread with an isolated temp subdirectory so
        concurrent downloads never share output paths or interfere with each
        other's postprocessing (FFmpeg can delete one thread's .webm while
        another is still converting it).

        Args:
            song: Track dict from ytmusicapi (must contain ``title``,
                ``trackNumber``, ``videoId``).
            album: Album metadata dict (must contain ``title``, ``year``).
            artist: Primary artist name.
            thumbnail_path: Local path to the cover image.
            thread_id: Thread identifier used for temp dir isolation.

        Returns:
            Dict with keys ``title``, ``artist``, ``album``, ``track_number``,
            ``status``, ``s3_path``, ``error``.
        """
        import yt_dlp

        from zimmporter.postprocessors import EnrichMeta, UploadToS3

        title = song["title"]
        trackNumber = song["trackNumber"]
        zimm = Zimmporter()
        tid = thread_id or os.getpid()
        sid = f"worker_{tid}"

        # Isolated temp dir per thread — prevents cross-thread file races
        work_dir = f"{temp_dir}{artist}/{album['title']}/{sid}/songs"
        os.makedirs(work_dir, exist_ok=True)
        song_dir = f"{work_dir}{trackNumber} - {title}"
        zimm.logger.info(
            f"[{sid}] [STARTING] {album['title']} - {title} ({trackNumber}) (dir: {song_dir.replace(temp_dir, '')})"
        )
        zimm.ytdlp_logger.set_song(title)
        zimm.ytdlp_logger.set_album(album["title"])

        YTDL_OPTS["outtmpl"] = f"{song_dir}/%(id)s.%(ext)s"
        s3_path = Zimmporter._build_s3_path(artist, album["title"], title, track_number=trackNumber)
        err_msg = None

        with yt_dlp.YoutubeDL(YTDL_OPTS) as ydl:
            metadata = {
                "title": title,
                "artist": artist,
                "album": album["title"],
                "date": str(album["year"]),
                "tracknumber": str(trackNumber),
                "genre": album.get("genre"),
            }
            lyrics = _fetch_lyrics(artist, title)
            if lyrics:
                metadata["lyrics"] = lyrics
                zimm.logger.info(f"[{sid}] Lyrics fetched for {artist} - {title}")
            else:
                zimm.logger.info(f"[{sid}] No lyrics found for {artist} - {title}")
            ydl.add_post_processor(EnrichMeta(metadata, thumbnail_path), when="post_process")
            ydl.add_post_processor(UploadToS3(metadata), when="post_process")

            for attempt in range(MAX_RETRIES):
                try:
                    ydl.download([f"https://music.youtube.com/watch?v={song['videoId']}"])
                    break
                except Exception as err:
                    is_403 = getattr(err, "response", None) is not None and err.response.status_code == 403
                    _flag_stale_cookies(err)
                    zimm.logger.warning(f"[{sid}] Attempt {attempt + 1}/{MAX_RETRIES} failed for {title}: {err}")
                    if attempt < MAX_RETRIES - 1:
                        delay = (
                            RETRY_DELAY * (BACKOFF_MULTIPLIER**attempt)
                            if is_403 and attempt < BACKOFF_MAX_ATTEMPTS
                            else RETRY_DELAY
                        )
                        time.sleep(delay)
                    else:
                        err_msg = str(err)

        # Clean up isolated temp dir regardless of success/failure
        shutil.rmtree(work_dir, ignore_errors=True)

        zimm.logger.info(
            f"[{sid}] [FINISHED] {album['title']} - {title} ({trackNumber}) "
            f"(status: {'ok' if err_msg is None else 'failed'})"
        )

        return {
            "title": title,
            "artist": artist,
            "album": album["title"],
            "track_number": trackNumber,
            "status": "success" if err_msg is None else "failed",
            "s3_path": s3_path,
            "error": err_msg,
        }

    @staticmethod
    def download_single_song(
        song: dict,
        artist: str,
        thumbnail_path: str,
        year: str | int | None = None,
        thread_id: int = None,
    ) -> dict:
        """Download, convert, and upload a single standalone track.

        Same retry/backoff behaviour as :meth:`download_album_song`, but the
        track is stored under ``{artist}/Singles/{title}.m4a`` and carries no
        track number.  The album tag is set to ``"Singles"`` so it matches the
        S3 layout and the library index.

        Args:
            song: Track dict from ytmusicapi (must contain ``title``,
                ``videoId``).
            artist: Primary artist name.
            thumbnail_path: Local path to the cover image.
            year: Release year (used for the ``date`` tag when known).
            thread_id: Thread identifier used for temp dir isolation.

        Returns:
            Dict with keys ``title``, ``artist``, ``album``, ``track_number``,
            ``status``, ``s3_path``, ``error``.
        """
        import yt_dlp

        from zimmporter.postprocessors import EnrichMeta, UploadToS3

        title = song["title"]
        zimm = Zimmporter()
        tid = thread_id or os.getpid()
        sid = f"worker_{tid}"

        # Isolated temp dir per thread — prevents cross-thread file races
        worker_dir = f"{temp_dir}Singles/{artist}/{sid}"
        work_dir = f"{worker_dir}/songs"
        os.makedirs(work_dir, exist_ok=True)
        song_dir = f"{work_dir}/{title}"
        zimm.logger.info(f"[{sid}] [STARTING] Singles - {artist} - {title} (dir: {song_dir.replace(temp_dir, '')})")
        zimm.ytdlp_logger.set_song(title)
        zimm.ytdlp_logger.set_album("Singles")

        YTDL_OPTS["outtmpl"] = f"{song_dir}/%(id)s.%(ext)s"
        s3_path = Zimmporter._build_s3_path(artist, "Singles", title)
        err_msg = None

        with yt_dlp.YoutubeDL(YTDL_OPTS) as ydl:
            metadata = {
                "title": title,
                "artist": artist,
                "album": "Singles",
                "date": str(year) if year not in (None, "") else None,
            }
            lyrics = _fetch_lyrics(artist, title)
            if lyrics:
                metadata["lyrics"] = lyrics
                zimm.logger.info(f"[{sid}] Lyrics fetched for {artist} - {title}")
            else:
                zimm.logger.info(f"[{sid}] No lyrics found for {artist} - {title}")
            ydl.add_post_processor(EnrichMeta(metadata, thumbnail_path), when="post_process")
            ydl.add_post_processor(UploadToS3(metadata), when="post_process")

            for attempt in range(MAX_RETRIES):
                try:
                    ydl.download([f"https://music.youtube.com/watch?v={song['videoId']}"])
                    break
                except Exception as err:
                    is_403 = getattr(err, "response", None) is not None and err.response.status_code == 403
                    _flag_stale_cookies(err)
                    zimm.logger.warning(f"[{sid}] Attempt {attempt + 1}/{MAX_RETRIES} failed for {title}: {err}")
                    if attempt < MAX_RETRIES - 1:
                        delay = (
                            RETRY_DELAY * (BACKOFF_MULTIPLIER**attempt)
                            if is_403 and attempt < BACKOFF_MAX_ATTEMPTS
                            else RETRY_DELAY
                        )
                        time.sleep(delay)
                    else:
                        err_msg = str(err)

        # Clean up isolated temp dir regardless of success/failure
        shutil.rmtree(worker_dir, ignore_errors=True)

        zimm.logger.info(
            f"[{sid}] [FINISHED] Singles - {artist} - {title} (status: {'ok' if err_msg is None else 'failed'})"
        )

        return {
            "title": title,
            "artist": artist,
            "album": "Singles",
            "track_number": None,
            "status": "success" if err_msg is None else "failed",
            "s3_path": s3_path,
            "error": err_msg,
        }

    @staticmethod
    def _download_album_song_task(song, album, artist, thumbnail_path):
        """Pool-compatible wrapper for :meth:`download_album_song`."""
        return Zimmporter.download_album_song(song, album, artist, thumbnail_path, thread_id=threading.get_ident()) or {
            "title": song["title"]
        }

    @staticmethod
    def _download_playlist_song_task(song, album, artist, thumbnail_path):
        """Pool-compatible wrapper for :meth:`download_playlist_song`."""
        return Zimmporter.download_playlist_song(
            song, album, artist, thumbnail_path, thread_id=threading.get_ident()
        ) or {"title": song["title"]}

    @staticmethod
    def _download_single_song_task(song, artist, thumbnail_path, year=None):
        """Pool-compatible wrapper for :meth:`download_single_song`."""
        result = Zimmporter.download_single_song(song, artist, thumbnail_path, year, thread_id=threading.get_ident())
        return result or {"title": song["title"]}

    def _my_hook(self, d):
        """yt-dlp progress hook — logs a message when download finishes."""
        if d["status"] == "finished":
            self.ytdlp_logger.info("Done downloading, now converting ...")
            self.ytdlp_logger.info(f"Path downloaded: {d['filename']}")


def _lookup_genre(artist: str, album: str) -> str | None:
    """Best-effort genre lookup for an album.

    Lazily imports the genre module so the API container never pulls it.
    Returns ``None`` (without raising) when genre lookup is disabled,
    unavailable, or the lookup errors.
    """
    from zimmporter.genre import lookup_genre

    try:
        return lookup_genre(artist, album)
    except Exception:  # noqa: BLE001 - genres are best-effort
        return None


def _fetch_lyrics(artist: str, title: str) -> str | None:
    """Best-effort lyrics lookup for a single track.

    Lazily imports the lyrics module so the API container never pulls it.
    Returns ``None`` (without raising) when lyrics are disabled, unavailable,
    or the lookup errors.
    """
    from zimmporter.lyrics import fetch_lyrics

    try:
        return fetch_lyrics(artist, title)
    except Exception:  # noqa: BLE001 - lyrics are best-effort
        return None
