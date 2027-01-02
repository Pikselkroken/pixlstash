<template>
  <div ref="root" class="tm" @focusout="onFocusOut">
    <!-- One root, but no box of its own (`display: contents`): the rows are
         the popover body's own flex children, so its gap spaces them. -->
    <!-- A finished run is not an active task, and the panel is not empty with
         one in it either: the idle line gives way. -->
    <div
      v-if="tasksStore.activeEntries.length === 0 && finished.length === 0"
      class="tm-idle-msg"
    >
      No active tasks
    </div>
    <!-- The GPU, one bar per device (Direction A): what holds each card's memory,
         with the free part and the spare margin. Drawn only when the backend
         reports `resources`. -->
    <div v-if="tasksStore.vramBars.length" class="tm-gpu" data-testid="tm-gpu">
      <div
        v-for="bar in tasksStore.vramBars"
        :key="bar.device.uuid"
        class="tm-gpu-dev"
      >
        <div class="tm-gpu-head">
          <span class="tm-gpu-name">{{ bar.device.name }}</span>
          <span class="tm-gpu-figs">
            {{ formatGb(bar.total) }} VRAM · {{ formatGb(bar.free) }} free
          </span>
        </div>
        <div
          class="tm-vram"
          role="img"
          :aria-label="`${bar.device.name}: ${formatGb(bar.free)} free of ${formatGb(bar.total)}`"
        >
          <span
            v-for="segment in bar.segments"
            :key="segment.key"
            class="tm-vram-seg"
            :class="[
              `tm-vram-seg--${segment.kind}`,
              { 'tm-vram-seg--reserved': segment.reserved },
            ]"
            :style="{ width: pctText(segment.pct) }"
          >
            <Tooltip
              :text="segmentTip(segment)"
              activator="parent"
              :describe="false"
            />
          </span>
        </div>
      </div>
      <ul class="tm-legend" aria-label="What the bars show">
        <li><span class="tm-swatch tm-vram-seg--pixlstash"></span>PixlStash</li>
        <li><span class="tm-swatch tm-vram-seg--comfyui"></span>ComfyUI</li>
        <li><span class="tm-swatch tm-vram-seg--aitoolkit"></span>AI Toolkit</li>
        <li><span class="tm-swatch tm-vram-seg--other"></span>Other apps</li>
        <li><span class="tm-swatch tm-vram-seg--spare"></span>Headroom</li>
      </ul>
      <!-- ComfyUI, standing: what it holds, and the broom that has it unload
           its models whenever it is idle, with no run involved. Unavailable,
           not hidden, while it has jobs: it is never cleared mid-job. Left out
           while every job it has is already a run row under Running. -->
      <div
        v-if="showComfyuiHost"
        class="tm-row"
        data-testid="tm-comfy-host"
      >
        <span
          class="tm-mark"
          :class="{ 'tm-mark--running': !tasksStore.comfyuiHost.idle }"
          aria-hidden="true"
        ></span>
        <ComfyuiIcon :size="18" class="tm-app" aria-hidden="true" />
        <span class="tm-name">
          ComfyUI
          <span
            v-if="tasksStore.comfyuiHost.jobs"
            class="tm-count"
            data-testid="tm-comfy-host-jobs"
            >{{ tasksStore.comfyuiHost.jobs }}</span
          >
        </span>
        <span class="visually-hidden">, {{ hostDetail }}</span>
        <span class="tm-figure">
          <span class="tm-fig-text">{{ formatGb(tasksStore.comfyuiHost.held_mb) }}</span>
          <span v-if="!isReadOnly" class="tm-acts">
            <button
              class="tm-act"
              type="button"
              data-testid="tm-clear-comfyui"
              :aria-label="hostClearTip"
              :aria-disabled="hostClearable ? undefined : 'true'"
              @click="clearComfyuiNow"
            >
              <Tooltip :text="hostClearTip" activator="parent" :describe="false" />
              <v-icon size="16">mdi-broom</v-icon>
            </button>
          </span>
        </span>
        <Tooltip :text="`ComfyUI · ${hostDetail}`" activator="parent" :describe="false" />
      </div>
    </div>

    <!-- Running: ComfyUI runs as rows of their own, PixlStash's own background
         work folded behind one row, and imports as before. -->
    <section
      v-if="tasksStore.runningEntries.length"
      class="tm-group"
      aria-labelledby="tm-running-head"
    >
      <div class="tm-group-head">
        <span id="tm-running-head" class="section-label">Running</span>
        <span class="tm-group-col">VRAM</span>
      </div>
      <div class="tm-worker-list">
        <template v-for="entry in tasksStore.runningEntries" :key="entry.key">
          <!-- A ComfyUI run in flight: its own row, named for what it is. The
               stop button takes the figure's place on hover or focus, and stops
               this run alone. -->
          <div
            v-if="entry.kind === 'comfyui'"
            class="tm-row tm-row--run"
            data-testid="tm-comfy-row"
          >
            <span
              class="tm-mark"
              :class="entry.run.status === 'running' ? 'tm-mark--running' : ''"
              aria-hidden="true"
            ></span>
            <ComfyuiIcon :size="18" class="tm-app" aria-hidden="true" />
            <span class="tm-name tm-name--pill">
              <span class="tm-name-text">{{ entry.run.label }}</span>
              <button
                v-if="sheetSetOf(entry)"
                type="button"
                class="tm-open-set"
                data-testid="tm-open-set"
                @click="openSet(sheetSetOf(entry))"
              >
                Open set
              </button>
            </span>
            <!-- The run's percent as a hairline under its name, sharing the
                 name's grid cell so the row keeps its height. -->
            <span
              class="tm-run-line"
              role="progressbar"
              aria-valuemin="0"
              aria-valuemax="100"
              :aria-valuenow="Math.round(entry.run.percent)"
              :aria-label="`${entry.run.label} progress`"
              data-testid="tm-comfy-progress"
            >
              <span class="tm-run-line-fill" :style="{ width: barWidth(entry.run) }"></span>
            </span>
            <span class="tm-figure">
              <span class="tm-fig-text">{{ formatGb(entry.figureMb) }}</span>
              <span v-if="!isReadOnly" class="tm-acts">
                <button
                  class="tm-act"
                  type="button"
                  aria-label="Stop this run"
                  @click="tasksStore.stopComfyuiRun(entry.runId)"
                >
                  <Tooltip text="Stop this run" activator="parent" :describe="false" />
                  <v-icon size="16">mdi-stop</v-icon>
                </button>
              </span>
            </span>
            <Tooltip
              :text="`${entry.run.message}, ${Math.round(entry.run.percent)}%`"
              activator="parent"
              :describe="false"
            />
          </div>
          <!-- AI Toolkit's run holding the card: one row, named for the run, with
               its step, total and latest loss beside the name and the VRAM it
               holds as the figure. Its lease is the only source, so no worker
               row repeats it. -->
          <div
            v-else-if="entry.kind === 'aitoolkit'"
            class="tm-row tm-row--run"
            data-testid="tm-aitoolkit-row"
          >
            <span class="tm-mark tm-mark--running" aria-hidden="true"></span>
            <AiToolkitIcon :size="18" class="tm-app" aria-hidden="true" />
            <span class="tm-name">
              {{ entry.label }}
              <span
                v-if="aitoolkitProgress(entry)"
                class="tm-count"
                data-testid="tm-aitoolkit-progress"
                >{{ aitoolkitProgress(entry) }}</span
              >
            </span>
            <!-- The run's steps as the same hairline a ComfyUI run draws. -->
            <span
              class="tm-run-line"
              role="progressbar"
              aria-valuemin="0"
              aria-valuemax="100"
              :aria-valuenow="aitoolkitPercent(entry)"
              :aria-label="`${entry.label} progress`"
              data-testid="tm-aitoolkit-line"
            >
              <span class="tm-run-line-fill" :style="{ width: `${aitoolkitPercent(entry)}%` }"></span>
            </span>
            <span class="tm-figure">
              <span class="tm-fig-text">{{ formatGb(entry.figureMb) }}</span>
              <!-- The run's own page, in the shelf's Training runs tab. -->
              <span v-if="entry.jobId" class="tm-acts">
                <button
                  class="tm-act"
                  type="button"
                  data-testid="tm-aitoolkit-watch"
                  :aria-label="`Watch ${entry.label} in Training runs`"
                  @click="watchTraining(entry)"
                >
                  <Tooltip text="Watch in Training runs" activator="parent" :describe="false" />
                  <v-icon size="16">mdi-chart-line</v-icon>
                </button>
              </span>
            </span>
            <Tooltip
              :text="
                entry.progress?.shown_as
                  ? aitoolkitProgress(entry)
                  : `${aitoolkitProgress(entry) || entry.label}, ${aitoolkitPercent(entry)}%`
              "
              activator="parent"
              :describe="false"
            />
          </div>
          <!-- PixlStash's own background work: one card, its row on top and,
               open, one line per task below a hairline, on the same columns:
               the task's mark under the padlock, its name where the parent's
               starts, a row-sized sparkline, and its figure under VRAM. -->
          <div
            v-else-if="entry.kind === 'pixlstash'"
            class="tm-fold tm-fold--card"
            data-testid="tm-pixlstash"
          >
            <div class="tm-row tm-row--fold">
              <span
                class="tm-mark"
                :class="pixlstashRunning(entry) ? 'tm-mark--running' : ''"
                aria-hidden="true"
              ></span>
              <span class="tm-system-mark tm-app-logo" aria-hidden="true"></span>
              <span class="tm-name">
                PixlStash processing
                <span class="tm-count" data-testid="tm-pixl-count">{{ entry.count }}</span>
              </span>
              <span class="tm-figure">
                <span class="tm-fig-text">{{ formatGb(entry.mb) }}</span>
                <button
                class="tm-caret"
                type="button"
                :aria-expanded="pixlOpen ? 'true' : 'false'"
                aria-controls="tm-pixl-children"
                :aria-label="pixlOpen ? 'Hide PixlStash tasks' : 'Show PixlStash tasks'"
                data-testid="tm-pixl-caret"
                @click="togglePixl"
              >
                <v-icon size="16">{{ pixlOpen ? "mdi-chevron-down" : "mdi-chevron-right" }}</v-icon>
              </button>
              </span>
              <Tooltip :text="foldTip(entry)" activator="parent" :describe="false" />
            </div>
            <div v-if="pixlOpen" id="tm-pixl-children" class="tm-children">
              <div
                v-for="child in entry.children"
                :key="child.key"
                class="tm-row--child"
                :class="{ 'tm-row--child-done': childDone(child) }"
                data-testid="tm-pixl-child"
              >
                <span
                  v-if="childDone(child)"
                  class="tm-mark tm-mark--done"
                  data-state="done"
                  aria-hidden="true"
                >
                  <v-icon size="14">mdi-check</v-icon>
                </span>
                <span
                  v-else
                  class="tm-mark"
                  :class="{ 'tm-mark--running': childRunning(child) }"
                  :data-state="child.stopped ? 'stopped' : undefined"
                  aria-hidden="true"
                ></span>
                <span class="tm-name tm-child-name">
                  {{ childName(child) }}
                  <span v-if="childProgress(child)" class="tm-child-n">{{
                    childProgress(child)
                  }}</span>
                </span>
                <!-- The tooltip is hover-only on a row with no focus stop, so
                     what it says is read out here too. -->
                <span v-if="childDetail(child)" class="visually-hidden"
                  >, {{ childDetail(child) }}</span
                >
                <span class="tm-child-spark">
                  <canvas
                    v-if="child.snapshot && !childDone(child)"
                    :ref="(el) => tmRegisterCanvas(child.workerKey, el)"
                    class="tm-sparkline"
                    aria-hidden="true"
                  ></canvas>
                </span>
                <span class="tm-figure">
                  <span class="tm-fig-text">{{ childFigure(child) }}</span>
                </span>
                <Tooltip :text="childTip(child)" activator="parent" :describe="false" />
              </div>
            </div>
          </div>
          <!-- A model downloading for a workflow: its bytes as a bar, and a
               cancel that discards what it had fetched. -->
          <div
            v-else-if="entry.kind === 'download'"
            class="tm-worker-row"
            data-testid="tm-download-row"
          >
            <div class="tm-worker-row-top">
              <span class="tm-status-dot tm-status-dot--running"></span>
              <span class="tm-worker-label">{{ entry.run.label }}</span>
              <button
                v-if="!isReadOnly"
                class="tm-comfy-abort"
                type="button"
                :aria-label="`Cancel ${entry.upload ? 'uploading' : 'downloading'} ${entry.run.label}`"
                data-testid="tm-download-cancel"
                @click="
                  entry.upload
                    ? tasksStore.cancelUpload(entry.id)
                    : tasksStore.cancelDownload(entry.id)
                "
              >
                <Tooltip
                  :text="entry.upload ? 'Cancel upload' : 'Cancel download'"
                  activator="parent"
                  :describe="false"
                />
                ✕
              </button>
            </div>
            <div class="tm-comfy-bar">
              <div class="tm-comfy-fill" :style="{ width: barWidth(entry.run) }"></div>
            </div>
            <div class="tm-comfy-message">{{ entry.run.message }}</div>
          </div>
          <!-- Async import (#459): a determinate task row from the drop on
               (#2512), the record for anyone not looking at the grid's
               arriving tiles. -->
          <div
            v-else-if="entry.kind === 'import'"
            class="tm-worker-row tm-import-row"
            :data-import-task-row="entry.key"
          >
            <div class="tm-worker-row-top">
              <span
                class="tm-status-dot"
                :class="{
                  'tm-status-dot--running': entry.run.status === 'running',
                }"
              ></span>
              <span class="tm-worker-label">{{ entry.run.label }}</span>
              <span v-if="entry.run.total > 0" class="tm-worker-progress">
                {{ entry.run.current }} / {{ entry.run.total }}
              </span>
              <!-- Cancel is offered only while the import is genuinely
                   client-abortable (the pre-commit upload window, run.abortable).
                   A committed server-side import cannot be stopped from the
                   client, so no cancel control is shown for it. -->
              <button
                v-if="entry.run.abortable && !isReadOnly"
                class="tm-comfy-abort"
                type="button"
                aria-label="Cancel import"
                @click="tasksStore.abortImportRun(entry.key)"
              >
                <Tooltip
                  text="Cancel import"
                  activator="parent"
                  :describe="false"
                />
                ✕
              </button>
            </div>
            <div class="tm-comfy-bar">
              <div class="tm-comfy-fill" :style="{ width: barWidth(entry.run) }"></div>
            </div>
            <div class="tm-comfy-message">{{ entry.run.message }}</div>
          </div>
        </template>
      </div>
    </section>

    <!-- Waiting for the GPU: in the order the arbiter will run them. The
         backend's sentence is the tooltip; the actions it offers take the
         figure's place on hover or focus. -->
    <section
      v-if="tasksStore.waitingEntries.length"
      class="tm-group"
      aria-labelledby="tm-waiting-head"
    >
      <div class="tm-group-head">
        <span id="tm-waiting-head" class="section-label">Waiting for the GPU</span>
        <span class="tm-group-col">Needs</span>
      </div>
      <div class="tm-worker-list">
        <div
          v-for="entry in tasksStore.waitingEntries"
          :key="entry.key"
          class="tm-row tm-row--waiting"
          data-testid="tm-waiting-row"
        >
          <span class="tm-mark tm-mark--waiting" aria-hidden="true">
            <v-icon size="16">mdi-hourglass</v-icon>
          </span>
          <ComfyuiIcon
            v-if="entry.tenant === 'comfyui'"
            :size="18"
            class="tm-app"
            aria-hidden="true"
          />
          <AiToolkitIcon
            v-else-if="entry.tenant === 'aitoolkit'"
            :size="18"
            class="tm-app"
            aria-hidden="true"
          />
          <span v-else class="tm-app-gap" aria-hidden="true"></span>
          <span class="tm-name">{{ entry.label }}</span>
          <span class="tm-figure">
            <span class="tm-fig-text">{{ needText(entry) }}</span>
            <span v-if="actionsOf(entry).length" class="tm-acts">
              <button
                v-if="actionsOf(entry).includes('quit_comfyui')"
                class="tm-act"
                type="button"
                data-testid="tm-quit-comfyui"
                :aria-label="quitTip(entry)"
                :disabled="busyLease === entry.lease?.id"
                @click="quitComfyui(entry)"
              >
                <Tooltip :text="quitTip(entry)" activator="parent" :describe="false" />
                <v-icon size="16">mdi-power</v-icon>
              </button>
              <button
                v-if="actionsOf(entry).includes('run_anyway')"
                class="tm-act"
                type="button"
                data-testid="tm-run-anyway"
                :aria-label="`Run ${entry.label} anyway`"
                :disabled="busyLease === entry.lease?.id"
                @click="askRunAnyway(entry)"
              >
                <Tooltip text="Run anyway" activator="parent" :describe="false" />
                <v-icon size="16">mdi-play</v-icon>
              </button>
              <button
                v-if="actionsOf(entry).includes('cancel')"
                class="tm-act"
                type="button"
                data-testid="tm-cancel-wait"
                :aria-label="`Cancel ${entry.label}`"
                :disabled="busyLease === entry.lease?.id"
                @click="cancelWait(entry)"
              >
                <Tooltip text="Cancel" activator="parent" :describe="false" />
                <v-icon size="16">mdi-close</v-icon>
              </button>
            </span>
          </span>
          <!-- Waiting on ComfyUI: its jobs, its clear, then the run. -->
          <div v-if="entry.clear" class="tm-clear" data-testid="tm-clear-phase">
            <span
              class="tm-clear-text"
              :class="{ 'tm-clear-text--short': entry.clear.phase === 'cleared' }"
              >{{ clearText(entry) }}</span
            >
            <ol class="tm-phase" aria-label="Progress">
              <li
                v-for="step in phaseSteps(entry.clear)"
                :key="step.label"
                :data-state="step.state"
                :aria-current="step.state === 'now' ? 'step' : undefined"
              >
                {{ step.label }}<span class="visually-hidden"
                  >, {{ PHASE_STATE_NAMES[step.state] }}</span
                >
              </li>
            </ol>
          </div>
          <Tooltip
            :text="entry.text || `${entry.label} is waiting for the GPU`"
            activator="parent"
            :describe="false"
          />
        </div>
      </div>
    </section>

    <!-- Mounted only while it is asked: a closed Vuetify dialog still sets up
         its overlay, which a panel with nothing to ask need not carry. -->
    <RunAnywayDialog
      v-if="runAnyway"
      open
      :label="runAnyway?.label || ''"
      :need-mb="runAnyway?.needMb || 0"
      :device="runAnyway?.device || null"
      :holders="tasksStore.resources?.holders || []"
      :busy="busyLease !== ''"
      @close="closeRunAnyway"
      @confirm="confirmRunAnyway"
    />
    <!-- Finished (#2050): the runs that ended, one line each on the Running and
         Waiting grid, read from the server so a reload and every tab agree. A
         run with changes from the workflow (#1850) wears a pill and opens to
         its pictures and the Run popup's two verbs again, so the offer to save
         is always one of the runs you can see. Pictures get rated before that
         is decided: it stays until dismissed, saved, or the workflow runs
         again. -->
    <section
      v-if="finished.length"
      ref="offersList"
      class="tm-group"
      aria-labelledby="tm-finished-head"
      data-testid="tm-finished"
    >
      <div class="tm-group-head tm-group-head--finished">
        <span id="tm-finished-head" class="section-label">Finished</span>
        <!-- Clear finished stands in the column label's place, always shown:
             on hover alone nobody found it. It clears every row, unsaved
             changes too, as each row's × would. -->
        <span class="tm-group-col">
          <span v-if="isReadOnly" aria-hidden="true">Made</span>
          <button
            v-else
            class="tm-head-act"
            type="button"
            data-testid="tm-finished-clear"
            aria-label="Clear finished: also discards their unsaved workflow changes"
            :disabled="Boolean(dismissing) || Boolean(busy)"
            @click="clearFinished"
          >
            Clear finished
          </button>
        </span>
      </div>
      <div class="tm-worker-list">
        <div
          v-for="run in finished"
          :key="run.id"
          class="tm-fold"
          data-testid="tm-finished-run"
          :data-run="run.id"
          :role="run.offer ? 'group' : undefined"
          :aria-label="run.offer ? `Changes the run of ${run.offer.name} was made with` : undefined"
          :data-offer="run.offer ? run.offer.workflowId : undefined"
        >
          <div class="tm-row tm-row--done" :class="{ 'tm-row--open': run.open }">
            <span
              class="tm-mark tm-mark--done"
              :data-state="run.failed ? 'failed' : 'done'"
              aria-hidden="true"
            >
              <v-icon size="14">{{ run.failed ? "mdi-alert-circle-outline" : "mdi-check" }}</v-icon>
            </span>
            <ComfyuiIcon :size="18" class="tm-app" aria-hidden="true" />
            <!-- The name gives way to the pill: folded, the pill is all that
                 says the changes are still unsaved. -->
            <span class="tm-name tm-name--pill">
              <span class="tm-name-text">{{ run.label }}</span>
              <button
                v-if="run.sheetSet"
                type="button"
                class="tm-open-set"
                data-testid="tm-open-set"
                @click="openSet(run.sheetSet)"
              >
                Open set
              </button>
              <span v-if="run.offer" class="tm-pill" data-testid="tm-finished-pill">{{
                changesWord(run.offer.count)
              }}</span>
            </span>
            <span class="tm-figure">
              <span class="tm-fig-text">
                <v-icon size="12">mdi-image-outline</v-icon>
                {{ run.made }}
              </span>
              <span class="tm-acts">
                <button
                  v-if="!isReadOnly"
                  class="tm-act"
                  type="button"
                  data-testid="tm-finished-dismiss"
                  :aria-label="run.offer ? `Dismiss what the run of ${run.label} changed` : `Clear the run of ${run.label}`"
                  :disabled="Boolean(dismissing) || Boolean(busy)"
                  @click="dismiss(run)"
                >
                  <Tooltip
                    :text="run.offer ? 'Dismiss' : 'Clear'"
                    activator="parent"
                    :describe="false"
                  />
                  <v-icon size="16">mdi-close</v-icon>
                </button>
              </span>
              <button
                class="tm-caret"
                type="button"
                data-testid="tm-finished-caret"
                :aria-expanded="run.open ? 'true' : 'false'"
                :aria-controls="`${whyId}-run-${run.id}`"
                :aria-label="run.open ? `Hide the run of ${run.label}` : `Show the run of ${run.label}`"
                @click="tasksStore.toggleFinished(run.id)"
              >
                <v-icon size="16">{{ run.open ? "mdi-chevron-down" : "mdi-chevron-right" }}</v-icon>
              </button>
            </span>
            <Tooltip :text="run.tip" activator="parent" :describe="false" />
          </div>
          <div
            v-if="run.open"
            :id="`${whyId}-run-${run.id}`"
            class="tm-detail"
          >
            <div
              v-if="run.pictureIds.length"
              class="tm-tiles"
              role="group"
              aria-label="Pictures the run made"
            >
              <button
                v-for="(pictureId, at) in run.pictureIds.slice(0, TILES)"
                :key="pictureId"
                class="tm-tile"
                type="button"
                :aria-label="`Open picture ${at + 1} of ${run.pictureIds.length}`"
                data-testid="tm-finished-tile"
                @click="openPicture(pictureId)"
              >
                <img
                  :src="pictureThumbnailUrl(pictureId)"
                  alt=""
                  loading="lazy"
                  @error="$event.target.hidden = true"
                />
              </button>
            </div>
            <p v-if="run.offer" class="tm-offer-text">
              Ran {{ run.ago }} with
              <b>{{ changesWord(run.offer.count) }} from the workflow</b
              ><template v-if="run.offer.text">: {{ run.offer.text }}</template
              ><template v-else>.</template>
            </p>
            <p v-else class="tm-offer-text">
              {{ run.failed ? "Failed" : "Finished" }} {{ run.ago
              }}<template v-if="run.message">: {{ run.message }}</template
              ><template v-else>.</template>
            </p>
            <template v-if="run.offer">
              <!-- Save as new… is the row's one question: the name. One write is
                   out at a time, and while it is every verb of every row says
                   so. The field is `readonly` for it, not `disabled`: Enter
                   leaves the keyboard in it, a disabled field cannot hold the
                   keyboard, and a refusal has to find it there. -->
              <template v-if="naming === run.offer.workflowId">
                <AppInput
                  v-model="newName"
                  label="Name of the new workflow"
                  :readonly="Boolean(busy)"
                  :class="{ 'tm-offer-refused': Boolean(busy) }"
                  @enter="saveAsNew(run.offer)"
                  @keydown.esc="!isImeKey($event) && backFromName(run.offer)"
                  @keydown.stop
                />
                <div class="tm-offer-acts">
                  <AppButton
                    variant="ghost"
                    size="sm"
                    :disabled="Boolean(busy)"
                    @click="backFromName(run.offer)"
                  >
                    Back
                  </AppButton>
                  <AppButton
                    size="sm"
                    :loading="busy === `new:${run.offer.workflowId}`"
                    :disabled="Boolean(busy)"
                    :class="{ 'tm-offer-refused': !newName.trim() }"
                    :aria-disabled="newName.trim() ? undefined : 'true'"
                    @click="saveAsNew(run.offer)"
                  >
                    Save as new workflow
                  </AppButton>
                </div>
              </template>
              <div v-else class="tm-offer-acts">
                <AppButton
                  data-as-new
                  size="sm"
                  :disabled="Boolean(busy)"
                  @click="askName(run.offer)"
                >
                  Save as new…
                </AppButton>
                <!-- `aria-disabled`, not `disabled`: a closed Save stays
                     reachable, with the server's reason as its description. -->
                <AppButton
                  size="sm"
                  icon-left="content-save-outline"
                  :loading="busy === `save:${run.offer.workflowId}`"
                  :disabled="Boolean(busy)"
                  :class="{ 'tm-offer-refused': Boolean(run.offer.closed) }"
                  :aria-disabled="run.offer.closed ? 'true' : undefined"
                  :aria-describedby="run.offer.closed ? `${whyId}-${run.offer.workflowId}` : undefined"
                  @click="save(run.offer)"
                >
                  Save
                </AppButton>
              </div>
              <p
                v-if="run.offer.closed && naming !== run.offer.workflowId"
                :id="`${whyId}-${run.offer.workflowId}`"
                class="tm-offer-why"
              >
                {{ run.offer.closed }}
              </p>
              <p
                v-if="errors[run.offer.workflowId]"
                class="tm-offer-why tm-offer-bad"
                role="alert"
              >
                {{ errors[run.offer.workflowId] }}
              </p>
            </template>
          </div>
        </div>
      </div>
    </section>
    <!-- What the last save here did, and where focus goes when the row and its
         buttons leave with the offer: read on landing there, so it is no live
         region as well. It stands until an offer arrives after it. What the
         save left of the Workflow tab's changes is inside it, so it is read
         with it and goes with it: two lines to the eye, and a space between
         them for whatever reads the text. -->
    <p
      v-if="doneNote"
      ref="doneLine"
      class="tm-offer-done"
      tabindex="-1"
      data-testid="tm-offer-done"
    >
      {{ doneNote }}
      <span v-if="doneLost" class="tm-offer-lost">{{ doneLost }}</span
      >{{ " " }}<span v-if="doneWaits">{{ doneWaits }}</span>
    </p>
    <div v-if="tmSystemItems.length" class="tm-system-bar">
      <!-- The figures are the server process's own, not the machine's. -->
      <div class="tm-system-heading section-label">
        <span class="tm-system-mark" aria-hidden="true"></span>
        PixlStash resource usage
      </div>
      <div v-for="item in tmSystemItems" :key="item.label" class="tm-system-item">
        <span class="tm-system-label">{{ item.label }}</span>
        <span class="tm-system-value">{{ item.value }}</span>
      </div>
    </div>
  </div>
</template>

<script setup>
// The task manager: the body of the title bar's Tasks pill (`TitleBarTasks`),
// which is on every screen. It started as a Tasks tab in the right rails; those
// tabs are gone, so a run can be watched from anywhere without a rail open.
//
// The data (worker snapshots, rate series, active-state, ComfyUI runs) lives in
// the shared tasks store, which is the single poller of /workers/progress. This
// component owns only the view: canvas sparkline drawing and the label / number
// formatting - and, while it is mounted, the store's fast poll cadence.

import {
  computed,
  inject,
  nextTick,
  onMounted,
  onUnmounted,
  reactive,
  ref,
  useId,
  watch,
} from "vue";

import { useRoute, useRouter } from "vue-router";

import { pictureThumbnailUrl } from "../../api/pictures";
import {
  clearFinishedRuns,
  dismissFinishedRun,
  getWorkflowChanges,
  saveWorkflow,
  saveWorkflowAsNew,
} from "../../api/workflows";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useRunDialogStore } from "../../stores/useRunDialogStore";
import { useTasksStore } from "../../stores/useTasksStore";
import { useEntityListsStore } from "../../stores/useEntityListsStore";
import { setOfSheetRun } from "../../utils/trainingSetBuild";
import { useWorkflowsStore } from "../../stores/useWorkflowsStore";
import { useReviewSessionsStore } from "../../stores/useReviewSessionsStore";
import { useOpenInLightbox } from "../../composables/useOpenInLightbox";
import { isReadOnly } from "../../utils/apiClient";
import {
  changesWord,
  describeChanges,
  saveFailure,
  suggestedName,
} from "../../utils/workflowChanges";
import { formatGb } from "../../utils/gpuMemory";
import { relativeDate } from "../../utils/snapshots";
import AiToolkitIcon from "../widgets/AiToolkitIcon.vue";
import AppButton from "../widgets/AppButton.vue";
import AppInput from "../widgets/AppInput.vue";
import ComfyuiIcon from "../widgets/ComfyuiIcon.vue";
import Tooltip from "../widgets/Tooltip.vue";
import RunAnywayDialog from "./RunAnywayDialog.vue";
import { isImeKey } from "../../utils/keyboard";

const root = ref(null);

// A row goes when its run does, and takes a focused Stop or Cancel with it;
// focus then falls to <body>: the ring is gone and a keyboard user is out of
// the tab order with nothing saying so. The keyboard goes back to the title
// bar's popover (#2158) that holds the panel. Checked a tick later, after any
// hand-off of the panel's own (a save's receipt line) has had its turn.
function onFocusOut(event) {
  const left = event.target;
  nextTick(() => {
    if (left.isConnected) return;
    const now = document.activeElement;
    if (now && now !== document.body) return;
    root.value?.closest('[role="dialog"]')?.focus();
  });
}

const tasksStore = useTasksStore();

// ── The GPU queue (VRAM orchestration) ────────────────────────────────────────
//
// What the poll's `resources` says, shown in place: the bars, the Running group
// with PixlStash's own work folded, and the Waiting group. The backend writes
// every sentence; this only places figures and wires the row actions.

/** The waiting lease Run anyway is asked about: `{leaseId, label, needMb, device}`. */
const runAnyway = ref(null);
/** The lease id a Run anyway or Cancel is out for, or "". */
const busyLease = ref("");

// The PixlStash fold is remembered per browser, as the inspector sections are.
// Its own key rather than the sidebar's blob: two instances of that composable
// would overwrite each other's saved state.
const PIXL_FOLD_KEY = "pixlstash:tasks:pixlstash-fold";

function readPixlOpen() {
  try {
    return globalThis.localStorage?.getItem(PIXL_FOLD_KEY) === "1";
  } catch (err) {
    console.warn(
      `The PixlStash fold could not be read (${PIXL_FOLD_KEY}); it starts closed.`,
      err,
    );
    return false;
  }
}

const pixlOpen = ref(readPixlOpen());

function togglePixl() {
  pixlOpen.value = !pixlOpen.value;
  try {
    globalThis.localStorage?.setItem(PIXL_FOLD_KEY, pixlOpen.value ? "1" : "0");
  } catch (err) {
    console.warn(
      `The PixlStash fold could not be remembered (${PIXL_FOLD_KEY}).`,
      err,
    );
  }
}

// A Character sheet run belongs to a training set still being built; its row
// links there, always shown, so the build can always be found again.
const entityLists = useEntityListsStore();

/** The set being built that a running sheet run's row belongs to, or null. */
function sheetSetOf(entry) {
  return setOfSheetRun(entityLists.pictureSets, { runKeys: [entry.runId] });
}

function openSet(set) {
  router.push({ name: "set", params: { id: set.id } });
}

/** Open an AI Toolkit run's page in the shelf's Training runs tab (#2118). */
function watchTraining(entry) {
  router.push({ name: "models-runs", query: { run: entry.jobId } });
}

/** What a side pass (the lease's shown_as) is doing, in place of its steps. */
const AITOOLKIT_SIDE_PASS = {
  checking: "checking memory and speed",
  previews: "generating previews",
};

/**
 * The AI Toolkit row's "step 2750/4000 · loss 0.123", or "" until the run has
 * reported a total. The loss is left out until the run has one. A side pass
 * (the memory probe before training, previews after) counts its own few steps,
 * not the run's, so it is named instead.
 */
function aitoolkitProgress(entry) {
  const progress = entry.progress;
  const pass = progress?.shown_as;
  if (pass) return AITOOLKIT_SIDE_PASS[pass] ?? pass;
  if (!progress || !(Number(progress.total) > 0)) return "";
  const step = `step ${Number(progress.step) || 0}/${Number(progress.total)}`;
  if (progress.loss == null || !Number.isFinite(Number(progress.loss))) return step;
  const loss = Number(progress.loss);
  return `${step} · loss ${loss < 0.01 ? loss.toExponential(2) : loss.toFixed(3)}`;
}

/**
 * The AI Toolkit row's step over total as a whole percent, 0 until it has a
 * total. A side pass's steps are its own (the 6-step probe would read 100%),
 * so it reads 0, as ModelsSideBar's runs status leaves it out.
 */
function aitoolkitPercent(entry) {
  const total = Number(entry.progress?.total);
  if (entry.progress?.shown_as || !(total > 0)) return 0;
  const step = Number(entry.progress.step) || 0;
  return Math.min(100, Math.max(0, Math.round((step / total) * 100)));
}

/**
 * Whether a fold child is working now: not stopped, and a worker only while it
 * runs or moves, as its own dot says; between batches it is in the fold idle.
 */
function childRunning(child) {
  if (child.stopped) return false;
  if (!child.snapshot) return true;
  return Boolean(child.snapshot.running) || tmGetLatestRate(child.workerKey) > 0;
}

/** The fold's mark pulses while any of its tasks runs, on the GPU or the CPU. */
function pixlstashRunning(entry) {
  return entry.children.some(childRunning);
}

const SEGMENT_NAMES = {
  pixlstash: "PixlStash",
  comfyui: "ComfyUI",
  aitoolkit: "AI Toolkit",
  other: "Other apps",
  spare: "Headroom",
};

/** A bar segment's tooltip: whose it is, how big, and what holds it. */
function segmentTip(segment) {
  const name = SEGMENT_NAMES[segment.kind] ?? segment.kind;
  if (segment.kind === "spare") {
    return `Headroom · ${formatGb(segment.mb)} kept free so a job that overshoots its estimate doesn't run the card out`;
  }
  if (segment.reserved) {
    return `${name} · ${formatGb(segment.mb)} reserved, not in use yet`;
  }
  if (segment.kind === "pixlstash") {
    const count = tasksStore.pixlstashEntry?.count ?? 0;
    return `${name} · ${formatGb(segment.mb)} · ${count} ${count === 1 ? "task" : "tasks"}`;
  }
  const holders = segment.holders.length ? ` · ${segment.holders.join(", ")}` : "";
  return `${name} · ${formatGb(segment.mb)}${holders}`;
}

/** A width for a bar segment or a track, clamped to 0-100%. */
function pctText(value) {
  return `${Math.min(100, Math.max(0, Number(value) || 0)).toFixed(2)}%`;
}

// What a row waiting on ComfyUI offers, by phase: while its jobs run, quit
// instead or cancel; while it clears, cancel; still short after, the quit,
// Run anyway and cancel.
const PHASE_ACTIONS = {
  jobs: ["quit_comfyui", "cancel"],
  clearing: ["cancel"],
};

function actionsOf(entry) {
  // Every action writes; a read-only session is offered none.
  if (isReadOnly.value) return [];
  let actions = entry.actions ?? [];
  const only = PHASE_ACTIONS[entry.clear?.phase];
  if (only) actions = actions.filter((action) => only.includes(action));
  // The quit is a training run's: its route names the run.
  if (!entry.lease?.job_id || entry.lease.tenant !== "aitoolkit") {
    actions = actions.filter((action) => action !== "quit_comfyui");
  }
  return actions;
}

function jobsText(count) {
  return count ? `${count} ${count === 1 ? "job" : "jobs"}` : "jobs";
}

/** The line under a row waiting on ComfyUI, for the phase it is in. */
function clearText(entry) {
  const clear = entry.clear;
  if (clear.phase === "jobs") {
    return `Waits for ComfyUI's ${jobsText(clear.jobs)}, then clears its memory and starts.`;
  }
  if (clear.phase === "clearing") {
    return clear.freed_mb
      ? `Clearing ComfyUI's memory: ${formatGb(clear.freed_mb)} freed.`
      : "Clearing ComfyUI's memory.";
  }
  if (clear.failed) return "ComfyUI did not clear its memory.";
  const closing = entry.lease?.waiting_reason?.comfyui_closing;
  const short = formatGb(entry.shortMb || 0);
  return [
    clear.freed_mb
      ? `Cleared ${formatGb(clear.freed_mb)}; still ${short} short.`
      : `Still ${short} short after clearing.`,
    closing?.kept_mb
      ? `ComfyUI keeps ${formatGb(closing.kept_mb)} until it ${closing.can_quit ? "quits" : "is closed"}.`
      : "",
  ]
    .filter(Boolean)
    .join(" ");
}

const PHASE_STATE_NAMES = { done: "done", now: "in progress", next: "not started" };

// Cleared and still waiting: the first two done, training not begun.
const PHASE_ORDER = ["jobs", "clearing", "cleared"];

function phaseSteps(clear) {
  const at = PHASE_ORDER.indexOf(clear.phase);
  return ["ComfyUI's jobs", "Clear memory", "Train"].map((label, index) => ({
    label,
    // A failed clear is not a done one.
    state:
      clear.failed && index === 1
        ? "next"
        : index < at
          ? "done"
          : index === at && clear.phase !== "cleared"
            ? "now"
            : "next",
  }));
}

function quitTip(entry) {
  return entry.clear?.phase === "jobs"
    ? "Quit ComfyUI after its jobs instead"
    : "Quit ComfyUI and train";
}

async function quitComfyui(entry) {
  if (!entry.lease || busyLease.value) return;
  busyLease.value = entry.lease.id;
  // Never rejects; see `confirmRunAnyway`.
  try {
    await tasksStore.quitComfyuiFor(entry.lease);
  } finally {
    busyLease.value = "";
  }
}

const clearingHost = ref(false);
// The standing row says nothing the run rows do not while there are as many of
// them as ComfyUI has jobs and one is running, which then shows what ComfyUI
// holds. It stays while ComfyUI has more jobs than rows, and for the broom
// once ComfyUI is idle. ComfyUI reports a count, not which jobs, so this
// compares counts.
const showComfyuiHost = computed(() => {
  const host = tasksStore.comfyuiHost;
  if (!host) return false;
  const runs = tasksStore.runningEntries.filter((e) => e.kind === "comfyui");
  const oneRunning = runs.some((e) => e.run.status === "running");
  return !(host.jobs > 0 && oneRunning && runs.length >= host.jobs);
});
const hostClearable = computed(
  () => Boolean(tasksStore.comfyuiHost?.idle) && !clearingHost.value,
);
const hostClearTip = computed(() => {
  if (clearingHost.value) return "Clearing ComfyUI's memory…";
  return tasksStore.comfyuiHost?.idle
    ? "Clear ComfyUI's memory"
    : "ComfyUI's memory can be cleared once its jobs are done";
});
const hostDetail = computed(() => {
  const host = tasksStore.comfyuiHost;
  if (!host) return "";
  const held = `holds ${formatGb(host.held_mb)}`;
  return host.idle
    ? `idle, ${held}`
    : `${jobsText(host.jobs)} queued or running, ${held}`;
});

async function clearComfyuiNow() {
  if (!hostClearable.value) return;
  clearingHost.value = true;
  try {
    await tasksStore.freeComfyuiCache();
  } finally {
    clearingHost.value = false;
  }
}

function needText(entry) {
  return entry.needMb == null ? "" : formatGb(entry.needMb);
}

function askRunAnyway(entry) {
  if (!entry.lease || busyLease.value) return;
  const devices = tasksStore.resources?.devices ?? [];
  const device = devices.find((d) => d.uuid === entry.lease.device) ?? devices[0] ?? null;
  runAnyway.value = {
    leaseId: entry.lease.id,
    label: entry.label,
    needMb: Number(entry.lease.need_mb) || 0,
    device,
    // Opened from code, so the overlay cannot hand focus back by itself.
    trigger: document.activeElement,
  };
}

/** Close the dialog and give focus back to the button that opened it. */
function closeRunAnyway() {
  const trigger = runAnyway.value?.trigger;
  runAnyway.value = null;
  // Gone if the run started meanwhile; then focus stays where it lands.
  nextTick(() => trigger?.isConnected && trigger.focus?.());
}

async function confirmRunAnyway() {
  const pending = runAnyway.value;
  if (!pending) return;
  busyLease.value = pending.leaseId;
  // Never rejects: the store's `waitingAction` catches a refusal, logs it and
  // tells the owner in a notice, then re-reads the queue.
  try {
    await tasksStore.runWaitingAnyway(pending.leaseId);
  } finally {
    busyLease.value = "";
    closeRunAnyway();
  }
}

async function cancelWait(entry) {
  if (!entry.lease || busyLease.value) return;
  // A waiting AI Toolkit lease is a queued training run: cancelling it is
  // Stop training, so it asks the same question.
  if (
    entry.lease.tenant === "aitoolkit" &&
    !window.confirm(
      `Stop training "${entry.label}"? The checkpoints it saved are kept.`,
    )
  ) {
    return;
  }
  busyLease.value = entry.lease.id;
  // Never rejects either; see `confirmRunAnyway`.
  try {
    await tasksStore.cancelWaiting(entry.lease.id);
  } finally {
    busyLease.value = "";
  }
}

function childLabel(child) {
  return child.stopped && child.workerKey
    ? tmFallbackWorkerLabel(child.workerKey)
    : child.label;
}

/** A fold child's name: a worker's own label, else the lease's or the task's. */
function childName(child) {
  return child.snapshot
    ? tmFormatLabel(child.workerKey, child.snapshot.label)
    : childLabel(child);
}

/** How far a fold child is, "812 / 1190", or "" when it reports nothing. */
function childProgress(child) {
  if (child.snapshot) return tmFormatProgress(child.snapshot);
  return child.progress?.total ? `${child.progress.current} / ${child.progress.total}` : "";
}

/**
 * A worker that has worked through all it was given and is not running: a
 * check in place of its dot, and no chart or figure. Its own `running`, not
 * the rate: the rate averages a minute and outlives the row's grace.
 */
function childDone(child) {
  if (!child.snapshot || child.stopped || child.mb || child.snapshot.running) return false;
  const total = Number(child.snapshot.total || 0);
  return total > 0 && Number(child.snapshot.current || 0) >= total;
}

/** What a PixlStash task holds, in the figure column: stopped, CPU, or VRAM. */
function childFigure(child) {
  if (child.stopped) return "stopped";
  if (child.onCpu) return "CPU";
  return child.mb ? formatGb(child.mb) : "";
}

/** Why a fold child is unusual, its rate and what is left: its tooltip after its name. */
function childDetail(child) {
  const parts = [];
  if (child.stopped) parts.push(child.text || "Stopped to make room; nothing was lost");
  else if (child.onCpu) parts.push("Running on the CPU");
  const rate = child.snapshot && !childDone(child) ? tmGetLatestRate(child.workerKey) : 0;
  if (rate > 0) parts.push(`${tmFormatRate(rate)}/s`);
  const progress = child.snapshot ?? child.progress;
  const left = Number(progress?.total || 0) - Number(progress?.current || 0);
  if (Number(progress?.total) > 0 && left > 0) parts.push(`${left} to go`);
  return parts.join(" · ");
}

function childTip(child) {
  return [childName(child), childDetail(child)].filter(Boolean).join(" · ");
}

/** The fold's tooltip: its size, and anything unusual about its tasks. */
function foldTip(entry) {
  const unusual = entry.children
    .filter((child) => child.stopped || child.onCpu)
    .map((child) => `${childLabel(child)} ${child.stopped ? "stopped" : "on the CPU"}`);
  return [
    `${entry.count} ${entry.count === 1 ? "task" : "tasks"}, ${formatGb(entry.mb)} of VRAM`,
    ...unusual,
  ].join(". ");
}

// ── Finished runs, and saving what one changed (#1850, #2050) ───────────────
//
// The Finished group is the poll's `finished`: the runs that ended, read from
// the server, so a reload and every tab agree. Whether a run has an offer is
// the server's to say too (`offer`, the batch its workflow's run set was made
// with), and `GET …/changes` answers what that set is. The Run popup leaves a
// record of the run in `useRunDialogStore` (the band's own words), which is
// what an offer is WORDED from where this tab saw the run; after a reload the
// record is gone, and the offer reads with a count alone.

const runDialog = useRunDialogStore();
const workflows = useWorkflowsStore();
const route = useRoute();
const router = useRouter();
const reviewSessions = useReviewSessionsStore();
const openInLightbox = useOpenInLightbox();
/** Whether the picture grid is behind the panel. App.vue provides it. */
const gridOnScreen = inject("grid-on-screen", ref(true));
const whyId = useId();
/** How many of a run's pictures its row shows. */
const TILES = 4;

/** The workflows there is an offer for. None in a read-only session. */
const candidates = computed(() => {
  if (isReadOnly.value) return [];
  return [
    ...new Set(
      tasksStore.finishedRuns
        .filter((run) => run.offer && run.workflow_id)
        .map((run) => run.workflow_id),
    ),
  ];
});
/** workflow id -> what the server answered, for the ones it has a `ran` for. */
const confirmed = ref({});
let confirmAsk = 0;

/** Ask the server about every candidate; only the newest asking is kept. */
async function confirmOffers() {
  const ask = ++confirmAsk;
  const ids = candidates.value;
  const answers = await Promise.all(
    ids.map((id) =>
      getWorkflowChanges(id).catch((err) => {
        console.warn(`[tasks] could not read what the last run of ${id} changed`, err);
        return null;
      }),
    ),
  );
  if (ask !== confirmAsk) return;
  confirmed.value = Object.fromEntries(
    ids.map((id, at) => [id, answers[at]]).filter(([, state]) => state?.ran),
  );
}

// Asked before anything is drawn, and again whenever a workflow may have
// changed: a save made in this tab (`saved`), and the grid being read again,
// which is how a save from another tab or from ComfyUI arrives here.
watch(
  [() => candidates.value.join("\n"), () => runDialog.saved, () => workflows.cards],
  confirmOffers,
  { immediate: true },
);

/** The offer of the run *run* is, or null: the server's set, the band's words. */
function offerOf(run) {
  const state = run.offer ? confirmed.value[run.workflow_id] : null;
  if (!state) return null;
  const id = run.workflow_id;
  const kept = runDialog.ranChanges[id];
  // The band's words are of the run on record, not of an earlier one.
  const record = !kept?.runIds?.length || kept.runIds.includes(run.id) ? kept : null;
  const card = workflows.cards.find((entry) => entry.id === id);
  return {
    workflowId: id,
    name: record?.name || card?.name || run.label || "This workflow",
    // The band's own count and sentence where this tab saw the run; a count
    // alone otherwise, since the labels were the popup's.
    count: record?.count ?? describeChanges(state.ran).count,
    text: record?.text || "",
    ran: state.ran,
    version: state.version ?? null,
    // The server's sentence for a closed Save, printed as sent.
    closed:
      state.ran_save && !state.ran_save.open
        ? state.ran_save.reason || "Save is not open for these changes."
        : "",
  };
}

const finished = computed(() =>
  tasksStore.finishedRuns.map((run) => {
    const failed = run.status === "failed";
    const ago = relativeDate(run.ended_at);
    const made = Number(run.made) || 0;
    return {
      id: run.id,
      label: run.label,
      // A finished batch names no run ids; the sheets it drew find the set.
      sheetSet: setOfSheetRun(entityLists.pictureSets, {
        pictureIds: run.picture_ids || [],
      }),
      failed,
      made,
      message: run.message || "",
      pictureIds: run.picture_ids ?? [],
      offer: offerOf(run),
      open: Boolean(tasksStore.finishedOpen[run.id]),
      ago,
      tip: failed
        ? `Failed ${ago}`
        : `Finished ${ago}, ${made} ${made === 1 ? "picture" : "pictures"}`,
    };
  }),
);

const offers = computed(() => finished.value.flatMap((run) => run.offer ?? []));

/** The run id a dismiss or a Clear is out for, or "". */
const dismissing = ref("");

/** Put the keyboard on the row at *at* (or the one before it) once it is drawn. */
async function focusRowAt(at) {
  await nextTick();
  const carets = offersList.value?.querySelectorAll('[data-testid="tm-finished-caret"]');
  const next = carets?.[Math.min(at, (carets?.length ?? 0) - 1)];
  next?.focus();
}

/** Forget what this tab holds of the offers of *workflowIds*, gone with their runs. */
function dropOffers(workflowIds) {
  if (!workflowIds.length) return;
  const next = { ...confirmed.value };
  for (const workflowId of workflowIds) {
    delete next[workflowId];
    if (naming.value === workflowId) naming.value = "";
    runDialog.ranWith(workflowId, null);
  }
  confirmed.value = next;
}

/** The × of a row: the run, and with an offer what its workflow kept from it. */
async function dismiss(run) {
  if (dismissing.value || busy.value) return;
  dismissing.value = run.id;
  const at = finished.value.findIndex((entry) => entry.id === run.id);
  try {
    const answer = await dismissFinishedRun(run.id);
    tasksStore.forgetFinished([run.id]);
    const workflowId = answer?.workflow_id || run.offer?.workflowId;
    if (workflowId) dropOffers([workflowId]);
    await focusRowAt(at);
  } catch (err) {
    console.warn(`[tasks] could not dismiss the run ${run.id}`, err);
    useNoticeStore().error(`The run of ${run.label} could not be dismissed.`);
  } finally {
    dismissing.value = "";
    tasksStore.nudge();
  }
}

/** The group's Clear finished: every finished run, unsaved changes and all. */
async function clearFinished() {
  // A save out keeps the keyboard where it is: Clear would move it.
  if (dismissing.value || busy.value) return;
  dismissing.value = "clear";
  try {
    // The rows as the poll listed them: an offer still being confirmed is
    // one the server clears too.
    const cleared = tasksStore.finishedRuns;
    await clearFinishedRuns();
    tasksStore.forgetFinished(cleared.map((run) => run.id));
    dropOffers(cleared.flatMap((run) => (run.offer && run.workflow_id ? [run.workflow_id] : [])));
    await focusRowAt(0);
  } catch (err) {
    console.warn("[tasks] could not clear the finished runs", err);
    useNoticeStore().error("The finished runs could not be cleared.");
  } finally {
    dismissing.value = "";
    tasksStore.nudge();
  }
}

/**
 * Open one of a run's pictures in the lightbox. The Workflows view opens it
 * itself (it parks its place first). The grid behind the panel opens whatever
 * `?overlay=` names; a screen without the grid opens it over All Pictures and
 * comes back when it closes.
 */
function openPicture(pictureId) {
  // Tags to review takes the Workflows view's place on its own route.
  if (route?.name === "workflows" && !reviewSessions.overlayOpen) {
    workflows.requestOpenPicture(pictureId);
    return;
  }
  if (!gridOnScreen.value) {
    openInLightbox(pictureId);
    return;
  }
  router?.push({ query: { ...route?.query, overlay: String(pictureId) } });
}

/** `save:<id>` or `new:<id>` while that write is out, else "". */
const busy = ref("");
/** workflow id -> why its last save here did not land. */
const errors = reactive({});
/** The workflow whose row is asking for a name, or "". */
const naming = ref("");
const newName = ref("");
const offersList = ref(null);
/** What the last save here did, or "". */
const doneNote = ref("");
const doneLine = ref(null);
// A save here writes what the run used. A change made in the Workflow tab
// after the run is not part of it: the server keeps it waiting
// (`still_waiting`), or drops it where the saved workflow can no longer take
// it (`not_kept`), and says which once, in the save's answer. `still_waiting`
// also counts a waiting set that was already stale, which the save leaves
// untouched and which was not necessarily made after the run, so its sentence
// says only that they wait and were not part of this save. Both are said
// in the receipt, inside the line that takes focus, so they are read with it
// and stand as long as it does. Not a notice while there is a line: a card
// is announced politely just as focus moves here and holds one sentence,
// clamped to three lines, and what was not kept needs its names and reason.
const doneLost = ref("");
const doneWaits = ref("");

/** A control of one offer's row: found by the `data-offer` the row carries. */
function inOffer(workflowId, selector) {
  const row = [...(offersList.value?.querySelectorAll("[data-offer]") ?? [])].find(
    (el) => el.dataset.offer === String(workflowId),
  );
  return row?.querySelector(selector) ?? null;
}

// The line is the receipt of the last save made here, and is taken down as
// the Run popup's is: when there is something to save again. An offer that
// arrives after it is news the line would sit beside as if it were current.
// One that was on screen before it is not, and a later save writes its own
// line over this one.
watch(
  () => offers.value.map((offer) => offer.workflowId),
  async (now, before) => {
    const arrived = now.find((id) => !before.includes(id));
    if (!arrived || !doneNote.value) return;
    // Taken down from under the keyboard, it hands focus to what took its place.
    const held = document.activeElement === doneLine.value;
    doneNote.value = "";
    if (!held) return;
    await nextTick();
    inOffer(arrived, "[data-as-new]")?.focus();
  },
);

/** A save landed: the offer goes, and so must not take the keyboard with it. */
async function landed(offer, note, saved, savedAs = "") {
  doneNote.value = note;
  // Named as the offer names changes, without the popup's word for a
  // parameter, which left with the popup: what cannot be kept is a LoRA or a
  // model, and neither needs one.
  const lost = describeChanges(saved?.not_kept);
  doneLost.value = lost.text
    ? `Could not keep ${changesWord(lost.count)} made after the run: ${lost.text} The saved workflow no longer has what was changed, so this is gone: not saved, and not left waiting.`
    : "";
  // They wait on the workflow the offer was for, which Save as new left alone.
  const waits = Number(saved?.still_waiting) || 0;
  doneWaits.value = waits
    ? `${offer.name} still has ${changesWord(waits)} waiting in the Workflow tab. They were not part of this save.`
    : "";
  // Its own name question goes with it; another row's is still being answered.
  if (naming.value === offer.workflowId) naming.value = "";
  const next = { ...confirmed.value };
  delete next[offer.workflowId];
  confirmed.value = next;
  // The run stays as a receipt; the server says the same on the next poll.
  tasksStore.dropOffer(offer.workflowId);
  runDialog.changesSaved(offer.workflowId, savedAs);
  workflows.invalidate();
  await nextTick();
  doneLine.value?.focus?.();
  // No line to say it on: the tab was closed while the save was out. What was
  // not kept is said this once and shows nowhere else, so a notice carries it.
  if (!doneLine.value && doneLost.value) {
    useNoticeStore().warning(`${note} ${doneLost.value}`);
  }
}

/** Save: what that run changed, written over the workflow as its next version. */
async function save(offer) {
  if (busy.value || offer.closed) return;
  busy.value = `save:${offer.workflowId}`;
  delete errors[offer.workflowId];
  try {
    const saved = await saveWorkflow(offer.workflowId, {
      changes: offer.ran,
      version: offer.version,
      from_run: true,
    });
    await landed(offer, `Saved to ${offer.name}.`, saved);
  } catch (err) {
    errors[offer.workflowId] = saveFailure(err);
  } finally {
    busy.value = "";
  }
}

async function askName(offer) {
  if (busy.value) return;
  delete errors[offer.workflowId];
  newName.value = suggestedName(offer.name);
  naming.value = offer.workflowId;
  await nextTick();
  const field = inOffer(offer.workflowId, "input");
  field?.focus();
  field?.select();
}

async function backFromName(offer) {
  // Escape reaches here from a field that is only read-only while a write is
  // out: it waits as the Back button does.
  if (busy.value) return;
  naming.value = "";
  await nextTick();
  inOffer(offer.workflowId, "[data-as-new]")?.focus();
}

/** Save as new: the same changes stored as a new workflow; this one is left alone. */
async function saveAsNew(offer) {
  const name = newName.value.trim();
  if (busy.value || !name) return;
  busy.value = `new:${offer.workflowId}`;
  delete errors[offer.workflowId];
  try {
    const saved = await saveWorkflowAsNew(offer.workflowId, {
      name,
      changes: offer.ran,
      from_run: true,
    });
    await landed(
      offer,
      `Saved as ${saved?.name || name}.`,
      saved,
      saved?.workflow_id || "",
    );
  } catch (err) {
    errors[offer.workflowId] = saveFailure(err);
  } finally {
    busy.value = "";
  }
}

const TM_WINDOW_SECONDS = 120; // sparkline x-axis span, seconds
const tmCanvasRefs = new Map(); // key → { el, observer }

// Mounted is exactly "the task list is on screen": the popover unmounts it when
// it closes, so the fast cadence follows what is actually visible. The store
// keeps polling either
// way (that's what drives the app-wide activity light); this only changes how
// often.
onMounted(() => tasksStore.setTasksTabOpen(true));

onUnmounted(() => {
  tasksStore.setTasksTabOpen(false);
  for (const { observer } of tmCanvasRefs.values()) observer.disconnect();
  tmCanvasRefs.clear();
});

function tmRegisterCanvas(key, el) {
  const existing = tmCanvasRefs.get(key);
  if (existing) {
    existing.observer.disconnect();
    tmCanvasRefs.delete(key);
  }
  if (!el) return;
  const observer = new ResizeObserver(() => {
    tmDrawSparkline(el, tasksStore.series[key] || []);
  });
  observer.observe(el);
  tmCanvasRefs.set(key, { el, observer });
  requestAnimationFrame(() =>
    tmDrawSparkline(el, tasksStore.series[key] || []),
  );
}

// Read off the canvas, not the document: a host may restate the theme's
// colours on the panel, and a canvas only sees what it is told.
function tmGetThemeRgb(el, name) {
  if (typeof window === "undefined") return null;
  return (
    getComputedStyle(el)
      .getPropertyValue(`--v-theme-${name}`)
      .trim() || null
  );
}

function tmThemeRgba(el, name, alpha, fallback = "0,0,0") {
  const v = tmGetThemeRgb(el, name) || fallback;
  return `rgba(${v}, ${alpha})`;
}

function tmFormatRate(value) {
  const rate = Number(value || 0);
  if (rate >= 10) return rate.toFixed(0);
  if (rate >= 1) return rate.toFixed(1);
  return rate.toFixed(2);
}

function tmDrawAll() {
  for (const [key, { el }] of tmCanvasRefs.entries()) {
    tmDrawSparkline(el, tasksStore.series[key] || []);
  }
}

// The store reassigns its `series` ref on every poll; redraw the sparklines
// whenever it does. tmDrawAll is a no-op when no canvases are mounted (no
// backend worker running), so this is cheap to leave always-on.
watch(
  () => tasksStore.series,
  () => requestAnimationFrame(tmDrawAll),
);

function tmDrawSparkline(canvas, samples) {
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const width = Math.max(
    4,
    Math.floor(rect.width || 48),
  );
  const height = Math.max(4, Math.floor(rect.height || 14));
  const tw = Math.floor(width * dpr);
  const th = Math.floor(height * dpr);
  if (canvas.width !== tw || canvas.height !== th) {
    canvas.width = tw;
    canvas.height = th;
  }
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, width, height);

  const plotSamples = samples.length
    ? samples
    : [{ rate: 0, t: Date.now() / 1000 }];
  const maxRate = Math.max(1, ...plotSamples.map((s) => s.rate || 0));
  const pad = 2;
  const plotW = width - pad * 2;
  const plotH = height - pad * 2;
  const tNow = Date.now() / 1000;
  const tMin = tNow - TM_WINDOW_SECONDS;
  const tRange = tNow - tMin;
  const tToX = (t) => pad + ((t - tMin) / tRange) * plotW;

  ctx.beginPath();
  plotSamples.forEach((s, i) => {
    const x = tToX(s.t ?? tNow);
    const y = pad + plotH * (1 - (s.rate || 0) / maxRate);
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.strokeStyle = tmThemeRgba(canvas, "tertiary", 0.85, "142,166,4");
  ctx.lineWidth = 1.25;
  ctx.stroke();

  const last = plotSamples[plotSamples.length - 1];
  ctx.lineTo(tToX(last.t ?? tNow), pad + plotH);
  ctx.lineTo(pad, pad + plotH);
  ctx.closePath();
  ctx.fillStyle = tmThemeRgba(canvas, "tertiary", 0.18, "142,166,4");
  ctx.fill();
}

const tmLabelMap = {
  quality_scored: "Quality",
  pictures_tagged: "Tags",
  descriptions_generated: "Descriptions",
  text_embeddings: "Text embeddings",
  image_embeddings: "Image embeddings",
  faces_extracted: "Faces extracted",
  likeness_pairs: "Likeness pairs",
  likeness_parameters: "Likeness params",
  watch_folder_import: "Folder import",
  comfyui_extraction: "ComfyUI backfill",
  tag_predictions_scored: "Tag Predictions",
  missing_file_purge: "File cleanup",
  snapshot_identity_scrub: "Snapshot cleanup",
  planner_managed: "Planner task",
  checkpoints_hashed: "Checkpoint Hash",
  workflows_carded: "Workflow cards",
  training_previews_scored: "Training preview faces",
  text_score: "Text score",
  smart_scored: "Smart score",
  text_read: "Text in pictures",
  object_detection: "Object detection",
};

const tmWorkerLabelMap = {
  ReferenceFolderScanTask: "Reference folder scan",
  SourceFaceLikenessTask: "Source face likeness",
  SmartScoreTask: "Smart score",
};

function tmToTitleWords(value) {
  return String(value || "")
    .replace(/_/g, " ")
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replace(/\b\w/g, (char) => char.toUpperCase())
    .trim();
}

function tmFallbackWorkerLabel(key) {
  if (tmWorkerLabelMap[key]) return tmWorkerLabelMap[key];
  return tmToTitleWords(String(key || "").replace(/(Worker|Task)$/, ""));
}

function tmFormatLabel(key, label) {
  if (tmLabelMap[label]) {
    if (label === "planner_managed") return tmFallbackWorkerLabel(key);
    return tmLabelMap[label];
  }
  if (label && label !== "idle" && label !== "uninitialized") {
    return tmToTitleWords(label);
  }
  return tmFallbackWorkerLabel(key);
}

/** A ComfyUI run, download or import's bar fill, as a CSS width clamped to 0-100%. */
function barWidth(run) {
  return `${Math.min(100, Math.max(0, Math.round(run.percent)))}%`;
}

function tmFormatProgress(snapshot) {
  const current = Number(snapshot?.current || 0);
  const total = Number(snapshot?.total || 0);
  if (!total) return current ? `${current}` : "";
  return `${current} / ${total}`;
}

function tmFormatPercent(value) {
  const percent = Number(value);
  if (!Number.isFinite(percent)) return "n/a";
  if (percent >= 10) return `${percent.toFixed(0)}%`;
  return `${percent.toFixed(1)}%`;
}

function tmFormatGigabytes(value) {
  const amount = Number(value);
  if (!Number.isFinite(amount)) return "n/a";
  return `${amount.toFixed(1)} GB`;
}

function tmFormatUsage(used, total, percent) {
  const usedLabel = tmFormatGigabytes(used);
  if (Number.isFinite(total)) {
    return `${usedLabel} / ${tmFormatGigabytes(total)} (${tmFormatPercent(percent)})`;
  }
  const percentLabel = tmFormatPercent(percent);
  if (percentLabel !== "n/a") return `${usedLabel} (${percentLabel})`;
  return usedLabel;
}

function tmGetLatestRate(key) {
  return tasksStore.getLatestRate(key);
}

const tmSystemItems = computed(() => {
  const usage = tasksStore.systemUsage || {};
  const items = [];
  const cpuAllCores = Number.isFinite(usage.cpu_percent_all_cores)
    ? usage.cpu_percent_all_cores
    : usage.cpu_percent;
  if (Number.isFinite(cpuAllCores)) {
    items.push({ label: "CPU", value: tmFormatPercent(cpuAllCores) });
  }
  if (Number.isFinite(usage.ram_used_gb)) {
    items.push({
      label: "RAM",
      value: tmFormatUsage(
        usage.ram_used_gb,
        usage.ram_total_gb,
        usage.ram_percent,
      ),
    });
  }
  items.push({
    label: "VRAM",
    value: Number.isFinite(usage.vram_used_gb)
      ? tmFormatUsage(
          usage.vram_used_gb,
          usage.vram_total_gb,
          usage.vram_percent,
        )
      : "n/a",
  });
  return items;
});
</script>

<style scoped>
/* No box of its own: the rows are the popover body's own flex children. */
.tm {
  display: contents;
}

.tm-idle-msg {
  font-size: var(--text-xs);
  color: rgba(var(--v-theme-on-surface), 0.4);
  font-style: italic;
  padding: var(--space-4) 0 var(--space-2);
}

.tm-worker-list {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  width: 100%;
}

.tm-worker-row {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-md);
  background: rgba(var(--v-theme-on-surface), 0.04);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.07);
  min-width: 0;
}

.tm-worker-row-top {
  display: flex;
  align-items: center;
  gap: var(--space-3);
  min-width: 0;
}

/* A fold child's throughput: a trend at row size, not a readable history. */
.tm-sparkline {
  display: block;
  width: 48px;
  height: 14px;
}

.tm-status-dot {
  /* Sized as the attention dot (visual-language §12); amber only while running. */
  width: var(--badge-size-dot);
  height: var(--badge-size-dot);
  border-radius: var(--radius-pill);
  flex-shrink: 0;
  background: rgba(var(--v-theme-on-surface), 0.2);
}

.tm-status-dot--running {
  background: rgb(var(--v-theme-accent));
  box-shadow: 0 0 5px rgba(var(--v-theme-accent), 0.55);
  animation: tm-dot-pulse 1.4s ease-in-out infinite;
}

/* ── ComfyUI run rows ──────────────────────────────────────────────────────── */
.tm-comfy-bar {
  height: 6px;
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-on-surface), 0.12);
  overflow: hidden;
}

