# Issue title and description

Issues follow the same plain English as pull requests
(`.github/pull-requests.md`). Many readers do not speak English as their
first language. The owner wants to understand an issue in a few seconds.
So the title and the summary use simple words, the kind a high-school
student can read on the first try.

The numbers below are a guide, not a law. What matters is that a reader
understands the problem quickly.

## Title

- Start with the area of the app, then a colon: `Search: …`, `Export: …`.
- Then one short sentence about what goes wrong for the person using
  PixlStash, or what they want to do. Aim for about 12 words after the colon.
- Describe the problem as it is now: "Export: hidden pictures are included".
  Do not write the fix in the title.
- Leave out function names, file names, flags, numbers from your own
  machine and issue numbers. Put "follow-up to #N" in the summary instead.
- One problem per issue. If the title needs "and" or a semicolon, it is
  probably two issues.

## Summary

The description starts with the summary, before any heading.

- Usually two to four short sentences or bullets.
- Say what goes wrong, who sees it, and when. For a feature, say what the
  person wants to do and why they cannot do it today.
- If it can lose or expose data, say so in the first sentence.
- Keep most sentences under about 20 words, with one idea per sentence.
- Do not use backticks, file names or function names in the summary.
- If it comes from a PR or a review, say so here: "Found in the review of #N."

## How to write it

The rules in "How to write it" in `.github/pull-requests.md` apply here too:
the common word, plain statements, the active voice, and two sentences
instead of one joined by dashes or semicolons.

## Details for whoever fixes it

Put anything technical below the summary, under one `## Details` heading:
steps to reproduce, where the code goes wrong, a suggested direction, and
what "fixed" means. Use short bullets. You may name code there, but the
sentences stay short and plain.

An issue is public and permanent, like a PR. Never put a path under
`$HOME`, a listing of the owner's library or models, their disk usage, or
a private address into one. Use the stand-in values from `CLAUDE.md`.

## Lists of follow-ups

A follow-up issue that collects many small items keeps the same shape.
Its title is the one place where PR numbers are fine:
"Follow-ups from the reviews of #N to #M" says what the list is.

- The summary says, in plain words, what the list is and whether anything
  in it is urgent.
- Group the items under a heading per area of the app.
- Each item starts with one plain sentence about what goes wrong. For a
  missing test or a tidy-up, that sentence says what is missing instead.
  The code names and line numbers come after that sentence, not before it.

Before:

> - [ ] `predicate_filter.py` (~299-300): `character_id`'s `int()` is
>   outside the `try`, so `³` (passes `isdigit()`) gives a 500 on save and
>   in the listing.

After:

> - [ ] A smart set with an odd digit in a person id causes a server
>   error when it is saved or listed. In `predicate_filter.py` (~299),
>   `int()` runs outside the `try`. Use `isdecimal()` or move it inside.

## Examples

| Before | After |
|---|---|
| Watermark tokens can still be served an old unmarked cached render (#2982 follow-up) | Watermark links: an old cached picture can still be shown without its watermark |
| Watermark tokens get video unmarked; export status and download don't check who started them | Two issues. Watermark links: a video can be opened without the watermark. Export: any access token can download an export it did not start |
| Search: free-text search takes 8-17 s on a 36k-picture library (per-image INFO logging + duplicated Levenshtein loop) | Search: a text search takes many seconds on a large library |

A summary, before:

> On `GET /pictures/{id}.{ext}`, the cached `{stem}_watermarked{ext}`
> render is served before the check #2982 added for whether a watermark is
> available.

After:

> A watermark link can show a picture without its watermark. This happens
> on a server that once ran without its watermark file. The server kept
> unmarked copies from that time and still shows them.
>
> Found in the review of #2982.
