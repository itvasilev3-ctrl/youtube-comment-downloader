"""Comment download backends.

Two backends produce the same normalized result:

* ``scraper`` - uses yt-dlp to read comments the way the YouTube web page does.
  No API key needed. Timestamps are estimates ("3 years ago").
* ``api``     - uses the official YouTube Data API v3. Needs an API key, gives
  exact timestamps and exact per-thread reply counts.

Normalized comment fields:
    id, parent_id (None for top-level), author, author_channel_id, author_url,
    text, like_count, reply_count_reported, published (ISO, UTC),
    published_is_estimate, time_text, is_pinned, is_hearted, is_uploader
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timezone

import requests
import yt_dlp
from yt_dlp.extractor.youtube._video import YoutubeIE
from yt_dlp.utils import get_first, traverse_obj

VIDEO_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}$')


class Cancelled(Exception):
    pass


class DownloadError(Exception):
    pass


def extract_video_id(url_or_id: str) -> str:
    s = (url_or_id or '').strip()
    if VIDEO_ID_RE.match(s):
        return s
    patterns = [
        r'[?&]v=([A-Za-z0-9_-]{11})',
        r'youtu\.be/([A-Za-z0-9_-]{11})',
        r'/(?:shorts|live|embed|v|e)/([A-Za-z0-9_-]{11})',
    ]
    for p in patterns:
        m = re.search(p, s)
        if m:
            return m.group(1)
    raise DownloadError('Could not find a YouTube video ID in: %r' % s)


def parse_count(text):
    """'1,234 replies' -> 1234, '1.2K replies' -> 1200 (approximate). Returns (value, is_exact)."""
    if text is None:
        return None, True
    text = str(text).strip()
    if text == '':
        return 0, True
    m = re.search(r'([\d][\d,.\s ]*)\s*([KMB])?', text, re.I)
    if not m:
        return None, True
    num, suffix = m.group(1), (m.group(2) or '').upper()
    num = re.sub(r'[\s ]', '', num)
    if suffix:
        value = float(num.replace(',', '.') if num.count(',') == 1 and '.' not in num else num.replace(',', ''))
        mult = {'K': 1_000, 'M': 1_000_000, 'B': 1_000_000_000}[suffix]
        return int(value * mult), False
    return int(num.replace(',', '').replace('.', '')), True


# ---------------------------------------------------------------------------
# yt-dlp hook: yt-dlp drops YouTube's per-comment reply count, so we wrap its
# comment parser to keep it (needed for per-thread verification), and to report
# live progress / honour cancellation for the job running in this thread.
# ---------------------------------------------------------------------------
_tls = threading.local()
_orig_extract_comment = YoutubeIE._extract_comment


def _patched_extract_comment(self, entities, parent=None):
    job = getattr(_tls, 'job', None)
    if job is not None and job.cancel_requested:
        raise Cancelled()
    comment = _orig_extract_comment(self, entities, parent)
    if comment is not None:
        payload = get_first(entities, ('payload', 'commentEntityPayload', {dict}))
        a11y = traverse_obj(payload, ('toolbar', 'replyCountA11y', {str}))
        raw = traverse_obj(payload, ('toolbar', 'replyCount', {str}))
        value, exact = parse_count(a11y if a11y is not None else raw)
        comment['_reply_count'] = value
        comment['_reply_count_exact'] = exact
        if job is not None:
            job.scraped += 1
            if job.scraped % 20 == 0:
                job.set_progress(job.base_done + job.scraped, job.expected)
    return comment


if getattr(YoutubeIE, '_ytc_patched', False) is False:
    YoutubeIE._extract_comment = _patched_extract_comment
    YoutubeIE._ytc_patched = True


class _ProbeDone(Exception):
    pass


class _YtdlpLogger:
    def __init__(self, job=None, probe=False):
        self.job = job
        self.probe = probe
        self.expected = None
        self.warnings = []
        self.errors = []

    def _handle(self, msg):
        m = re.search(r'Downloading ~(\d+) comments', msg)
        if m:
            self.expected = int(m.group(1))
            if self.job:
                self.job.expected = self.expected
            if self.probe:
                raise _ProbeDone()
        if self.job and ('comment' in msg.lower() or 'Extracting' in msg):
            self.job.log(re.sub(r'^\[youtube\]\s*', '', msg.strip()))

    def debug(self, msg):
        self._handle(msg)

    def info(self, msg):
        self._handle(msg)

    def warning(self, msg):
        if 'JavaScript runtime' in msg or 'formats' in msg.lower():
            return  # irrelevant for comments (we never download the video)
        self.warnings.append(msg)
        if self.job:
            self.job.log('WARNING: ' + msg)

    def error(self, msg):
        self.errors.append(msg)
        if self.job:
            self.job.log('ERROR: ' + msg)


def _base_opts(logger, sort=None):
    opts = {
        'skip_download': True,
        'getcomments': True,
        'ignoreerrors': True,          # keep partial comments if YouTube fails mid-way
        'ignore_no_formats_error': True,
        'logger': logger,
        'quiet': True,
        'no_warnings': False,
        'extractor_retries': 8,
        'retries': 10,
    }
    if sort:
        opts['extractor_args'] = {'youtube': {'comment_sort': [sort]}}
    return opts


def probe_reported_count(video_id: str):
    """Ask YouTube how many comments it currently reports (exact header number).

    Stops right after the comment header is read, so it is fast."""
    logger = _YtdlpLogger(probe=True)
    url = f'https://www.youtube.com/watch?v={video_id}'
    with yt_dlp.YoutubeDL(_base_opts(logger)) as ydl:
        try:
            info = ydl.extract_info(url, download=False)
        except _ProbeDone:
            info = None
    return {
        'reported_count': logger.expected,
        'title': (info or {}).get('title'),
    }


def _ts_to_iso(ts):
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _normalize_ytdlp(c):
    parent = c.get('parent')
    return {
        'id': c.get('id'),
        'parent_id': None if parent in (None, 'root') else parent,
        'author': c.get('author'),
        'author_channel_id': c.get('author_id'),
        'author_url': c.get('author_url'),
        'text': c.get('text'),
        'like_count': c.get('like_count'),
        'reply_count_reported': c.get('_reply_count'),
        'reply_count_exact': c.get('_reply_count_exact', True),
        'published': _ts_to_iso(c.get('timestamp')),
        'published_is_estimate': True,
        'time_text': c.get('_time_text'),
        'is_pinned': bool(c.get('is_pinned')),
        'is_hearted': bool(c.get('is_favorited')),
        'is_uploader': bool(c.get('author_is_uploader')),
    }


def _scrape_pass(video_id, job, sort):
    logger = _YtdlpLogger(job=job)
    job.scraped = 0
    _tls.job = job
    try:
        with yt_dlp.YoutubeDL(_base_opts(logger, sort)) as ydl:
            info = ydl.extract_info(f'https://www.youtube.com/watch?v={video_id}', download=False)
    finally:
        _tls.job = None
    if job.cancel_requested:
        raise Cancelled()
    if not info:
        raise DownloadError('; '.join(logger.errors) or 'yt-dlp could not read the video')
    comments = info.get('comments')
    disabled = comments is None
    # yt-dlp sets comment_count=None when extraction stopped with an error
    interrupted = (not disabled) and info.get('comment_count') is None
    # ...but when YouTube keeps returning broken pages yt-dlp only warns "Giving up after N
    # retries" (or "comments looping") and ends the list early WITHOUT an error. Catch that.
    incomplete = any(('Giving up after' in w) or ('looping' in w) for w in logger.warnings + logger.errors)
    return {
        'info': info,
        'comments': comments or [],
        'reported_count': logger.expected,
        'comments_disabled': disabled,
        'interrupted': interrupted,
        'incomplete': incomplete,
        'warnings': logger.warnings,
        'errors': logger.errors,
    }


SORT_NAME = {'new': 'newest first', 'top': 'top comments'}
MAX_RETRY_PASSES = 2


def fetch_scraper(video_id, job, sort='new', cross_check=False):
    raw, seen = [], set()
    dup_count = 0
    passes = []
    info, reported = None, None

    def run_pass(label, s):
        nonlocal info, reported, dup_count
        job.log(f'{label}: scraping comments ({SORT_NAME[s]})')
        job.base_done = 0  # progress bar shows the current pass
        p = _scrape_pass(video_id, job, s)
        info = info or p['info']
        if reported is None:
            reported = p['reported_count']
        new = 0
        pass_ids = set()
        for c in p['comments']:
            cid = c.get('id')
            if cid in pass_ids:
                dup_count += 1
                continue
            pass_ids.add(cid)
            if cid in seen:
                continue
            seen.add(cid)
            raw.append(c)
            new += 1
        entry = {
            'label': label, 'sort': s, 'downloaded': len(p['comments']),
            'interrupted': p['interrupted'], 'incomplete': p['incomplete'],
            'warnings': p['warnings'], 'errors': p['errors'], 'new_found': new,
            'comments_disabled': p['comments_disabled'],
        }
        passes.append(entry)
        if p['incomplete'] or p['interrupted']:
            job.log(f'{label} was cut short by YouTube after {len(p["comments"]):,} comments.')
        if len(passes) > 1:
            job.log(f'{label} found {new:,} comment(s) not seen before (merged). Total now {len(raw):,}.')
        return entry

    first = run_pass('Pass 1', sort)
    # YouTube sometimes serves broken pages; retry the main pass until one run reaches the end.
    attempt = 0
    while (first['incomplete'] or first['interrupted']) and attempt < MAX_RETRY_PASSES \
            and not first['comments_disabled']:
        attempt += 1
        first = run_pass(f'Retry {attempt}', sort)

    if cross_check and not passes[0]['comments_disabled']:
        other = 'top' if sort == 'new' else 'new'
        cc = run_pass('Cross-check', other)
        cc['cross_check'] = True

    complete = any(not (p['incomplete'] or p['interrupted']) for p in passes)
    return {
        'method': 'scraper',
        'video': {
            'id': video_id,
            'title': info.get('title'),
            'channel': info.get('channel') or info.get('uploader'),
            'channel_id': info.get('channel_id'),
            'url': f'https://www.youtube.com/watch?v={video_id}',
        },
        'reported_count': reported,
        'reported_count_source': 'YouTube comment section header',
        'comments_disabled': passes[0]['comments_disabled'],
        'interrupted': not complete,
        'duplicates_removed': dup_count,
        'passes': passes,
        'comments': [_normalize_ytdlp(c) for c in raw],
    }


# ---------------------------------------------------------------------------
# YouTube Data API v3 backend
# ---------------------------------------------------------------------------
API = 'https://www.googleapis.com/youtube/v3/'


def _api_get(session, endpoint, params, job):
    for attempt in range(6):
        if job and job.cancel_requested:
            raise Cancelled()
        try:
            r = session.get(API + endpoint, params=params, timeout=30)
        except requests.RequestException as e:
            if attempt == 5:
                raise DownloadError(f'Network error: {e}')
            time.sleep(2 ** attempt)
            continue
        if r.status_code == 200:
            return r.json()
        try:
            err = r.json().get('error', {})
            reason = (err.get('errors') or [{}])[0].get('reason', '')
            message = err.get('message', r.text[:200])
        except ValueError:
            reason, message = '', r.text[:200]
        if r.status_code >= 500 or reason in ('rateLimitExceeded', 'userRateLimitExceeded', 'backendError'):
            time.sleep(2 ** attempt)
            continue
        if reason == 'commentsDisabled':
            raise _CommentsDisabled()
        raise DownloadError(f'YouTube API error ({r.status_code} {reason}): {message}')
    raise DownloadError('YouTube API kept failing after retries')


class _CommentsDisabled(Exception):
    pass


def _normalize_api(snippet, cid, parent_id, reply_count=None, channel_id=None):
    author_ch = (snippet.get('authorChannelId') or {}).get('value')
    return {
        'id': cid,
        'parent_id': parent_id,
        'author': snippet.get('authorDisplayName'),
        'author_channel_id': author_ch,
        'author_url': snippet.get('authorChannelUrl'),
        'text': snippet.get('textOriginal') if snippet.get('textOriginal') is not None else snippet.get('textDisplay'),
        'like_count': snippet.get('likeCount'),
        'reply_count_reported': reply_count,
        'reply_count_exact': True,
        'published': snippet.get('publishedAt'),
        'published_is_estimate': False,
        'time_text': snippet.get('publishedAt'),
        'updated': snippet.get('updatedAt'),
        'is_pinned': False,
        'is_hearted': False,
        'is_uploader': bool(channel_id and author_ch == channel_id),
    }


def fetch_api(video_id, api_key, job, order='time'):
    s = requests.Session()
    job.log('Reading video details from YouTube Data API')
    vid = _api_get(s, 'videos', {'part': 'snippet,statistics', 'id': video_id, 'key': api_key}, job)
    items = vid.get('items') or []
    if not items:
        raise DownloadError('Video not found (private, deleted or wrong ID).')
    snippet, stats = items[0].get('snippet', {}), items[0].get('statistics', {})
    channel_id = snippet.get('channelId')
    reported = int(stats['commentCount']) if 'commentCount' in stats else None
    job.expected = reported
    job.log(f'YouTube reports {reported} comments')

    comments, seen, dups = [], set(), 0
    disabled = False

    def add(c):
        nonlocal dups
        if c['id'] in seen:
            dups += 1
            return
        seen.add(c['id'])
        comments.append(c)
        if len(comments) % 50 == 0:
            job.set_progress(len(comments), reported)

    try:
        token, page = None, 0
        while True:
            page += 1
            params = {'part': 'snippet,replies', 'videoId': video_id, 'maxResults': 100,
                      'textFormat': 'plainText', 'order': order, 'key': api_key}
            if token:
                params['pageToken'] = token
            data = _api_get(s, 'commentThreads', params, job)
            job.log(f'Thread page {page}: {len(data.get("items", []))} threads ({len(comments)}/~{reported})')
            for th in data.get('items', []):
                ts = th['snippet']
                top = ts['topLevelComment']
                total_replies = ts.get('totalReplyCount', 0)
                add(_normalize_api(top['snippet'], top['id'], None, total_replies, channel_id))
                inline = (th.get('replies') or {}).get('comments') or []
                if total_replies and len(inline) >= total_replies:
                    for r in inline:
                        add(_normalize_api(r['snippet'], r['id'], top['id'], None, channel_id))
                elif total_replies:
                    rtoken = None
                    while True:
                        rp = {'part': 'snippet', 'parentId': top['id'], 'maxResults': 100,
                              'textFormat': 'plainText', 'key': api_key}
                        if rtoken:
                            rp['pageToken'] = rtoken
                        rd = _api_get(s, 'comments', rp, job)
                        for r in rd.get('items', []):
                            add(_normalize_api(r['snippet'], r['id'], top['id'], None, channel_id))
                        rtoken = rd.get('nextPageToken')
                        if not rtoken:
                            break
            token = data.get('nextPageToken')
            if not token:
                break
    except _CommentsDisabled:
        disabled = True
        job.log('Comments are disabled for this video.')

    job.set_progress(len(comments), reported)
    return {
        'method': 'api',
        'video': {
            'id': video_id,
            'title': snippet.get('title'),
            'channel': snippet.get('channelTitle'),
            'channel_id': channel_id,
            'url': f'https://www.youtube.com/watch?v={video_id}',
        },
        'reported_count': reported,
        'reported_count_source': 'YouTube Data API statistics.commentCount',
        'comments_disabled': disabled,
        'interrupted': False,
        'duplicates_removed': dups,
        'passes': [{'label': 'Pass 1', 'sort': order, 'downloaded': len(comments) + dups,
                    'interrupted': False, 'incomplete': False,
                    'warnings': [], 'errors': [], 'new_found': len(comments)}],
        'comments': comments,
    }


def api_reported_count(video_id, api_key):
    data = _api_get(requests.Session(), 'videos',
                    {'part': 'snippet,statistics', 'id': video_id, 'key': api_key}, None)
    items = data.get('items') or []
    if not items:
        return {'reported_count': None, 'title': None}
    stats = items[0].get('statistics', {})
    return {'reported_count': int(stats['commentCount']) if 'commentCount' in stats else None,
            'title': items[0].get('snippet', {}).get('title')}