.tm-comfy-fill {
  height: 100%;
  border-radius: var(--radius-pill);
  background: rgb(var(--v-theme-primary));
  transition: width 0.25s ease;
}

/* A run row's progress: a hairline in the name's own grid cell, at its foot and
   nudged into the row padding, so it sits under the name without adding height. */
.tm-row--run > .tm-name,
.tm-run-line {
  grid-area: 1 / 3;
}

.tm-run-line {
  align-self: end;
  height: 2px;
  margin-bottom: calc(-1 * var(--space-1));
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-on-surface), 0.12);
  overflow: hidden;
}

.tm-run-line-fill {
  display: block;
  height: 100%;
  background: rgb(var(--v-theme-primary));
  transition: width var(--dur-3) var(--ease-standard);
}

.tm-comfy-message {
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-surface), 0.5);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.tm-comfy-abort {
  flex-shrink: 0;
  color: rgba(var(--v-theme-on-surface), 0.45);
  font-size: var(--text-xs);
  line-height: 1;
  padding: var(--space-1) var(--space-2);
  border-radius: var(--radius-sm);
}
.tm-comfy-abort:hover {
  color: rgb(var(--v-theme-surface-error));
  background: rgba(var(--v-theme-error), 0.12);
}

@keyframes tm-dot-pulse {
  0%,
  100% {
    opacity: 1;
    transform: scale(1);
  }
  50% {
    opacity: 0.45;
    transform: scale(0.78);
  }
}

