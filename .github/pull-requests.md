# Pull request title and description

Many people who read our pull requests do not speak English as their first
language. The owner reads them too, and wants to understand a change in a few
seconds. So the title and the summary use simple, plain English, the kind a
high-school student can read on the first try.

The numbers below are a guide, not a law. Go over them when the change
needs it. What matters is that a reader understands the change quickly.

## Title

- Start with the area of the app, then a colon: `Search: …`, `Export: …`.
- Then one short sentence about what changes for the person using PixlStash.
  Aim for about 12 words after the colon.
- Say what happens now. Prefer "is now logged" to "no longer goes unlogged".
- Leave out function names, file names, flags and issue numbers.

## Summary

The description starts with the summary, before any heading.

- Usually two to four short sentences or bullets.
- Say what was wrong or missing, what is different now, and who will notice.
- Keep most sentences under about 20 words, with one idea per sentence.
- Do not use backticks, file names or function names in the summary.
- If there is an issue, put `Closes #N` on its own line after the summary.

## How to write it

- Write as if you are explaining the change to a colleague who uses the
  app but has not read the code.
- Choose the common word: "use", not "leverage"; "start", not "kick off".
- Write plain statements. Do not use wordplay, metaphors, idioms or clever
  phrasing. Plain is correct here, even when it sounds flat.
- Use the active voice: "The export now skips hidden pictures."
- Do not join several clauses with dashes, semicolons or "which".
  Write two sentences instead.

## Details for the reviewer

Put anything technical below the summary, under one `## Details` heading:
how the change works, review points you did not follow and why, overlap
with other branches, known limits. Use short bullets. You may name code
there, but the sentences stay short and plain. Most PRs need only a few
bullets. Test plans and paths on the owner's machine never go in a PR
(see "Say what to test, in the session, never in the PR").

This format replaces the template in any general PR-writing skill, such as
`mattpocock-skills:pr`.

## Examples

| Before | After |
|---|---|
| Files: a drive mounted below a reference folder no longer reads as deleted when unplugged | Reference folders: pictures on an unplugged drive now stay in the library |
| Search, tags and Models tab no longer wait behind background writes | Search and Models tab: answers come quickly even while pictures are being tagged |
| Watch folders: files a stopped import did not reach are no longer skipped | Watch folders: files left over from a stopped import are now imported later |

A summary, before:

> Search and the Models tab could take over a minute to answer on a library
> that was still being tagged and scored. Their reads went through the
> vault's single writer queue. `DBPriority.IMMEDIATE` only moves a task up
> the queue: it still waits for the write already running.

After:

> Search and the Models tab could take more than a minute to answer while
> new pictures were being tagged. They waited for background work to finish
> first. Now they read the library straight away.
>
> Closes #3230
