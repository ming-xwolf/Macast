# Copyright (c) 2021 by xfangfang. All Rights Reserved.

import os
import re
import shutil
import logging
import threading
import subprocess
from datetime import datetime
from urllib.parse import urlparse, unquote

import cherrypy
import requests

from .utils import Setting

logger = logging.getLogger("Downloader")

CHUNK_SIZE = 1024 * 256
REQUEST_TIMEOUT = 30
MAX_FILENAME_LENGTH = 120
HLS_PROBE_BYTES = 2048


def ffmpeg_available():
    return shutil.which('ffmpeg') is not None


def sanitize_filename(title):
    if not title:
        title = 'macast_video'
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', '_', str(title)).strip(' ._')
    if not name:
        name = 'macast_video'
    if len(name) > MAX_FILENAME_LENGTH:
        name = name[:MAX_FILENAME_LENGTH].rstrip(' ._')
    return name


def extension_from_url(url):
    path = unquote(urlparse(url).path)
    _, ext = os.path.splitext(path)
    ext = ext.lower().lstrip('.')
    if ext in ('mp4', 'mkv', 'webm', 'mov', 'avi', 'flv', 'ts', 'm4v', 'mp3',
               'aac', 'flac', 'wav', 'ogg', 'm4a'):
        return ext
    return 'mp4'


def build_output_path(title, ext):
    download_dir = Setting.get_download_dir()
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = '{}_{}.{}'.format(sanitize_filename(title), stamp, ext)
    return os.path.join(download_dir, filename)


def is_hls_url(url):
    lowered = url.lower()
    if '.m3u8' in lowered or 'm3u8' in lowered:
        return True
    return False


def probe_hls_playlist(url):
    """Return (is_hls, is_vod_or_unknown).

    is_vod_or_unknown is True when playlist contains #EXT-X-ENDLIST or when
    content cannot be probed (treat as downloadable); False for live playlists.
    """
    try:
        resp = requests.get(url, stream=True, timeout=REQUEST_TIMEOUT)
        resp.raise_for_status()
        content_type = (resp.headers.get('Content-Type') or '').lower()
        chunk = b''
        for part in resp.iter_content(chunk_size=HLS_PROBE_BYTES):
            if part:
                chunk = part
                break
        resp.close()
        text = chunk.decode('utf-8', errors='ignore')
        looks_playlist = '#EXTM3U' in text or 'application/vnd.apple.mpegurl' in content_type \
            or 'application/x-mpegurl' in content_type or 'mpegurl' in content_type
        if not looks_playlist and not is_hls_url(url):
            return False, True
        is_live = looks_playlist and '#EXT-X-ENDLIST' not in text
        return True, not is_live
    except Exception as e:
        logger.warning('probe HLS failed: {}'.format(e))
        if is_hls_url(url):
            # Cannot probe; allow attempt (VOD unknown)
            return True, True
        return False, True


def is_hls(url):
    if is_hls_url(url):
        return True
    is_playlist, _ = probe_hls_playlist(url)
    return is_playlist


def download_progressive(url, path, on_progress=None):
    with requests.get(url, stream=True, timeout=REQUEST_TIMEOUT) as resp:
        resp.raise_for_status()
        total = resp.headers.get('Content-Length')
        total = int(total) if total and total.isdigit() else None
        written = 0
        with open(path, 'wb') as f:
            for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                if not chunk:
                    continue
                f.write(chunk)
                written += len(chunk)
                if on_progress:
                    on_progress(written, total)
    if written == 0:
        raise IOError('Downloaded empty file')
    return path