@media (prefers-reduced-motion: reduce) {
  .tm-status-dot--running {
    animation: none;
  }
}

/* Landing punctuation for the async import (#459): a one-shot spring-pop + accent
   glow-and-settle when the FLIP flight from the import dialog lands the chip on
   this row (mirrors the gridNewPulse landing-pulse pattern, visual-language §10).
   One-shot `both` so it plays once on the row's first render, then rests. */
.tm-import-row {
  animation:
    tm-import-pop var(--dur-4) var(--ease-spring) both,
    tm-import-glow 2.2s ease-out both;
}

@keyframes tm-import-pop {
  0% {
    transform: scale(0.92);
  }
  100% {
    transform: scale(1);
  }
}

@keyframes tm-import-glow {
  0% {
    box-shadow: 0 0 0 0 rgba(var(--v-theme-accent), 0.5);
    border-color: rgba(var(--v-theme-accent), 0.6);
  }
  35% {
    box-shadow: 0 0 0 4px rgba(var(--v-theme-accent), 0.18);
    border-color: rgba(var(--v-theme-accent), 0.45);
  }
  100% {
    box-shadow: 0 0 0 0 rgba(var(--v-theme-accent), 0);
    border-color: rgba(var(--v-theme-on-surface), 0.07);
  }
}

