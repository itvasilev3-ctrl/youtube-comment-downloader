"""Markdown export: comments laid out as threads, the way YouTube shows them.

* Top-level comments in the order they were downloaded (newest first or top,
  whichever was chosen), with the pinned comment first, like on YouTube.
* Replies indented under the comment they answer, oldest first (YouTube's
  reply order). Replies to replies are nested one level deeper.
* Each entry shows who posted it, when, likes, and creator/pinned/heart marks.
"""
from __future__ import annotations

import re
from collections import defaultdict
from datetime import datetime

SORT_LABEL = {'new': 'Newest first', 'time': 'Newest first', 'top': 'Top comments', 'relevance': 'Top comments'}
_INLINE = re.compile(r'([\\`*_\[\]<>|~])')
_LINE_START = re.compile(r'^(\s*)([#>+\-=]|\d+[.)])')


def _esc(text: str) -> str:
    """Escape Markdown so comment text renders literally."""
    text = _INLINE.sub(r'\\\1', text or '')
    return _LINE_START.sub(lambda m: m.group(1) + '\\' + m.group(2), text)


def _fmt_count(n):
    return '' if n is None else f'{n:,}'


def _when(c):
    if c.get('published_is_estimate', True):
        return c.get('time_text') or ''
    p = c.get('published') or ''
    try:
        return datetime.fromisoformat(p.replace('Z', '+00:00')).strftime('%Y-%m-%d %H:%M UTC')
    except ValueError:
        return p


def _header_line(c, uploader_heart):
    parts = [f'**{_esc(c.get("author") or "(unknown)")}**']
    if c.get('is_uploader'):
        parts[0] += ' 🎬 *creator*'
    when = _when(c)
    if when:
        parts.append(_esc(when))
    if c.get('like_count'):
        parts.append(f'👍 {_fmt_count(c["like_count"])}')
    marks = []
    if c.get('is_pinned'):
        marks.append('📌 pinned')
    if c.get('is_hearted'):
        marks.append(f'❤️ by {uploader_heart}')
    if c.get('updated') and c.get('published') and c['updated'] != c['published']:
        marks.append('*(edited)*')
    if marks:
        parts.append(' · '.join(marks))
    return ' · '.join(parts)


def _quote(text, indent):
    lines = _esc(text).split('\n') if text else ['*(empty)*']
    return '\n'.join(f'{indent}> {ln}'.rstrip() if ln.strip() else f'{indent}>' for ln in lines)


def build_markdown(data: dict) -> str:
    comments = data.get('comments') or []
    video = data.get('video') or {}
    v = data.get('verification') or {}
    passes = data.get('passes') or [{}]
    sort = passes[0].get('sort', 'new')
    method = data.get('method')
    estimated = method == 'scraper'
    uploader = video.get('channel') or 'creator'

    # ---- build the tree, keeping download order ----
    by_id = {c['id']: c for c in comments if c.get('id')}
    children = defaultdict(list)
    tops = []
    for c in comments:
        pid = c.get('parent_id')
        if pid and pid in by_id:
            children[pid].append(c)
        elif not pid:
            tops.append(c)
        else:  # orphan reply (parent missing): show it at top level, marked
            tops.append(dict(c, _orphan=True))

    # YouTube order: replies oldest first. API data has exact times, so sort them;
    # scraped replies already arrive in YouTube's order.
    if not estimated:
        for lst in children.values():
            lst.sort(key=lambda c: c.get('published') or '')
        if sort == 'time':
            tops.sort(key=lambda c: c.get('published') or '', reverse=True)
    # Pinned comment always on top, like on YouTube
    tops.sort(key=lambda c: 0 if c.get('is_pinned') else 1)

    st = v.get('stats') or {}
    out = []
    out.append(f'# {_esc(video.get("title") or video.get("id") or "YouTube comments")}\n')
    meta = [
        f'**Channel:** {_esc(video.get("channel") or "")}',
        f'**Video:** <{video.get("url", "")}>',
        f'**Downloaded:** {(data.get("downloaded_at") or "")[:16].replace("T", " ")} UTC',
        f'**Order:** {SORT_LABEL.get(sort, sort)}',
    ]
    out.append('  \n'.join(meta) + '\n')
    if st:
        out.append(f'**Comments:** {st.get("total", len(comments)):,} '
                   f'({st.get("top_level", 0):,} comments, {st.get("replies", 0):,} replies)'
                   + (f' · YouTube reports {v["reported_count"]:,}' if v.get('reported_count') is not None else '')
                   + '  ')
    if v:
        out.append(f'**Verification:** {v.get("overall", "").upper()}: {_esc(v.get("summary", ""))}\n')
    if estimated:
        out.append('*Times are as YouTube showed them on the download date ("2 days ago" means 2 days '
                   'before the download), so they are approximate.*\n')
    out.append('---\n')

    def render(c, depth, number=None):
        indent = '  ' * depth
        if depth == 0:
            head = _header_line(c, uploader)
            if c.get('_orphan'):
                head += ' · *(reply; parent comment not downloaded)*'
            out.append(f'### {number}. {head.replace("**", "", 2)}\n')  # heading is bold already
            out.append(_quote(c.get('text'), '') + '\n')
            kids = children.get(c['id'], [])
            if kids:
                total = c.get('reply_count_reported')
                n_all = _count_desc(c['id'])
                label = f'{n_all} repl{"y" if n_all == 1 else "ies"}'
                if total and total != n_all:
                    label += f' (YouTube shows {total:,})'
                out.append(f'**↳ {label}**\n')
                for k in kids:
                    render(k, 1)
                out.append('')
            out.append('---\n')
        else:
            out.append(f'{indent[:-2]}- {_header_line(c, uploader)}\n')
            out.append(_quote(c.get('text'), indent) + '\n')
            for k in children.get(c['id'], []):
                render(k, depth + 1)

    desc_cache = {}

    def _count_desc(cid):
        if cid not in desc_cache:
            desc_cache[cid] = sum(1 + _count_desc(k['id']) for k in children.get(cid, []))
        return desc_cache[cid]

    for i, c in enumerate(tops, 1):
        render(c, 0, i)

    if not tops:
        out.append('*No comments.*\n')
    return '\n'.join(out)
