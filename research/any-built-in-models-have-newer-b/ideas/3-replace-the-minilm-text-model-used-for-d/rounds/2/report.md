# Idea 3, round 2: replace MiniLM when the full picture text must fit

**Objection to round 1:** the picture text has to hold the whole context: description,
character names, ComfyUI prompt, and model and LoRA names. 128 tokens is too few, and a small
increase in query time is acceptable.

**Verdict: positive.** Under that requirement, MiniLM is obsolete. It has room for the
description and almost nothing else. **mxbai-embed-xsmall-v1** has the same size class and
licence, matches it on description search, is no slower, and accepts 4096 tokens. The catch:
nobody has yet measured search quality on long prompt-carrying texts. That is follow-up 3.1.

This round runs no new search. The owner asked for a conclusion from the evidence already
gathered. It joins round 1's results (`../1/evidence/`) with each model's input limit, read
from its config. It also adds the token length of the 111 demo-library descriptions, counted
with each model's own tokenizer.

![Room for prompt and LoRA names after the description, per model](evidence/context_room.png)

| model | licence | layers | trained / usable tokens | room after longest description | right first / 58 | top 5 / 58 | CPU ms per query | Metal ms per description | query prompt needed |
|---|---|---|---|---|---|---|---|---|---|
| **all-MiniLM-L6-v2 (current)** | Apache-2.0 | 6 | **128** (loads at 256) | **13** | 49 | 56 | 12.2 | 2.5 | no |
| **mxbai-embed-xsmall-v1** | Apache-2.0 | 6 | 4096 * | 3981 | **49** | 56 | **8.8** | 2.7 | **no** |
| snowflake-arctic-embed-xs | Apache-2.0 | 6 | 512 | 397 | 47 | 54 | 14.1 | 2.5 | yes |
| granite-embedding-30m-english | Apache-2.0 | 6 | 512 | 394 | 46 | 55 | 13.6 | 4.6 | no |
| snowflake-arctic-embed-s | Apache-2.0 | 12 | 512 | 397 | 50 | 55 | 25.0 | 4.7 | yes |
| bge-small-en-v1.5 | MIT | 12 | 512 | 397 | 51 | 56 | 28.2 | 4.8 | yes |
| gte-small | MIT | 12 | 512 | 397 | 50 | 57 | 42.2 | 4.2 | no |
| e5-small-v2 | MIT | 12 | 512 | 397 | 51 | 55 | 51.3 | 4.9 | yes |
| all-MiniLM-L12-v2 | Apache-2.0 | 12 | 128 | 13 | 47 | 57 | 24.7 | 4.8 | no |

\* **How the token limits were found:**
- MiniLM's 128 is the input length its sentence training used, from its model card.
- For the other models, the table assumes they were trained at their position limit, as their
  cards state for the 512-token ones.
- mxbai-xsmall's 4096 is its position limit from its config. This round did not check its
  search quality on texts that long.

All the 6-layer models are the same compute class as MiniLM.

- **Descriptions fill MiniLM:**
  - Florence-2 descriptions run to a median of 92 tokens and a longest of 115.
  - MiniLM was trained on 128 tokens and loads with a 256 cut-off. Anything past 256 is
    dropped silently, and text between 128 and 256 is past what it was trained on.
  - The character descriptions, the prompt, and the model and LoRA names all come after the
    description, so they are what MiniLM loses or reads poorly.
- **mxbai-xsmall is the only drop-in that keeps everything else:**
  - It matches MiniLM on description search (49 / 58, one query won and one lost against
    MiniLM in round 1).
  - It has the same 6 layers and 384-number vectors as MiniLM, so stored embeddings stay the
    same size.
  - It needs no query prompt and has the same Apache-2.0 licence.
  - Its weights are half the size (48 MB, fp16).
  - It was the fastest model per query on CPU in round 1. Those CPU times were noisy, because
    the machine was low on memory.
- **Fallback if mxbai-xsmall fails the long-text test:**
  - bge-small-en-v1.5 (MIT, 512 tokens) has the best description score, 51 / 58. That is within
    chance of MiniLM.
  - It has 12 layers, about 2× the time per description on Metal, and needs a query prompt.
    That is more than "a small increase".
- **Costs of any switch:**
  - Every picture's text must be embedded again.
  - The search cut-off value `SEARCH_MATCH_FLOORS["sbert"] = 0.45` must be recalibrated, since
    it was tuned to MiniLM.
  - The app must set a maximum input length, such as 512, because mxbai-xsmall ships none.
    The time to read a text grows faster than its length, so longer texts cost more per
    picture.
- **Not measured:**
  - How long real ComfyUI prompts in a library are.
  - Whether any model, mxbai-xsmall included, actually finds pictures by details deep in a
    long prompt.
  - Whether a long prompt crowds out the description in the vector.
  - Follow-ups 3.1 and 3.2 cover these.