@media (prefers-reduced-motion: reduce) {
  .tm-import-row {
    animation: none;
  }
}

.tm-worker-label {
  flex: 1;
  font-size: var(--text-2xs);
  font-weight: 500;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  color: rgba(var(--v-theme-on-surface), 0.85);
}

.tm-worker-progress {
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-surface), 0.5);
  white-space: nowrap;
  flex-shrink: 0;
}

/* ── What a run changed, offered for saving (in a Finished row's detail) ────────────────────────────────── */
.tm-offer-text,
.tm-offer-why,
.tm-offer-done {
  margin: 0;
  font-size: var(--text-xs);
  line-height: var(--leading-body);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}
.tm-offer-text b {
  font-weight: var(--weight-semibold);
  color: rgb(var(--v-theme-on-surface));
}
.tm-offer-acts {
  display: flex;
  justify-content: flex-end;
  gap: var(--space-3);
}
/* A closed verb stays reachable (`aria-disabled`), and so does the name field
   while a write is out (`readonly`), so each is dimmed by hand, as far as a
   natively disabled button is. */
.tm-offer-refused {
  opacity: var(--opacity-disabled);
}
.tm-offer-bad {
  color: rgb(var(--v-theme-surface-error));
}
.tm-offer-done {
  padding: var(--space-2) 0;
}
/* What the save left, each on a line of its own under the receipt. */
.tm-offer-done span {
  display: block;
  margin-top: var(--space-1);
}
/* The one outcome that loses something. */
.tm-offer-lost {
  color: rgb(var(--v-theme-surface-warning));
}
.tm-system-bar {
  margin-top: auto;
  padding-top: var(--space-3);
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.08);
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  width: 100%;
}

