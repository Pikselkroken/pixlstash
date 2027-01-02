# Comparing searches

These tools answer two questions about a change to the text search: are the
results better, and are they faster? They run the real app and its real search
endpoint on a library made for the purpose. They never open your own library.

Run everything from the checkout, in the app's Python environment.

## Quick start

```bash
tool() { python "scripts/search_eval/$1.py" "${@:2}"; }
HOME_DIR=~/search-eval/photos            # a new folder outside any checkout

tool library new "$HOME_DIR"             # an empty library with its own login
tool serve "$HOME_DIR" --work            # terminal 1: also tags and describes
tool library add "$HOME_DIR" PHOTOS      # terminal 2: upload a folder
# Wait until the pictures are tagged and described. Then start serve.py again
# without --work, so that nothing rewrites the library while you measure.
tool library share "$HOME_DIR"           # links to 0, 1, 10, 50, 90, 99, 100 %
tool collect "$HOME_DIR" QUERIES ANSWERS --arms head,both
tool report QUERIES ANSWERS > report.md
```

QUERIES has one JSON object per line. `coco.py` writes such a file for photos of
the [COCO](https://cocodataset.org) dataset, with the right answers in it.
`collect.py` can be stopped and started again: it only sends what is missing.

## The searches ("arms")

Each request names its arm in the header `X-Search-Arm`.

| Arm | What it is |
|---|---|
| `head` | the search PixlStash uses today |
| `neither`, `cache`, `index`, `both` | the new search without its two speed-ups, with one, with both. All four give the same results. |
| `soft`, `subject`, `numeric` | the new search without some of its checks (`both` has all of them) |
| `counts-tags`, `counts-descriptions`, `counts-both` | the new search, where "2 dogs" also finds "two dogs" |
| `without-tags`, `without-sbert`, `without-clip`, `without-texts` | the new search without one kind of evidence: the tags, the text embeddings, the image embeddings, or the words in texts |
| `veto` | drops pictures whose tags state only another number |
| `original` | the tag score that was tried first, which wants half of the words |
| `original-neither`, `original-cache`, `original-index` | the same with fewer speed-ups (`original` has both) |
| `original-35`, `stepped`, `wide`, `bonuses` | that score with other limits, or with a bonus for whole labels and neighbours |
| `strict`, `broad` | the tag score that was tried next, in its two settings |
| `rerank-minilm`, `rerank-ettin` | a small model reorders the first ten |

From `veto` on, the rows are not part of PixlStash. They only run here. The
rows from `original` to `broad` need the files of the trials, with
`--trials DIR`. The last row needs its models, with `--models DIR`.

The scorers of the trials know nothing about permissions. So they get a copy
that holds only the tags of the pictures the request may see. The first search
over a set of pictures makes that copy, and tags that change later are not in
it. The time it takes is the stage `copy`.

`report.py --why ARM` also says which evidence let in the first ten results of an
arm, right ones and others.

## Your own library, judged by you

1. Take a snapshot in PixlStash. Never copy `vault.db` while the app runs: the
   copy can miss the latest changes, and `library.py` refuses it.
2. Make a library from it. It has a login of its own, and no path in it leads
   to your folders any more:

   ```bash
   tool library new "$HOME_DIR" --from .../snapshots/YYYY/MM/DD/ID.sqlite.zst
   ```

3. To see the pictures while judging, copy the files of your image folder and
   its `.pixlstash-thumbnails` into `$HOME_DIR/config/pixlstash/images`. Leave
   out `vault.db*` and `snapshots`. Pictures of a reference folder go below
   `$HOME_DIR/folders`, under their full old path.
4. Keep the models local and offline, then start the server and make the links:

   ```bash
   export HF_HOME=~/.cache/huggingface HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
   tool serve "$HOME_DIR"
   tool library share "$HOME_DIR"
   ```

5. Fill in the plan (a CSV file, its columns are in `pilot.py`). `plan` sends
   nothing. It says what is missing and splits the searches, so that you tune on
   one part and test on the other:

   ```bash
   tool pilot plan PLAN.csv FOLDER --tuning 0.5
   tool collect "$HOME_DIR" FOLDER/held-out.jsonl ANSWERS --keep 1000
   tool pilot pool "$HOME_DIR" FOLDER/held-out.jsonl ANSWERS POOL
   tool pilot judge "$HOME_DIR" POOL GRADES
   tool report FOLDER/held-out.jsonl ANSWERS --grades GRADES
   ```

   The page of `judge` shows the pictures in random order. It does not say which
   search found one, or at which place. Stop whenever you like and start the
   same command again.

Queries, answers and grades say what is in a library. The tools do not write
them into a Git checkout. The report leaves out the text of the searches unless
you add `--texts`.

## Speed

```bash
tool library grow "$HOME_DIR" --to 36000      # with the server stopped
tool collect "$HOME_DIR" QUERIES ANSWERS --phase repeat --trials 5
tool collect "$HOME_DIR" QUERIES ANSWERS --clients 4 --writes 5
```

- `--phase unseen` encodes the text in every request, `repeat` sends each request
  once before it counts (one client, no writes), and `cold` needs a fresh server
  for every trial:

  ```bash
  for trial in 0 1 2 3 4; do
      python scripts/search_eval/serve.py "$HOME_DIR" & server=$!
      until tool collect "$HOME_DIR" ONE_QUERY ANSWERS --phase cold \
          --arms both --first-trial $trial; do sleep 2; done
      kill $server; wait $server
  done
  ```

- Compare arms on one server only. A graphics card and a processor round
  differently, so scores differ in the third decimal. `library.py new` therefore
  picks the processor (`--device auto` uses the card).
- `grow` adds altered copies of the pictures. They measure speed. Never judge
  quality on them.
- Close other programs first, and look at the interval behind each number: if it
  holds 1.0 (times) or 0 (differences), the arms may be equal.