def download_hls(url, path):
    if not ffmpeg_available():
        raise RuntimeError('ffmpeg_not_found')
    cmd = [
        'ffmpeg', '-y',
        '-i', url,
        '-c', 'copy',
        '-bsf:a', 'aac_adtstoasc',
        path,
    ]
    logger.info('ffmpeg cmd: {}'.format(' '.join(cmd)))
    result = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=None,
    )
    if result.returncode != 0:
        err = result.stderr.decode('utf-8', errors='ignore')[-800:]
        logger.error('ffmpeg failed: {}'.format(err))
        if os.path.exists(path) and os.path.getsize(path) == 0:
            os.remove(path)
        raise RuntimeError('ffmpeg_failed: {}'.format(err.strip() or 'unknown'))
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise IOError('ffmpeg produced empty file')
    return path


class MediaDownloader:
    """Single-flight media downloader for cast URIs."""

    def __init__(self, lang=None):
        self._lock = threading.Lock()
        self._thread = None
        self.status = 'idle'
        self.last_error = None
        self.last_path = None
        self._ = lang if lang else (lambda s: s)

    def is_running(self):
        return self.status == 'running'

    def start(self, url, title=''):
        _ = self._
        if not url:
            cherrypy.engine.publish('app_notify', _('Error'), _('No video URI to download'))
            return False
        with self._lock:
            if self.status == 'running':
                cherrypy.engine.publish('app_notify', _('Info'), _('Download already in progress'))
                return False
            self.status = 'running'
            self.last_error = None
            self.last_path = None

        self._thread = threading.Thread(
            target=self._run,
            args=(url, title or 'macast_video'),
            daemon=True,
            name='MEDIA_DOWNLOAD',
        )
        self._thread.start()
        return True

    def _run(self, url, title):
        _ = self._
        path = None
        try:
            use_hls = False
            if is_hls_url(url):
                is_playlist, is_vod = probe_hls_playlist(url)
                if is_playlist and not is_vod:
                    raise RuntimeError('live_stream_unsupported')
                use_hls = True
            else:
                # Only probe when URL extension is not a clear media file
                path_ext = unquote(urlparse(url).path).lower()
                has_media_ext = any(path_ext.endswith('.' + e) for e in (
                    'mp4', 'mkv', 'webm', 'mov', 'avi', 'flv', 'ts', 'm4v',
                    'mp3', 'aac', 'flac', 'wav', 'ogg', 'm4a'))
                if not has_media_ext:
                    is_playlist, is_vod = probe_hls_playlist(url)
                    if is_playlist and not is_vod:
                        raise RuntimeError('live_stream_unsupported')
                    use_hls = is_playlist

            if use_hls:
                if not ffmpeg_available():
                    raise RuntimeError('ffmpeg_not_found')
                path = build_output_path(title, 'mp4')
                cherrypy.engine.publish(
                    'app_notify', _('Info'),
                    _('Download started (HLS). Keep Macast running.'))
                download_hls(url, path)
            else:
                ext = extension_from_url(url)
                path = build_output_path(title, ext)
                cherrypy.engine.publish(
                    'app_notify', _('Info'),
                    _('Download started. Keep Macast running.'))
                download_progressive(url, path)

            self.last_path = path
            self.status = 'done'
            cherrypy.engine.publish(
                'app_notify', _('Info'),
                _('Download complete: {}').format(path))
            logger.info('download complete: {}'.format(path))
        except Exception as e:
            self.status = 'error'
            self.last_error = str(e)
            if path and os.path.exists(path) and os.path.getsize(path) == 0:
                try:
                    os.remove(path)
                except OSError:
                    pass
            msg = self._error_message(e)
            cherrypy.engine.publish('app_notify', _('Error'), msg)
            logger.error('download failed: {}'.format(e))
        finally:
            with self._lock:
                if self.status == 'running':
                    self.status = 'idle'

    def _error_message(self, error):
        _ = self._
        text = str(error)
        if text == 'ffmpeg_not_found' or 'ffmpeg_not_found' in text:
            return _('ffmpeg not found. Install ffmpeg to download HLS.')
        if text == 'live_stream_unsupported' or 'live_stream_unsupported' in text:
            return _('Live streams are not supported for download.')
        if text.startswith('ffmpeg_failed'):
            return _('Download failed: ffmpeg error')
        return _('Download failed: {}').format(text)