.tm-system-heading {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

/* The logo as a silhouette in the label's own ink: a quiet mark in chrome,
   not the amber brand moment. */
.tm-system-mark {
  width: 1.2em;
  height: 1.2em;
  flex-shrink: 0;
  background-color: currentColor;
  -webkit-mask: url("/Logo.png") center / contain no-repeat;
  mask: url("/Logo.png") center / contain no-repeat;
}

.tm-system-item {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: var(--space-3);
  font-size: var(--text-2xs);
}

.tm-system-label {
  font-weight: var(--weight-semibold);
  letter-spacing: var(--tracking-label);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  text-transform: uppercase;
  font-size: var(--text-2xs);
  flex-shrink: 0;
}

.tm-system-value {
  color: rgba(var(--v-theme-on-surface), 0.75);
  text-align: right;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
/* ── The GPU: one bar per device, a legend of four words ───────────────────── */
.tm-gpu {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  min-width: 0;
}

.tm-gpu-dev {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}

.tm-gpu-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-3);
  min-width: 0;
}

.tm-gpu-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: var(--text-xs);
  font-weight: var(--weight-semibold);
  color: rgb(var(--v-theme-on-surface));
}

.tm-gpu-figs {
  flex-shrink: 0;
  white-space: nowrap;
  font-size: var(--text-2xs);
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

/* The track is the card's whole memory; the empty part is free memory. */
.tm-vram {
  display: flex;
  height: var(--space-4);
  overflow: hidden;
  border-radius: var(--radius-sm);
  background: rgba(var(--v-theme-on-surface), 0.08);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
}

.tm-vram-seg {
  display: block;
  flex: none;
  height: 100%;
}

.tm-vram-seg--pixlstash,
.tm-swatch.tm-vram-seg--pixlstash {
  background: rgb(var(--tenant-pixlstash));
}
.tm-vram-seg--comfyui,
.tm-swatch.tm-vram-seg--comfyui {
  background: rgb(var(--tenant-comfyui));
}
.tm-vram-seg--aitoolkit,
.tm-swatch.tm-vram-seg--aitoolkit {
  background: rgb(var(--tenant-aitoolkit));
}
/* A tenant's reservation it has not grown into yet: its colour, paler, since
   the memory is free on the card but promised to it. */
.tm-vram-seg--pixlstash.tm-vram-seg--reserved {
  background: rgba(var(--tenant-pixlstash), 0.4);
}
.tm-vram-seg--comfyui.tm-vram-seg--reserved {
  background: rgba(var(--tenant-comfyui), 0.4);
}
.tm-vram-seg--aitoolkit.tm-vram-seg--reserved {
  background: rgba(var(--tenant-aitoolkit), 0.4);
}
/* Memory in use that is no tenant's: the hatch. */
.tm-vram-seg--other,
.tm-swatch.tm-vram-seg--other {
  background: var(--hatch-not-ours);
}
/* Free memory PixlStash keeps back: thin upright lines, sparser than other
   apps' diagonal hatch, so the two read apart without colour. */
.tm-vram-seg--spare,
.tm-swatch.tm-vram-seg--spare {
  background: var(--spare-margin);
}

.tm-legend {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-1) var(--space-4);
  margin: 0;
  padding: 0;
  list-style: none;
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.tm-legend li {
  display: flex;
  align-items: center;
  gap: var(--space-2);
}

.tm-swatch {
  width: var(--space-3);
  height: var(--space-3);
  flex: none;
  border-radius: var(--radius-sm);
}

/* ── Groups: Running and Waiting for the GPU ──────────────────────────────── */
.tm-group {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}

/* The column label sits over the rows' figures: inset by a row's padding and
   border. */
.tm-group-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--space-3);
  padding-inline-end: calc(var(--space-3) + 1px);
}

