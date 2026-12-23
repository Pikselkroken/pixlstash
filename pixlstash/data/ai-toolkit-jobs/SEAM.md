# ai-toolkit integration seam (the firewall contract)

This documents **everything PixlStash's ai-toolkit training plugin (`AiToolkitPlugin`) relies on**
about ai-toolkit, so a version bump is a change inside the plugin. Verified against the local clone
`~/ai-toolkit` @ commit `9490f03` (v0.10.11). Re-verify on every bump.

This file is the ai-toolkit half of the contract. Its generic half is
`pixlstash.training.backend.TrainerBackend`, which every training plugin implements
(`docs/backend_architecture.md` §25.14, "Training plugins: the trainer seam").

> **Maintenance rule:** no ai-toolkit-specific knowledge lives outside the plugin package,
> `pixlstash/training_plugins/ai_toolkit/` (`adapter.py`, with `live.py` for what the live view
> reads and `install.py` for the checkout). If a fact below changes, change the plugin, never the
> data model, API, or UI.

## Launch

```
<ai_toolkit_python> run.py <config.json> --log <training_folder>/<name>/log.txt
  cwd  = <ai_toolkit_repo_path>
  stdin = /dev/null, stdout + stderr = <work_dir>/trainer_output.log
  env  = parent env - {PYTHONPATH, PYTHONHOME, PIXLSTASH_*} + {
           AITK_JOB_ID        = <our job uuid>        # enables soft UI mode (status/step/cancel)
           CUDA_VISIBLE_DEVICES = <gpu id(s)>
           CUDA_DEVICE_ORDER  = PCI_BUS_ID
           PYTORCH_CUDA_ALLOC_CONF = expandable_segments:True  # unless the owner set it (or PYTORCH_ALLOC_CONF)
           HF_TOKEN           = <secret, only if set> # NEVER logged
           PYTHONPATH         = <pixlstash>/training_plugins/ai_toolkit/trainer_hook   # holds only sitecustomize.py
           TRAINER_PEAKS_DIR  = <work_dir>/allocator_peaks         # where it writes <pid>.log
         }
```

`trainer_hook/sitecustomize.py` starts a thread that, once the process has a CUDA context,
appends `<peak reserved since the last line> <reserved now>` (MB) a few times a second, so
PixlStash sees a spike that is freed between two of its polls. It imports the interpreter's own
`sitecustomize` after itself. Its one effect on the trainer is resetting torch's peak memory
counters each time it writes; ai-toolkit's training code does not read them. If it stops (it says
why in `trainer_output.log`), the backend logs that the run is measured by polls alone.
It also loads a recipe's `model.inference_lora_path` (a LoRA on only while previews are drawn)
before the first preview where ai-toolkit's model class does not (Krea 2), and draws the previews
without it, saying why in `trainer_output.log`, if it cannot.

The install check (the torch probe and `run.py --help`) runs with the same parent env minus those
keys, so it sees the torch the trainer will.

`run.py` accepts `config… [-r/--recover] [-n/--name] [-l/--log <path>]`; raises (non-zero exit) on
job failure when `--recover` is absent. Spawn in **its own process group** so cancel can signal the
group and a restart can reconcile by PID. Its stdio is never the backend's: under the desktop app
those are pipes that close when the app quits, and the trainer's next print would raise
`BrokenPipeError` and end the run. `--log` tees into `log.txt` (deleted and reopened by the trainer,
so not shared with our redirect); `trainer_output.log` also holds what is printed before that tee
starts. On Windows the spawn adds `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW`, keeping console
Ctrl+C and close events away from it. No flag takes it out of the backend's process tree, which
the desktop app's `taskkill /T` on quit follows by parent pid, so there a short-lived launcher
(`<ai_toolkit_python> -c …`) starts the trainer, prints its pid and exits. The trainer then has no
live parent, and the backend tracks it like a pid inherited across a restart.

## Config (skeleton: `built-in/zimage-turbo-lora.json`, values: `../training-presets/`)

