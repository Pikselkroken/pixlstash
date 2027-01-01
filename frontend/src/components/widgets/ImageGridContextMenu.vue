<template>
  <Teleport to="body">
    <div
      v-if="visible"
      ref="menuRef"
      class="image-ctx-menu ctx-menu"
      :class="{ 'ctx-flip-sub': submenusFlip, 'ctx-menu--on-dark': onDark }"
      :style="menuStyle"
      :data-tooltip-layer="tooltipSide"
      role="menu"
      aria-orientation="vertical"
      tabindex="-1"
      @keydown="onMenuKeydown"
    >
      <!-- ── Read-only indicator ───────────────────────────────────── -->
      <div v-if="isReadOnly" class="ctx-readonly-header">
        <span class="ctx-readonly-pill">
          <v-icon size="10">mdi-lock-outline</v-icon>
          Read only
        </span>
      </div>

      <!-- ════════════════════════════════════════════════════════════
           OVERLAY (lightbox) MODE - a restricted, dark-surface action
           set that strictly COMPLEMENTS the lightbox chrome. Everything
           else the grid menu offers is already reachable from the
           lightbox chrome or is multi-select-only, so it is hidden here.
           ════════════════════════════════════════════════════════════ -->
      <template v-if="lightboxMode">
        <button
          v-if="contextImage?.id"
          class="ctx-item"
          role="menuitem"
          :aria-keyshortcuts="saveAriaShortcut"
          @click="onAction('save-picture')"
        >
          <Tooltip
            :text="`Save this ${lightboxMediaNoun} to your device (${saveShortcutHint})`"
            activator="parent"
          />
          <v-icon class="ctx-icon">mdi-download</v-icon>
          <span>Save {{ lightboxMediaNoun }}</span>
          <span class="ctx-shortcut" aria-hidden="true">{{ saveShortcutHint }}</span>
        </button>
        <button
          v-if="contextImage?.id"
          class="ctx-item"
          role="menuitem"
          @click="onAction('save-picture-as')"
        >
          <Tooltip
            :text="`Choose where to save this ${lightboxMediaNoun}`"
            activator="parent"
          />
          <v-icon class="ctx-icon">mdi-content-save-edit-outline</v-icon>
          Save {{ lightboxMediaNoun }} as…
        </button>
        <OpenWithMenu
          v-if="showOpenWith"
          :image="contextImage"
          :open="openGroup === 'open-with'"
          @update:open="openGroup = $event ? 'open-with' : null"
          @pick="onAction('open-with', $event)"
        />
        <!-- The slot form, so the reason span below keeps `aria-describedby`:
             a parent-activated tip would overwrite it. -->
        <Tooltip
          v-if="contextImage?.id"
          :text="copyPictureTitle"
          :describe="false"
        >
          <template #activator="{ props: tipProps }">
            <button
              v-bind="tipProps"
              class="ctx-item"
              role="menuitem"
              :disabled="contextImage?.copyAvailable !== true"
              :aria-keyshortcuts="copyAriaShortcut"
              :aria-describedby="
                contextImage?.copyAvailable === true
                  ? undefined
                  : lightboxCopyReasonId
              "
              @click="onAction('copy-picture')"
            >
              <v-icon class="ctx-icon">mdi-content-copy</v-icon>
              <span>{{ copyPictureLabel }}</span>
              <span class="ctx-shortcut" aria-hidden="true">{{
                copyShortcutHint
              }}</span>
            </button>
          </template>
        </Tooltip>
        <span
          v-if="contextImage?.id && contextImage?.copyAvailable !== true"
          :id="lightboxCopyReasonId"
          class="visually-hidden"
        >
          {{ copyPictureTitle }}
        </span>
        <!-- Read from the original at the video's current time, so it does
             not wait for the frame to be copyable. -->
        <button
          v-if="isLightboxVideo && contextImage?.id && !isReadOnly && !isScrapheapView"
          class="ctx-item"
          role="menuitem"
          @click="onAction('extract-frame')"
        >
          <Tooltip
            text="Add the current frame to the library as a JPEG, dated like the video, in its stack"
            activator="parent"
          />
          <v-icon class="ctx-icon">mdi-image-plus-outline</v-icon>
          Extract frame to picture
        </button>
        <!-- After Copy, so Save / Save as / Copy stay the extraction group. -->
        <button
          v-if="showShowInFolder"
          class="ctx-item"
          role="menuitem"
          @click="onAction('show-in-folder', contextImage.id)"
        >
          <Tooltip
            text="Open the folder this file is in, on the machine running PixlStash"
            activator="parent"
          />
          <v-icon class="ctx-icon">mdi-folder-open-outline</v-icon>
          Show in folder
        </button>
        <div class="ctx-sep" role="separator" />
        <template v-if="!isScrapheapView">
          <template v-if="stackEdit">
            <EditStackMenu
              :target="stackEdit"
              :read-only="isReadOnly"
              order-only
              data-group="edit-stack"
              :open="openGroup === 'edit-stack'"
              @update:open="openGroup = $event ? 'edit-stack' : null"
              @stack-move="onAction('stack-move', $event)"
            />
            <div class="ctx-sep" role="separator" />
          </template>
          <!-- 1. Share -->
          <button
            v-if="contextImage?.id"
            class="ctx-item"
            role="menuitem"
            :disabled="isReadOnly"
            @click="onAction('share-picture')"
          >
            <v-icon class="ctx-icon">mdi-link-variant</v-icon>
            Share picture
          </button>
          <!-- 2. Find similar faces -->
          <template v-if="contextImage?.id && contextImageFaces.length">
            <button
              v-if="contextClickedFace || contextImageFaces.length === 1"
              class="ctx-item"
              role="menuitem"
              @click="
                onAction(
                  'find-similar-faces',
                  (contextClickedFace ?? contextImageFaces[0]).id,
                )
              "
            >
              <Tooltip
                text="Find pictures with similar faces"
                activator="parent"
              />
              <v-icon class="ctx-icon">mdi-face-recognition</v-icon>
              Find similar faces
            </button>
            <div
              v-else
              class="ctx-submenu-wrap"
              data-group="faces"
              @mouseenter="openFaceSubmenu"
              @mouseleave="openGroup = null"
            >
              <button
                class="ctx-item"
                role="menuitem"
                aria-haspopup="menu"
                :aria-expanded="openGroup === 'faces' ? 'true' : 'false'"
                @click="openFaceSubmenu"
              >
                <v-icon class="ctx-icon">mdi-face-recognition</v-icon>
                Find similar faces
                <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
              </button>
              <div
                v-if="openGroup === 'faces'"
                v-submenu-fit
                class="ctx-submenu ctx-face-submenu"
                role="menu"
              >
                <button
                  v-for="(face, idx) in contextImageFaces"
                  :key="face.id ?? idx"
                  class="ctx-item ctx-face-item"
                  role="menuitem"
                  @click="onAction('find-similar-faces', face.id)"
                >
                  <div
                    class="ctx-face-thumb"
                    :style="getFaceThumbStyle(face, idx)"
                  />
                  <span>{{ faceLabel(face, idx) }}</span>
                </button>
              </div>
            </div>
          </template>
          <!-- 3. Reverse image search -->
          <button
            v-if="contextImage?.id"
            class="ctx-item"
            role="menuitem"
            @click="onAction('reverse-image-search')"
          >
            <Tooltip text="Find visually similar images" activator="parent" />
            <v-icon class="ctx-icon">mdi-image-search-outline</v-icon>
            Reverse image search
          </button>
          <!-- 3b. Every picture from this picture's workflow (#4067). -->
          <button
            v-if="contextImage?.id"
            class="ctx-item"
            role="menuitem"
            data-testid="show-workflow-pictures"
            :disabled="!pictureWorkflow.id"
            @click="showWorkflowPictures"
          >
            <Tooltip :text="showWorkflowTitle" activator="parent" />
            <v-icon class="ctx-icon">mdi-sitemap-outline</v-icon>
            Show all from this workflow
          </button>
          <!-- 4. Use this picture as the input of another workflow (#1406).
               Acts on the lightbox picture and closes the lightbox, which the
               popup would otherwise open behind.

               The name is true again since #1457: `POST /workflows/run` fills
               a card's picture inputs, and one picture behaves like a
               selection of one, so a workflow with one open picture input is
               run ON this picture. A workflow that takes no picture still
               opens, starting from this picture's recipe. -->
          <button
            v-if="comfyuiConfigured && contextImage?.id"
            class="ctx-item"
            role="menuitem"
            :disabled="isReadOnly"
            @click="delegateWith('use-as-input', contextImage?.id)"
          >
            <Tooltip
              text="Run another workflow on this picture"
              activator="parent"
            />
            <v-icon class="ctx-icon">mdi-sitemap-outline</v-icon>
            Use as input for…
          </button>
          <!-- 5. Segment -->
          <button
            class="ctx-item"
            role="menuitem"
            :disabled="!selectedImageIds.length || isReadOnly"
            @click="onAction('segment')"
          >
            <Tooltip
              text="Detect objects and store bounding boxes"
              activator="parent"
            />
            <v-icon class="ctx-icon">mdi-shape-outline</v-icon>
            Segment
          </button>
          <!-- 6. Restore from snapshot -->
          <div
            v-if="!isReadOnly && selectedImageIds.length >= 1"
            class="ctx-submenu-wrap"
            data-group="restore"
            @mouseenter="openGroup = 'restore'"
            @mouseleave="openGroup = null"
          >
            <button
              class="ctx-item"
              role="menuitem"
              aria-haspopup="menu"
              :aria-expanded="openGroup === 'restore' ? 'true' : 'false'"
              :disabled="!selectedImageIds.length || isReadOnly"
              @click="openGroup = 'restore'"
            >
              <v-icon class="ctx-icon">mdi-restore</v-icon>
              Restore from snapshot
              <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
            </button>
            <div
              v-if="openGroup === 'restore'"
              v-submenu-fit
              class="ctx-submenu"
              role="menu"
            >
              <button
                v-for="cp in recentSnapshots"
                :key="cp.id"
                class="ctx-item"
                role="menuitem"
                :disabled="identicalSnapshotIds.has(cp.id)"
                @click="handleRestoreFromSnapshot(cp.id)"
              >
                <Tooltip
                  :text="
                    identicalSnapshotIds.has(cp.id)
                      ? 'Selection is identical to this snapshot'
                      : ''
                  "
                  activator="parent"
                />
                <v-icon class="ctx-icon">mdi-camera-outline</v-icon>
                {{ cp.label || cp.kind }}
                <span class="ctx-default-pill">{{
                  cp.created_at ? formatSnapshotDate(cp.created_at) : ""
                }}</span>
              </button>
              <button class="ctx-item" role="menuitem" @click="handleRestoreMore">
                <v-icon class="ctx-icon">mdi-dots-horizontal</v-icon>
                More…
              </button>
            </div>
          </div>
          <div class="ctx-sep" role="separator" />
          <!-- 7. Delete (soft-delete → scrapheap; NOT permanent) -->
          <button
            class="ctx-item ctx-item--danger"
            role="menuitem"
            :disabled="!selectedImageIds.length || isReadOnly || !!lockReason"
            @click="onAction('delete-selected')"
          >
            <Tooltip
              :text="lockReason || 'Move to the scrapheap'"
              activator="parent"
            />
            <v-icon class="ctx-icon">mdi-delete</v-icon>
            Delete
          </button>
        </template>
        <!-- Scrapheap overlay: Restore / Delete forever -->
        <template v-else>
          <button
            class="ctx-item"
            role="menuitem"
            :disabled="!selectedImageIds.length || isReadOnly"
            @click="onAction('remove-from-group')"
          >
            <Tooltip
              text="Restore this picture to the library"
              activator="parent"
            />
            <v-icon class="ctx-icon">mdi-backup-restore</v-icon>
            Restore
          </button>
          <div class="ctx-sep" role="separator" />
          <button
            class="ctx-item ctx-item--danger"
            role="menuitem"
            :disabled="!selectedImageIds.length || isReadOnly"
            @click="onAction('delete-selected')"
          >
            <Tooltip
              text="Permanently delete - this cannot be undone"
              activator="parent"
            />
            <v-icon class="ctx-icon">mdi-delete-forever</v-icon>
            Delete forever
          </button>
        </template>
      </template>

      <!-- ════════════════════════════════════════════════════════════
           GRID MODE - the full context menu for grid cells. What changes a
           picture's membership stays at the top; every tool folds into one of
           four fixed groups (Analyse, Generate, Adjust, Find & compare), so
           nothing sits deeper than today's two levels. Lists inside a group
           are a heading over their rows, never a third level. Mirrored row for
           row in SelectionMenu.vue (frontend/e2e/specs/menu-parity.spec.js).
           ════════════════════════════════════════════════════════════ -->
      <template v-else>
      <!-- ── Set / Character / Project + Stack ─────────────────────── -->
      <template v-if="!isScrapheapView">
        <Tooltip
          v-if="entityLists.canSeeProjects"
          :text="groupingLockReason || ''"
        >
          <template #activator="{ props: tipProps }">
            <AddToEntityControl
              v-bind="tipProps"
              type="project"
              placement="right"
              :subject-ids="selectedImageIds"
              :disabled="!selectedImageIds.length || !!groupingLockReason"
              :readonly="isReadOnly"
              @selected="onAction('set-project', $event)"
            />
          </template>
        </Tooltip>
        <Tooltip :text="groupingLockReason || ''">
          <template #activator="{ props: tipProps }">
            <AddToEntityControl
              v-bind="tipProps"
              type="character"
              placement="right"
              allow-create
              :subject-ids="selectedImageIds"
              :disabled="!selectedImageIds.length || !!groupingLockReason"
              :readonly="isReadOnly"
              @added="emit('add-to-character', $event)"
              @removed="emit('remove-from-character', $event)"
              @create="delegateWith('create-character', $event)"
            />
          </template>
        </Tooltip>
        <Tooltip :text="groupingLockReason || ''">
          <template #activator="{ props: tipProps }">
            <AddToEntityControl
              v-bind="tipProps"
              type="set"
              placement="right"
              allow-create
              :subject-ids="selectedImageIds"
              :disabled="!selectedImageIds.length || !!groupingLockReason"
              :readonly="isReadOnly"
              :locked-set-ids="lockedSetIds"
              @added="emit('added-to-set', $event)"
              @create="delegateWith('create-set', $event)"
            />
          </template>
        </Tooltip>

        <!-- Making stacks stays at the top level; everything that acts on a
             stack that already exists is behind the one Edit stack ▸ row. -->
        <button
          v-if="showCreateStackButton"
          class="ctx-item"
          data-guide="stacks-duplicates.stack-pictures"
          :disabled="isReadOnly"
          @click="onAction('create-stack')"
        >
          <Tooltip
            text="Create a stack from the selected images"
            activator="parent"
          />
          <v-icon class="ctx-icon">mdi-layers</v-icon>
          Stack
        </button>
        <button
          v-if="showGroupStackButton"
          class="ctx-item"
          :disabled="isReadOnly"
          @click="onAction('create-stacks-from-groups')"
        >
          <Tooltip
            text="Create stacks from selected likeness groups"
            activator="parent"
          />
          <v-icon class="ctx-icon">mdi-layers-plus</v-icon>
          Stack groups
        </button>
        <EditStackMenu
          :target="stackEdit"
          :read-only="isReadOnly"
          :keep-cover-only-stack-count="keepCoverOnlyStackCount"
          :keep-cover-only-lock-reason="keepCoverOnlyLockReason"
          :selected-count="selectedCount"
          data-group="edit-stack"
          :open="openGroup === 'edit-stack'"
          @update:open="openGroup = $event ? 'edit-stack' : null"
          @stack-move="onAction('stack-move', $event)"
          @open-stack="onAction('open-stack')"
          @remove-from-stack="onAction('remove-from-stack')"
          @dissolve-stacks="onAction('dissolve-stacks')"
          @keep-cover-only="onAction('keep-cover-only')"
        />
        <div class="ctx-sep" />
      </template>

      <!-- ── Tag + the four tool groups ────────────────────────────── -->
      <template v-if="!isScrapheapView">
        <button
          class="ctx-item"
          :disabled="!selectedImageIds.length || isReadOnly || !!lockReason"
          aria-keyshortcuts="T"
          @click="delegate('open-tag-panel')"
        >
          <Tooltip
            :text="lockReason || 'Tag selected (T)'"
            activator="parent"
          />
          <v-icon class="ctx-icon">mdi-tag-plus</v-icon>
          Tag…
          <span class="ctx-shortcut" aria-hidden="true">T</span>
        </button>

        <!-- Analyse ▸: what reads the picture. Segment and Detect faces
             again are always there, so the group always has rows. -->
        <div
          class="ctx-submenu-wrap"
          data-group="analyse"
          @mouseenter="openGroup = 'analyse'"
          @mouseleave="openGroup = null"
        >
          <button
            class="ctx-item"
            aria-haspopup="menu"
            :aria-expanded="openGroup === 'analyse'"
            @click="openGroup = 'analyse'"
          >
            <v-icon class="ctx-icon">mdi-magnify-scan</v-icon>
            Analyse
            <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
          </button>
          <div v-if="openGroup === 'analyse'" v-submenu-fit class="ctx-submenu" role="menu">
            <template v-if="taggerPlugins.length">
              <div class="ctx-label section-label" data-guide="tags-descriptions.tag-automatically">Tag automatically</div>
              <button
                v-for="plugin in taggerPlugins"
                :key="plugin.name"
                class="ctx-item"
                :disabled="!selectedImageIds.length || isReadOnly || !!lockReason"
                @click="onAction('auto-tag', { model: plugin.name })"
              >
                <Tooltip :text="lockReason || ''" activator="parent" />
                <v-icon class="ctx-icon">mdi-tag-outline</v-icon>
                {{ plugin.display_name || plugin.name }}
                <span v-if="plugin.default_enabled" class="ctx-default-pill"
                  >default</span
                >
              </button>
            </template>
            <template v-if="captionerPlugins.length">
              <div class="ctx-label section-label" data-guide="tags-descriptions.generate-description">Generate description</div>
              <button
                v-for="plugin in captionerPlugins"
                :key="plugin.name"
                class="ctx-item"
                :disabled="!selectedImageIds.length || isReadOnly || !!lockReason"
                @click="onAction('generate-description', { model: plugin.name })"
              >
                <Tooltip :text="lockReason || ''" activator="parent" />
                <v-icon class="ctx-icon">mdi-text-box-outline</v-icon>
                {{ plugin.display_name || plugin.name }}
                <span v-if="plugin.default_enabled" class="ctx-default-pill"
                  >default</span
                >
              </button>
            </template>
            <div class="ctx-sep" />
            <button
              class="ctx-item"
              :disabled="!selectedImageIds.length || isReadOnly"
              @click="onAction('segment')"
            >
              <Tooltip
                text="Detect objects and store bounding boxes"
                activator="parent"
              />
              <v-icon class="ctx-icon">mdi-shape-outline</v-icon>
              Segment
            </button>
            <button
              class="ctx-item"
              :disabled="!selectedImageIds.length || isReadOnly"
              @click="onAction('detect-faces')"
            >
              <Tooltip
                text="Find the faces again; a face named as a person keeps its person"
                activator="parent"
              />
              <v-icon class="ctx-icon">mdi-face-recognition</v-icon>
              Detect faces again
            </button>
          </div>
        </div>

        <!-- Generate ▸: the three ComfyUI runs, mirrored word for word in
             SelectionMenu.vue and asserted by menuRunEntryParity.test.js. All
             three act on the SELECTION, so none is context-only. Absent
             without ComfyUI, as the rows always were. -->
        <div
          v-if="comfyuiConfigured"
          class="ctx-submenu-wrap"
          data-group="generate"
          @mouseenter="openGroup = 'generate'"
          @mouseleave="openGroup = null"
        >
          <button
            class="ctx-item"
            aria-haspopup="menu"
            :aria-expanded="openGroup === 'generate'"
            @click="openGroup = 'generate'"
          >
            <v-icon class="ctx-icon">mdi-sitemap-outline</v-icon>
            Generate
            <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
          </button>
          <div v-if="openGroup === 'generate'" v-submenu-fit class="ctx-submenu" role="menu">
            <button
              v-if="comfyuiConfigured"
              class="ctx-item"
              :disabled="!selectedImageIds.length || isReadOnly"
              data-guide="generate-comfyui.make-more"
              @click="delegate('make-more')"
            >
              <Tooltip
                text="Run each picture's own recipe again, with a new seed"
                activator="parent"
              />
              <v-icon class="ctx-icon">mdi-content-copy</v-icon>
              Make more like these…
            </button>
            <button
              v-if="comfyuiConfigured"
              class="ctx-item"
              :disabled="!selectedImageIds.length || isReadOnly"
              data-guide="generate-comfyui.run-workflow"
              @click="delegate('run-workflow')"
            >
              <v-icon class="ctx-icon">mdi-sitemap-outline</v-icon>
              Run a workflow on these…
            </button>
            <button
              v-if="comfyuiConfigured"
              class="ctx-item"
              :disabled="!selectedImageIds.length || isReadOnly"
              data-guide="edit-picture.edit-tab"
              @click="delegate('edit-pictures')"
            >
              <Tooltip
                text="Open the lightbox on the Edit tab: mark where, say what should change, or crop"
                activator="parent"
              />
              <v-icon class="ctx-icon">mdi-auto-fix</v-icon>
              Edit…
            </button>
          </div>
        </div>

        <!-- Adjust ▸: what changes the file. -->
        <div
          class="ctx-submenu-wrap"
          data-group="adjust"
          @mouseenter="openGroup = 'adjust'"
          @mouseleave="openGroup = null"
        >
          <button
            class="ctx-item"
            aria-haspopup="menu"
            :aria-expanded="openGroup === 'adjust'"
            @click="openGroup = 'adjust'"
          >
            <v-icon class="ctx-icon">mdi-tune-variant</v-icon>
            Adjust
            <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
          </button>
          <div v-if="openGroup === 'adjust'" v-submenu-fit class="ctx-submenu" role="menu">
            <!-- Rotate in place: applied on click, no dialog and no
                 confirmation. The label counts the selection because a bare
                 "Rotate left" over twelve tiles reads as an action on the one
                 under the cursor. Greyed rather than hidden when nothing in
                 the selection can carry a rotation, since the tooltip is what
                 points at the copy route. -->
            <button
              class="ctx-item"
              :disabled="!selectedImageIds.length || isReadOnly || !!rotateBlockReason"
              @click="onAction('rotate-left')"
            >
              <Tooltip :text="rotateLeftTitle" activator="parent" />
              <v-icon class="ctx-icon">mdi-rotate-left</v-icon>
              {{ rotateLeftLabel }}
            </button>
            <button
              class="ctx-item"
              :disabled="!selectedImageIds.length || isReadOnly || !!rotateBlockReason"
              @click="onAction('rotate-right')"
            >
              <Tooltip :text="rotateRightTitle" activator="parent" />
              <v-icon class="ctx-icon">mdi-rotate-right</v-icon>
              {{ rotateRightLabel }}
            </button>
            <button
              v-if="pluginOptions.length"
              class="ctx-item"
              :disabled="!selectedImageIds.length || isReadOnly"
              @click="delegate('open-plugin-panel')"
            >
              <v-icon class="ctx-icon">mdi-tune-variant</v-icon>
              Filters…
            </button>
          </div>
        </div>

        <!-- Restore from snapshot ▸: its own submenu, not part of Adjust. -->
        <div
          v-if="!isReadOnly && selectedImageIds.length >= 1"
          class="ctx-submenu-wrap"
          data-group="restore"
          @mouseenter="openGroup = 'restore'"
          @mouseleave="openGroup = null"
        >
          <button
            class="ctx-item"
            aria-haspopup="menu"
            :aria-expanded="openGroup === 'restore'"
            @click="openGroup = 'restore'"
          >
            <v-icon class="ctx-icon">mdi-restore</v-icon>
            Restore from snapshot
            <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
          </button>
          <div v-if="openGroup === 'restore'" v-submenu-fit class="ctx-submenu" role="menu">
            <button
              v-for="cp in recentSnapshots"
              :key="cp.id"
              class="ctx-item"
              :disabled="identicalSnapshotIds.has(cp.id)"
              @click="handleRestoreFromSnapshot(cp.id)"
            >
              <Tooltip
                :text="
                  identicalSnapshotIds.has(cp.id)
                    ? 'Selection is identical to this snapshot'
                    : ''
                "
                activator="parent"
              />
              <v-icon class="ctx-icon">mdi-camera-outline</v-icon>
              {{ cp.label || cp.kind }}
              <span class="ctx-default-pill">{{
                cp.created_at ? formatSnapshotDate(cp.created_at) : ""
              }}</span>
            </button>
            <button class="ctx-item" @click="handleRestoreMore">
              <v-icon class="ctx-icon">mdi-dots-horizontal</v-icon>
              More…
            </button>
          </div>
        </div>

        <!-- Find & compare ▸: what looks for other pictures. The grid always
             opens on a picture, so Reverse image search keeps this at two
             rows or more. -->
        <div
          class="ctx-submenu-wrap"
          data-group="find"
          @mouseenter="openFindGroup"
          @mouseleave="openGroup = null"
        >
          <button
            class="ctx-item"
            aria-haspopup="menu"
            :aria-expanded="openGroup === 'find'"
            @click="openFindGroup"
          >
            <v-icon class="ctx-icon">mdi-image-search-outline</v-icon>
            Find &amp; compare
            <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
          </button>
          <div v-if="openGroup === 'find'" v-submenu-fit class="ctx-submenu" role="menu">
            <!-- Faces act on the one right-clicked picture. A clicked face, or
                 the only one, is a single row; several are listed inline. -->
            <template v-if="contextImage?.id && selectedImageIds.length === 1">
              <button
                v-if="
                  contextImageFaces.length &&
                  (contextClickedFace || contextImageFaces.length === 1)
                "
                class="ctx-item"
                @click="
                  onAction(
                    'find-similar-faces',
                    (contextClickedFace ?? contextImageFaces[0]).id,
                  )
                "
              >
                <Tooltip
                  text="Find pictures with similar faces"
                  activator="parent"
                />
                <v-icon class="ctx-icon">mdi-face-recognition</v-icon>
                Find similar faces
              </button>
              <template v-else-if="contextImageFaces.length">
                <div class="ctx-label section-label">Similar faces</div>
                <button
                  v-for="(face, idx) in contextImageFaces"
                  :key="face.id ?? idx"
                  class="ctx-item ctx-face-item"
                  @click="onAction('find-similar-faces', face.id)"
                >
                  <div
                    class="ctx-face-thumb"
                    :style="getFaceThumbStyle(face, idx)"
                  />
                  <span>{{ faceLabel(face, idx) }}</span>
                </button>
              </template>
              <div v-if="contextImageFaces.length" class="ctx-sep" />
            </template>
            <button
              v-if="contextImage?.id"
              class="ctx-item"
              :disabled="!selectedImageIds.length"
              data-guide="similar-faces.reverse-image-search"
              @click="onAction('reverse-image-search')"
            >
              <Tooltip text="Find visually similar images" activator="parent" />
              <v-icon class="ctx-icon">mdi-image-search-outline</v-icon>
              Reverse image search
            </button>
            <!-- One picture only (#4067): a selection has no one workflow. -->
            <button
              v-if="contextImage?.id && selectedImageIds.length === 1"
              class="ctx-item"
              data-testid="show-workflow-pictures"
              :disabled="!pictureWorkflow.id"
              @click="showWorkflowPictures"
            >
              <Tooltip :text="showWorkflowTitle" activator="parent" />
              <v-icon class="ctx-icon">mdi-sitemap-outline</v-icon>
              Show all from this workflow
            </button>
            <!-- Any two pictures, ComfyUI or not; mirrors SelectionMenu.vue. -->
            <button
              class="ctx-item"
              :disabled="!!compareBlockReason"
              data-guide="browse-inspect.compare"
              @click="delegate('compare-pictures')"
            >
              <Tooltip
                :text="compareBlockReason || 'Lay one picture over the other, cut at a slider'"
                activator="parent"
              />
              <v-icon class="ctx-icon">mdi-compare-horizontal</v-icon>
              Compare
              <span v-if="compareBlockReason" class="ctx-meta">{{
                COMPARE_NOTES[compareBlockReason]
              }}</span>
            </button>
            <!-- Mirrors SelectionMenu.vue. -->
            <button
              class="ctx-item"
              :disabled="!!seedClusterReason"
              data-testid="start-cluster"
              @click="delegate('start-cluster')"
            >
              <Tooltip
                :text="seedClusterReason || `Group ${seedPersonName}'s faces that look like these`"
                activator="parent"
              />
              <v-icon class="ctx-icon">mdi-account-search-outline</v-icon>
              Start a cluster from these…
              <span v-if="seedClusterReason" class="ctx-meta">{{
                SEED_NOTES[seedClusterReason]
              }}</span>
            </button>
          </div>
        </div>
        <div class="ctx-sep" />
      </template>

      <!-- ── Share image + Move to library ─────────────────────────── -->
      <template v-if="contextImage?.id && selectedImageIds.length === 1">
        <button
          class="ctx-item"
          :disabled="isReadOnly"
          data-guide="share-links.share-picture"
          @click="onAction('share-picture')"
        >
          <v-icon class="ctx-icon">mdi-link-variant</v-icon>
          Share image
        </button>
        <button
          v-if="isShared"
          class="ctx-item ctx-item--danger"
          data-guide="share-links.remove-shares"
          :disabled="isReadOnly"
          @click="onAction('remove-picture-shares')"
        >
          <v-icon class="ctx-icon">mdi-link-variant-off</v-icon>
          Remove all shares
        </button>
      </template>
      <!-- Sends the picture out of the library, so it sits with Share rather
           than among the tools that act inside it. One picture only. -->
      <OpenWithMenu
        v-if="showOpenWith && selectedImageIds.length === 1"
        :image="contextImage"
        :open="openGroup === 'open-with'"
        @update:open="openGroup = $event ? 'open-with' : null"
        @pick="onAction('open-with', $event)"
      />
      <button
        v-if="showShowInFolder && selectedImageIds.length === 1"
        class="ctx-item"
        role="menuitem"
        @click="onAction('show-in-folder', contextImage.id)"
      >
        <Tooltip
          text="Open the folder this file is in, on the machine running PixlStash"
          activator="parent"
        />
        <v-icon class="ctx-icon">mdi-folder-open-outline</v-icon>
        Show in folder
      </button>
      <!-- Mirrored in SelectionMenu.vue. Absent rather than disabled with one
           library: there is nowhere to move to and nothing to explain. -->
      <div
        v-if="!isReadOnly && !isScrapheapView && otherLibraries.length"
        class="ctx-submenu-wrap"
        data-group="move"
        @mouseenter="selectedImageIds.length && (openGroup = 'move')"
        @mouseleave="openGroup = null"
      >
        <button
          class="ctx-item"
          :disabled="!selectedImageIds.length"
          aria-haspopup="true"
          :aria-expanded="openGroup === 'move'"
          @click="openGroup = openGroup === 'move' ? null : 'move'"
        >
          <Tooltip
            text="Copies the selection into another library and moves it to this library's Scrapheap. Tags, score, heart and description go with it; people, sets, projects and stacks do not."
            activator="parent"
          />
          <v-icon class="ctx-icon">mdi-folder-move-outline</v-icon>
          Move to library
          <v-icon class="ctx-arrow">mdi-chevron-right</v-icon>
        </button>
        <div v-if="openGroup === 'move'" v-submenu-fit class="ctx-submenu">
          <button
            v-for="library in otherLibraries"
            :key="library.uuid"
            class="ctx-item"
            :disabled="!selectedImageIds.length"
            @click="onAction('move-to-library', library)"
          >
            <v-icon class="ctx-icon">mdi-image-multiple-outline</v-icon>
            {{ library.name }}
          </button>
        </div>
      </div>
      <div v-if="showShareOrMoveGroup" class="ctx-sep" />

      <!-- ── Restore / Delete ──────────────────────────────────────────
           The trailing group. Keep cover only lives under Edit stack ▸, next
           to the other actions on a stack. Restore undoes a delete, so it is
           not drawn as one (as in the lightbox's Scrapheap menu above). -->
      <button
        v-if="showRemoveButton"
        class="ctx-item"
        :disabled="!selectedImageIds.length || isReadOnly"
        @click="onAction('remove-from-group')"
      >
        <v-icon class="ctx-icon">mdi-backup-restore</v-icon>
        {{ removeButtonLabel }}
      </button>
      <button
        class="ctx-item ctx-item--danger"
        :disabled="!selectedImageIds.length || isReadOnly || !!lockReason"
        aria-keyshortcuts="Delete"
        @click="onAction('delete-selected')"
      >
        <Tooltip
          :text="lockReason || 'Delete selected items (DEL)'"
          activator="parent"
        />
        <v-icon class="ctx-icon">mdi-delete</v-icon>
        {{ deleteButtonLabel }}
        <span class="ctx-shortcut" aria-hidden="true">Del</span>
      </button>
      </template>
    </div>
  </Teleport>
</template>

<script setup>
import {
  computed,
  nextTick,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
} from "vue";
import { API_BASE_URL, isReadOnly } from "../../utils/apiClient";
import { hashCompareSnapshot } from "../../api/snapshots";
import { getCharacterName } from "../../api/characters";
import { faceBoxColor } from "../../utils/utils.js";
import { isApplePlatform } from "../../utils/shortcutHints.js";
import { COMPARE_NOTES } from "../../utils/compare";
import { SEED_NOTES } from "../../utils/seedCluster";
import { ROTATE_CCW, ROTATE_CW, rotateMenuLabel } from "../../utils/rotate";
import { isVideo } from "../../utils/media";
import { serverIsOnThisMachine } from "../../utils/serverLocation";
import { vSubmenuFit } from "../../utils/submenuFit";
import { entityMenuWidth } from "../../utils/dom.js";
import { useSnapshotsStore } from "../../stores/useSnapshotsStore";
import { useEntityListsStore } from "../../stores/useEntityListsStore";
import { useLibrariesStore } from "../../stores/useLibrariesStore";
import { useWorkflowsStore } from "../../stores/useWorkflowsStore";
import { getPictureRecipe } from "../../api/comfyui";
import { getWorkflowCard } from "../../api/workflows";
import { recipeForPanel } from "../../utils/pictureRecipe";
import AddToEntityControl from "./AddToEntityControl.vue";
import EditStackMenu from "./EditStackMenu.vue";
import OpenWithMenu from "./OpenWithMenu.vue";
import Tooltip from "./Tooltip.vue";

const props = defineProps({
  visible: { type: Boolean, default: false },
  x: { type: Number, default: 0 },
  y: { type: Number, default: 0 },
  selectedImageIds: { type: Array, default: () => [] },
  selectedMediaSupport: {
    type: Object,
    default: () => ({ hasImages: false, hasVideos: false }),
  },
  selectedCharacter: { type: String, default: "" },
  selectedGroupName: { type: String, default: "" },
  selectedSort: { type: String, default: "" },
  scrapheapPicturesId: { type: String, required: true },
  backendUrl: { type: String, default: () => API_BASE_URL },
  comfyuiConfigured: { type: Boolean, default: false },
  // What the selection is as far as stacks go (see EditStackMenu's `target`),
  // or null when it names no stack and there is no Edit stack row.
  stackEdit: { type: Object, default: null },
  // How many collapsible stacks the selection names. The unit of Keep cover
  // only is the stack, so the item is offered only when the selection names at
  // least one, and its label counts stacks rather than echoing the tile count.
  keepCoverOnlyStackCount: { type: Number, default: 0 },
  // Reason string when EVERY stack the selection names is frozen by a locked
  // set, which is the only case where the action provably cannot do anything.
  // A mixed selection stays enabled and the dialog reports the skips, which is
  // the same rule the shipped Delete item follows.
  keepCoverOnlyLockReason: { type: String, default: null },
  groupingLockReason: { type: String, default: null },
  // Reason string when NOTHING in the selection can be rotated in place (every
  // picture is a WebP/TIFF/BMP/GIF/video, or lives in a reference folder), used
  // as the rotate items' tooltip. Null while at least one can: a mixed
  // selection stays enabled and the receipt reports what was left alone, the
  // same rule Delete and Keep cover only follow.
  rotateBlockReason: { type: String, default: null },
  // Why Compare is greyed (`compareBlockReason`), or null for two pictures.
  compareBlockReason: { type: String, default: null },
  // Why "Start a cluster from these…" is greyed, and the person it groups.
  seedClusterReason: { type: String, default: null },
  seedPersonName: { type: String, default: null },
  // Reason string when at least one selected picture is frozen by a locked set;
  // gates the label-data actions (tag / auto-tag / description / delete) and is
  // shown as their tooltip. Null when nothing in the selection is locked.
  lockReason: { type: String, default: null },
  // Ids of all locked sets, so the add-to-set control can grey them out.
  lockedSetIds: { type: Object, default: () => new Set() },
  availablePlugins: { type: Array, default: () => [] },
  taggerPlugins: { type: Array, default: () => [] },
  captionerPlugins: { type: Array, default: () => [] },
  contextImage: { type: Object, default: null },
  contextClickedFace: { type: Object, default: null },
  isShared: { type: Boolean, default: false },
  // Lightbox mode: renders the restricted lightbox action set,
  // applies the dark-surface skin, and enables keyboard focus management
  // (auto-focus first item, arrow roving, focus-return to the invoker on close).
  lightboxMode: { type: Boolean, default: false },
});

// The dark-surface skin is tied to overlay invocation - the menu renders over
// the dark lightbox there and nowhere else.
const onDark = computed(() => props.lightboxMode);
const isLightboxVideo = computed(() => props.contextImage?.mediaKind === "video");
const lightboxMediaNoun = computed(() =>
  isLightboxVideo.value ? "video" : "picture",
);
const copyPictureLabel = computed(() =>
  isLightboxVideo.value ? "Copy current frame" : "Copy picture",
);
const saveShortcutHint = computed(() =>
  isApplePlatform() ? "⌘S" : "Ctrl+S",
);
const copyShortcutHint = computed(() =>
  isApplePlatform() ? "⌘C" : "Ctrl+C",
);
const saveAriaShortcut = computed(() =>
  isApplePlatform() ? "Meta+S" : "Control+S",
);
const copyAriaShortcut = computed(() =>
  isApplePlatform() ? "Meta+C" : "Control+C",
);
const copyPictureTitle = computed(() =>
  props.contextImage?.copyAvailable === true
    ? `${copyPictureLabel.value} as PNG (${copyShortcutHint.value})`
    : props.contextImage?.copyUnavailableReason ||
      "This picture is not ready to copy.",
);
const lightboxCopyReasonId = computed(
  () => `lightbox-copy-reason-${props.contextImage?.id ?? "media"}`,
);

const emit = defineEmits([
  "close",
  "added-to-set",
  "add-to-character",
  "remove-from-character",
  "create-character",
  "create-set",
  "set-project",
  "remove-from-stack",
  "dissolve-stacks",
  "stack-move",
  "open-stack",
  "create-stack",
  "create-stacks-from-groups",
  "remove-from-group",
  "keep-cover-only",
  "delete-selected",
  "move-to-library",
  "open-tag-panel",
  "open-plugin-panel",
  "make-more",
  "run-workflow",
  "edit-pictures",
  "compare-pictures",
  "start-cluster",
  "use-as-input",
  "segment",
  "detect-faces",
  "auto-tag",
  "generate-description",
  "save-picture",
  "save-picture-as",
  "copy-picture",
  "extract-frame",
  "share-picture",
  "remove-picture-shares",
  "reverse-image-search",
  "find-similar-faces",
  "rotate-left",
  "rotate-right",
  "open-with",
  "show-in-folder",
  "show-workflow-pictures",
]);

const menuRef = ref(null);
const adjustedX = ref(props.x);
const adjustedY = ref(props.y);
const submenusFlip = ref(false);
const tooltipSide = ref("top");
// The open submenu, by its wrap's `data-group`, or null. One at a time, so one
// ref, in both modes: analyse, generate, adjust, restore, find, move,
// open-with and edit-stack in the grid; open-with, faces, restore and
// edit-stack in the lightbox. Every submenu the menu draws itself goes through
// it, so the keyboard handlers below treat them all alike.
const openGroup = ref(null);
const identicalSnapshotIds = ref(new Set());

// Run token guards against rapid submenu toggles: when the watcher fires
// again before its previous batch finishes, the old in-flight requests must
// not write their (now-stale) results into identicalSnapshotIds and overwrite
// the new batch's state. Same pattern as SnapshotsSection.vue:88.
let _hashCompareRunToken = 0;

// The snapshot rows are in the lightbox's submenu or the grid's own one.
watch(
  () => openGroup.value === "restore",
  async (isOpen) => {
    if (!isOpen || !props.selectedImageIds.length) {
      return;
    }
    const token = ++_hashCompareRunToken;
    identicalSnapshotIds.value = new Set();
    const pictureIds = props.selectedImageIds;
    const matchedIds = new Set();
    await Promise.all(
      recentSnapshots.value.map(async (cp) => {
        try {
          const body = await hashCompareSnapshot(cp.id, pictureIds);
          // Bail on stale apply - a newer run has superseded this one.
          if (token !== _hashCompareRunToken) return;
          const identicalSet = new Set(body.identical_ids);
          const allIdentical = pictureIds.every((id) => identicalSet.has(id));
          if (allIdentical) {
            matchedIds.add(cp.id);
          }
        } catch (err) {
          // On error, leave the snapshot enabled (conservative).
          console.warn(`Hash-compare failed for snapshot ${cp.id}:`, err);
        }
      }),
    );
    if (token === _hashCompareRunToken) {
      identicalSnapshotIds.value = matchedIds;
    }
  },
);

const snapshotsStore = useSnapshotsStore();
// A token scoped to a character / picture / set was granted no project scope,
// so the Project row would open a flyout that lists nothing and POSTs a
// membership read the server 403s. Omit the row instead of offering a dead one.
const entityLists = useEntityListsStore();
// Where the selection can be moved to: every library but the open one that is
// on a drive that is plugged in. Empty for a share or read-only session, which
// never loads the registry.
const librariesStore = useLibrariesStore();
const otherLibraries = computed(() =>
  // `canManage` is the server's own answer to "is this session on the tier the
  // library routes need", and the move is on that tier.
  librariesStore.canManage
    ? librariesStore.libraries.filter(
        (library) => !library.is_active && library.is_reachable,
      )
    : [],
);
const recentSnapshots = computed(() =>
  snapshotsStore.snapshots.filter((cp) => cp.is_compatible).slice(0, 5),
);

// Snapshot created_at may arrive as a bare ISO string (treat as UTC, append
// "Z") OR already carry a "Z" / offset suffix. Blindly appending "Z" to the
// latter yields "...+00:00Z" which Date parses as Invalid Date.
function formatSnapshotDate(iso) {
  if (!iso) return "";
  const hasTz = /(Z|[+-]\d{2}:?\d{2})$/.test(iso);
  const d = new Date(hasTz ? iso : iso + "Z");
  return Number.isNaN(d.getTime()) ? "" : d.toLocaleDateString();
}

function handleRestoreFromSnapshot(cpId) {
  const resources = props.selectedImageIds.map((id) => ({
    type: "picture",
    id,
  }));
  snapshotsStore.openRestoreDialog(cpId, resources);
  emit("close");
}

function handleRestoreMore() {
  const resources = props.selectedImageIds.map((id) => ({
    type: "picture",
    id,
  }));
  snapshotsStore.openRestoreDialog(null, resources);
  emit("close");
}
const faceCharacterNames = ref({}); // face.id -> character name string or null

// ── Face helpers ───────────────────────────────────────────────────────────

const contextImageFaces = computed(() => {
  if (!props.contextImage?.faces) return [];
  return props.contextImage.faces.filter(
    (f) => f.frame_index === 0 && f.id != null,
  );
});

async function loadFaceCharacterNames() {
  const faces = contextImageFaces.value;
  if (!faces.length || !props.backendUrl) return;
  const pending = faces.filter(
    (f) => f.character_id && !(f.id in faceCharacterNames.value),
  );
  await Promise.all(
    pending.map(async (face) => {
      try {
        const body = await getCharacterName(face.character_id);
        faceCharacterNames.value = {
          ...faceCharacterNames.value,
          [face.id]: body?.name || null,
        };
      } catch (e) {
        // Non-fatal: the menu entry just shows no name. Log it so a
        // systematically failing lookup is visible.
        console.debug(
          `Failed to resolve the name of character ${face.character_id}`,
          e,
        );
        faceCharacterNames.value = {
          ...faceCharacterNames.value,
          [face.id]: null,
        };
      }
    }),
  );
}

function openFaceSubmenu() {
  openGroup.value = "faces";
  loadFaceCharacterNames();
}

// The grid's Find & compare group lists the faces inline for one picture, so
// their names load when it opens over one.
function openFindGroup() {
  openGroup.value = "find";
  if (props.selectedImageIds.length === 1) loadFaceCharacterNames();
}

function faceLabel(face, idx) {
  if (face.character_id) {
    const name = faceCharacterNames.value[face.id];
    if (name) return name.charAt(0).toUpperCase() + name.slice(1);
    if (name === undefined) return `Face ${idx + 1}`; // still loading
  }
  return "Unassigned";
}

function getFaceThumbStyle(face, idx) {
  const color = faceBoxColor(idx);
  const img = props.contextImage;
  const bbox = Array.isArray(face?.bbox) ? face.bbox : null;
  if (!img?.thumbnail || !bbox || bbox.length !== 4) {
    return { width: "34px", height: "34px", borderColor: color };
  }
  const [x1, y1, x2, y2] = bbox;
  const imageW = img.thumbnail_width || img.width || 1;
  const imageH = img.thumbnail_height || img.height || 1;
  const faceW = Math.max(1, x2 - x1);
  const faceH = Math.max(1, y2 - y1);
  const targetMax = 34;
  const scale = targetMax / Math.max(faceW, faceH);
  const targetW = Math.max(1, Math.round(faceW * scale));
  const targetH = Math.max(1, Math.round(faceH * scale));
  return {
    width: `${targetW}px`,
    height: `${targetH}px`,
    borderColor: color,
    backgroundImage: `url(${img.thumbnail})`,
    backgroundSize: `${Math.round(imageW * scale)}px ${Math.round(imageH * scale)}px`,
    backgroundPosition: `${Math.round(-x1 * scale)}px ${Math.round(-y1 * scale)}px`,
  };
}

// ── Position clamping ──────────────────────────────────────────────────────

async function clampPosition() {
  await nextTick();
  if (!menuRef.value) {
    adjustedX.value = props.x;
    adjustedY.value = props.y;
    submenusFlip.value = false;
    return;
  }
  const rect = menuRef.value.getBoundingClientRect();
  const newX = Math.max(
    4,
    Math.min(props.x, window.innerWidth - rect.width - 4),
  );
  adjustedX.value = newX;
  adjustedY.value = Math.max(
    4,
    Math.min(props.y, window.innerHeight - rect.height - 4),
  );
  // Flip submenus leftward when there is not enough room to the right for the
  // widest one: the Set / Person / Project flyouts at --filter-menu-w (320px),
  // which flip on that width themselves (#3342).
  submenusFlip.value =
    newX + rect.width + entityMenuWidth() > window.innerWidth - 8;
  // Row tips open on the left, away from right-opening sub-menus, when a
  // widest tip fits there. Otherwise above the row: a sub-menu starts level
  // with its row's top, so a tip above covers neither. The right side never
  // works: sub-menus flip left exactly when it has no room.
  const tipWidth = parseFloat(
    getComputedStyle(document.documentElement).getPropertyValue(
      "--tooltip-max-w",
    ),
  );
  tooltipSide.value =
    !submenusFlip.value && newX >= tipWidth + 16 ? "start" : "top";
}

// Element focused before the menu opened, so Escape / an action can return
// focus to the invoker (e.g. the lightbox media) instead of dropping it to
// document.body. Only tracked in lightbox mode (grid right-click keeps its
// mouse-driven, focus-neutral behaviour).
let previouslyFocused = null;

// The Project / Person / Set triggers are `.ate-btn` (in this flyout placement
// also `.ctx-item`). Left out of this selector they were unreachable by arrow
// keys, which made assignment a pointer-only action in the grid (#759).
const MENU_ITEM_SELECTOR =
  ".ctx-item:not([disabled]), .ate-btn:not([disabled])";

// A trigger's own flyout rows are `.ctx-item` as well (one row design), and the
// flyout stays in the DOM while closed, so its rows are dropped here or they
// would leak into this outer roving order. A grid group's rows rove on their
// own while focus is inside the group, and stay out of the outer order.
function menuItems() {
  const group = document.activeElement?.closest?.("[data-group] .ctx-submenu");
  const root = group && menuRef.value?.contains(group) ? group : menuRef.value;
  return Array.from(root?.querySelectorAll(MENU_ITEM_SELECTOR) || []).filter(
    (el) =>
      !el.closest(".ate-menu") &&
      (group || !el.closest("[data-group] .ctx-submenu")),
  );
}

function focusFirstItem() {
  menuItems()[0]?.focus();
}

// Opens the submenu in `wrap` (a `[data-group]`) and focuses its first row.
// Open with's rows arrive later; it moves focus on to them itself.
async function openSubmenuAndFocus(wrap) {
  const group = wrap.dataset.group;
  if (group === "find") openFindGroup();
  else if (group === "faces") openFaceSubmenu();
  else openGroup.value = group;
  await nextTick();
  wrap.querySelector(".ctx-submenu .ctx-item:not([disabled])")?.focus();
}

// Closes the submenu in `wrap` and puts focus back on the row that opened it.
async function closeSubmenu(wrap) {
  openGroup.value = null;
  await nextTick();
  wrap.querySelector(":scope > .ctx-item")?.focus();
}

watch(
  () => props.visible,
  (val) => {
    if (val) {
      clampPosition();
      if (props.lightboxMode) {
        previouslyFocused =
          document.activeElement instanceof HTMLElement
            ? document.activeElement
            : null;
        nextTick(focusFirstItem);
      }
    } else {
      // Reset transient submenu state so a reopen starts clean.
      openGroup.value = null;
      if (props.lightboxMode && previouslyFocused) {
        try {
          previouslyFocused.focus();
        } catch {
          // Invoker may have been unmounted (e.g. lightbox closed) - nothing
          // to return focus to; the browser keeps it on <body>.
        }
        previouslyFocused = null;
      }
    }
  },
);

// Roving focus for keyboard users: Up/Down move between enabled items, Home/End
// jump to the ends. Only fires while focus is inside the menu, so the grid menu
// (never auto-focused) is unaffected. Every keystroke handled here also stops
// bubbling so it never reaches the lightbox's window-level key handler - which
// would otherwise navigate prev/next on arrows or toggle chrome on Space while
// the user is driving the menu. (Escape is intercepted earlier, in the
// capture-phase document handler.)
async function onMenuKeydown(event) {
  // Inside an open Add-to flyout the control owns the keyboard (it has to: with
  // `floatMenu` its menu is teleported and never bubbles here at all). Only stop
  // the keystroke from leaking to the lightbox's global handlers.
  if (event.target?.closest?.(".ate-menu")) {
    event.stopPropagation();
    return;
  }
  // ArrowRight opens the focused Add-to trigger's flyout and puts the caret in
  // its search box; ArrowLeft back out is the control's own job. Mirrors
  // SelectionMenu.vue, which already drives these controls this way.
  if (
    event.key === "ArrowRight" &&
    event.target?.classList?.contains("ate-btn")
  ) {
    event.preventDefault();
    event.stopPropagation();
    const ateRoot = event.target.closest(".ate");
    if (!ateRoot?.classList.contains("open")) event.target.click();
    await nextTick();
    ateRoot?.querySelector(".ate-menu.open input")?.focus();
    return;
  }
  // ArrowRight or Enter on a submenu's row opens it and focuses its first row;
  // ArrowLeft inside one closes it and returns to that row. Escape does the
  // same as ArrowLeft, in `onDocumentKeydown`. Enter is taken here rather than
  // left to the row's click, which opens without moving focus (and toggles
  // the rows whose click toggles).
  const groupWrap = event.target?.closest?.("[data-group]");
  if (
    groupWrap &&
    (event.key === "ArrowRight" || event.key === "Enter") &&
    event.target.parentElement === groupWrap
  ) {
    event.preventDefault();
    event.stopPropagation();
    await openSubmenuAndFocus(groupWrap);
    return;
  }
  if (
    groupWrap &&
    event.key === "ArrowLeft" &&
    event.target.closest(".ctx-submenu")
  ) {
    event.preventDefault();
    event.stopPropagation();
    await closeSubmenu(groupWrap);
    return;
  }
  if (
    props.lightboxMode &&
    (event.ctrlKey || event.metaKey) &&
    !event.altKey &&
    !event.shiftKey &&
    !event.repeat
  ) {
    const key = event.key?.toLowerCase();
    if (key === "s" && props.contextImage?.id) {
      event.preventDefault();
      event.stopPropagation();
      onAction("save-picture");
      return;
    }
    if (key === "c" && props.contextImage?.copyAvailable === true) {
      event.preventDefault();
      event.stopPropagation();
      onAction("copy-picture");
      return;
    }
  }
  if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
    const items = menuItems();
    if (items.length) {
      event.preventDefault();
      const current = items.indexOf(document.activeElement);
      let next;
      if (event.key === "Home") next = 0;
      else if (event.key === "End") next = items.length - 1;
      else if (event.key === "ArrowDown")
        next = current < 0 ? 0 : (current + 1) % items.length;
      else next = current <= 0 ? items.length - 1 : current - 1;
      items[next]?.focus();
    }
  }
  // Keep menu keystrokes from leaking to global (lightbox) handlers. Native
  // button activation (Enter / Space → click) is a default action, unaffected
  // by stopping propagation.
  event.stopPropagation();
}

// The Set and Person flyouts keep this menu open across toggles (#1262), but
// the grid may answer one by dropping the pictures from view and clearing the
// selection (Unassigned view, the person's own view, a set being viewed). A
// menu over a selection that changed while it was open is stale, so close it.
// Only while it stays visible: opening the menu changes the selection too.
watch(
  [() => props.visible, () => (props.selectedImageIds || []).join(",")],
  ([visible, ids], [wasVisible, oldIds]) => {
    if (visible && wasVisible && ids !== oldIds) emit("close");
  },
);

watch([() => props.x, () => props.y], () => {
  adjustedX.value = props.x;
  adjustedY.value = props.y;
  if (props.visible) clampPosition();
});

const menuStyle = computed(() => ({
  left: `${adjustedX.value}px`,
  top: `${adjustedY.value}px`,
}));

// ── Computed state (mirrors SelectionBar logic) ─────────────────────────────

const selectedCount = computed(() => props.selectedImageIds.length);

const isScrapheapView = computed(() => {
  const scrapId = String(
    props.scrapheapPicturesId || "SCRAPHEAP",
  ).toUpperCase();
  return String(props.selectedCharacter || "").toUpperCase() === scrapId;
});

const showRemoveButton = computed(() => {
  if (!selectedCount.value) return false;
  return isScrapheapView.value;
});

const removeButtonLabel = computed(() =>
  isScrapheapView.value
    ? "Restore selected"
    : `Remove from ${props.selectedGroupName || "group"}`,
);

const deleteButtonLabel = computed(() =>
  isScrapheapView.value ? "Permanently delete" : "Delete",
);

// A selection that is all one stack is edited, not stacked again.
const showCreateStackButton = computed(
  () =>
    selectedCount.value > 1 &&
    !(props.stackEdit && props.stackEdit.kind !== "stacks"),
);

const showGroupStackButton = computed(
  () =>
    !isScrapheapView.value &&
    selectedCount.value > 0 &&
    props.selectedSort === "LIKENESS_GROUPS",
);

const rotateLeftLabel = computed(() =>
  rotateMenuLabel(ROTATE_CCW, selectedCount.value),
);
const rotateRightLabel = computed(() =>
  rotateMenuLabel(ROTATE_CW, selectedCount.value),
);
// The refusal replaces the label as the tooltip when there is one: a greyed
// item whose tooltip only repeats its own label explains nothing.
const rotateLeftTitle = computed(
  () => props.rotateBlockReason || rotateLeftLabel.value,
);
const rotateRightTitle = computed(
  () => props.rotateBlockReason || rotateRightLabel.value,
);

// Open with ▸ launches an app on the machine the server runs on, so it is
// offered only where that machine is this one; the server refuses everyone
// else anyway. Videos are not opened with (nothing saves back over one).
const showOpenWith = computed(
  () =>
    !!props.contextImage?.id &&
    !isReadOnly.value &&
    !isScrapheapView.value &&
    !isVideo(props.contextImage) &&
    serverIsOnThisMachine(),
);

// Show in folder opens a file manager on the server's machine, so the same
// rule as Open with, minus the edit-only exclusions: a video has a folder too.
const showShowInFolder = computed(
  () =>
    !!props.contextImage?.id && !isReadOnly.value && serverIsOnThisMachine(),
);

// Share image, Open with and Move to library are one group with one rule
// under it.
const showShareOrMoveGroup = computed(
  () =>
    (!!props.contextImage?.id && selectedCount.value === 1) ||
    (!isReadOnly.value && !isScrapheapView.value && otherLibraries.value.length > 0),
);

const pluginOptions = computed(() => {
  if (!Array.isArray(props.availablePlugins)) return [];
  const hasImages = props.selectedMediaSupport?.hasImages === true;
  const hasVideos = props.selectedMediaSupport?.hasVideos === true;
  return props.availablePlugins.filter((plugin) => {
    if (!plugin?.name) return false;
    if (hasImages && plugin.supports_images === false) return false;
    if (hasVideos && plugin.supports_videos !== true) return false;
    return true;
  });
});

// ── Show all from this workflow (#4067) ─────────────────────────────────────
// The workflow is read when the menu opens on one picture, so the entry is
// greyed with a reason rather than offered and then refused. The read is the
// Recipe tab's (`preflight: false`: one file read, no ComfyUI), and its
// `workflow_id` resolves the way `GET /pictures?workflow=` filters.
const workflowsStore = useWorkflowsStore();
const pictureWorkflow = ref({ state: "idle", id: null });
let pictureWorkflowRead = null;

const workflowPictureId = computed(() =>
  props.visible &&
  props.contextImage?.id != null &&
  (props.lightboxMode || selectedCount.value === 1)
    ? props.contextImage.id
    : null,
);

watch(
  workflowPictureId,
  async (id) => {
    pictureWorkflowRead?.abort();
    pictureWorkflowRead = null;
    if (id == null) {
      pictureWorkflow.value = { state: "idle", id: null };
      return;
    }
    const read = (pictureWorkflowRead = new AbortController());
    pictureWorkflow.value = { state: "loading", id: null };
    let next;
    try {
      const recipe = recipeForPanel(
        await getPictureRecipe(id, { preflight: false, signal: read.signal }),
      );
      const workflowId = recipe?.workflowId ?? null;
      next = workflowId
        ? { state: "found", id: workflowId }
        : { state: "none", id: null };
    } catch (err) {
      if (read.signal.aborted) return;
      console.warn(`Failed to read the workflow of picture ${id}:`, err);
      next = { state: "error", id: null };
    }
    if (read !== pictureWorkflowRead) return;
    pictureWorkflow.value = next;
  },
  { immediate: true },
);
onBeforeUnmount(() => pictureWorkflowRead?.abort());

const showWorkflowTitle = computed(
  () =>
    ({
      loading: "Looking up this picture's workflow…",
      none: "This picture has no workflow recorded",
      error: "Could not read this picture's workflow",
    })[pictureWorkflow.value.state] ??
    "Show every picture made by the same workflow",
);

/**
 * The chip's name: the Workflows screen's cards when they are loaded, the card
 * read otherwise, the id when even that fails - the action is not held up for
 * a label.
 */
async function workflowName(id) {
  const cached = workflowsStore.cards.find((card) => card.id === id);
  if (cached) return cached.name || "Unnamed workflow";
  try {
    const body = await getWorkflowCard(id);
    return body?.card?.name || "Unnamed workflow";
  } catch (err) {
    console.warn(`Failed to read the name of workflow ${id}:`, err);
    return id;
  }
}

async function showWorkflowPictures() {
  const id = pictureWorkflow.value.id;
  if (!id) return;
  emit("close");
  emit("show-workflow-pictures", { id, name: await workflowName(id) });
}

// ── Actions ─────────────────────────────────────────────────────────────────

function onAction(eventName, payload) {
  emit("close");
  if (payload !== undefined) {
    emit(eventName, payload);
  } else {
    emit(eventName);
  }
}

function delegate(panelEvent) {
  emit("close");
  nextTick(() => emit(panelEvent));
}

// `delegate` plus a payload, for panels that need to know which picture was
// right-clicked. The nextTick is the point of it: the menu's own teardown must
// finish before the dialog opens, or the two race over focus and the dialog
// loses it back to the closing menu.
function delegateWith(panelEvent, payload) {
  emit("close");
  nextTick(() => emit(panelEvent, payload));
}

// ── Click-outside + Escape ───────────────────────────────────────────────────

function onDocumentMousedown(event) {
  if (!props.visible) return;
  if (menuRef.value?.contains(event.target)) return;
  // Don't close when clicking inside a Vuetify overlay (e.g. AddToSet sub-menu)
  if (event.target.closest?.(".v-overlay-container")) return;
  // Don't close when clicking inside teleported flyout menus from the Add-to controls
  if (event.target.closest?.(".ate-menu")) return;
  emit("close");
}

function onDocumentKeydown(event) {
  if (!props.visible) return;
  // Escape inside an open Add-to flyout dismisses that flyout, not this menu -
  // same exemption `onDocumentMousedown` already makes for clicks. Without it
  // this capture-phase handler tore the whole menu down on the first Escape
  // while the user was typing in the flyout's search box (#759). The control
  // returns focus to its trigger, so a second Escape lands here and closes.
  if (event.target?.closest?.(".ate-menu")) return;
  if (event.key !== "Escape") return;
  // Stopped here, in the capture phase, so the window's key handlers (the
  // lightbox's, the grid's, the global ones) never see it.
  event.stopImmediatePropagation();
  // Escape inside a submenu closes only that submenu and returns focus to its
  // row, as ArrowLeft does; the next Escape, from that row, closes the menu.
  const submenu = event.target?.closest?.("[data-group] .ctx-submenu");
  if (submenu && menuRef.value?.contains(submenu)) {
    event.preventDefault();
    closeSubmenu(submenu.closest("[data-group]"));
    return;
  }
  emit("close");
}

onMounted(() => {
  document.addEventListener("mousedown", onDocumentMousedown);
  document.addEventListener("keydown", onDocumentKeydown, true);
});

onBeforeUnmount(() => {
  document.removeEventListener("mousedown", onDocumentMousedown);
  document.removeEventListener("keydown", onDocumentKeydown, true);
});
</script>

<style scoped>
/* Surface and rows come from styles/context-menu.css (`.ctx-menu`); this only
   places the teleported menu. */
.image-ctx-menu {
  position: fixed;
  z-index: var(--z-overlay);
  min-width: 185px;
  max-width: 260px;
  user-select: none;
  outline: none;
}

.ctx-face-submenu {
  min-width: 160px;
}

.ctx-face-thumb {
  flex-shrink: 0;
  border: 2px solid;
  border-radius: var(--radius-sm);
  background-color: rgba(var(--v-theme-on-surface), 0.08);
  background-repeat: no-repeat;
}
</style>