.tm-group-col {
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

/* One line per task, on one grid: state mark, app mark, name, figure. */
.tm-row {
  display: grid;
  grid-template-columns: var(--gutter-glyph) 18px minmax(0, 1fr) auto;
  align-items: center;
  gap: var(--space-3);
  min-width: 0;
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-md);
  background: rgba(var(--v-theme-on-surface), 0.04);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.07);
  font-size: var(--text-xs);
}

/* PixlStash processing and its tasks are one card: the parent's row on top,
   its tasks below one hairline. The rows inside draw no box of their own, so
   their columns line up with the bordered rows beside the card. */
.tm-fold--card {
  gap: 0;
  border-radius: var(--radius-md);
  background: rgba(var(--v-theme-on-surface), 0.04);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.07);
}

.tm-fold--card > .tm-row {
  background: none;
  border: 0;
}

.tm-children {
  display: flex;
  flex-direction: column;
  padding: var(--space-1) 0 var(--space-2);
  border-top: 1px solid rgba(var(--v-theme-on-surface), 0.07);
}

/* A task: the parent's columns, its mark moved under the padlock so its name
   starts where "PixlStash processing" does, then a sparkline and the figure. */
.tm-row--child {
  display: grid;
  grid-template-columns: var(--gutter-glyph) 18px minmax(0, 1fr) 48px 56px;
  align-items: center;
  gap: var(--space-3);
  min-width: 0;
  min-height: 28px;
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-sm);
  font-size: var(--text-xs);
}