One `JobConfig` tree (`ui/src/types.ts`). The template is the passthrough skeleton; the recipe in
`pixlstash/data/training-presets/` supplies every value it owns (locked model keys, defaults, the
choices' tables and the resolved memory profile, see `docs/backend_architecture.md` §25.16). The
placeholders are substituted last; a sample prompt (`sample.samples[].prompt`) expands only
`{{TRIGGER_WORD}}`, so no host path reaches one:

| Placeholder | Goes to | Notes |
|---|---|---|
| `{{JOB_NAME}}` | `config.name`, `meta.name` | our job uuid/slug; defines `save_root` |
| `{{TRAINING_FOLDER}}` | `process[0].training_folder` | per-job work dir |
| `{{SQLITE_DB_PATH}}` | `process[0].sqlite_db_path` | our per-job `Job`-table DB (below) |
| `{{TRIGGER_WORD}}` | `process[0].trigger_word` + sample prompts | character/set name |
| `{{DATASET_FOLDER}}` | `process[0].datasets[0].folder_path` | the exported image+`.txt` dataset |

`type: "diffusion_trainer"`, `logging.use_ui_logger: true`. A different base model is a new recipe
with its own locked `model.name_or_path` / `model.arch` / `model.assistant_lora_path` (see
`options.tsx`) and `requires_arch`, the `extensions_built_in/diffusion_models/<dir>` it needs. Send
`arch` literally (e.g. `"zimage:turbo"`); the backend strips the `:turbo` tag. ai-toolkit validates
the config: a bad config fails the run, so the adapter does not re-validate the full tree.

## Outputs (all under `save_root = <training_folder>/<name>`)

- **Checkpoints:** `<save_root>/<name>_<step:09d>.safetensors` every `save.save_every` (250) steps;
  pruned to newest `max_step_saves_to_keep` (4 in the template, 16 from every recipe but the motion
  one; PixlStash thins the early ones once the trainer has exited). Final (loop completes): `<save_root>/<name>.safetensors`.
- **Samples:** `<save_root>/samples/[time]__<step:09d>_<n>.<ext>`.
- **Loss DB:** `<save_root>/loss_log.db` (always written when `use_ui_logger=true`).

## Training on (Train longer)

Verified against the local clone at v0.13.32 (`jobs/process/BaseSDTrainProcess.py`,
`toolkit/scheduler.py`); re-verify on every bump.

- **Resume is automatic.** At start the trainer globs `save_root` for `<name>*.safetensors`,
  `<name>*.pt` and `<name>*`, takes the newest by **ctime**, loads its weights and reads its step
  from the `training_info` metadata (`{"step", "epoch"}`) every save writes, **the final included**.
  It then trains from that step to `train.steps`. The loop's step runs `start .. steps-1` and a
  stamped save is written where it divides by `save_every`, except at `start`; so no stamped file is
  ever at `train.steps`, which is the final's step.
- **The optimizer** is `<save_root>/optimizer.pt`, overwritten beside every save, so it belongs to the
  newest checkpoint. Absent, the optimizer starts fresh. Its LR groups are reset to the configured
  LR after loading.
- **The LR schedule is not resumed.** It is built afresh over the new `train.steps` and stepped to the
  resumed step (closed form), so it is spread over the new length. `constant` (the default; no
  recipe sets one) is unchanged. A decaying one restarts warm: a cosine run trained on from its end
  at 3,000 to 4,000 starts again at 15% of its base rate and decays to the new end; carried on as it
  was, it would sit near zero and the extra steps would train nothing. Training on from an earlier
  step to the old total repeats the original schedule exactly. Every schedule is offered.
- **`loss_log.db`** drops rows past the resumed step by itself, on its first logged step. When an
  earlier step sets a take aside, PixlStash copies the log into the take and drops those rows
  itself first, so the abandoned steps' loss is kept and progress never reads their last step.
- **From the final:** PixlStash renames `<name>.safetensors` to `<name>_<step:09d>.safetensors` (on
  POSIX the rename makes it the newest ctime; on Windows ctime is creation time and the final was
  created last anyway), raises `train.steps`, sets `train.skip_first_sample`, and
  relaunches in the same `save_root`: weights, step and optimizer carry on.
- **From an earlier step:** the later checkpoints, the final, `optimizer.pt` and the later previews
  move into `<save_root>/take-<n>/` (no `<name>*` match, so the trainer never sees them); the chosen
  file is then the newest, with a fresh optimizer.
- `network.pretrained_lora_path` is only read when `save_root` holds no checkpoint, so it plays no
  part here.

## Progress / status: TWO independent sqlite files

### 1. `loss_log.db` (`<save_root>/loss_log.db`): step + loss. WAL mode; read WAL-aware.
- `steps(step INTEGER PK, wall_time REAL)` → step progress: `SELECT MAX(step) FROM steps;`
- `metrics(step, key, value_real, value_text, PK(step,key))` → loss curve:
  `SELECT step, value_real FROM metrics WHERE key='loss/loss' ORDER BY step;` (LR key = `learning_rate`)

### 2. `Job` table in `sqlite_db_path`: status/info/speed + cooperative cancel.
`DiffusionTrainer` enables this ("soft UI mode") only when the DB file exists **and** `AITK_JOB_ID`
is set; otherwise it silently skips it (no raise, safe). **PixlStash must create the DB + row before
launch.** Minimal hand-rolled table (only the columns the trainer touches):

```sql
CREATE TABLE Job (
  id              TEXT    NOT NULL PRIMARY KEY,   -- = AITK_JOB_ID
  status          TEXT    NOT NULL DEFAULT 'stopped',  -- running|stopped|error|completed|queued
  info            TEXT    NOT NULL DEFAULT '',    -- human string ("Loading model", "Saving model", …)
  step            INTEGER NOT NULL DEFAULT 0,
  speed_string    TEXT    NOT NULL DEFAULT '',    -- e.g. "2.31 iter/sec" → ETA
  stop            INTEGER NOT NULL DEFAULT 0,     -- set to 1 to request cooperative stop
  return_to_queue INTEGER NOT NULL DEFAULT 0,
  save_now        INTEGER NOT NULL DEFAULT 0,
  sample_now      INTEGER NOT NULL DEFAULT 0,    -- read every step since 0.12 ("Sample Next Step")
  job_config      TEXT                           -- the rendered config; an Extend Training
                                                 -- trainer reads train.steps from it every step
);
INSERT INTO Job (id, status, job_config) VALUES ('<job uuid>', 'queued', '<rendered config JSON>');
```
- **Read progress/status:** `SELECT status, info, step, speed_string FROM Job WHERE id=?`.
- Trainer UPDATEs are keyed `WHERE id=?` (no upsert) → silently no-op if the row is absent, so the
  INSERT is mandatory.

## Cancellation

- **Cooperative (preferred):** `UPDATE Job SET stop=1 WHERE id=?`. Polled every step; trainer raises
  cleanly, records final `step`, sets status `stopped`. Does **not** write an extra checkpoint; only
  `save_every` checkpoints survive, so keep `save_every` modest.
- **Hard fallback / shutdown:** SIGTERM→SIGKILL the process group. Windows has neither, so there
  both steps are TerminateProcess (a hard kill) on the trainer and every process it started, through
  psutil. Loses progress since the last `save_every` checkpoint. `stop` is polled only between
  steps, so a cancel while the model loads or latents/text are cached, when that outlasts the
  cooperative grace, ends here with `Job.status` still `running`.

## Restart reconciliation

A PixlStash row left `running` after a restart: check PID liveness; if dead, read `Job.status` (if it
reached `completed`/`error`) else mark `stopped` when `Job.stop` is set (we asked; see above) and
`error`/`interrupted` when not. Collect any checkpoints already in
`save_root`.

## Known facts to re-verify on bump
- `loss/loss` metric key; `steps`/`metrics` schema in `toolkit/logging_aitk.py`.
- The `Job` columns `DiffusionTrainer`/`UITrainer` read/write (`extensions_built_in/sd_trainer/`).
- Z-Image-Turbo overrides + required `assistant_lora_path` (`ui/src/app/jobs/new/options.ts`).
- `save_root = training_folder/name` and checkpoint/sample naming (`jobs/process/BaseSDTrainProcess.py`).
