"""YouTube Comment Downloader - local web interface.

Run:  python app.py      then open http://127.0.0.1:5000
"""
from __future__ import annotations

import csv
import json
import os
import re
import threading
import time
import traceback
import uuid
from collections import OrderedDict, deque
from datetime import datetime, timezone

from flask import Flask, abort, jsonify, render_template, request, send_file

import downloader
from export_md import build_markdown
from verify import verify

BASE = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(BASE, 'downloads')
os.makedirs(OUT_DIR, exist_ok=True)
FILE_ID_RE = re.compile(r'^[A-Za-z0-9_-]{11}_\d{8}-\d{6}$')

app = Flask(__name__)
app.json.ensure_ascii = False
app.json.sort_keys = False

CSV_FIELDS = ['id', 'parent_id', 'is_reply', 'author', 'author_channel_id', 'text', 'like_count',
              'reply_count_reported', 'published', 'published_is_estimate', 'time_text',
              'is_pinned', 'is_hearted', 'is_uploader', 'author_url']


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------
class Job:
    def __init__(self, params):
        self.id = uuid.uuid4().hex[:12]
        self.params = params
        self.status = 'running'
        self.done = 0
        self.expected = None
        self.logs = deque(maxlen=400)
        self.cancel_requested = False
        self.scraped = 0
        self.base_done = 0
        self.error = None
        self.file_id = None
        self.verification = None
        self.video = None
        self.started = time.time()
        self.finished = None

    def log(self, msg):
        self.logs.append(f'[{datetime.now().strftime("%H:%M:%S")}] {msg}')

    def set_progress(self, done, expected=None):
        self.done = done
        if expected is not None:
            self.expected = expected

    def to_dict(self):
        return {
            'id': self.id, 'status': self.status, 'done': self.done, 'expected': self.expected,
            'logs': list(self.logs)[-150:], 'error': self.error, 'file_id': self.file_id,
            'verification': self.verification, 'video': self.video,
            'elapsed': round((self.finished or time.time()) - self.started, 1),
        }


JOBS: dict[str, Job] = {}


def _file_paths(fid):
    if not FILE_ID_RE.match(fid or ''):
        abort(404)
    return {
        'json': os.path.join(OUT_DIR, fid + '.json'),
        'csv': os.path.join(OUT_DIR, fid + '.csv'),
        'md': os.path.join(OUT_DIR, fid + '.md'),
        'summary': os.path.join(OUT_DIR, fid + '.summary.json'),
    }


def _write_json(path, data):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _write_csv(path, comments):
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction='ignore')
        w.writeheader()
        for c in comments:
            row = dict(c)
            row['is_reply'] = bool(c.get('parent_id'))
            w.writerow(row)


def _summary(fid, data):
    return {
        'file_id': fid,
        'video': data['video'],
        'method': data['method'],
        'downloaded_at': data['downloaded_at'],
        'verification': data['verification'],
    }


def save_result(result):
    vid = result['video']['id']
    fid = f'{vid}_{datetime.now().strftime("%Y%m%d-%H%M%S")}'
    p = _file_paths(fid)
    data = {k: v for k, v in result.items() if k != 'comments'}
    data['downloaded_at'] = datetime.now(timezone.utc).isoformat()
    data['verification'] = verify(result)
    data['comments'] = result['comments']
    _write_json(p['json'], data)
    _write_csv(p['csv'], result['comments'])
    _write_json(p['summary'], _summary(fid, data))
    return fid, data['verification']


def run_job(job: Job):
    prm = job.params
    try:
        vid = downloader.extract_video_id(prm['url'])
        job.video = {'id': vid}
        if prm['method'] == 'api':
            result = downloader.fetch_api(vid, prm['api_key'], job,
                                          order='relevance' if prm.get('sort') == 'top' else 'time')
        else:
            result = downloader.fetch_scraper(vid, job, sort=prm.get('sort', 'new'),
                                              cross_check=prm.get('cross_check', False))
        job.video = result['video']
        job.set_progress(len(result['comments']))
        job.log(f'Downloaded {len(result["comments"]):,} comments. Verifying and saving...')
        job.file_id, job.verification = save_result(result)
        job.log(f'Saved downloads/{job.file_id}.json and .csv  -  verification: {job.verification["overall"].upper()}')
        job.status = 'done'
    except downloader.Cancelled:
        job.status = 'cancelled'
        job.log('Cancelled. Nothing was saved.')
    except Exception as e:  # noqa: BLE001
        job.status = 'error'
        job.error = str(e)
        job.log('ERROR: ' + str(e))
        traceback.print_exc()
    finally:
        job.finished = time.time()


# ---------------------------------------------------------------------------
# Comment cache for browsing big files
# ---------------------------------------------------------------------------
_cache: OrderedDict = OrderedDict()
_cache_lock = threading.Lock()


def load_file(fid):
    p = _file_paths(fid)
    if not os.path.exists(p['json']):
        abort(404)
    mtime = os.path.getmtime(p['json'])
    with _cache_lock:
        hit = _cache.get(fid)
        if hit and hit[0] == mtime:
            _cache.move_to_end(fid)
            return hit[1]
    with open(p['json'], encoding='utf-8') as f:
        data = json.load(f)
    with _cache_lock:
        _cache[fid] = (mtime, data)
        while len(_cache) > 3:
            _cache.popitem(last=False)
    return data


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get('/')
def index():
    return render_template('index.html')