.tm-row--child:hover {
  background: var(--hover-wash);
}

.tm-row--child > .tm-mark {
  grid-column: 2;
}

.tm-row--child .tm-figure {
  min-width: 0;
}

.tm-child-name {
  font-weight: var(--weight-regular);
}

.tm-row--child-done .tm-child-name {
  color: rgba(var(--v-theme-on-surface), 0.55);
}

.tm-child-n {
  margin-left: var(--space-3);
  font-size: var(--text-2xs);
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

/* The parent's app mark: the padlock, as the resource-usage footer draws it. */
.tm-app-logo {
  width: var(--gutter-glyph);
  height: var(--gutter-glyph);
  margin: calc(var(--space-1) / 2);
  color: rgb(var(--v-theme-on-surface));
}

.tm-mark {
  justify-self: center;
  width: var(--badge-size-dot);
  height: var(--badge-size-dot);
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-on-surface), 0.2);
}

/* Running: a pulsing olive dot. */
.tm-mark--running {
  background: rgb(var(--state-running));
  box-shadow: 0 0 5px rgba(var(--state-running), 0.55);
  animation: tm-dot-pulse 1.4s ease-in-out infinite;
}

/* Waiting: a bare amber hourglass, a different shape as well as a colour. */
.tm-mark--waiting {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--gutter-glyph);
  height: var(--gutter-glyph);
  background: none;
  color: rgb(var(--state-waiting));
}

