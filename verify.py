"""Completeness verification for a downloaded comment set.

Each check returns {id, name, status, detail, [items]} with status one of
pass | warn | fail | info.  The overall status is the worst one.
"""
from __future__ import annotations

import math
from collections import defaultdict

ORDER = {'pass': 0, 'info': 0, 'warn': 1, 'fail': 2}


def _check(cid, name, status, detail, items=None):
    c = {'id': cid, 'name': name, 'status': status, 'detail': detail}
    if items:
        c['items'] = items
    return c


def compute_stats(comments):
    top = sum(1 for c in comments if not c.get('parent_id'))
    authors = {c.get('author_channel_id') or c.get('author') for c in comments}
    return {
        'total': len(comments),
        'top_level': top,
        'replies': len(comments) - top,
        'unique_authors': len(authors - {None}),
        'threads_with_replies': sum(1 for c in comments if not c.get('parent_id')
                                    and (c.get('reply_count_reported') or 0) > 0),
    }


def verify(result, reported_override=None):
    comments = result.get('comments') or []
    checks = []
    reported = reported_override if reported_override is not None else result.get('reported_count')
    n = len(comments)

    # 1. Extraction finished ------------------------------------------------
    passes = result.get('passes') or []
    pass_lines = [
        f'{p.get("label", "Pass")} ({p.get("sort")}): read {p.get("downloaded", 0):,} comments, '
        f'{p.get("new_found", 0):,} new - '
        + ('CUT SHORT by YouTube' if (p.get('incomplete') or p.get('interrupted')) else 'reached the end')
        for p in passes
    ]
    if result.get('comments_disabled'):
        checks.append(_check('finished', 'Comments available', 'info',
                             'Comments are disabled (or unavailable) for this video, so there is nothing to download.'))
    elif result.get('interrupted'):
        checks.append(_check('finished', 'Download reached the end of the comment list', 'fail',
                             'Every pass stopped before YouTube ran out of comment pages '
                             '(YouTube kept sending broken pages, a network error, or cancel). Run it again later.',
                             pass_lines))
    else:
        retried = sum(1 for p in passes if p.get('incomplete') or p.get('interrupted'))
        checks.append(_check('finished', 'Download reached the end of the comment list', 'pass',
                             'YouTube returned no further pages: the comment list was read to the end.'
                             + (f' ({retried} other pass(es) were cut short by YouTube; see details.)' if retried else ''),
                             pass_lines if len(passes) > 1 else None))

    # 2. Total vs YouTube's own counter -------------------------------------
    if reported is None:
        checks.append(_check('total', "Total matches YouTube's comment count", 'info',
                             'YouTube did not report a comment count for this video, so the total cannot be compared.'))
    else:
        gap = reported - n
        pct = (n / reported * 100) if reported else 100.0
        tol = max(2, math.ceil(reported * 0.005))
        base = f'Downloaded {n:,} of {reported:,} reported by YouTube ({pct:.2f}%).'
        if gap <= 0:
            status = 'pass'
            detail = base + (' All reported comments were downloaded.' if gap == 0 else
                             f' {-gap:,} more than the counter: YouTube\'s counter often lags behind new comments.')
        elif gap <= tol:
            status = 'pass'
            detail = (base + f' {gap:,} missing is within normal tolerance: YouTube\'s counter also counts '
                      'comments held for review, removed as spam or deleted, which nobody can download.')
        elif reported and gap / reported <= 0.03:
            status = 'warn'
            detail = (base + f' {gap:,} missing. Small gaps are usually hidden/held/spam-filtered comments, '
                      'but a cross-check pass may recover some.')
        else:
            status = 'fail'
            detail = base + f' {gap:,} missing: the download is incomplete. Try again, or use the cross-check pass.'
        checks.append(_check('total', "Total matches YouTube's comment count", status, detail))

    # 3. Duplicates ---------------------------------------------------------
    ids = [c.get('id') for c in comments]
    missing_ids = sum(1 for i in ids if not i)
    dup_in_file = len(ids) - len(set(ids))
    removed = result.get('duplicates_removed', 0)
    if dup_in_file:
        checks.append(_check('unique', 'Every comment is unique', 'fail',
                             f'{dup_in_file} duplicate comment IDs in the saved data.'))
    else:
        checks.append(_check('unique', 'Every comment is unique', 'pass',
                             'No duplicate comment IDs.' + (f' ({removed} duplicate(s) returned by YouTube were removed while downloading.)' if removed else '')))

    # 4. Orphan replies -----------------------------------------------------
    id_set = set(ids)
    orphans = [c['id'] for c in comments if c.get('parent_id') and c['parent_id'] not in id_set]
    if orphans:
        checks.append(_check('orphans', 'Every reply has its parent comment', 'fail',
                             f'{len(orphans)} repl(ies) point to a parent comment that was not downloaded.',
                             orphans[:50]))
    else:
        checks.append(_check('orphans', 'Every reply has its parent comment', 'pass',
                             'All replies belong to a downloaded comment.'))

    # 5. Per-thread reply counts --------------------------------------------
    children = defaultdict(list)
    for c in comments:
        if c.get('parent_id'):
            children[c['parent_id']].append(c['id'])
    desc_cache = {}

    def descendants(cid, depth=0):
        if cid in desc_cache:
            return desc_cache[cid]
        total = 0
        if depth < 50:
            for ch in children.get(cid, ()):
                total += 1 + descendants(ch, depth + 1)
        desc_cache[cid] = total
        return total

    # YouTube's "N replies" under a top-level comment is the size of the whole thread
    # (nested replies included), so compare it with all descendants. Counts shown on
    # replies themselves are not reliable (YouTube flattens deep nesting), so they are skipped.
    threads_checked, short_threads, short_total, expected_replies, over = 0, [], 0, 0, 0
    tops = [c for c in comments if not c.get('parent_id')]
    for c in tops:
        rc = c.get('reply_count_reported')
        if not rc:
            continue
        threads_checked += 1
        got = descendants(c['id'])
        need = rc if c.get('reply_count_exact', True) else math.floor(rc * 0.95)
        expected_replies += rc
        if got < need:
            short_total += rc - got
            short_threads.append({
                'id': c['id'], 'author': c.get('author'), 'reported': rc,
                'exact': c.get('reply_count_exact', True), 'downloaded': got,
                'text': (c.get('text') or '')[:120],
            })
        elif got > rc:
            over += got - rc
    thread_sum = len(tops) + expected_replies
    if threads_checked == 0:
        checks.append(_check('threads', 'Every reply thread is complete', 'info' if n else 'pass',
                             'No comment has replies according to YouTube.' if n else 'No comments.'))
    elif not short_threads:
        checks.append(_check('threads', 'Every reply thread is complete', 'pass',
                             f'All {threads_checked:,} threads with replies contain as many replies as YouTube shows '
                             f'under each comment ({expected_replies:,} replies expected, '
                             f'{sum(descendants(c["id"]) for c in tops):,} downloaded).'))
    else:
        share = short_total / max(1, expected_replies)
        status = 'warn' if share <= 0.02 or short_total <= 2 else 'fail'
        short_threads.sort(key=lambda t: t['reported'] - t['downloaded'], reverse=True)
        checks.append(_check('threads', 'Every reply thread is complete', status,
                             f'{len(short_threads):,} of {threads_checked:,} threads have fewer replies than YouTube shows '
                             f'({short_total:,} of {expected_replies:,} replies short). Replies that are held for review '
                             'or removed still count in YouTube\'s number.',
                             short_threads[:100]))

    # 6. Data integrity -----------------------------------------------------
    no_text = sum(1 for c in comments if not (c.get('text') or '').strip())
    no_author = sum(1 for c in comments if not c.get('author'))
    if missing_ids:
        checks.append(_check('fields', 'Each comment has ID, author and text', 'fail',
                             f'{missing_ids} comment(s) without ID.'))
    elif no_text or no_author:
        checks.append(_check('fields', 'Each comment has ID, author and text', 'warn',
                             f'{no_text} comment(s) with empty text, {no_author} without author name.'))
    else:
        checks.append(_check('fields', 'Each comment has ID, author and text', 'pass',
                             'All comments have an ID, author and text.'))

    # 7. Cross-check pass ---------------------------------------------------
    cc = next((p for p in passes if p.get('cross_check')), None)
    if cc:
        new = cc.get('new_found', 0)
        cut = cc.get('incomplete') or cc.get('interrupted')
        if new == 0 and not cut:
            status, detail = 'pass', (f'A second, independent download sorted by "{cc["sort"]}" read '
                                      f'{cc["downloaded"]:,} comments and found none missing from the first pass.')
        elif new == 0:
            status, detail = 'warn', (f'The second download (sorted by "{cc["sort"]}") was cut short by YouTube after '
                                      f'{cc["downloaded"]:,} comments, so it only partly confirms the first pass. '
                                      'It found nothing new in the part it read.')
        else:
            status, detail = 'warn', (f'The second download (sorted by "{cc["sort"]}") found {new:,} comment(s) the '
                                      'first pass missed. They are merged into this file.')
        checks.append(_check('crosscheck', 'Independent second pass agrees', status, detail))

    # 8. YouTube / yt-dlp warnings --------------------------------------------
    warns = [w for p in passes for w in (p.get('warnings') or []) + (p.get('errors') or [])]
    retries = [w for w in warns if 'Retrying (' in w]
    serious = [w for w in warns if w not in retries]
    # "Giving up"/incomplete-data warnings are already judged by the checks above
    other = [w for w in serious if 'Giving up' not in w and 'ncomplete data' not in w]
    if serious and not other and not result.get('interrupted'):
        checks.append(_check('warnings', 'No errors from YouTube', 'info',
                             f'YouTube sent broken pages ({len(retries)} retries); where a pass was cut short '
                             'it is reported above.', serious[:20]))
    elif serious:
        checks.append(_check('warnings', 'No errors from YouTube', 'warn' if not result.get('interrupted') else 'fail',
                             f'{len(serious)} warning(s)/error(s) while downloading'
                             + (f', plus {len(retries)} page retries.' if retries else '.'), serious[:20]))
    elif result.get('method') == 'scraper':
        checks.append(_check('warnings', 'No errors from YouTube', 'pass',
                             'No looping pages, data errors or failures.'
                             + (f' YouTube sent {len(retries)} broken page(s) that succeeded on retry.' if retries else '')))

    worst = max((ORDER[c['status']] for c in checks), default=0)
    overall = {0: 'pass', 1: 'warn', 2: 'fail'}[worst]
    summary = {
        'pass': 'Verified: all available comments were downloaded.',
        'warn': 'Probably complete, with small gaps worth reviewing.',
        'fail': 'Incomplete: some comments are missing.',
    }[overall]
    return {
        'overall': overall,
        'summary': summary,
        'reported_count': reported,
        'stats': compute_stats(comments),
        'checks': checks,
    }