@app.post('/api/jobs')
def create_job():
    body = request.get_json(force=True) or {}
    url = (body.get('url') or '').strip()
    method = body.get('method', 'scraper')
    if method not in ('scraper', 'api'):
        return jsonify(error='Unknown method'), 400
    try:
        downloader.extract_video_id(url)
    except downloader.DownloadError as e:
        return jsonify(error=str(e)), 400
    if method == 'api' and not (body.get('api_key') or '').strip():
        return jsonify(error='An API key is required for the YouTube Data API method.'), 400
    job = Job({
        'url': url, 'method': method, 'api_key': (body.get('api_key') or '').strip(),
        'sort': 'top' if body.get('sort') == 'top' else 'new',
        'cross_check': bool(body.get('cross_check')),
    })
    JOBS[job.id] = job
    job.log(f'Started ({method}) for {url}')
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return jsonify(job_id=job.id)


@app.get('/api/jobs/<jid>')
def job_status(jid):
    job = JOBS.get(jid) or abort(404)
    return jsonify(job.to_dict())


@app.post('/api/jobs/<jid>/cancel')
def job_cancel(jid):
    job = JOBS.get(jid) or abort(404)
    job.cancel_requested = True
    job.log('Cancel requested...')
    return jsonify(ok=True)


@app.get('/api/files')
def list_files():
    out = []
    for name in os.listdir(OUT_DIR):
        if name.endswith('.summary.json'):
            try:
                with open(os.path.join(OUT_DIR, name), encoding='utf-8') as f:
                    out.append(json.load(f))
            except (OSError, ValueError):
                pass
    out.sort(key=lambda s: s.get('downloaded_at', ''), reverse=True)
    return jsonify(out)


@app.get('/api/files/<fid>')
def file_summary(fid):
    p = _file_paths(fid)
    if not os.path.exists(p['summary']):
        abort(404)
    with open(p['summary'], encoding='utf-8') as f:
        return jsonify(json.load(f))


@app.get('/api/files/<fid>/comments')
def file_comments(fid):
    data = load_file(fid)
    comments = data['comments']
    q = (request.args.get('q') or '').strip().lower()
    kind = request.args.get('kind', 'all')
    offset = max(0, int(request.args.get('offset', 0)))
    limit = min(500, max(1, int(request.args.get('limit', 100))))
    if kind == 'top':
        comments = [c for c in comments if not c.get('parent_id')]
    elif kind == 'replies':
        comments = [c for c in comments if c.get('parent_id')]
    if q:
        comments = [c for c in comments if q in (c.get('text') or '').lower()
                    or q in (c.get('author') or '').lower() or q == (c.get('id') or '').lower()
                    or q == (c.get('parent_id') or '').lower()]
    return jsonify(total=len(comments), offset=offset, items=comments[offset:offset + limit])


@app.get('/api/files/<fid>/download/<fmt>')
def file_download(fid, fmt):
    p = _file_paths(fid)
    if fmt == 'md':
        if not os.path.exists(p['json']):
            abort(404)
        # (re)build when missing or older than the data (e.g. after re-verify)
        if not os.path.exists(p['md']) or os.path.getmtime(p['md']) < os.path.getmtime(p['json']):
            tmp = p['md'] + '.tmp'
            with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
                f.write(build_markdown(load_file(fid)))
            os.replace(tmp, p['md'])
    elif fmt not in ('json', 'csv') or not os.path.exists(p[fmt]):
        abort(404)
    return send_file(p[fmt], as_attachment=True, download_name=f'comments_{fid}.{fmt}')


@app.post('/api/files/<fid>/reverify')
def file_reverify(fid):
    body = request.get_json(silent=True) or {}
    data = load_file(fid)
    vid = data['video']['id']
    api_key = (body.get('api_key') or '').strip()
    try:
        if data['method'] == 'api' and api_key:
            fresh = downloader.api_reported_count(vid, api_key)
            source = 'YouTube Data API statistics.commentCount (re-checked now)'
        else:
            fresh = downloader.probe_reported_count(vid)
            source = 'YouTube comment section header (re-checked now)'
    except Exception as e:  # noqa: BLE001
        return jsonify(error=f'Could not reach YouTube: {e}'), 502
    if fresh['reported_count'] is None:
        reported = data.get('reported_count')
    else:
        reported = fresh['reported_count']
    v = verify(data, reported_override=reported)
    v['reverified_at'] = datetime.now(timezone.utc).isoformat()
    v['reported_count_at_download'] = data.get('reported_count')
    v['reported_count_source'] = source
    data['verification'] = v
    p = _file_paths(fid)
    _write_json(p['json'], data)
    _write_json(p['summary'], _summary(fid, data))
    return jsonify(v)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    print(f'\n  YouTube Comment Downloader running at  http://127.0.0.1:{port}\n')
    app.run(host='127.0.0.1', port=port, threaded=True, debug=False)