/* Stopped to make room: a dashed grey ring, quiet on purpose. */
.tm-mark[data-state="stopped"] {
  background: none;
  border: 1px dashed rgba(var(--v-theme-on-surface), 0.5);
}

.tm-app {
  flex: none;
  color: rgb(var(--v-theme-on-surface));
}

.tm-app-gap {
  display: block;
  width: 18px;
}

.tm-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: var(--weight-medium);
  color: rgba(var(--v-theme-on-surface), 0.85);
}

.tm-count {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: var(--badge-size);
  height: var(--badge-size);
  margin-left: var(--space-2);
  padding: 0 var(--space-2);
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-on-surface), 0.12);
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  font-variant-numeric: tabular-nums;
}

/* The figure column. Actions take its place on hover or keyboard focus. */
.tm-figure {
  min-width: 56px;
  text-align: right;
  white-space: nowrap;
  font-size: var(--text-2xs);
  font-variant-numeric: tabular-nums;
  color: rgba(var(--v-theme-on-surface), 0.6);
}

/* The figure and its actions share one cell, the hidden one keeping its
   space, so the row is the same size at rest and on hover. */
.tm-figure:has(> .tm-acts) {
  display: grid;
  align-items: center;
  justify-items: end;
}

.tm-figure:has(> .tm-acts) > * {
  grid-area: 1 / 1;
}

.tm-acts {
  display: inline-flex;
  visibility: hidden;
  justify-content: flex-end;
  gap: var(--space-1);
}

.tm-row:hover .tm-acts,
.tm-row:focus-within .tm-acts {
  visibility: visible;
}

.tm-row:hover .tm-figure:has(> .tm-acts) > .tm-fig-text,
.tm-row:focus-within .tm-figure:has(> .tm-acts) > .tm-fig-text {
  visibility: hidden;
}

.tm-act,
.tm-caret {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--control-h-sm);
  height: var(--control-h-sm);
  border-radius: var(--radius-sm);
  color: rgba(var(--v-theme-on-surface), 0.7);
}

.tm-act:hover,
.tm-act:focus-visible,
.tm-caret:hover,
.tm-caret:focus-visible {
  background: var(--hover-wash);
  color: rgb(var(--v-theme-on-surface));
}

.tm-act:disabled,
.tm-act[aria-disabled="true"] {
  opacity: var(--opacity-disabled);
}

/* A row waiting on ComfyUI: a line of what is happening, then three short
   tracks (its jobs, the clear, the run), under the name and figure. Teal,
   the meter's hue, not olive: progress is not selection. */
.tm-clear {
  grid-column: 3 / -1;
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  min-width: 0;
}

.tm-clear-text {
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.tm-clear-text--short {
  color: rgb(var(--v-theme-surface-warning));
}

.tm-phase {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-2);
  margin: 0;
  padding: 0;
  list-style: none;
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-surface), 0.6);
}

.tm-phase li {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.tm-phase li::before {
  content: "";
  height: var(--space-1);
  border-radius: var(--radius-pill);
  background: rgba(var(--v-theme-on-surface), 0.12);
}

.tm-phase li[data-state="now"] {
  color: rgb(var(--v-theme-on-surface));
}

.tm-phase li[data-state="now"]::before {
  background: linear-gradient(
    90deg,
    rgb(var(--v-theme-tertiary)) 0 40%,
    rgba(var(--v-theme-on-surface), 0.12) 40%
  );
}

.tm-phase li[data-state="done"] {
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
}

.tm-phase li[data-state="done"]::before {
  background: rgb(var(--v-theme-tertiary));
}

.tm-fold {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
}

.tm-row--fold .tm-figure {
  font-weight: var(--weight-semibold);
}

/* ── Finished (#2050) ────────────────────────────────────────────────────── */

/* Done: a grey check, a different shape from the running dot and the waiting
   hourglass, not only a different colour. */
.tm-mark--done {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: var(--gutter-glyph);
  height: var(--gutter-glyph);
  background: none;
  color: rgba(var(--v-theme-on-surface), 0.55);
}

.tm-name--pill {
  display: flex;
  align-items: center;
}

/* "Open set" on a Character sheet row: a link, shown at rest, not on hover. */
.tm-open-set {
  flex: none;
  margin-left: var(--space-2);
  padding: 0 var(--space-1);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: none;
  color: rgb(var(--v-theme-on-surface));
  font: inherit;
  font-weight: var(--weight-regular);
  text-decoration: underline;
  cursor: pointer;
}

.tm-open-set:hover {
  background: var(--hover-wash);
}

.tm-name-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

/* What keeps a folded run with unsaved changes findable. */
.tm-pill {
  flex: none;
  display: inline-flex;
  align-items: center;
  height: var(--badge-size);
  margin-left: var(--space-2);
  padding: 0 var(--space-2);
  border-radius: var(--radius-pill);
  background: rgba(var(--state-waiting), 0.22);
  color: rgb(var(--v-theme-surface-warning));
  font-size: var(--text-2xs);
  font-weight: var(--weight-medium);
}

.tm-row--done .tm-figure {
  display: inline-flex;
  align-items: center;
  justify-content: flex-end;
  gap: var(--space-1);
}

.tm-row--done .tm-fig-text {
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
}

.tm-row--done:hover .tm-fig-text,
.tm-row--done:focus-within .tm-fig-text {
  display: none;
}

/* Open: the row and its detail are one card. */
.tm-row--open {
  border-bottom-left-radius: 0;
  border-bottom-right-radius: 0;
  border-bottom-color: transparent;
}

/* Indented to the name column: past the row's padding, both marks and gaps. */
.tm-detail {
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  margin-top: calc(-1 * var(--space-1));
  padding: var(--space-2) var(--space-3) var(--space-3)
    calc(var(--space-3) + var(--gutter-glyph) + 18px + 2 * var(--space-3));
  border: 1px solid rgba(var(--v-theme-on-surface), 0.07);
  border-top: 0;
  border-radius: 0 0 var(--radius-md) var(--radius-md);
  background: rgba(var(--v-theme-on-surface), 0.04);
}

/* The verbs stay right-aligned to the row, not to the indented text. */
.tm-detail .tm-offer-acts {
  margin-left: calc(-1 * (var(--gutter-glyph) + 18px + 2 * var(--space-3)));
}

.tm-tiles {
  display: flex;
  gap: var(--space-2);
}

.tm-tile {
  width: 40px;
  height: 40px;
  padding: 0;
  overflow: hidden;
  border-radius: var(--radius-sm);
  background: rgba(var(--v-theme-on-surface), 0.08);
}

.tm-tile img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
}

/* A thumbnail that will not load leaves the tile's own ground, not a broken glyph. */
.tm-tile img[hidden] {
  display: none;
}

.tm-head-act {
  padding: 0;
  font-size: var(--text-2xs);
  color: rgba(var(--v-theme-on-surface), 0.85);
}

.tm-head-act:hover,
.tm-head-act:focus-visible {
  text-decoration: underline;
}

.tm-head-act:disabled {
  color: rgba(var(--v-theme-on-surface), var(--opacity-text-secondary));
  text-decoration: none;
}

@media (prefers-reduced-motion: reduce) {
  .tm-mark--running {
    animation: none;
  }
}
</style>
