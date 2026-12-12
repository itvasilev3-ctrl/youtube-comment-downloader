# YouTube Comment Downloader

A local web app that downloads every comment and reply under a YouTube video, then checks that nothing is missing.

## Start

Double-click `start.bat`, or run:

```powershell
python app.py
```

Then open http://127.0.0.1:5000

## Methods

- **Scraper (no API key):** reads comments the same way the YouTube page loads them, using yt-dlp. Dates are estimates ("2 years ago").
- **YouTube Data API v3:** needs a free API key from Google Cloud Console. Dates are exact. Quota is 10,000 units/day, roughly 1 unit per 100 comments.

Results are saved in `downloads/` as JSON (everything, including the verification report) and CSV (opens in Excel). The **Markdown** export shows the comments as threads, like YouTube does: each comment numbered in YouTube's order (pinned first), with replies indented under the comment they answer, oldest first. Every entry shows author, time, likes, and creator/pinned/heart marks.

## Verification checks

| Check | What it proves |
|---|---|
| Reached the end of the list | YouTube ran out of pages. yt-dlp sometimes stops quietly after broken pages. That case is detected, and the pass is retried automatically up to 2 times. |
| Total matches YouTube's count | Downloaded vs the number in YouTube's comment header. Small gaps are normal: the counter includes comments that are held for review, spam-filtered or deleted. |
| Every reply thread is complete | Each top-level comment's "N replies" is compared with the replies actually downloaded. Any thread that comes up short is listed. |
| Unique / parent present / fields | No duplicates, no replies without their parent, no comments missing ID, author or text. |
| Independent second pass (optional) | Downloads everything again in the other sort order and merges anything the first pass missed. |
| Re-verify button | Asks YouTube for its current count later and re-runs all the checks against the saved file. |

To update yt-dlp when YouTube changes something:

```powershell
python -m pip install -U yt-dlp
```
