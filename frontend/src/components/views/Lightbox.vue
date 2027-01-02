<template>
  <!-- The lightbox opens inside the frame (#2163): teleported into App.vue's
       host over the centre column and the right rail, so the title bar and
       the left sidebar never move. Drawn in place when there is no host (a
       component test mounting the lightbox on its own). -->
  <Teleport :to="lightboxHost" :disabled="!lightboxHost">
  <div
    v-if="open"
    ref="lightboxRootRef"
    class="lightbox"
    @keydown.tab="keepTabInside"
    @pointerdown.capture="noteRootPointerDown"
    @pointermove.capture="noteRootPointerMove"
    @mousedown.capture="notePressOrigin"
    @mousedown="preventMiddleAutoscroll"
    @auxclick="handleMiddleClick"
    @click.self="handleBackdropClick"
  >
    <div
      class="lightbox-shell"
      :class="{
        'chrome-hidden': chromeHidden,
        'sidebar-open': inspectorShown,
        'lightbox-shell--fullscreen': fullscreen,
        'lightbox-shell--bar-down': fullscreen && fullscreenBarShown,
      }"
      @mousemove="handleMouseActivity"
      @mousedown="handleMouseActivity"
      @click="handleLightboxClick"
      @wheel.passive="handleWheelActivity"
    >
      <!-- Toolbar, stage and filmstrip: the centre column. -->
      <div class="lightbox-column">
      <!-- The grid's toolbar line, its contents swapped: the way back, where
           the picture sits in the view, then the picture's own tools and the
           rail toggle in the grid's place. No rating here: it heads the rail. -->
      <header class="lightbox-topbar" role="toolbar" aria-label="Picture">
        <!-- The picture's own tools. When even the folded bar is too wide
             for them they scroll sideways, as the last link of the shrink
             chain. The ⋯, undo and the rail toggle sit outside this
             scroller, so no width or open rail pushes them off the bar. -->
        <div class="lightbox-topbar-tools">
          <ViewBackButton
            class="lightbox-back"
            :label="viewLabel"
            tooltip="Back to the grid (Esc)"
            @click="emit('close')"
          />
          <span class="bar-separator" aria-hidden="true"></span>
          <AppBarButton
            icon="chevron-left"
            tooltip="Previous (←)"
            :disabled="!canStep"
            @click.stop="showPrevImage"
          />
          <span class="lightbox-position num" aria-live="polite">{{
            positionLabel
          }}</span>
          <AppBarButton
            icon="chevron-right"
            tooltip="Next (→)"
            :disabled="!canStep"
            @click.stop="showNextImage"
          />
          <!-- Where this picture sits in its stack, arrows to step through it
               even while it is folded in the filmstrip, and the one-click way
               to make it the cover. -->
          <div
            v-if="image && lightboxStackPlace"
            class="lightbox-stack-chip"
            :class="{ 'lightbox-stack-chip--tinted': lightboxStackTint }"
            :style="
              lightboxStackTint ? { '--stack-chip-tint': lightboxStackTint } : null
            "
          >
            <button
              type="button"
              class="lightbox-stack-chip-step"
              aria-label="Previous in this stack"
              @click.stop="stepStack(-1)"
            >
              <Tooltip
                text="Previous in this stack (Shift+←)"
                activator="parent"
                :describe="false"
              />
              <v-icon size="16">mdi-chevron-left</v-icon>
            </button>
            <v-icon size="16">mdi-layers-outline</v-icon>
            <span class="lightbox-stack-chip-text num"
              >{{ lightboxStackPlace.position + 1 }} of
              {{ lightboxStackPlace.count }} in this stack</span
            >
            <button
              type="button"
              class="lightbox-stack-chip-step"
              aria-label="Next in this stack"
              @click.stop="stepStack(1)"
            >
              <Tooltip
                text="Next in this stack (Shift+→)"
                activator="parent"
                :describe="false"
              />
              <v-icon size="16">mdi-chevron-right</v-icon>
            </button>
            <button
              v-if="!isReadOnly && lightboxStackPlace.position > 0"
              type="button"
              class="lightbox-stack-chip-btn"
              @click.stop="moveStackMember(image.id, 'cover')"
            >
              <Tooltip
                text="Make this the cover of its stack"
                activator="parent"
                :describe="false"
              />
              <v-icon size="14" :icon="COVER_OUTLINE" />
              Make cover
            </button>
          </div>
          <Tooltip
            v-if="image && isCurrentLocked"
            location="bottom"
            :text="currentLockReason"
            :describe="false"
          >
            <template #activator="{ props: lockTipProps }">
              <div
                v-bind="lockTipProps"
                class="lightbox-lock-chip"
                role="img"
                :aria-label="currentLockReason"
              >
                <v-icon size="16">mdi-lock-outline</v-icon>
                <span class="lightbox-lock-chip-text">Locked</span>
              </div>
            </template>
          </Tooltip>
          <span class="lightbox-topbar-spacer"></span>

          <!-- Set and Project float their menus (`float-menu`): the tools
               scroll sideways, so they clip anything drawn in place below.
               Neither is offered in the Scrapheap: the server adds no deleted
               picture to a set or a project, and the grid's menus hide both
               there too. -->
          <Tooltip
            v-if="image && !isReadOnly && !inScrapheap"
            :text="stackGroupingLockReason || lastSetHint"
          >
            <template #activator="{ props: setTipProps }">
              <AddToEntityControl
                v-bind="withRef(setTipProps, (el) => (addToSetControlRef = el))"
                type="set"
                float-menu
                :key="addToSetControlKey"
                :subject-ids="[image.id]"
                :include-deleted-members="true"
                :disabled="!!stackGroupingLockReason"
                last-set-key="G"
                :locked-set-ids="lockedSetsStore.lockedSetIds"
                @added="(payload) => emit('added-to-set', payload)"
              />
            </template>
          </Tooltip>
          <Tooltip
            v-if="image && !isReadOnly && !inScrapheap"
            :text="stackGroupingLockReason || ''"
          >
            <template #activator="{ props: projectTipProps }">
              <AddToEntityControl
                v-bind="projectTipProps"
                type="project"
                float-menu
                :subject-ids="[image.id]"
                :include-deleted-members="true"
                :expand-stacks="false"
                :disabled="!!stackGroupingLockReason"
                @selected="(payload) => emit('set-project', payload)"
              />
            </template>
          </Tooltip>
          <!-- Segmentation boxes stay on while this is pressed; starting a
               Segment run presses it (`showSegmentation`). -->
          <AppBarButton
            v-if="image"
            class="lightbox-segmentation-btn"
            icon="shape-outline"
            tooltip="Segmentation boxes"
            :active="showDetections"
            :aria-pressed="showDetections ? 'true' : 'false'"
            @click.stop="showDetections = !showDetections"
          />
          <!-- Compare two pictures Ctrl-clicked in the filmstrip. Shown greyed
               until there are two: the tip says how to pick them. -->
          <AppBarButton
            v-if="image"
            class="lightbox-compare-btn"
            icon="compare-horizontal"
            :tooltip="filmstripCompareReason || 'Compare the two pictures picked'"
            :aria-disabled="filmstripCompareReason ? 'true' : undefined"
            @click.stop="compareFilmstripPicks"
          />
          <!-- The zoom readout lives ON the control (owner ruling): a live
               whole-percent of natural size beside the retained icon. The
               label width is reserved once (5ch, tabular numerals) so the
               toolbar never jumps as the value changes. Click semantics match
               Z: at fit → snap to 100%, otherwise → snap to fit. -->
          <AppBarButton
            class="zoom-btn"
            data-guide="browse-inspect.zoom"
            icon="magnify"
            :aria-label="zoomButtonTitle"
            :tooltip="zoomButtonTitle"
            @click="toggleZoomSnap"
          >
            <span class="zoom-btn-label">{{ zoomButtonLabel }}</span>
          </AppBarButton>
          <!-- Full screen (F): the real one, title bar and sidebar gone. In it
               this bar comes down from the top edge and ends in the way out. -->
          <AppBarButton
            v-if="!fullscreen"
            class="lightbox-fullscreen-btn"
            icon="fullscreen"
            tooltip="Full screen (F)"
            aria-keyshortcuts="F"
            @click.stop="toggleFullscreen"
          />
          <!-- Windows of 720px or less have no rail, so the rating comes back
               here as a menu. Not in the Scrapheap: the server rates no
               deleted picture. -->
          <v-menu
            v-if="image && railDropped && !inScrapheap"
            v-model="starMenuOpen"
            location="bottom end"
            origin="top end"
            transition="scale-transition"
          >
            <template #activator="{ props: menuProps }">
              <AppBarButton
                v-bind="menuProps"
                class="lightbox-star-mobile-btn"
                icon="star"
                tooltip="Set rating (1–5)"
                :open="starMenuOpen"
              >
                <span class="lightbox-star-mobile-label">{{
                  shownScore(image)
                }}</span>
              </AppBarButton>
            </template>
            <div class="lightbox-star-menu ctx-menu" role="menu" aria-label="Rating">
              <button
                v-for="n in [0, 1, 2, 3, 4, 5]"
                :key="n"
                class="ctx-item"
                role="menuitemradio"
                :aria-checked="
                  shownScore(image) === n
                    ? 'true'
                    : 'false'
                "
                type="button"
                @click.stop="setScore(n)"
              >
                <span class="lightbox-star-menu-stars" aria-hidden="true">
                  <v-icon
                    v-for="s in 5"
                    :key="s"
                    size="16"
                    :color="
                      s <= n
                        ? 'rgba(var(--v-theme-accent))'
                        : 'rgba(var(--v-theme-on-surface), 0.2)'
                    "
                    >mdi-star</v-icon
                  >
                </span>
                <span class="ctx-label-text">{{
                  n === 0 ? "No rating" : n
                }}</span>
                <v-icon
                  v-if="shownScore(image) === n"
                  class="ctx-check"
                  >mdi-check</v-icon
                >
              </button>
            </div>
          </v-menu>
        </div>
        <!-- The bar's ⋯: the picture tools that fold first when the rail
             takes the width (`@container lbbar`, Lightbox.css). Outside the
             scroller, so its in-place panel is not clipped. Each row is its
             bar button again, with the same v-if. -->
        <TbOverflowMenu v-if="image" class="lightbox-overflow">
          <template #default="{ close }">
            <button
              type="button"
              class="ctx-item lightbox-overflow-segmentation"
              role="menuitemcheckbox"
              :aria-checked="showDetections ? 'true' : 'false'"
              @click.stop="
                showDetections = !showDetections;
                close();
              "
            >
              <v-icon class="ctx-icon">mdi-shape-outline</v-icon>
              <span class="ctx-label-text">Segmentation boxes</span>
              <v-icon v-if="showDetections" class="ctx-check">mdi-check</v-icon>
            </button>
            <button
              type="button"
              class="ctx-item lightbox-overflow-compare"
              :class="{ 'ctx-item--disabled': !!filmstripCompareReason }"
              role="menuitem"
              :aria-disabled="filmstripCompareReason ? 'true' : undefined"
              @click.stop="
                if (!filmstripCompareReason) {
                  close();
                  compareFilmstripPicks();
                }
              "
            >
              <Tooltip
                v-if="filmstripCompareReason"
                :text="filmstripCompareReason"
                activator="parent"
              />
              <v-icon class="ctx-icon">mdi-compare-horizontal</v-icon>
              <span class="ctx-label-text">Compare the two pictures picked</span>
            </button>
            <button
              v-if="!fullscreen"
              type="button"
              class="ctx-item lightbox-overflow-fullscreen"
              role="menuitem"
              aria-keyshortcuts="F"
              @click.stop="
                close({ focusTrigger: false });
                toggleFullscreen();
              "
            >
              <v-icon class="ctx-icon">mdi-fullscreen</v-icon>
              <span class="ctx-label-text">Full screen</span>
              <kbd class="ctx-shortcut" aria-hidden="true">F</kbd>
            </button>
          </template>
        </TbOverflowMenu>
        <!-- The grid's rail toggle, in the grid's place, driving the
             lightbox's own open flag (`lightboxRailOpen`). -->
        <span v-if="!fullscreen" class="lightbox-topbar-sidebar-toggle">
          <span class="bar-separator" aria-hidden="true"></span>
          <TbGlobalActions rail="lightbox" rail-name="Picture details" />
        </span>
        <template v-else>
          <span class="bar-separator" aria-hidden="true"></span>
          <AppBarButton
            class="lightbox-fullscreen-exit"
            icon="fullscreen-exit"
            aria-keyshortcuts="Escape"
            tooltip="Leave full screen (Esc)"
            @click.stop="toggleFullscreen"
          >
            Exit full screen
            <kbd class="bar-btn-kbd" aria-hidden="true">Esc</kbd>
          </AppBarButton>
        </template>
      </header>

      <div ref="lightboxMainRef" class="lightbox-main">
        <div
          v-if="comfyuiProgress && comfyuiProgress.visible && !editTabShowsRun"
          class="lightbox-progress lightbox-progress--comfyui"
        >
          <div class="lightbox-progress-title">
            {{ comfyuiProgress.message }}
          </div>
          <div class="lightbox-progress-bar">
            <div
              class="lightbox-progress-fill"
              :style="{ width: `${comfyuiProgressPercent}%` }"
            ></div>
          </div>
        </div>

        <div
          v-if="pluginProgress && pluginProgress.visible"
          class="lightbox-progress lightbox-progress--plugin"
          :class="{
            'lightbox-progress--error': pluginProgress.status === 'failed',
          }"
        >
          <div class="lightbox-progress-title">
            {{ pluginProgress.message }}
          </div>
          <div class="lightbox-progress-bar">
            <div
              class="lightbox-progress-fill"
              :style="{ width: `${pluginProgressPercent}%` }"
            ></div>
          </div>
          <div class="lightbox-progress-meta">
            {{ pluginProgress.current || 0 }} / {{ pluginProgress.total || 0 }}
          </div>
        </div>
        <div
          ref="lightboxCanvasRef"
          class="lightbox-canvas"
          :class="{
            'lightbox-canvas--idle': fullscreenIdle,
            'lightbox-canvas--edge-tab': edgeTabShown,
            'lightbox-canvas--map-beside': zoomMapOpen && stageSize.width < 960,
            'lightbox-canvas--map-under': zoomMapOpen && stageSize.width < 660,
          }"
          tabindex="0"
          aria-label="Image - right-click or press the menu key for actions"
          @mousemove="onStagePointerMove"
          @mouseleave="pictureFaceIdx = null"
          @touchstart="onTouchStart"
          @touchmove="onTouchMove"
          @touchend="onTouchEnd"
          @dblclick="onCanvasDblClick"
          @wheel.prevent="onCanvasWheel"
          @contextmenu="handleMediaContextMenu"
        >
          <div
            class="lightbox-media"
            :style="mediaTransformStyle"
            :class="{ panning: isPanning }"
            @pointerdown="onPanStart"
            @pointermove="onPanMove"
            @pointerup="onPanEnd"
            @pointercancel="onPanEnd"
            @pointerleave="onPanEnd"
          >
            <div ref="mediaInnerRef" class="lightbox-media-inner">
              <!-- The last frame of the video just left (#3774). -->
              <canvas
                v-if="heldFrame"
                :ref="paintHeldFrame"
                :width="heldFrame.width"
                :height="heldFrame.height"
                aria-hidden="true"
                class="lightbox-img"
              />
              <template v-if="image">
                <template v-if="isSupportedVideoFile(getLightboxFormat(image))">
                  <img
                    v-if="heldImageSrc && !videoError"
                    :src="heldImageSrc"
                    alt=""
                    aria-hidden="true"
                    class="lightbox-img"
                  />
                  <video
                    v-if="!videoError"
                    ref="videoRef"
                    :src="videoSrc"
                    class="lightbox-video"
                    :class="{ 'lightbox-incoming--held': heldImageSrc || heldFrame }"
                    controls
                    preload="metadata"
                    playsinline
                    :draggable="!isZoomed"
                    @dragstart="handleMediaDragStart"
                    @loadstart="watchVideoOrigin"
                    @loadedmetadata="handleVideoMetadata"
                    @loadeddata="releaseHolds"
                    @error="handleVideoError"
                    @pointerover="notePointerOnClip"
                    @pointermove="notePointerOnClip"
                    @pointerdown="notePointerOnClip"
                    @pointerleave="notePointerOffClip"
                    @play="takeKeysFromVideoControls"
                    @pause="takeKeysFromVideoControls"
                    @seeking="takeKeysFromVideoControls"
                    @volumechange="takeKeysFromVideoControls"
                    @ratechange="takeKeysFromVideoControls"
                  ></video>
                  <!-- One box for every way a refused clip goes (#2807): a
                       copy being made, a copy offered, or no copy at all. -->
                  <div
                    v-else
                    ref="videoErrorRef"
                    class="lightbox-video-error"
                  >
                    <v-progress-circular
                      v-if="copyNotice?.wait"
                      indeterminate
                      size="28"
                      width="3"
                    />
                    <v-icon v-else size="48" color="grey-lighten-1"
                      >mdi-video-off-outline</v-icon
                    >
                    <template v-if="copyNotice">
                      <p v-if="copyNotice.head" class="lightbox-video-error-head">
                        {{ copyNotice.head }}
                      </p>
                      <p v-if="copyNotice.text" class="lightbox-video-error-msg">
                        {{ copyNotice.text }}
                      </p>
                    </template>
                    <p v-else class="lightbox-video-error-msg">
                      Your browser cannot play this video format ({{
                        getLightboxFormat(image).toUpperCase()
                      }}).
                      <template v-if="videoCopy?.detail">{{
                        videoCopy.detail
                      }}</template>
                    </p>
                    <div class="lightbox-video-error-acts">
                      <AppButton
                        v-if="copyNotice?.offer"
                        variant="primary"
                        on-dark
                        icon-left="play"
                        @click.stop="askForCopy(true)"
                      >
                        Make a playable copy
                      </AppButton>
                      <AppButton
                        ref="videoDownloadRef"
                        class="lightbox-video-download-btn"
                        variant="secondary"
                        on-dark
                        icon-left="download"
                        @click.stop="downloadOriginalVideo"
                      >
                        Download video
                      </AppButton>
                    </div>
                  </div>
                </template>
                <img
                  v-else-if="deletePreview?.src && deletePreview.id === String(image.id)"
                  :key="deletePreview.id"
                  :src="deletePreview.src"
                  :alt="image.description || 'Preview'"
                  class="lightbox-img"
                  style="width: 100%; height: 100%"
                  aria-busy="true"
                  draggable="false"
                  @load="onDeletePreviewLoad"
                  @error="deletePreview = null"
                />
                <template v-else>
                  <img
                    v-if="shownImageSrc && !fullImageError"
                    :key="shownImageSrc"
                    ref="imgRef"
                    :src="shownImageSrc"
                    :alt="image.description || 'Full Image'"
                    class="lightbox-img"
                    :class="{ 'lightbox-incoming--held': heldFrame }"
                    :draggable="!isZoomed"
                    @dragstart="handleMediaDragStart"
                    @load="handleFullImageLoad"
                    @error="handleFullImageError"
                  />
                  <div v-else-if="fullImageError" class="lightbox-image-error">
                    <v-icon size="64" color="grey-lighten-1"
                      >mdi-image-broken-variant</v-icon
                    >
                    <p class="lightbox-image-error-msg">Could not load image</p>
                  </div>
                </template>
              </template>
              <!-- A box is drawn while the reader asks about what it outlines
                   (a face crop or a detected tag pointed at in Info), every
                   box while B is held, the detection boxes while the
                   Segmentation boxes toggle is pressed, the face boxes while
                   one is being drawn, and a face's box for as long as its crop
                   is clicked on. Out of the way while a selection is being
                   painted. -->
              <!-- Detail faces' pick mode: every face, the picked ones ringed
                   and numbered in the order they are redrawn. -->
              <template v-if="lightboxReady && facePick.state.active">
                <button
                  v-for="face in facePick.state.faces"
                  :key="`pick-${face.face_id}`"
                  type="button"
                  class="face-pick-box"
                  :class="{
                    'face-pick-box--picked': facePick.isPicked(face),
                    'face-pick-box--blocked': !!facePick.blockedReason(face),
                  }"
                  :style="facePickBoxStyle(face)"
                  :aria-pressed="facePick.isPicked(face) ? 'true' : 'false'"
                  :aria-label="`Pick ${facePick.label(face)}`"
                  @pointerdown.stop
                  @click.stop="facePick.pick(face, $event)"
                >
                  <span class="face-pick-label">
                    <span
                      v-if="facePick.runNumber(face)"
                      class="face-pick-number"
                      :class="{
                        'face-pick-number--idle': !facePick.isPicked(face),
                      }"
                      aria-hidden="true"
                      >{{ facePick.runNumber(face) }}</span
                    >{{ facePick.label(face) }}</span
                  >
                </button>
              </template>
              <template v-if="lightboxReady && !paintActive">
                <div
                  v-for="(face, idx) in faceBboxes"
                  v-show="
                    boxesAll ||
                    drawMode ||
                    hoveredFaceIdx === idx ||
                    pinnedFaceIdxs.has(idx)
                  "
                  :key="`face-${idx}`"
                  class="face-bbox-overlay"
                  :style="{
                    ...getOverlayBoxStyle(face.bbox, faceBoxColor(idx)),
                    borderStyle: face.character_id == null ? 'dashed' : 'solid',
                  }"
                >
                  <span class="face-bbox-label">
                    {{ face.character_name || `Face ${idx + 1}` }}
                  </span>
                </div>
                <div
                  v-for="(det, idx) in detectionBboxes"
                  v-show="
                    boxesAll ||
                    showDetections ||
                    detectionMatchesTag(det, hoveredTagLabel)
                  "
                  :key="`det-${idx}`"
                  class="face-bbox-overlay"
                  :style="getOverlayBoxStyle(det.bbox, detectionBoxColor(det))"
                >
                  <span class="face-bbox-label">
                    {{ det.label || `Object ${idx + 1}` }}
                  </span>
                </div>
              </template>
              <!-- Word boxes for the Text tab. Same layout space as the face
                   boxes (inside the transformed media), so they follow zoom
                   and pan; box coordinates are fractions of the displayed,
                   orientation-corrected picture. aria-hidden: the word buttons
                   in the sidebar are the keyboard and screen-reader path. -->
              <svg
                v-if="showTextBoxes"
                class="picture-text-boxes"
                aria-hidden="true"
                :style="wordLayerStyle(lightboxDims)"
                :viewBox="`0 0 ${lightboxDims.width} ${lightboxDims.height}`"
              >
                <g
                  v-for="word in pictureText.words.value"
                  v-show="word.box"
                  :key="word.index"
                  class="picture-text-box"
                  :class="{
                    'picture-text-box--match': word.matched,
                    'picture-text-box--selected': selectedWordSet.has(
                      word.index,
                    ),
                  }"
                  @pointerdown.stop
                  @dblclick.stop
                  @click.stop="onTextBoxClick(word.index, $event)"
                >
                  <rect
                    v-for="part in ['halo', 'line']"
                    :key="part"
                    :class="`picture-text-box-${part}`"
                    v-bind="wordBoxRect(word.box, lightboxDims)"
                  />
                  <title>{{ word.text }}</title>
                </g>
              </svg>
              <!-- The rubber-band rectangle rides INSIDE the transformed
                   media (like the face boxes), so the same layout-space math
                   is correct at every continuous zoom scale; the draw layer
                   below only owns the pointer events and the hint. -->
              <div
                v-if="drawMode && drawRectStyle"
                class="lightbox-draw-rect"
                :style="drawRectStyle"
              ></div>
              <!-- A skin detail set drawn over the picture, not saved (Edit tab). -->
              <img
                v-if="skinPreview && sidebarTab === 'edit'"
                class="skin-detail-preview"
                :src="skinPreview.url"
                alt=""
                :style="wordLayerStyle(lightboxDims)"
              />
              <!-- The Edit tab's selection and crop frame (Paint tools). -->
              <PaintLayer
                v-if="paintActive && lightboxReady"
                :paint="paint"
                :dims="lightboxDims"
                :scale="mediaScale"
                :hot="extendHot"
              />
              <!-- One picture over another, cut at the slider: the original
                   over an edit's result, or any two pictures picked. -->
              <div
                v-if="compareShown"
                class="paint-compare"
                :style="wordLayerStyle(compareDims)"
              >
                <img
                  class="paint-compare-before"
                  :src="compare.beforeSrc"
                  alt=""
                  :style="{ clipPath: `inset(0 ${100 - comparePosition}% 0 0)` }"
                />
                <span
                  class="paint-compare-split"
                  :style="{ left: `${comparePosition}%` }"
                  aria-hidden="true"
                >
                  <v-icon size="18">mdi-compare-horizontal</v-icon>
                </span>
                <input
                  v-model.number="comparePosition"
                  class="paint-compare-range"
                  type="range"
                  min="0"
                  max="100"
                  step="1"
                  :aria-label="`Compare: how much of ${compare.versions ? compareLabel('before') : compare.beforeLabel || 'the original'} shows`"
                  @pointerdown.stop.prevent="onCompareStart"
                  @pointermove="onCompareMove"
                  @pointerup="onCompareEnd"
                  @pointercancel="onCompareEnd"
                  @dblclick.stop
                  @touchstart.stop
                  @touchmove.stop
                  @touchend.stop
                  @keydown.esc.stop.prevent="closeCompare"
                />
                <!-- Between versions of one picture, each side's name opens
                     their list: another version takes that side. -->
                <template v-if="compare.versions">
                  <v-menu
                    v-for="side in COMPARE_SIDES"
                    :key="side"
                    :location="side === 'before' ? 'bottom start' : 'bottom end'"
                    :offset="4"
                  >
                    <template #activator="{ props: menuProps }">
                      <button
                        v-bind="menuProps"
                        type="button"
                        class="paint-compare-tag"
                        :class="`paint-compare-tag--${side}`"
                        aria-haspopup="menu"
                        :aria-label="`${side === 'before' ? 'Before' : 'After'}: ${compareLabel(side)}. Choose another version`"
                        @pointerdown.stop
                        @dblclick.stop
                      >
                        {{ compareLabel(side) }}
                        <span
                          v-if="compare.going.includes(compareSideId(side))"
                          class="paint-compare-going"
                        >
                          <v-icon size="14">mdi-trash-can-outline</v-icon>
                          Going
                        </span>
                        <v-icon size="14">mdi-chevron-down</v-icon>
                      </button>
                    </template>
                    <div
                      class="ctx-menu"
                      role="menu"
                      :aria-label="side === 'before' ? 'Before' : 'After'"
                      @keydown="onMenuKeydown"
                    >
                      <button
                        v-for="version in compare.versions"
                        :key="version.id"
                        type="button"
                        class="ctx-item"
                        role="menuitemradio"
                        :aria-checked="compareSideId(side) === version.id ? 'true' : 'false'"
                        @click="pickVersion(version.id, side)"
                      >
                        <v-icon v-if="compareSideId(side) === version.id" class="ctx-icon" aria-hidden="true">mdi-check</v-icon>
                        <span v-else class="ctx-icon" aria-hidden="true"></span>
                        <span class="ctx-label-text">{{ version.name }}</span>
                        <span v-if="compare.going.includes(version.id)" class="ctx-meta">Going</span>
                      </button>
                    </div>
                  </v-menu>
                </template>
                <!-- Each side's name is also the way out onto that side. -->
                <button
                  v-for="side in compare.versions ? [] : COMPARE_SIDES"
                  :key="side"
                  type="button"
                  class="paint-compare-tag"
                  :class="`paint-compare-tag--${side}`"
                  @click.stop="leaveCompare(side)"
                  @pointerdown.stop
                  @dblclick.stop
                >
                  <Tooltip
                    :text="`Leave the comparison on ${compareLabel(side)}`"
                    activator="parent"
                    :describe="false"
                  />
                  <v-icon v-if="side === 'before'" size="14">mdi-chevron-left</v-icon>
                  {{ compareLabel(side) }}
                  <v-icon v-if="side === 'after'" size="14">mdi-chevron-right</v-icon>
                </button>
              </div>
            </div>
          </div>

          <!-- No boxes to draw. Outside the transformed media, so the note
               and its button keep their size and place at every zoom. -->
          <template v-if="lightboxReady && !paintActive && !compareShown">
            <div
              v-if="boxesAll && !faceBboxes.length && !detectionBboxes.length"
              class="face-bbox-empty"
            >
              No faces or objects found
            </div>
            <div
              v-else-if="showDetections && !detectionBboxes.length"
              class="face-bbox-empty"
              @dblclick.stop
            >
              <template v-if="segmentStartedIds.has(String(image?.id))">
                Object detection started
              </template>
              <template v-else>
                No objects found
                <AppButton
                  v-if="canSegment"
                  class="lightbox-segment-btn"
                  size="sm"
                  on-dark
                  icon-left="shape-outline"
                  tooltip="Detect objects and store bounding boxes"
                  @click.stop="emit('segment', image)"
                >
                  Segment
                </AppButton>
              </template>
            </div>
          </template>

          <!-- A skin detail preview being drawn (Edit tab). Styled with the
               preview, in SkinDetailSection. -->
          <div
            v-if="skinPreviewBusy && sidebarTab === 'edit'"
            class="skin-detail-busy"
            aria-hidden="true"
            data-testid="skin-detail-busy"
          >
            <v-icon size="16" class="mdi-spin">mdi-loading</v-icon>
            Drawing skin detail
          </div>

          <!-- The way out of a comparison, where it cannot be zoomed or
               panned away: the bottom of the screen, glowing its own teal. -->
          <div
            v-if="compareShown"
            class="compare-exit"
            role="group"
            aria-label="Leave the comparison"
            @pointerdown.stop
            @dblclick.stop
          >
            <button
              type="button"
              class="compare-exit-side compare-exit-side--before"
              @click.stop="leaveCompare('before')"
            >
              <v-icon size="18">mdi-chevron-left</v-icon>
              {{ compareLabel("before") }}
            </button>
            <button
              type="button"
              class="compare-exit-main"
              aria-keyshortcuts="Escape"
              @click.stop="leaveCompare('after')"
            >
              {{ compare.versions ? `Exit, keep all ${compare.versions.length}` : "Exit comparison" }}
              <kbd class="compare-exit-key" aria-hidden="true">Esc</kbd>
            </button>
            <button
              type="button"
              class="compare-exit-side compare-exit-side--after"
              @click.stop="leaveCompare('after')"
            >
              {{ compareLabel("after") }}
              <v-icon size="18">mdi-chevron-right</v-icon>
            </button>
          </div>

          <!-- Takes the pointer while a Paint tool is in hand; with none held
               the lightbox's own pan has it. A stroke's click and
               touches stop here: on the canvas they hide the chrome (the
               toolbox with it) or read as a swipe to the next picture. -->
          <div
            v-if="
              paintActive &&
              lightboxReady &&
              !compareShown &&
              paint.tool.value
            "
            class="paint-input-layer"
            :class="[
              `paint-input-layer--${paint.tool.value}`,
              paint.tool.value === 'extend' &&
                extendHot &&
                `paint-input-layer--extend-${extendCursor}`,
            ]"
            @pointerdown.prevent="onPaintStart"
            @pointermove.prevent="onPaintMove"
            @pointerup.prevent="onPaintEnd"
            @pointercancel.prevent="onPaintCancel"
            @pointerleave="onPaintLeave"
            @click.stop
            @dblclick.stop
            @touchstart.stop
            @touchmove.stop
            @touchend.stop
          ></div>

          <div
            v-if="drawMode"
            class="lightbox-draw-layer"
            @pointerdown.prevent="onDrawStart"
            @pointermove.prevent="onDrawMove"
            @pointerup.prevent="onDrawEnd"
            @pointercancel.prevent="onDrawCancel"
            @pointerleave.prevent="onDrawCancel"
          >
            <div class="lightbox-draw-hint">
              <span>
                Draw a bounding box to create the {{ drawModeLabel }}
              </span>
              <button
                class="lightbox-draw-cancel"
                type="button"
                @click.stop="clearDrawMode"
              >
                Cancel
              </button>
            </div>
          </div>

          <button
            v-show="!versionsShown"
            class="lightbox-nav lightbox-nav-left"
            :class="{ hidden: chromeHidden }"
            @click.stop="showPrevImage"
            @dblclick.stop
            aria-label="Previous (←)"
          >
            <Tooltip text="Previous (←)" activator="parent" :describe="false" />
            <v-icon>mdi-chevron-left</v-icon>
          </button>
          <button
            v-show="!versionsShown"
            class="lightbox-nav lightbox-nav-right"
            :class="{ hidden: chromeHidden }"
            @click.stop="showNextImage"
            @dblclick.stop
            aria-label="Next (→)"
          >
            <Tooltip text="Next (→)" activator="parent" :describe="false" />
            <v-icon>mdi-chevron-right</v-icon>
          </button>
          <!-- The frames below show, but cannot seek a clip that will not
               play; they will once its copy does (#2807). -->
          <span
            v-if="copyNotice && band === 'clip'"
            class="lightbox-copy-hint"
            :class="{ hidden: chromeHidden }"
            >Frames seek once the copy plays</span
          >
          <!-- The signpost to the Edit tab, shown and hidden with the arrows.
               Gone while that tab is up (you are already there) and under a
               comparison, whose After tag holds this corner. -->
          <button
            v-if="editTabOffered && !compareShown"
            type="button"
            class="lightbox-edit-chip"
            :class="{ hidden: chromeHidden }"
            aria-keyshortcuts="E"
            @click.stop="openEditTab"
            @dblclick.stop
          >
            <Tooltip
              text="Edit this picture: mark an area, describe the change, run it"
              shortcut="E"
              activator="parent"
            />
            <v-icon size="18">mdi-image-edit-outline</v-icon>
            Edit
            <kbd aria-hidden="true">E</kbd>
          </button>

          <LightboxZoomMap
            :shown="zoomMapShown"
            :zoomed="isZoomed"
            :pinned="facePinText"
            :picture="mapPicture"
            :frame="zoomMapFrame"
            :faces="zoomMapFaces"
            :stage-height="stageSize.height"
            :collapsed="sidebarStore.zoomMapCollapsed"
            @toggle="sidebarStore.toggleZoomMap()"
            @zoom-out="zoomOutFromMap"
            @zoom-to-face="zoomToFace"
            @pin="pinFace"
            @unpin="facePin = null"
            @focus-lost="focusLightboxCanvas"
          />

          <!-- The zoom announcer: the button's aria-label carries the live
               value (no aria-live on the button); this hidden status node
               announces on settle - 500 ms after the last wheel change, and
               immediately on a snap stop. The settle timer lives in
               useWheelZoom. -->
          <span class="visually-hidden" role="status" aria-live="polite">{{
            zoomAnnouncement
          }}</span>

          <!-- Both hints (this one and the chrome hint under the filmstrip)
               stand down while a receipt is up: they are ambient teaching with
               no deadline, the receipt is feedback on a committed action that
               expires. "Click or Space to show controls" beside an Undo button
               is worse than redundant, because that click is not the click the
               user wants. They return when the receipt retires. -->
          <div
            v-if="swipeHintVisible && !hasReceipt"
            class="lightbox-swipe-hint"
          >
            <v-icon size="18">mdi-swap-horizontal</v-icon>
            <span>Swipe to navigate</span>
          </div>
        </div>

        <!-- The closed inspector's edge tab (the app's standard handle),
             naming the tab it reopens on. With every tool in the inspector,
             closing it is the everyday focus view. In full screen the
             pointer at the right edge brings it out. -->
        <InspectorEdgeTab
          v-if="edgeTabShown"
          :label="edgeTabLabel"
          :nudge="edgeTabNudge"
          :name="`Show picture details: ${edgeTabLabel}`"
          @open="openInspectorFromEdge"
        />
        <!-- Said once on entering full screen, then gone for the visit. -->
        <div
          v-if="fullscreenNotice && !fullscreenBarShown"
          class="lightbox-fullscreen-notice"
          role="status"
        >
          Point at the top for controls ·
          <kbd>Esc</kbd> exits full screen
        </div>

        <!-- The tools themselves are in the Edit tab; the options of the one
             in hand that act on the picture (combine mode, tolerance, crop
             framings) float above it. Brush size is in the tab too. -->
        <div
          v-if="facePick.state.active && !chromeHidden"
          class="face-pick-bar"
          role="toolbar"
          aria-label="Detail faces"
        >
          <span class="face-pick-bar-text" role="status">
            {{ facePickBarText }}
          </span>
          <template v-if="facePick.several.value">
            <span class="face-pick-bar-hint">
              <kbd>{{ addKey }}</kbd> click adds or removes one
            </span>
            <span class="face-pick-bar-hint">
              <kbd>Shift</kbd> click picks every face up to it
            </span>
          </template>
          <AppButton
            size="sm"
            variant="ghost"
            on-dark
            key-hint="esc"
            @click.stop="facePick.stop()"
          >
            Cancel
          </AppButton>
        </div>
        <PaintOptionsBar
          v-if="paintActive && !chromeHidden && paintOptionsShown"
          :paint="paint"
          :framings="cropFramingsHere"
          @apply-crop="applyCrop"
        />

        <!-- Right-click on a filmstrip thumb: the picks when it is one of
             them, else that thumb alone. Every verb says how many. -->
        <Teleport to="body">
          <div
            v-if="filmstripMenuView"
            ref="filmstripMenuRef"
            class="filmstrip-ctx-menu ctx-menu ctx-menu--on-dark"
            :style="{ left: `${filmstripMenu.x}px`, top: `${filmstripMenu.y}px` }"
            role="menu"
            tabindex="-1"
          >
            <div
              v-if="filmstripMenuView.heading"
              class="ctx-label section-label"
            >
              {{ filmstripMenuView.heading }}
            </div>
            <button
              class="ctx-item"
              role="menuitem"
              type="button"
              data-verb="compare"
              :disabled="!!filmstripMenuView.compareReason"
              @click="compareFromFilmstripMenu"
            >
              <Tooltip
                :text="
                  filmstripMenuView.compareReason ||
                  'Lay one picture over the other, cut at a slider'
                "
                activator="parent"
              />
              <v-icon class="ctx-icon">mdi-compare-horizontal</v-icon>
              {{ filmstripMenuView.compareLabel }}
              <span v-if="filmstripMenuView.compareReason" class="ctx-meta">{{
                FILMSTRIP_COMPARE_NOTES[filmstripMenuView.compareReason] ||
                "Ctrl-click another"
              }}</span>
            </button>
            <button
              class="ctx-item"
              role="menuitem"
              type="button"
              data-verb="save"
              @click="saveFromFilmstripMenu"
            >
              <Tooltip text="Save to your device" activator="parent" />
              <v-icon class="ctx-icon">mdi-download</v-icon>
              {{ filmstripMenuView.saveLabel }}
            </button>
            <button
              v-if="!isReadOnly"
              class="ctx-item"
              role="menuitem"
              type="button"
              data-verb="stack"
              :disabled="!!filmstripMenuView.stackReason"
              @click="stackFromFilmstripMenu"
            >
              <Tooltip
                :text="
                  filmstripMenuView.stackReason ||
                  'Stack these pictures under one cover'
                "
                activator="parent"
              />
              <v-icon class="ctx-icon">mdi-layers</v-icon>
              {{ filmstripMenuView.stackLabel }}
              <span v-if="filmstripMenuView.stackReason" class="ctx-meta">{{
                FILMSTRIP_STACK_NOTES[filmstripMenuView.stackReason]
              }}</span>
            </button>
            <template v-if="filmstripMenu.picked">
              <div class="ctx-sep" role="separator" />
              <button
                class="ctx-item"
                role="menuitem"
                type="button"
                data-verb="clear-picks"
                @click="clearFilmstripPicks"
              >
                <v-icon class="ctx-icon">mdi-close</v-icon>
                Clear picks
                <span class="ctx-shortcut" aria-hidden="true">Esc</span>
              </button>
            </template>
            <template v-if="!isReadOnly">
              <div class="ctx-sep" role="separator" />
              <button
                class="ctx-item ctx-item--danger"
                role="menuitem"
                type="button"
                data-verb="delete"
                @click="deleteFromFilmstripMenu"
              >
                <Tooltip
                  :text="
                    inScrapheap
                      ? 'Delete from the library for good'
                      : 'Move to the Scrapheap'
                  "
                  activator="parent"
                />
                <v-icon class="ctx-icon">mdi-delete</v-icon>
                {{ filmstripMenuView.deleteLabel }}
              </button>
            </template>
          </div>
        </Teleport>

        <!-- The lightbox's own narration of an undoable action. Last child of
             `.lightbox-main` on purpose: last-in-DOM is last-in-tab-order, and
             it escapes `.lightbox-canvas`'s `overflow: hidden`, which would clip
             the focus ring on the Undo button. -->
        <LightboxActionReceipt
          v-if="!isReadOnly"
          ref="receiptRef"
        />
      </div>
      <LightboxVersionTrays
        v-if="versionsShown"
        v-model:going="compare.going"
        :versions="compare.versions"
        :before-id="compare.beforeId"
        :after-id="compare.resultId"
        :hidden="chromeHidden"
        @show="showVersion"
        @tidy="tidyVersions"
      />
      <LightboxFilmstrip
        v-else
        ref="filmstripRef"
        :items="filmstripCanvasWindow"
        :offsets="filmstripLayout.offsets"
        :widths="filmstripLayout.widths"
        :hidden="chromeHidden"
        :read-only="isReadOnly"
        :picked-ids="filmstripPicks"
        :favouritable="!isReadOnly && favouritable"
        @select="selectImageByIndex"
        @pick="onFilmstripPick"
        @pick-range="onFilmstripPickRange"
        @context-menu="onFilmstripContextMenu"
        @toggle-expand="toggleFilmstripStackExpand"
        @prefetch="prefetchFilmstripStackMembers"
        @visible-range="onFilmstripRange"
        @point="onFilmstripPoint"
        @stack-move="(item, where) => moveStackMember(item.id, where)"
        @set-score="(item, n) => ratePicture(filmstripRow(item.id), n)"
        @toggle-favourite="(item) => favouritePicture(filmstripRow(item.id))"
      >
        <template v-if="bandOptions.length > 1" #lead>
          <Segmented
            v-model="band"
            variant="icon"
            orientation="horizontal"
            aria-label="Band shows"
            :options="bandOptions"
          />
        </template>
        <template v-if="band !== 'pictures'" #clip>
          <VideoStoryboard
            :src="storyboardSrc"
            :length="image?.duration_seconds ?? null"
            :origin="videoOrigin"
            :media="videoRef"
            :waveform="waveform"
            :clip-length="videoCopy?.duration_seconds ?? null"
            @unavailable="storyboardMissingId = image?.id"
          />
        </template>
      </LightboxFilmstrip>
      <!-- In the hidden filmstrip's place: the band keeps its room, so the
           picture never moves when the chrome goes. -->
      <div v-if="chromeHidden && !hasReceipt" class="lightbox-chrome-hint">
        <span>Click or <kbd>Space</kbd> to show controls</span>
      </div>
      </div>
      <!-- The shared inspector (shell contract rule 8), in its lightbox
           variant: dark in both themes. It stands where the right rail stands,
           with its own open flag (default open), not the rail's. -->
      <AppInspector
        v-model="sidebarTab"
        class="lightbox-sidebar"
        label="Picture details"
        lightbox
        :open="inspectorShown"
        :tabs="sidebarTabs"
      >
        <!-- `v-show`, never `v-if`: the panels hold editing state and the
             refs the lightbox reaches into for its keyboard shortcuts (T
             opens the tag field, Escape cancels an edit), and unmounting the
             Info group behind the Recipe tab would take those with it. -->
        <div v-show="sidebarTab === 'info'" class="lightbox-sidebar-group">
          <!-- The grid rail's one-picture view, on the dark pane: the
               picture's name, rating and faces, the tags with the field T
               focuses, the description and Properties. A face's crop draws
               its box on the picture; the pencil's panel can make a person
               and draw a face box. -->
          <RailPicture
            v-if="image"
            ref="railPictureRef"
            v-model:faces="faceBboxes"
            :picture-id="image.id"
            :card="image"
            :image="image"
            :score="shownScore(image)"
            :readonly="!!ratingBlock(image)"
            :favouritable="!isReadOnly && favouritable"
            :title="pictureName"
            :takes-tag-key="false"
            on-dark
            pinnable
            :pinned-faces="pinnedFaceIdxs"
            :ringed-face="pictureFaceIdx"
            allow-create
            :boxed-tags="detectionLabels"
            tag-keys
            :video-duration="videoMeta.duration"
            :faces-open="namingFaces"
            @update:faces-open="
              (on) => (on ? (namingFaces = true) : closeFacesPanel())
            "
            @set-score="setScore"
            @toggle-favourite="toggleFavourite"
            @hover-face="(idx) => (hoveredFaceIdx = idx)"
            @pin-face="togglePinnedFace"
            @create-person="openCreatePersonForFace"
            @hover-tag="(label) => (hoveredTagLabel = label)"
            @pick-title="descriptionPanelRef?.selectText(pictureName)"
            @colour-filter="emit('close')"
            @tags-applied="onTagsApplied"
            @lightbox-change="(payload) => emit('lightbox-change', payload)"
          >
            <template v-if="!railDropped" #faces-footer>
              <AppButton
                size="sm"
                on-dark
                icon-left="vector-square-plus"
                data-guide="people.draw-face-box"
                @click="drawFaceFromPanel"
              >
                Draw a face box
              </AppButton>
            </template>
            <template #description="{ highlight }">
              <LightboxDescriptionPanel
                ref="descriptionPanelRef"
                :image="image"
                :highlight="highlight"
                :locked="isCurrentLocked"
                :lock-note="currentLockReason"
                :text-state="pictureText.text.value.state"
                :text-lines="pictureText.text.value.lines"
                :active-tab="pictureText.activeTab.value"
                :selected-words="pictureText.selectedWords.value"
                :text-read-busy="pictureText.readAgainBusy.value"
                :read-failed="descriptionUnread"
                @update-description="handleDescriptionUpdate"
                @reread-description="rereadDescription"
                @retry-read="image && fetchLightboxMetadata(image.id)"
                @editing-finished="focusLightboxCanvas"
                @pick-tab="pictureText.pickTab"
                @select-word="pictureText.selectWord"
                @clear-word-selection="pictureText.clearSelection"
                @read-text-again="pictureText.readAgain"
              />
            </template>
          </RailPicture>
        </div>

        <!-- `v-if`, unlike the Info group above: the Recipe tab is read-only
             and holds nothing worth preserving across a tab switch, so it
             costs nothing to build on demand and nothing to throw away. -->
        <LightboxRecipePanel
          v-if="sidebarTab === 'recipe'"
          :recipe="comfyMetadata"
          :picture-id="image?.id ?? null"
          :can-generate-variants="
            comfyuiConfigured && !isReadOnly && !!image?.id
          "
          :comfyui-configured="comfyuiConfigured"
          @run="emit('run-recipe', image?.id)"
          @use-as-input="emit('use-as-input', image?.id)"
        />

        <!-- `v-show` inside a `v-if`: the typed instruction, the chosen
             workflow and a run in flight survive a trip to Info and a step
             over a video, where the tab itself is absent. -->
        <LightboxEditPanel
          v-if="editTabAvailable"
          ref="editPanelRef"
          v-show="sidebarTab === 'edit'"
          :picture-id="image?.id ?? null"
          :active="sidebarTab === 'edit'"
          :comfyui-progress="comfyuiProgress"
          :comfyui-progress-percent="comfyuiProgressPercent"
          v-model:what="editWhat"
          :paint="paint"
          :face-picking="facePick.state.active"
          :face-pick-count="facePick.picked.value.length"
          :face-pick-reason="facePick.confirmReason.value"
          @detail-faces="facePick.confirm()"
          :apply-to-ids="applyToIds"
          :comfyui-configured="comfyuiConfigured"
          @show-picture="showEditResult"
          @running="(on) => (editRunning = on)"
          @more-options="(payload) => emit('edit-more-options', payload)"
        >
          <!-- Quick changes: what changes this picture without a workflow
               (rotate, crop, filters) and Upscale. Rotate is one 90° step,
               immediately, with Undo on the receipt; greyed with the reason
               when the file cannot carry a turn every viewer agrees on. -->
          <template #quick-changes>
            <div class="lightbox-quick" data-guide="edit-picture.quick-changes">
              <div class="section-label section-label--on-dark">
                Quick changes
              </div>
              <div class="lightbox-quick-actions">
                <AppButton
                  size="sm"
                  variant="ghost"
                  on-dark
                  icon-left="rotate-left"
                  :tooltip="rotateLeftTitle"
                  aria-keyshortcuts="["
                  :aria-disabled="canRotateCurrent ? undefined : 'true'"
                  :aria-label="
                    canRotateCurrent ? undefined : `Rotate left: ${rotateLeftTitle}`
                  "
                  @click.stop="rotateCurrentImage(ROTATE_CCW)"
                >
                  Rotate left
                </AppButton>
                <AppButton
                  size="sm"
                  variant="ghost"
                  on-dark
                  icon-left="rotate-right"
                  :tooltip="rotateRightTitle"
                  aria-keyshortcuts="]"
                  :aria-disabled="canRotateCurrent ? undefined : 'true'"
                  :aria-label="
                    canRotateCurrent ? undefined : `Rotate right: ${rotateRightTitle}`
                  "
                  @click.stop="rotateCurrentImage(ROTATE_CW)"
                >
                  Rotate right
                </AppButton>
                <AppButton
                  size="sm"
                  variant="ghost"
                  on-dark
                  icon-left="crop"
                  data-guide="edit-picture.crop"
                  :tooltip="
                    paint.hasSelection.value
                      ? 'Crop to a new picture, starting around the selection (C)'
                      : 'Crop to a new picture (C)'
                  "
                  aria-keyshortcuts="C"
                  :aria-pressed="paint.tool.value === 'crop' ? 'true' : 'false'"
                  @click.stop="
                    paint.setTool(paint.tool.value === 'crop' ? null : 'crop')
                  "
                >
                  Crop
                </AppButton>
                <!-- Upscale… (#1868): this picture, by the factor and model
                     the Run popup's added upscale remembers, put first in
                     its stack as the cover. -->
                <AppButton
                  v-if="canUpscaleCurrent"
                  size="sm"
                  variant="ghost"
                  on-dark
                  icon-left="arrow-expand-all"
                  data-testid="lightbox-upscale"
                  :tooltip="upscaleTitle"
                  :aria-disabled="paint.hasSelection.value ? 'true' : undefined"
                  :aria-label="
                    paint.hasSelection.value
                      ? `Upscale: ${upscaleTitle}`
                      : undefined
                  "
                  @click.stop="
                    paint.hasSelection.value || upscale.openFor([image.id])
                  "
                >
                  Upscale…
                </AppButton>
                <v-menu
                  v-model="pluginMenuOpen"
                  :disabled="paint.hasSelection.value"
                  :close-on-content-click="false"
                  location-strategy="connected"
                  location="bottom end"
                  origin="top end"
                  transition="scale-transition"
                >
                  <template #activator="{ props: filterMenuProps }">
                    <AppButton
                      v-bind="filterMenuProps"
                      class="lightbox-comfy-activator"
                      data-guide="edit-picture.filters"
                      size="sm"
                      variant="ghost"
                      on-dark
                      icon-left="tune-variant"
                      :tooltip="
                        paint.hasSelection.value ? SELECTION_BLOCKS_REASON : ''
                      "
                      :aria-disabled="paint.hasSelection.value ? 'true' : undefined"
                      :aria-label="
                        paint.hasSelection.value
                          ? `Filters: ${SELECTION_BLOCKS_REASON}`
                          : undefined
                      "
                    >
                      Filters…
                    </AppButton>
                  </template>
                  <!-- An input method's Escape stops here, or Vuetify's
                       window listener closes the menu (as in AppDialog). -->
                  <div
                    class="lightbox-comfy-panel"
                    @keydown.esc="isImeKey($event) && $event.stopPropagation()"
                  >
                    <div class="lightbox-comfy-header">Filters</div>
                    <div class="lightbox-comfy-body">
                      <div
                        v-if="!lightboxPluginOptions.length"
                        class="lightbox-comfy-warning"
                      >
                        No filters available.
                      </div>
                      <template v-else>
                        <label class="lightbox-comfy-field-label">Filters</label>
                        <select
                          v-model="lightboxSelectedPluginName"
                          class="lightbox-comfy-select"
                        >
                          <option
                            v-for="plugin in lightboxPluginOptions"
                            :key="plugin.name"
                            :value="plugin.name"
                          >
                            {{ plugin.display_name || plugin.name }}
                          </option>
                        </select>
                        <PluginParametersUI
                          v-model="lightboxPluginParameters"
                          :plugin="activeLightboxPluginSchema"
                          :show-description="true"
                          tone="dark"
                          input-class="lightbox-comfy-select"
                          label-class="lightbox-comfy-field-label"
                        />
                        <label class="lightbox-comfy-checkbox-row">
                          <input v-model="stackFilterOutputs" type="checkbox" />
                          <span>Stack new images with the originals</span>
                        </label>
                        <div class="lightbox-comfy-actions">
                          <button
                            class="lightbox-comfy-run"
                            type="button"
                            :disabled="!image || !lightboxSelectedPluginName"
                            @click.stop="runLightboxPlugin"
                          >
                            <v-icon size="16">mdi-play</v-icon>
                            <span>Run</span>
                          </button>
                        </div>
                      </template>
                    </div>
                  </div>
                </v-menu>
                <!-- Detail faces: a pick mode on the picture, as Crop is, that
                     opens the Run popup on the face-detailer built-in. -->
                <AppButton
                  size="sm"
                  variant="ghost"
                  on-dark
                  icon-left="face-recognition"
                  data-testid="lightbox-detail-face"
                  :tooltip="detailFaceTitle"
                  :aria-pressed="facePick.state.active ? 'true' : 'false'"
                  :aria-disabled="detailFaceBlocked ? 'true' : undefined"
                  :aria-label="
                    detailFaceBlocked
                      ? `Detail faces: ${detailFaceTitle}`
                      : undefined
                  "
                  @click.stop="detailFaceBlocked || toggleFacePick()"
                >
                  Detail faces
                </AppButton>
              </div>
              <!-- On a skin-detail result, Detail face runs on its original and draws the skin detail again on
                   each output, so the new face gets its freckles and moles back. -->
              <label
                v-if="resultSkin && Object.keys(resultSkin.people).length"
                class="lightbox-then"
                data-testid="lightbox-then"
              >
                <input v-model="thenOn" type="checkbox" data-testid="lightbox-then-on" />
                Detail faces: then apply the skin detail again
              </label>
            </div>
          </template>
          <!-- Skin: the person's set on this picture, and the body freckles. -->
          <template #skin>
              <SkinDetailSection
                v-if="image?.id"
                :picture="image"
                :paint="paint"
                :foot="skinFoot"
                :faces-key="faceBboxes.map((f) => `${f.id}:${f.character_id ?? ''}`).join()"
                @name-faces="nameFacesFromSkinDetail"
                @run-plugin="(request) => emit('run-plugin', request)"
                @preview="skinPreview = $event"
                @preview-busy="skinPreviewBusy = $event"
              />
          </template>
        </LightboxEditPanel>
        <!-- Skin's Apply, put here by SkinDetailSection: under the tab's scroll area, so it is always on screen. -->
        <div
          v-if="editTabAvailable && editWhat === 'skin'"
          v-show="sidebarTab === 'edit'"
          ref="skinFoot"
          class="lightbox-skin-foot"
        ></div>
      </AppInspector>
    </div>

    <!-- New person from a face row (#645). Lightbox-hosted: the flow's state
         (the target face, the select to return focus to) is lightbox-local, and
         living inside the `v-if="open"` root means it cannot outlive the
         lightbox. `v-dialog` teleports the dialog itself to <body>, so nesting
         here costs no layout or stacking context. -->
    <CharacterEditor
      :open="createPersonOpen"
      :character="createPersonCharacter"
      :projects="createPersonProjects"
      @close="handleCreatePersonClose"
      @saved="handleCreatePersonSaved"
    />
    <LightboxSaveAsDialog
      v-if="fallbackSaveDialog.open"
      :open="fallbackSaveDialog.open"
      :suggested-name="fallbackSaveDialog.suggestedName"
      :original-extension="fallbackSaveDialog.originalExtension"
      :media-noun="fallbackSaveDialog.mediaNoun"
      @close="closeFallbackSaveDialog"
      @save="confirmFallbackSaveDialog"
    />
  </div>
  </Teleport>
</template>

<script setup>
import { withRef } from "../../utils/withRef.js";
import {
  onMounted,
  onUnmounted,
  ref,
  shallowRef,
  computed,
  nextTick,
  toRaw,
  toRefs,
  watch,
} from "vue";
import { useWheelZoom } from "../../composables/useWheelZoom";
import { useImageWindow } from "../../composables/useImageWindow";
import {
  TEXT_TAB,
  usePictureText,
  wordBoxRect,
  wordLayerStyle,
} from "../../composables/usePictureText";
import {
  isSupportedVideoFile,
  getLightboxFormat,
  buildMediaUrl,
  MediaFormat,
  mediaMimeType,
  safeDownloadName,
  setInternalDragPayload,
  dedupeDetections,
  displayedAspectRatio,
} from "../../utils/media.js";
import {
  API_BASE_URL,
  appendShareToken,
  isReadOnly,
} from "../../utils/apiClient";
import {
  getPictureMetadata,
  listPictureFaces,
  listPicturesByIds,
  listPictureDetections,
  addPictureFace,
  downloadPicture,
  rotatePictures,
  pictureStoryboardUrl,
  pictureThumbnailUrl,
  pictureVideoCopyUrl,
  fetchWaveform,
  fetchVideoCopyStatus,
  requestVideoCopy,
  getThumbnails,
} from "../../api/pictures";
import {
  listCharacters,
  getCharacterName,
  addCharacterFacesByFaceId,
} from "../../api/characters";
import {
  createStack,
  getStack,
  listStackPictures,
  setStackMemberPosition,
} from "../../api/stacks";
import { getPictureRecipe } from "../../api/comfyui";
import { getSkinDetailOriginal, getSkinDetailVersions } from "../../api/skinDetail";
import { versionNames } from "../../utils/skinDetail";
import { recipeForPanel } from "../../utils/pictureRecipe.js";
import { listProjects } from "../../api/projects";
import { useGenStackPrefsStore } from "../../stores/useGenStackPrefsStore";
import { useLockedSetsStore } from "../../stores/useLockedSetsStore";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useUpscaleStore } from "../../stores/useUpscaleStore";
import { useRunDialogStore } from "../../stores/useRunDialogStore";
import { useOperationStore } from "../../stores/useOperationStore";
import { useProjectStore } from "../../stores/useProjectStore";
import { useSearchStore } from "../../stores/useSearchStore";
import { useSidebarStore } from "../../stores/useSidebarStore";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";
import { useEntityListsStore } from "../../stores/useEntityListsStore";
import {
  normalizeWheelDelta,
  ZOOM_EXIT_GESTURE_GAP_MS,
  shareInside,
  visiblePart,
  ZOOM_MAX_SCALE,
} from "../../utils/zoomMath";
import { nextFreeCharacterName } from "../../utils/characterCreateFlow.js";
import {
  bareDigit,
  bareLetter,
  letterFromEvent,
} from "../../utils/shortcutKeys";
import { isImeKey } from "../../utils/keyboard";
import { onMenuKeydown } from "../../utils/menuKeyboard.js";
import AddToEntityControl from "../widgets/AddToEntityControl.vue";
import AppBarButton from "../widgets/AppBarButton.vue";
import AppButton from "../widgets/AppButton.vue";
import AppInspector from "../widgets/AppInspector.vue";
import InspectorEdgeTab from "../widgets/InspectorEdgeTab.vue";
import CharacterEditor from "../editors/CharacterEditor.vue";
import LightboxDescriptionPanel from "./LightboxDescriptionPanel.vue";
import LightboxFilmstrip from "./LightboxFilmstrip.vue";
import LightboxVersionTrays from "./LightboxVersionTrays.vue";
import LightboxRecipePanel from "./LightboxRecipePanel.vue";
import LightboxEditPanel from "./LightboxEditPanel.vue";
import PaintLayer from "./PaintLayer.vue";
import SkinDetailSection from "../skinDetail/SkinDetailSection.vue";
import PaintOptionsBar from "./PaintOptionsBar.vue";
import { useFacePick } from "../../composables/useFacePick";
import { isApplePlatform } from "../../utils/shortcutHints";
import TbGlobalActions from "../panels/TbGlobalActions.vue";
import TbOverflowMenu from "../panels/TbOverflowMenu.vue";
import {
  MODE_TOOLS,
  PAINT_TOOLS,
  SIZED_TOOLS,
  extendSidesAt,
  usePaintSelection,
} from "../../composables/usePaintSelection";
import { cropFramings } from "../../utils/cropFramings";
import LightboxActionReceipt from "../widgets/LightboxActionReceipt.vue";
import LightboxZoomMap from "../widgets/LightboxZoomMap.vue";
import LightboxSaveAsDialog from "../widgets/LightboxSaveAsDialog.vue";
import PluginParametersUI from "../widgets/PluginParametersUI.vue";
import RailPicture from "../panels/RailPicture.vue";
import Segmented from "../widgets/Segmented.vue";
import VideoStoryboard from "../widgets/VideoStoryboard.vue";
import { isDescriptionSentinel } from "../../utils/descriptions";
import { videoCopyNotice } from "../../utils/videoCopy";
import { FAVOURITE_KEY } from "../../stores/useFavouritesStore";
import Tooltip from "../widgets/Tooltip.vue";
import ViewBackButton from "../widgets/ViewBackButton.vue";
import {
  applyStackBadgeTint,
  arraysEqualByString,
  faceBoxColor,
  getStackColor,
  getStackColorIndexFromId,
  getStackHue,
  toggleScore,
} from "../../utils/utils.js";
import {
  focusedControlOwnsKey,
  hasNativeCopyContext,
  isEditableElement,
  isTypingTarget,
  LIGHTBOX_HOST_ID,
  cssDurationMs,
} from "../../utils/dom.js";
import { COMPARE_NOTES, compareBlockReason } from "../../utils/compare";
import {
  getPictureStackId,
  getStackPositionValue,
  moveStackMemberInOrder,
  rawRows,
  sortStackMembers,
} from "../../utils/stack.js";
import { dedupeTagList, getTagList } from "../../utils/tags.js";
import {
  ROTATE_CCW,
  ROTATE_CW,
  ROTATE_OP_TYPE,
  canRotateInPlace,
  rotateBlockReason,
  rotateSkipNote,
} from "../../utils/rotate.js";
import { errorDetail } from "../../utils/apiError";
import { COVER_OUTLINE } from "../../utils/iconPaths";

/** The dotted op type the backend records for a move to the Scrapheap, so the receipt note can match it. */
const SCRAPHEAP_MOVE_OP_TYPE = "pictures.scrapheap.move";

// Failures report through the notice surface instead of a blocking native
// alert() (docs/design/notice-surface.md §1).
const noticeStore = useNoticeStore();
const runDialogStore = useRunDialogStore();
// Undo/redo is the same stack the grid uses; only the narration differs here
// (LightboxActionReceipt, in the lightbox's own dark chrome).
const operationStore = useOperationStore();
const receiptRef = ref(null);
const fallbackSaveDialog = ref({
  open: false,
  suggestedName: "",
  originalExtension: "",
  mediaNoun: "picture",
});
let fallbackSaveResolver = null;

function closeFallbackSaveDialog() {
  fallbackSaveDialog.value = { ...fallbackSaveDialog.value, open: false };
  const resolve = fallbackSaveResolver;
  fallbackSaveResolver = null;
  resolve?.(null);
}

function confirmFallbackSaveDialog(filename) {
  fallbackSaveDialog.value = { ...fallbackSaveDialog.value, open: false };
  const resolve = fallbackSaveResolver;
  fallbackSaveResolver = null;
  resolve?.(filename);
}

function requestFallbackSaveFilename(info) {
  closeFallbackSaveDialog();
  fallbackSaveDialog.value = {
    open: true,
    suggestedName: info.filename,
    // Keep the suffix the user already recognises from the original filename.
    // The stored media format can be an equivalent alias (jpg vs jpeg), but
    // Save As should never rewrite the visible default name behind their back.
    originalExtension: MediaFormat(info.filename) || info.format,
    mediaNoun: info.noun,
  };
  return new Promise((resolve) => {
    fallbackSaveResolver = resolve;
  });
}
/** A receipt is on screen: the two bottom-centre hints stand down while it is. */
const hasReceipt = computed(() => Boolean(operationStore.receipt));

const props = defineProps({
  open: { type: Boolean, default: false },
  initialImageId: { type: [String, Number, null], default: null },
  initialExpandedStackIds: { type: Array, default: () => [] },
  allImages: { type: Array, default: () => [] },
  backendUrl: { type: String, default: () => API_BASE_URL },
  tagUpdate: { type: Object, default: () => ({}) },
  descriptionUpdate: { type: Object, default: () => ({}) },
  smartScoreUpdate: { type: Object, default: () => ({}) },
  detectionUpdate: { type: Object, default: () => ({}) },
  // Signals the OCR text of the named pictures changed (`ocr_text`).
  textUpdate: { type: Object, default: () => ({}) },
  // Signals the named pictures were turned (`orientation`) - a rotate, or the
  // undo/redo of one, from this tab or another.
  orientationUpdate: { type: Object, default: () => ({}) },
  // Signals the named pictures' pixels were rewritten or moved (`pixels`, `file_path`).
  pixelsUpdate: { type: Object, default: () => ({}) },
  // Signals a "Detect faces again" landed for the named pictures (`faces`).
  facesUpdate: { type: Object, default: () => ({}) },
  // Signals pictures were stacked, merged or unstacked in another tab or
  // window (`stack_id`).
  stackUpdate: { type: Object, default: () => ({}) },
  // Signals the named pictures were rated or hearted, or that was undone, in
  // any tab or window.
  ratingUpdate: { type: Object, default: () => ({}) },
  // Signals the live stream reopened, so any of the signals above may have
  // been missed.
  resync: { type: Object, default: () => ({}) },
  showStacks: { type: Boolean, default: true },
  // False when the grid lists every stack member on its own, as the Scrapheap
  // and the Random sort do (#3822). The filmstrip then shows every member too.
  foldsStacks: { type: Boolean, default: true },
  // The grid's own stack colour for a picture, so a stack wears the same hue
  // here as in the grid. The grid numbers stacks by where they appear on it,
  // which the lightbox cannot work out alone.
  stackColorFor: { type: Function, default: null },
  showProblemIcon: { type: Boolean, default: true },
  // False from the Scrapheap, which shows no heart: click and H both go inert.
  favouritable: { type: Boolean, default: true },
  // The Scrapheap, where the filmstrip menu's Delete is Delete forever.
  inScrapheap: { type: Boolean, default: false },
  availablePlugins: { type: Array, default: () => [] },
  comfyuiProgress: { type: Object, default: null },
  comfyuiProgressPercent: { type: Number, default: 0 },
  pluginProgress: { type: Object, default: null },
  pluginProgressPercent: { type: Number, default: 0 },
  comfyuiConfigured: { type: Boolean, default: false },
  // A guest's own ratings by picture id, newer than the rows' (see shownScore).
  guestScores: { type: Map, default: () => new Map() },
  // The grid's *Edit…* (`{pictureIds}`, a new object per gesture): open on
  // the Edit tab, with *Apply to* offering every picture named.
  editRequest: { type: Object, default: null },
  // The grid's *Compare* (`{beforeId, afterId}`, a new object per gesture):
  // the first picture laid over the second, which the lightbox opens on.
  compareRequest: { type: Object, default: null },
  // The view the picture was opened from ("All Pictures", a set's name): the
  // toolbar's way back names where it goes.
  viewLabel: { type: String, default: "Back" },
  // False in the detached Lightbox window (#3331): a window on another screen
  // is not an overlay, so Escape, a click on the dark area and a middle click
  // leave it up. The back button still closes it.
  dismissable: { type: Boolean, default: true },
});

const {
  open,
  initialImageId,
  initialExpandedStackIds,
  allImages,
  backendUrl,
  tagUpdate,
  descriptionUpdate,
  smartScoreUpdate,
  detectionUpdate,
  textUpdate,
  orientationUpdate,
  pixelsUpdate,
  facesUpdate,
  stackUpdate,
  ratingUpdate,
  resync,
  showStacks,
  showProblemIcon,
  availablePlugins,
  comfyuiProgress,
  comfyuiProgressPercent,
  pluginProgress,
  pluginProgressPercent,
  comfyuiConfigured,
  guestScores,
  editRequest,
  compareRequest,
} = toRefs(props);

const image = ref(null);
const searchStore = useSearchStore();
// Text in the picture (#1197). The sidebar's Text tab and the word boxes over
// the picture share its tab and selection.
const pictureText = usePictureText({
  // Null while closed, so reopening lands afresh (the search may have moved).
  pictureId: computed(() => (open.value ? (image.value?.id ?? null) : null)),
  getSearchQuery: () => searchStore.searchQuery || "",
});
// Hidden while a "Read again" runs: the old boxes are about to be replaced.
const showTextBoxes = computed(
  () =>
    pictureText.activeTab.value === TEXT_TAB &&
    !pictureText.readAgainBusy.value &&
    lightboxReady.value,
);
const selectedWordSet = computed(
  () => new Set(pictureText.selectedWords.value),
);
// Grouping (project/set) membership is stack-atomic: a single stack member shown
// in the lightbox cannot have its membership changed individually - the user must
// unstack first. Whole-stack edits happen from the collapsed grid tile.
const stackGroupingLockReason = computed(() => {
  if (!image.value) return null;
  const count = Number(image.value.stackCount ?? image.value.stack_count ?? 0);
  return count > 1
    ? "Unstack first to change the project or set of an individual stack picture."
    : null;
});
const addToSetControlRef = ref(null);
const entityListsStore = useEntityListsStore();
const lastSetHint = computed(() => {
  const name = entityListsStore.lastUsedSet?.name;
  return name ? `G adds to ${name}` : "";
});
// Info is the grid rail's one-picture view (`RailPicture`): T, Ctrl+V and the
// faces panel's focus reach into it.
const railPictureRef = ref(null);
const isAddingTag = computed(() => Boolean(railPictureRef.value?.tagsEditing));

/**
 * A tag gesture in Info landed: re-read the picture's tags and smart score,
 * and tell the grid. A reset only queues the tagger, whose own signal re-reads.
 */
function onTagsApplied(change) {
  if (change?.action === "reset") return;
  // The pictures that changed, not the one on screen: a write can land after
  // the reader has stepped on.
  for (const id of change?.pictureIds ?? []) {
    if (String(id) === String(image.value?.id)) {
      void fetchLightboxMetadata(image.value.id);
    }
    emit("lightbox-change", {
      imageId: id,
      fields: { tags: true, smartScore: true },
    });
  }
}
// The pane stands where the right rail stands (#2163) but keeps its own open
// flag, default open: a reader who keeps the grid's stats rail shut still
// wants a picture's details beside it. A shortcut that needs the pane (T, the
// grid's *Edit…*) opens it for the moment (`openSidebar`), without persisting
// the reader's choice; S and the toolbar toggle persist it.
const sidebarStore = useSidebarStore();
const sidebarOpen = computed(() => sidebarStore.lightboxRailOpen);
// In full screen the inspector is gone until asked for (I, or the edge tab),
// and asking does not touch the rail's own remembered flag. (Full screen
// itself is set up with the chrome below.)
const fullscreen = ref(false);
const fullscreenInspector = ref(false);
const inspectorShown = computed(() =>
  fullscreen.value ? fullscreenInspector.value : sidebarOpen.value,
);
function openSidebar() {
  if (fullscreen.value) fullscreenInspector.value = true;
  else sidebarStore.lightboxRailOpen = true;
}

// ── Info | Recipe (#1313) ──────────────────────────────────────────────────
//
// The v1.12 design puts the sidebar's two subjects on the inspector's own tab
// band rather than stacking a Recipe section under Tags: Info is everything the
// pane showed before, Recipe is everything about how the picture was made.
//
// The choice is remembered as the lightbox walks the filmstrip: somebody
// reading recipes wants the next picture's recipe, not its description.
//
// **Never disabled - absent instead, on a picture that has no recipe at all.**
// A disabled tab is a dead control: a disabled button fires no pointer events,
// so the tooltip explaining why would never open for a mouse. The design gives
// an A1111 picture "the same Recipe tab" and it still gets one, because it HAS
// a recipe; a holiday photo has nothing behind the tab but a sentence saying
// so, and a tab whose only content is its own denial is not worth a tab.
const chosenSidebarTab = ref("info");
// Held across the read rather than cleared with the recipe: clearing it would
// take the tab away for the length of one file read on every filmstrip step
// and put it back, under the reader's cursor.
const recipeTabShown = ref(false);
// ── Edit (#1381) ───────────────────────────────────────────────────────────
//
// Offered whenever the session may write, whether or not the picture has a
// recipe: a holiday photo gets Edit too. It holds the picture's Quick changes
// (rotate, crop, filters) as well as the edit workflows, so a machine without
// a ComfyUI gets the tab with only those. Absent rather than disabled when it
// cannot be used, by the Recipe tab's rule, and absent on a video (the
// design's answer: no edit workflow takes one yet).
//
// The PANEL hangs off `editTabAvailable` alone, so stepping over a video hides
// the tab without unmounting the typed instruction or a run in flight.
const editTabAvailable = computed(() => !isReadOnly.value);
const editTabShown = computed(
  () =>
    editTabAvailable.value &&
    !!image.value?.id &&
    !isSupportedVideoFile(getLightboxFormat(image.value)),
);
// Why rotate, Upscale… and Filters… are greyed while the Edit tab holds a
// selection: it marks where a Run edit goes, and none of those reads it.
const SELECTION_BLOCKS_REASON = "Clear the selection first";
// Upscale… on this picture (#1868): where the Edit tab can run, a picture.
const upscale = useUpscaleStore();
const canUpscaleCurrent = computed(
  () => editTabShown.value && comfyuiConfigured.value,
);
const upscaleTitle = computed(() => {
  if (paint.hasSelection.value) return SELECTION_BLOCKS_REASON;
  // Before the shelf is read the model is not known: the verb alone.
  if (upscale.models === null) return "Upscale…";
  const how = upscale.model?.name || "a Lanczos resize";
  return `Upscale ${upscale.factor}× with ${how}`;
});
// Whether a run the Edit tab started is still going. While that tab is on
// screen its own bar reports the run, so the lightbox's ComfyUI bar would be a
// second copy. A run from the grid's menus still gets the lightbox bar.
const editRunning = ref(false);
const editPanelRef = ref(null);
const editTabShowsRun = computed(
  () => editRunning.value && inspectorShown.value && sidebarTab.value === "edit",
);
// The reader's CHOICE is remembered even while the tab it names is gone, so
// stepping over a photo in a run of ComfyUI pictures does not silently move
// them to Info for the rest of the walk.
const sidebarTab = computed({
  get: () => {
    const chosen = chosenSidebarTab.value;
    if (chosen === "recipe" && !recipeTabShown.value) return "info";
    if (chosen === "edit" && !editTabShown.value) return "info";
    return chosen;
  },
  set: (value) => {
    chosenSidebarTab.value = value;
  },
});
// Empty, not one tab: a lone Info button would be a control with nothing to
// switch to - a dead tab by another name, which is the thing hiding Recipe was
// meant to avoid. The band itself stays, for the rating at its end.
const sidebarTabs = computed(() => {
  const tabs = [
    { value: "info", label: "Info", icon: "mdi-information-outline" },
  ];
  if (recipeTabShown.value) {
    tabs.push({ value: "recipe", label: "Recipe", icon: "mdi-bookmark-outline" });
  }
  if (editTabShown.value) {
    // Not `mdi-sitemap-outline`: that is the app's workflow glyph and read as
    // "Workflows". The canvas's Edit chip wears the same one.
    tabs.push({ value: "edit", label: "Edit", icon: "mdi-image-edit-outline" });
  }
  return tabs.length > 1 ? tabs : [];
});

// **The band taking focus with it when it goes.** Arrow keys are a window
// listener, so a reader can step the filmstrip with focus sitting on a tab
// button; the next picture having no recipe then unmounts the button under
// them and focus falls to `document.body`, where the ring is gone and the
// shortcuts that check for an editable target keep working - so nothing says
// it happened. It catches Info as well as Recipe, which means a reader who
// never opened Recipe loses focus the same way. The canvas is where the
// receipt's Escape path already sends it.
// Edit coming and going removes tab buttons the same way, so the rule is on the
// band as a whole: whenever the tab set changes and the focused tab button did
// not survive it.
watch(
  () => sidebarTabs.value.map((tab) => tab.value).join(","),
  () => {
    const active = document.activeElement;
    if (!active || !active.closest?.(".inspector-tabs")) return;
    nextTick(() => {
      if (!active.isConnected) lightboxCanvasRef.value?.focus?.();
    });
  },
);

const chromeHidden = ref(false);
const chromeRevealTimestamp = ref(0);

// ── Full screen (F) ────────────────────────────────────────────────────────
//
// The real one (the Fullscreen API, which Electron turns into the window's own
// full screen): the title bar and the sidebar go (App.css, keyed on
// FULLSCREEN_CLASS), and so do the toolbar, the filmstrip and the inspector.
// Pointing at the top 48px brings the toolbar down, ending in a labelled way
// out; pointing at the right 48px brings out the edge tab, and I or the edge
// tab brings the inspector back. Esc leaves full screen
// before it leaves the lightbox. Space still hides the chrome in a window.
const FULLSCREEN_CLASS = "lightbox-fullscreen";
const FULLSCREEN_EDGE_PX = 48;
const FULLSCREEN_BAR_LINGER_MS = 1000;
const FULLSCREEN_TAP_BAR_MS = 3000;
const FULLSCREEN_NOTICE_MS = 3000;
const FULLSCREEN_IDLE_MS = 2000;
const fullscreenBarShown = ref(false);
const fullscreenNotice = ref(false);
// The pointer has rested: the stage's arrows and the cursor fade.
const fullscreenIdle = ref(false);
// Bumped as the pointer arrives at the right edge: the edge tab shows on it.
const edgeTabNudge = ref(0);
let pointerAtRightEdge = false;
// The notice is said once a visit.
let fullscreenNoticeSaid = false;
let fullscreenBarTimer = null;
let fullscreenNoticeTimer = null;
let fullscreenIdleTimer = null;

/** The document's own full screen, never a video's (its controls have one). */
function documentIsFullscreen() {
  return document.fullscreenElement === document.documentElement;
}

async function toggleFullscreen() {
  try {
    if (documentIsFullscreen()) await document.exitFullscreen();
    else await document.documentElement.requestFullscreen();
  } catch (error) {
    console.warn(
      `Lightbox full screen could not be ${documentIsFullscreen() ? "left" : "entered"}:`,
      error,
    );
  }
}

function leaveFullscreen() {
  if (!documentIsFullscreen()) return;
  document.exitFullscreen().catch((error) => {
    console.warn("Lightbox full screen could not be left on close:", error);
  });
}

function onFullscreenChange() {
  const on = documentIsFullscreen() && open.value;
  fullscreen.value = on;
  document.documentElement.classList.toggle(FULLSCREEN_CLASS, on);
  fullscreenInspector.value = false;
  pointerAtRightEdge = false;
  hideFullscreenBar();
  clearTimeout(fullscreenNoticeTimer);
  fullscreenNotice.value = false;
  if (on && !fullscreenNoticeSaid) {
    fullscreenNoticeSaid = true;
    fullscreenNotice.value = true;
    fullscreenNoticeTimer = setTimeout(() => {
      fullscreenNotice.value = false;
    }, FULLSCREEN_NOTICE_MS);
  }
  noteFullscreenActivity();
}

/** A menu opened from the bar (Set, Project, the ⋯) keeps it down. */
function barMenuOpen() {
  return !!document.querySelector(
    ".v-overlay--active.v-menu, .lightbox-topbar .ate.open, .lightbox-topbar .tbo-panel",
  );
}

function scheduleFullscreenBarHide(ms) {
  clearTimeout(fullscreenBarTimer);
  fullscreenBarTimer = setTimeout(() => {
    fullscreenBarTimer = null;
    if (barMenuOpen()) scheduleFullscreenBarHide(ms);
    else fullscreenBarShown.value = false;
  }, ms);
}

function hideFullscreenBar() {
  clearTimeout(fullscreenBarTimer);
  fullscreenBarTimer = null;
  fullscreenBarShown.value = false;
}

/** The bar comes down while the pointer is at the top edge or on the bar, and
 * leaves a second after it goes. */
function noteFullscreenPointer(event) {
  if (!fullscreen.value) return;
  noteFullscreenActivity();
  const atTop =
    event.clientY <= FULLSCREEN_EDGE_PX ||
    !!event.target?.closest?.(".lightbox-topbar");
  if (atTop) {
    clearTimeout(fullscreenBarTimer);
    fullscreenBarTimer = null;
    fullscreenBarShown.value = true;
  } else if (fullscreenBarShown.value && !fullscreenBarTimer) {
    scheduleFullscreenBarHide(FULLSCREEN_BAR_LINGER_MS);
  }
  // Tracked only while the tab is up for it, so closing the inspector with the
  // pointer in the zone still counts as an arrival on the next move.
  const atRight =
    edgeTabShown.value &&
    event.clientX >= window.innerWidth - FULLSCREEN_EDGE_PX;
  if (atRight && !pointerAtRightEdge) edgeTabNudge.value += 1;
  pointerAtRightEdge = atRight;
}

function noteFullscreenActivity() {
  clearTimeout(fullscreenIdleTimer);
  fullscreenIdle.value = false;
  if (!fullscreen.value) return;
  fullscreenIdleTimer = setTimeout(() => {
    fullscreenIdle.value = true;
  }, FULLSCREEN_IDLE_MS);
}

watch(open, (isOpen) => {
  if (isOpen) {
    fullscreenNoticeSaid = false;
    return;
  }
  leaveFullscreen();
  namingFaces.value = false;
});
// The zoom family's shared core (Compare's model, adopted here): continuous
// cursor-anchored wheel zoom, basis 1 = actual pixels, entry at fit, snap
// stops at fit and 100%. The floor policy is `rest`: the lightbox is a
// DESTINATION, not a layer - wheeling out clamps hard at fit with no exit and
// no hysteresis (Escape/backdrop remain the exits; ZOOM_EXIT_RESISTANCE stays
// Compare-only). Pan transport stays the translate+scale transform on
// `.lightbox-media`, which the face-bbox overlays, draw-mode rectangle, and
// video ride on.
const zoom = useWheelZoom({ floorPolicy: "rest" });
const zoomAnnouncement = zoom.announcement;
const isPanning = ref(false);
const lastPointer = ref({ x: 0, y: 0 });
const lightboxExpandedStackIds = ref(new Set());
// Stacks unfolded on the reader's behalf, to show a member reached without
// opening its stack (the stack chip's arrows, a member opened directly). They
// stay folded as far as ← and → go, and fold again once the reader leaves.
const lightboxAutoExpandedStackIds = new Set();
const lightboxExpandedStackMembers = ref(new Map());
const lightboxExpandedStackLoading = ref(new Set());
const lightboxStackSignatures = ref(new Map());
const lightboxStackReloadToken = ref(0);

// Frozen navigation backbone. The filmstrip and prev/next read membership from
// `allImages` (the grid's allGridImages). While the lightbox is open we snapshot
// that sequence so the user's own edits (e.g. removing the tag a filtered view
// is filtered on) and any background refetch can't drop the current picture or
// its neighbours out from under the navigation. The snapshot is captured on
// open and cleared on close; on close ImageGrid applies the deferred grid
// reconcile so the now-non-matching picture leaves the grid. The currently
// displayed card stays fresh independently: it lives in `image.value` and is
// updated by local edits / fetchLightboxMetadata, not by this snapshot.
const frozenAllImages = ref(null);
// Pending id → the picture on screen when this gesture began, for Undo.
const pendingDeletes = ref(new Map());
const deletePreview = ref(null);

// Membership source for everything that builds the navigation sequence. While
// open, read the frozen snapshot; otherwise read live `allImages`. Plain rows:
// every edit replaces a row or is held in `liveRatings`, and the sequence, its
// index and its layout each walk the whole library on every delete (#4156).
const lightboxImages = computed(() => rawRows(membershipImages()));

function membershipImages() {
  if (
    open.value &&
    Array.isArray(frozenAllImages.value) &&
    frozenAllImages.value.length
  ) {
    return frozenAllImages.value;
  }
  return liveImages();
}

// Opened before the grid had a row (a reload, and always the detached window),
// the snapshot stays empty and the live list is read instead. It is the grid's
// to write, so a rating changed here waits in this map: id → its new fields.
const liveRatings = ref(new Map());

function liveImages() {
  const list = Array.isArray(allImages.value) ? allImages.value : [];
  const ratings = liveRatings.value;
  if (!ratings.size) return list;
  return list.map((item) => {
    const changed = ratings.get(String(item?.id));
    return changed ? { ...item, ...changed } : item;
  });
}

function captureFrozenAllImages() {
  frozenAllImages.value = liveImages().slice();
}

const allImageById = computed(() => {
  const map = new Map();
  const list = lightboxImages.value;
  for (const item of list) {
    if (!item || item.id == null) continue;
    map.set(String(item.id), item);
  }
  return map;
});

const allImagesByStackId = computed(() => {
  const map = new Map();
  const list = lightboxImages.value;
  for (const item of list) {
    const stackId = getPictureStackId(item);
    if (!stackId || item?.id == null) continue;
    if (!map.has(stackId)) {
      map.set(stackId, []);
    }
    map.get(stackId).push(item);
  }
  for (const [stackId, members] of map.entries()) {
    map.set(stackId, sortStackMembers(members));
  }
  return map;
});

const allImageLeaderByStackId = computed(() => {
  const leaders = new Map();
  for (const [stackId, members] of allImagesByStackId.value.entries()) {
    const leader = members[0];
    if (leader?.id != null) {
      leaders.set(stackId, String(leader.id));
    }
  }
  return leaders;
});

function resetLightboxStackState() {
  lightboxExpandedStackIds.value = new Set();
  lightboxAutoExpandedStackIds.clear();
  lightboxExpandedStackMembers.value = new Map();
  lightboxExpandedStackLoading.value = new Set();
  lightboxStackSignatures.value = new Map();
  lightboxStackReloadToken.value += 1;
}

function applyInitialExpandedStackState() {
  lightboxAutoExpandedStackIds.clear();
  const raw = Array.isArray(initialExpandedStackIds.value)
    ? initialExpandedStackIds.value
    : [];
  const next = new Set(
    raw
      .map((id) => (id === null || id === undefined ? "" : String(id)))
      .filter(Boolean),
  );
  lightboxExpandedStackIds.value = next;
}

function setLightboxImageById(nextId) {
  if (nextId == null || nextId === "") {
    image.value = null;
    return;
  }
  const nextIdKey = String(nextId);
  if (pendingDeletes.value.has(nextIdKey)) return;
  const currentId = image.value?.id;
  const isSameImage =
    currentId !== null &&
    currentId !== undefined &&
    String(currentId) === nextIdKey;
  const targetFromAll = allImageById.value.get(nextIdKey);
  let target = targetFromAll
    ? targetFromAll
    : filmstripImageById.value.get(nextIdKey);
  if (!target && open.value) {
    // The picture did not exist when the lightbox opened, so it is in the live
    // grid list but not in the snapshot frozen on open - an in-app ComfyUI
    // i2i/upscale stacking its output next to the picture being viewed is the
    // case that reaches here (ImageGrid's `update:lightboxImageId` handler). The
    // freeze exists to stop a background refetch dropping the current picture
    // out of the navigation sequence, not to refuse an explicit move to a new
    // one, so re-capture it: the filmstrip and next/prev must agree with what
    // is on screen. Without this the move is a silent no-op and the lightbox
    // stays on the old picture.
    const live = (Array.isArray(allImages.value) ? allImages.value : []).find(
      (item) => item?.id != null && String(item.id) === nextIdKey,
    );
    if (live) {
      captureFrozenAllImages();
      target = live;
    }
  }
  if (target) {
    const existingTags = getTagList(image.value?.tags);
    const targetTags = getTagList(target.tags);
    const existingDescription = image.value?.description;
    const existingSmartScore = image.value?.smartScore;
    const existingScore = image.value?.score;
    const existingFavourite = image.value?.favourite;
    // Captured beside the three above rather than read inline below, which is
    // correct only while the whole literal is evaluated before the assignment:
    // split it - build `next` then patch it, hoist a branch - and an inline
    // `image.value?.orientation` silently reads the value it is overwriting and
    // the preservation becomes a no-op, which is #1419 again.
    const existingOrientation = image.value?.orientation;
    const existingPixelSha = image.value?.pixel_sha;
    const existingDuration = image.value?.duration_seconds;
    image.value = {
      ...target,
      // Preserve the existing description when re-setting the same image from filmstrip
      // data, which may only carry partial fields (no description). The full description
      // is loaded separately by fetchLightboxMetadata and must not be overwritten here.
      // A known empty one (null) too: no read follows a re-resolve, and a missing
      // description is unknown, which the panel will not let anyone edit.
      ...(isSameImage && existingDescription !== undefined
        ? { description: existingDescription }
        : {}),
      // Preserve smartScore fetched by fetchLightboxMetadata - grid images don't carry it.
      ...(isSameImage && existingSmartScore != null
        ? { smartScore: existingSmartScore }
        : {}),
      // A video's length, which the storyboard seeks by, is only in the
      // metadata read too, and that read does not run again for the same id.
      ...(isSameImage && existingDuration != null
        ? { duration_seconds: existingDuration }
        : {}),
      // Preserve the locally-edited score. `target` here is the frozen navigation
      // snapshot captured on open; the score/heart write-back watcher keeps it
      // in step, but only once the edit's own reactive flush has run. Re-applying it
      // for the same image would clobber an optimistic rating change (a 0 toggle is a
      // valid edit, hence the != null guard rather than a truthiness check).
      ...(isSameImage && existingScore != null ? { score: existingScore } : {}),
      // The heart likewise: toggling it replaces the grid's array, which lands
      // here with the snapshot's old value.
      ...(isSameImage && existingFavourite != null
        ? { favourite: existingFavourite }
        : {}),
      // Preserve the file's bytes for the same reason. A rotate's metadata read
      // moved them, and `target` may be a row that read never reached (an
      // expanded stack member from the filmstrip); re-applying its old
      // orientation puts the pre-rotate `?v=` back on the <img>.
      //
      // `target` is usually the sequence FROZEN when the lightbox opened, and
      // this runs on every replacement of the `allImages` array - which is what
      // `ImageGrid.applyRotatedCards` does right after a rotate. So the same
      // clobber undid a turn that arrived over the socket: an undo turned the
      // picture back and the grid's own repaint turned it forward again a
      // moment later (#1419). Reading the snapshot rather than the array it is
      // handed, it did that even for a correctly-rotated new record.
      ...(isSameImage && existingOrientation != null
        ? { orientation: existingOrientation }
        : {}),
      ...(isSameImage && existingPixelSha != null
        ? { pixel_sha: existingPixelSha }
        : {}),
      tags: dedupeTagList(
        isSameImage ? (existingTags.length ? existingTags : targetTags) : [],
      ),
    };
  } else {
    if (!image.value) {
      image.value = { id: nextId, tags: [] };
    }
    return;
  }
  // Tag state reset is handled by RailTags' picture-id watcher.
}

/** Puts a picture read by id into the sequence, after *anchorId*, so next/prev and the filmstrip can reach it. */
function slotRowIn(row, anchorId) {
  const list = lightboxImages.value.slice();
  if (list.some((item) => String(item?.id) === String(row.id))) return;
  const at = list.findIndex((item) => String(item?.id) === String(anchorId));
  list.splice(at === -1 ? list.length : at + 1, 0, row);
  frozenAllImages.value = list;
  // The stack grew by this read, not by a restructure seen on the grid:
  // re-record its signature, or the next grid repaint reads the change as
  // one and sends the reader back to the leader.
  const stackId = getPictureStackId(row);
  if (stackId && lightboxStackSignatures.value.has(stackId)) {
    const next = new Map(lightboxStackSignatures.value);
    next.set(stackId, getLightboxStackSignature(stackId));
    lightboxStackSignatures.value = next;
  }
}

/**
 * The Edit tab's *Show it*: move to the picture its run made. The grid defers
 * `picture_imported` inserts while the lightbox is open (§9.1), so the result
 * is usually in neither the frozen snapshot nor the live list, and a plain
 * `initialImageId` move found nothing and did nothing. Its grid row is read by
 * id and slotted in after the picture the run started from, so next/prev and
 * the filmstrip agree with what is on screen; the move tells the grid, so
 * the URL follows. Its stack is re-read too, so every member's count and place
 * match what the run left (the stack chip hides while they disagree). A run's own result comes through here too (`showRunResult`),
 * which first checks the reader is still on the picture it was made from.
 */
async function showEditResult(id, sourceId) {
  const idKey = String(id);
  const fromId = image.value?.id;
  if (!open.value || idKey === "") return;
  // Stepping from the original: it is the before side of the compare.
  const beforeSrc =
    String(fromId) === String(sourceId) ? fullImageSrc.value : "";
  if (!allImageById.value.has(idKey) && !filmstripImageById.value.has(idKey)) {
    let row = null;
    try {
      const rows = await listPicturesByIds([idKey], { fields: "grid" });
      row = Array.isArray(rows) ? rows[0] : null;
    } catch (err) {
      console.warn(`Could not read edited picture ${idKey} to show it:`, err);
    }
    // Overtaken: the lightbox closed or the reader moved on meanwhile.
    if (!open.value || image.value?.id !== fromId) return;
    if (!row) {
      noticeStore.error("Couldn't open the edited picture. Try again.", {
        key: "edit-show-result",
      });
      return;
    }
    slotRowIn(row, sourceId ?? fromId);
  }
  setLightboxImageById(idKey);
  void ensureLightboxFilmstripForImage();
  // Stacking the result moved the rest of its stack too: the picture it was
  // made from into a new stack, or every member to a new count and place.
  // The snapshot still holds those rows as they were, and the stack chip
  // stays hidden while its count and the members it finds disagree. Re-read
  // the stack and place every member, as for a stack change from elsewhere.
  // Always: a row already in the snapshot may predate the stacking.
  void placeStackChangeFromElsewhere([idKey]);
  if (beforeSrc) {
    openCompare({ resultId: idKey, beforeSrc, beforeId: String(sourceId) });
  }
}

/**
 * A run started from the grid has landed a newer member in the stack of the
 * picture it was made from (`useGridComfyuiRuns`): go to it as *Show it*
 * does, unless the reader has since moved off that picture and its stack.
 * Decided here because only the lightbox knows what is on screen.
 */
function showRunResult(id, sourceId, stackId) {
  const shown = image.value;
  if (!open.value || shown?.id == null) return;
  const onSource = String(shown.id) === String(sourceId);
  const inItsStack =
    stackId != null && String(getPictureStackId(shown) ?? "") === String(stackId);
  if (onSource || inItsStack) return showEditResult(id, sourceId);
}

const emit = defineEmits([
  "close",
  "apply-score",
  "apply-favourite",
  "set-guest-score",
  "update-description",
  "lightbox-change",
  "added-to-set",
  "set-project",
  "run-plugin",
  "request-context-menu",
  "character-created",
  // The Recipe tab's "Run…" (#1407). The Run popup is mounted in App.vue, so
  // the lightbox asks for it rather than hosting a second one.
  "run-recipe",
  "use-as-input",
  // The picture on screen changed by the lightbox's own move (a step, the
  // Edit tab's *Show it* #1381), so the grid moves `?overlay=` with it.
  "show-picture",
  "edit-more-options",
  // Delete / Backspace on the picture on screen (#2346).
  "delete-picture",
  // The empty Segmentation boxes note's Segment: the grid owns the dialog.
  "segment",
]);

const descriptionPanelRef = ref(null);
const isDescriptionEditing = computed(
  () => descriptionPanelRef.value?.isEditingDescription ?? false,
);
const addToSetControlKey = ref(0);
const pluginMenuOpen = ref(false);
const starMenuOpen = ref(false);
let menuWasOpenOnPointerDown = false;
// A double-click in the grid opens the lightbox on its first click, so its
// second press lands here with a click count of 2: it would zoom (dblclick),
// hide the chrome or close on the backdrop. The first press after opening that
// already counts more than one click began outside, and is ignored. Every
// pointerdown clears the mark first: a cancelled pointerdown (pan, draw) sends
// no mousedown, so the mousedown alone would leave the mark stale.
let pressSeenSinceOpen = false;
let pressCarriedIn = false;
const lightboxSelectedPluginName = ref("");
const lightboxPluginParameters = ref({});

// Lock state for the currently displayed picture: drives the toolbar chip, the
// score/tags/description gating, and the panel lock notes.
const lockedSetsStore = useLockedSetsStore();
const userPrefsStore = useUserPrefsStore();
// The 2.0 checklist ticks a gesture when it is done for real (#2145).
const isCurrentLocked = computed(() =>
  lockedSetsStore.isLocked(image.value?.id),
);
const currentLockReason = computed(() =>
  lockedSetsStore.lockReason(image.value?.id),
);

// ── Tag copy and paste (#2139) ─────────────────────────────────────────────
// Ctrl+V writes only where the picture is editable: the same test the
// sidebar's own editing uses.
const tagsEditable = computed(
  () => !isReadOnly.value && !isCurrentLocked.value,
);

/**
 * Ctrl+V anywhere in the lightbox: paste the copied tags onto the open
 * picture. The Tags panel stays mounted while the sidebar is closed or on
 * another tab, so this works whatever has focus.
 */
function pasteClipboardToImage() {
  if (!tagsEditable.value) return;
  void railPictureRef.value?.pasteTags();
}

// ── Rotate in place ────────────────────────────────────────────────────────
// One click (or one `[` / `]`) is one 90° step, applied immediately.
//
// Presses are SERIALISED, never dropped. Two quick presses are a legitimate
// 180° and the second one has to land, so a busy flag is the wrong guard here -
// it would throw away exactly the gesture the design promises. Letting them run
// concurrently is not an option either: each request reads the file's current
// orientation and writes the next one, so two in flight over one picture race,
// and one of the turns is silently lost. A chain gives both properties.
let rotateQueue = Promise.resolve();
// How many byte-change metadata reads are in flight per picture id. A COUNT,
// not a set of ids: the lightbox's own rotate and the echo of that same rotate
// arriving over the socket can both be reading one picture at once, and with a
// bare set whichever finished first cleared the marker while the other was
// still out - dropping the cold-open unpin guard the later read was there to
// satisfy.
const rotateMetadataInFlightByImageId = new Map();

function isRotateMetadataInFlight(imageIdKey) {
  return (rotateMetadataInFlightByImageId.get(imageIdKey) || 0) > 0;
}

/** Why the rotate controls are greyed, or `null` when they are live. */
const rotateDisabledReason = computed(() =>
  image.value ? rotateBlockReason([image.value]) : null,
);
// A selection is drawn in fractions of the picture as it stands, so a turn
// would leave it over the wrong part. (`paint` is declared further down; this
// is only read once setup has run.)
const canRotateCurrent = computed(
  () =>
    !isReadOnly.value &&
    !isCurrentLocked.value &&
    !paint.hasSelection.value &&
    canRotateInPlace(image.value),
);

/**
 * The tooltip and the accessible name, which have to carry the refusal.
 *
 * A locked picture already has its own sentence (the toolbar chip states it),
 * so the lock wins over the format reason: naming the format when the real
 * blocker is a locked set would send the user off to convert a file that would
 * still be refused.
 */
function rotateTitle(side, shortcut) {
  if (isCurrentLocked.value) return currentLockReason.value;
  if (rotateDisabledReason.value) return rotateDisabledReason.value;
  if (paint.hasSelection.value) return SELECTION_BLOCKS_REASON;
  return `Rotate ${side} (${shortcut})`;
}
const rotateLeftTitle = computed(() => rotateTitle("left", "["));
const rotateRightTitle = computed(() => rotateTitle("right", "]"));

/**
 * Re-read everything a rewrite of one picture's bytes invalidates.
 *
 * Shared by the rotate made HERE and by the `orientationUpdate` signal that carries
 * one made anywhere else (an undo or redo, another tab), so the two can never
 * disagree about what a turn costs:
 *
 *   * **metadata**, always. `orientation` moves and `mediaVersion` rebuilds the
 *     `<img>`'s cache-buster; a rotate leaves the pixels exactly where they
 *     were, so the orientation is the ONLY thing that can tell the browser the
 *     file it decoded is now sideways. Counted in
 *     `rotateMetadataInFlightByImageId` for the duration, so a cold-opened card
 *     pinned at `orientation: null` unpins on the value this read brings back
 *     rather than keeping the URL it was pinned to;
 *   * the **face and detection boxes** and the **text**. The boxes are drawn in
 *     the file's own coordinate space, which the turn just redefined, and the
 *     server drops the text on a turn. Re-read rather than transformed here:
 *     whatever the server now reports is what every other surface draws.
 *
 * Both callers KNOW a turn happened rather than inferring one - `runRotate`
 * from the ids the server said it turned, the watcher from the event's
 * `orientation` field. An earlier version compared the orientation before and
 * after the metadata read instead, which was wrong three ways: the shared
 * `metadataRequestId` can discard that read (leaving the lightbox stale with
 * no retry), navigating away and back rebuilds `image.value` under it, and a
 * NULL orientation - every video, and any row the backfill has not reached -
 * read as "turned" and re-read everything for changes that turned nothing.
 *
 * @param {number|string} imageId - the picture that was turned.
 * @returns {Promise<void>} settles once the metadata read has landed.
 */
async function refreshAfterTurn(imageId) {
  const imageIdKey = String(imageId);
  rotateMetadataInFlightByImageId.set(
    imageIdKey,
    (rotateMetadataInFlightByImageId.get(imageIdKey) || 0) + 1,
  );
  try {
    await fetchLightboxMetadata(imageId);
  } finally {
    const left = (rotateMetadataInFlightByImageId.get(imageIdKey) || 1) - 1;
    if (left > 0) rotateMetadataInFlightByImageId.set(imageIdKey, left);
    else rotateMetadataInFlightByImageId.delete(imageIdKey);
  }
  if (String(image.value?.id) !== imageIdKey) return;
  fetchFaceBboxes(imageId);
  fetchDetections(imageId);
  pictureText.refresh();
}

/**
 * One 90° step on one picture, plus the three refreshes it owes.
 *
 * They travel three different paths, which is why this is not a one-liner:
 *
 *   * the **operation log**, so the receipt narrates the step and offers undo.
 *     Anything the server refused rides that same pill as a second sentence -
 *     a separate notice would be the half the user dismisses;
 *   * the **overlay's own record** - metadata, boxes and text, which
 *     {@link refreshAfterTurn} owns because a turn made elsewhere costs
 *     exactly the same reads;
 *   * the **grid card behind us**, whose thumbnail URL carries a version only the
 *     server can recompute. `lightbox-change` is the existing channel, and
 *     `fields.pixels` is what tells the grid this was a bitmap change rather
 *     than a metadata one.
 *
 * @param {number|string} imageId - captured when the gesture was made, not read
 *   at run time: the user may have navigated on while this waited its turn.
 * @param {string} direction - {@link ROTATE_CW} or {@link ROTATE_CCW}.
 * @returns {Promise<void>}
 */
async function runRotate(imageId, direction) {
  try {
    const result = await rotatePictures([imageId], direction);
    operationStore.noteNextReceipt(ROTATE_OP_TYPE, rotateSkipNote(result));
    operationStore.refresh();
    const rotated = Array.isArray(result?.rotated_picture_ids)
      ? result.rotated_picture_ids.map((id) => String(id))
      : [];
    // Nothing turned: the server refused this picture after all (a lock taken
    // between render and click, or a container the client gate misread). The
    // receipt already says so, so there is nothing left to refresh.
    if (!rotated.includes(String(imageId))) return;
    await refreshAfterTurn(imageId);
    emit("lightbox-change", { imageId, fields: { pixels: true } });
  } catch (e) {
    console.error(`Rotate ${direction} failed for picture ${imageId}`, e);
    noticeStore.error(`Couldn't rotate that picture. ${errorDetail(e)}`, {
      key: "rotate-picture",
    });
  }
}

/**
 * Take one rotate gesture, behind whatever is already in flight.
 *
 * @param {string} direction - {@link ROTATE_CW} or {@link ROTATE_CCW}.
 * @returns {Promise<void>} settles when THIS step has landed.
 */
function rotateCurrentImage(direction) {
  const imageId = image.value?.id;
  if (!imageId || !canRotateCurrent.value) return rotateQueue;
  rotateQueue = rotateQueue.then(() => runRotate(imageId, direction));
  return rotateQueue;
}

// Remembered "stack outputs with originals" prefs (persisted in localStorage).
const genStackPrefs = useGenStackPrefsStore();
const stackFilterOutputs = computed({
  get: () => genStackPrefs.stackFilterOutputs,
  set: (val) => genStackPrefs.setStackFilterOutputs(val),
});
const lightboxSelectionMedia = computed(() => {
  const format = image.value ? getLightboxFormat(image.value) : "";
  const hasVideos = format ? isSupportedVideoFile(format) : false;
  return {
    hasImages: !hasVideos,
    hasVideos,
  };
});

const lightboxPluginOptions = computed(() => {
  if (!Array.isArray(availablePlugins.value)) return [];
  const hasImages = lightboxSelectionMedia.value.hasImages;
  const hasVideos = lightboxSelectionMedia.value.hasVideos;
  return availablePlugins.value.filter((plugin) => {
    if (!plugin || !plugin.name) return false;
    const supportsImages = plugin.supports_images !== false;
    const supportsVideos = plugin.supports_videos === true;
    if (hasImages && !supportsImages) return false;
    if (hasVideos && !supportsVideos) return false;
    return true;
  });
});

const activeLightboxPluginSchema = computed(() => {
  if (!lightboxSelectedPluginName.value) return null;
  return (
    lightboxPluginOptions.value.find(
      (plugin) =>
        String(plugin.name) === String(lightboxSelectedPluginName.value),
    ) || null
  );
});


watch(open, (value) => {
  if (!value) {
    resetLightboxStackState();
    // Release the frozen navigation backbone so the next open re-snapshots the
    // current grid, and so closed-lightbox reads fall through to live allImages.
    frozenAllImages.value = null;
    liveRatings.value = new Map();
    pluginMenuOpen.value = false;
    chromeHidden.value = false;
    chromeRevealTimestamp.value = 0;
    addToSetControlKey.value += 1;
    zoom.reset();
    mapPicture.value = null;
    facePin.value = null;
  } else {
    // Snapshot the grid sequence up front so prev/next stay stable for the
    // whole lifetime of the lightbox regardless of edits or background refetches.
    captureFrozenAllImages();
    resetLightboxStackState();
    applyInitialExpandedStackState();
    pluginMenuOpen.value = false;
    chromeRevealTimestamp.value = Date.now();
    fetchCharacters();
  }
});

watch(
  lightboxPluginOptions,
  (plugins) => {
    if (!Array.isArray(plugins) || !plugins.length) {
      lightboxSelectedPluginName.value = "";
      return;
    }
    if (!lightboxSelectedPluginName.value) {
      lightboxSelectedPluginName.value = String(plugins[0].name);
      return;
    }
    const exists = plugins.some(
      (plugin) =>
        String(plugin.name) === String(lightboxSelectedPluginName.value),
    );
    if (!exists) {
      lightboxSelectedPluginName.value = String(plugins[0].name);
    }
  },
  { immediate: true },
);

watch(lightboxSelectedPluginName, () => {
  lightboxPluginParameters.value = {};
});

watch(pluginMenuOpen, (isOpen) => {
  if (!isOpen) return;
  if (!lightboxSelectedPluginName.value && lightboxPluginOptions.value.length) {
    lightboxSelectedPluginName.value = String(
      lightboxPluginOptions.value[0].name,
    );
  }
  lightboxPluginParameters.value = {};
});

function runLightboxPlugin() {
  if (!image.value?.id || !lightboxSelectedPluginName.value) return;
  emit("run-plugin", {
    pluginName: lightboxSelectedPluginName.value,
    pictureIds: [image.value.id],
    parameters: lightboxPluginParameters.value || {},
    stack: stackFilterOutputs.value,
    // The result opens over this picture, before / after (`showRunResult`).
    compare: true,
  });
  pluginMenuOpen.value = false;
}

function getFullImageUrl(targetImage = null) {
  const data = targetImage || image.value;
  return appendShareToken(
    buildMediaUrl({ backendUrl: backendUrl.value, image: data }),
  );
}

function getLightboxImageList() {
  const expanded = filmstripImages.value;
  if (Array.isArray(expanded) && expanded.length) return expanded;
  return lightboxImages.value;
}

const filmstripImageById = computed(() => {
  const map = new Map();
  const list = getLightboxImageList();
  for (const item of list) {
    if (!item || item.id == null) continue;
    map.set(String(item.id), item);
  }
  return map;
});

const filmstripIndexById = computed(() => {
  const map = new Map();
  const list = filmstripImages.value;
  for (let idx = 0; idx < list.length; idx += 1) {
    const item = list[idx];
    if (!item || item.id == null) continue;
    map.set(String(item.id), idx);
  }
  return map;
});

function isImageInFilmstrip(targetId) {
  if (!targetId) return false;
  const list = filmstripImages.value;
  if (!Array.isArray(list) || !list.length) return false;
  return list.some((item) => String(item?.id) === String(targetId));
}

async function ensureLightboxFilmstripForImage() {
  const targetId = image.value?.id ?? null;
  if (!targetId) return;
  const stackId = getPictureStackId(image.value);
  if (!stackId) return;
  const shouldExpand = !isImageInFilmstrip(targetId) && !!stackId;
  if (!shouldExpand) return;
  const stackCount = getLightboxStackCount(image.value);
  if (stackCount <= 1) return;
  unfoldStackForReader(stackId);
  await ensureLightboxStackMembersLoaded(stackId, image.value);
}

/** Unfold a folded stack to show one of its members; see the set above. */
function unfoldStackForReader(stackId) {
  if (lightboxExpandedStackIds.value.has(stackId)) return;
  lightboxAutoExpandedStackIds.add(stackId);
  lightboxExpandedStackIds.value = new Set([
    ...lightboxExpandedStackIds.value,
    stackId,
  ]);
}

// Leaving a stack unfolded on the reader's behalf folds it again, so the next
// ← or → into it lands on its cover.
watch(
  () => getPictureStackId(image.value),
  (stackId, previousStackId) => {
    if (
      !previousStackId ||
      stackId === previousStackId ||
      !lightboxAutoExpandedStackIds.has(previousStackId)
    ) {
      return;
    }
    lightboxAutoExpandedStackIds.delete(previousStackId);
    const nextIds = new Set(lightboxExpandedStackIds.value);
    nextIds.delete(previousStackId);
    lightboxExpandedStackIds.value = nextIds;
  },
);

function getLightboxLocalStackMembers(stackId) {
  if (!stackId) return [];
  const members = allImagesByStackId.value.get(stackId);
  return Array.isArray(members) ? members : [];
}

function getLightboxStackSignature(stackId) {
  if (!stackId) return "";
  const members = getLightboxLocalStackMembers(stackId);
  if (!members.length) return "";
  const parts = members.map((img) => {
    const id = img?.id != null ? String(img.id) : "";
    const pos = getStackPositionValue(img);
    return `${id}:${pos === null ? "x" : String(pos)}`;
  });
  return `${members.length}|${parts.join(",")}`;
}

function normalizeLightboxStackMembersForStack(stackId, members) {
  if (!stackId || !Array.isArray(members) || !members.length) return [];
  const normalized = [];
  for (const member of members) {
    if (!member || member.id == null) continue;
    const id = String(member.id);
    const latest = allImageById.value.get(id) || member;
    if (getPictureStackId(latest) !== stackId) continue;
    normalized.push(latest);
  }
  return sortStackMembers(normalized);
}

const lightboxStackCounts = computed(() => {
  const counts = new Map();
  const list = lightboxImages.value;
  for (const img of list) {
    const stackId = getPictureStackId(img);
    if (!stackId) continue;
    counts.set(stackId, (counts.get(stackId) || 0) + 1);
  }
  return counts;
});

function getLightboxStackCount(item) {
  const count = Number(item?.stackCount ?? item?.stack_count ?? 0);
  if (Number.isFinite(count) && count > 0) return count;
  const stackId = getPictureStackId(item);
  if (!stackId) return 0;
  const expanded = lightboxExpandedStackMembers.value.get(stackId);
  const ids = Array.isArray(expanded?.ids) ? expanded.ids : [];
  if (ids.length) return ids.length;
  return lightboxStackCounts.value.get(stackId) || 0;
}

function getLightboxStackColor(item) {
  if (!item) return null;
  if (props.stackColorFor) return props.stackColorFor(item);
  if (typeof item.stackColor === "string" && item.stackColor) {
    return item.stackColor;
  }
  const stackIndex =
    typeof item.stackIndex === "number"
      ? item.stackIndex
      : typeof item.stack_index === "number"
        ? item.stack_index
        : null;
  if (typeof stackIndex === "number") {
    return getStackColor(stackIndex);
  }
  const stackId = getPictureStackId(item);
  const index = getStackColorIndexFromId(stackId);
  if (index === null) return null;
  return getStackColor(index);
}

function buildLightboxExpandedStackImages(stackId, fallbackItem, stackCount) {
  const entry = lightboxExpandedStackMembers.value.get(stackId);
  const images = Array.isArray(entry?.images) ? entry.images : [];
  const normalizedCached = normalizeLightboxStackMembersForStack(
    stackId,
    images,
  );
  const localMembers = getLightboxLocalStackMembers(stackId);
  const imageById = new Map();
  for (const img of normalizedCached) {
    if (!img || img.id == null) continue;
    imageById.set(String(img.id), img);
  }
  for (const img of localMembers) {
    if (!img || img.id == null) continue;
    imageById.set(String(img.id), img);
  }
  const ordered = [];
  const seen = new Set();
  const addImage = (img) => {
    if (!img || img.id == null) return;
    const key = String(img.id);
    if (seen.has(key)) return;
    seen.add(key);
    ordered.push(img);
  };

  const orderedIds = sortStackMembers(Array.from(imageById.values())).map(
    (img) => String(img.id),
  );
  for (const id of orderedIds) {
    addImage(imageById.get(String(id)));
  }

  if (fallbackItem?.id != null) {
    addImage(fallbackItem);
  }

  if (ordered.length) {
    ordered[0] = { ...ordered[0], stackCount };
  }
  return ordered;
}

function collapseLightboxStackImages(images) {
  if (!Array.isArray(images) || images.length === 0) return [];
  if (!props.foldsStacks) return images;
  const counts = new Map();
  for (const img of images) {
    const stackId = getPictureStackId(img);
    if (!stackId) continue;
    counts.set(stackId, (counts.get(stackId) || 0) + 1);
  }
  if (!counts.size) return images;
  const leaders = allImageLeaderByStackId.value;
  const seen = new Set();
  const collapsed = [];
  for (const img of images) {
    const stackId = getPictureStackId(img);
    if (!stackId) {
      collapsed.push(img);
      continue;
    }
    const leaderId = leaders.get(stackId);
    if (leaderId && img?.id != null && String(img.id) !== leaderId) {
      continue;
    }
    if (seen.has(stackId)) continue;
    seen.add(stackId);
    const stackCount = getLightboxStackCount(img) || counts.get(stackId) || 1;
    if (lightboxExpandedStackIds.value.has(stackId)) {
      const expanded = buildLightboxExpandedStackImages(
        stackId,
        img,
        stackCount,
      );
      if (expanded.length) {
        collapsed.push(...expanded);
        continue;
      }
    }
    collapsed.push({
      ...img,
      stackCount,
    });
  }
  return collapsed;
}

async function ensureLightboxStackMembersLoaded(
  stackId,
  referenceItem = null,
  options = {},
) {
  if (!stackId) return false;
  const forceReload = options?.force === true;
  const localMembers = getLightboxLocalStackMembers(stackId);
  const expectedCount = Number(
    referenceItem?.stackCount ?? referenceItem?.stack_count ?? 0,
  );
  if (!forceReload && localMembers.length > 1) {
    const orderedLocal = sortStackMembers(localMembers);
    if (!Number.isFinite(expectedCount) || expectedCount <= 0) {
      const ids = orderedLocal
        .filter((img) => img && img.id != null)
        .map((img) => String(img.id));
      const nextMembers = new Map(lightboxExpandedStackMembers.value);
      nextMembers.set(stackId, { ids, images: orderedLocal });
      lightboxExpandedStackMembers.value = nextMembers;
      return true;
    }
    if (orderedLocal.length >= expectedCount) {
      const ids = orderedLocal
        .filter((img) => img && img.id != null)
        .map((img) => String(img.id));
      const nextMembers = new Map(lightboxExpandedStackMembers.value);
      nextMembers.set(stackId, { ids, images: orderedLocal });
      lightboxExpandedStackMembers.value = nextMembers;
      return true;
    }
  }
  const existing = lightboxExpandedStackMembers.value.get(stackId);
  if (
    !forceReload &&
    existing &&
    Array.isArray(existing.images) &&
    existing.images.length
  ) {
    if (
      !Number.isFinite(expectedCount) ||
      expectedCount <= 0 ||
      existing.images.length >= expectedCount
    ) {
      return true;
    }
  }
  if (lightboxExpandedStackLoading.value.has(stackId)) return false;
  if (!backendUrl.value) return false;
  const nextLoading = new Set(lightboxExpandedStackLoading.value);
  nextLoading.add(stackId);
  lightboxExpandedStackLoading.value = nextLoading;
  try {
    const data = await listStackPictures(stackId);
    const images = Array.isArray(data) ? data : [];
    const ordered = normalizeLightboxStackMembersForStack(stackId, images);
    const ids = ordered
      .filter((img) => img && img.id != null)
      .map((img) => String(img.id));
    const nextMembers = new Map(lightboxExpandedStackMembers.value);
    nextMembers.set(stackId, { ids, images: ordered });
    lightboxExpandedStackMembers.value = nextMembers;
    return true;
  } catch (e) {
    console.error("Failed to load overlay stack members:", e);
    return false;
  } finally {
    const cleared = new Set(lightboxExpandedStackLoading.value);
    cleared.delete(stackId);
    lightboxExpandedStackLoading.value = cleared;
  }
}

function getLightboxStackLeaderId(stackId) {
  if (!stackId) return null;
  const localMembers = getLightboxLocalStackMembers(stackId);
  if (localMembers.length && localMembers[0]?.id != null) {
    return String(localMembers[0].id);
  }
  const cached = lightboxExpandedStackMembers.value.get(stackId);
  const cachedIds = Array.isArray(cached?.ids) ? cached.ids : [];
  if (cachedIds.length) {
    return String(cachedIds[0]);
  }
  const cachedImages = Array.isArray(cached?.images) ? cached.images : [];
  const orderedCached = sortStackMembers(cachedImages);
  if (orderedCached.length && orderedCached[0]?.id != null) {
    return String(orderedCached[0].id);
  }
  return null;
}

async function toggleFilmstripStackExpand(item) {
  const stackId = getPictureStackId(item);
  if (!stackId) return;
  // The reader's own choice now: it stays as they leave it.
  lightboxAutoExpandedStackIds.delete(stackId);
  if (lightboxExpandedStackIds.value.has(stackId)) {
    const currentStackId = getPictureStackId(image.value);
    if (currentStackId === stackId && image.value?.id != null) {
      // Always navigate to the leader when collapsing, regardless of showStacks.
      // If the current image is a non-leader it will no longer be visible in the
      // collapsed filmstrip; staying on it would cause ensureLightboxFilmstripForImage
      // to immediately re-expand the stack on the next allImages poll or metadata fetch.
      const leaderId = getLightboxStackLeaderId(stackId);
      if (pendingDeletes.value.has(leaderId)) return;
      if (leaderId && leaderId !== String(image.value.id)) {
        setLightboxImageById(leaderId);
      }
    }
    const nextIds = new Set(lightboxExpandedStackIds.value);
    nextIds.delete(stackId);
    lightboxExpandedStackIds.value = nextIds;
    return;
  }
  const nextIds = new Set(lightboxExpandedStackIds.value);
  nextIds.add(stackId);
  lightboxExpandedStackIds.value = nextIds;
  await ensureLightboxStackMembersLoaded(stackId, item);
}

function prefetchFilmstripStackMembers(item) {
  const stackId = getPictureStackId(item);
  if (!stackId) return;
  void ensureLightboxStackMembersLoaded(stackId, item);
}

// ── Make cover / Move earlier / Move later ──────────────────────────────────
// The lightbox keeps its own copy of each stack (the filmstrip is frozen while
// it is open), so it reorders that copy itself and tells the grid, which
// refetches on close like any other stack change made here.

/** A stack's members in order, cover first, as the filmstrip draws them. */
function getLightboxStackOrder(stackId) {
  if (!stackId) return [];
  return buildLightboxExpandedStackImages(stackId, null, 0).map((img) =>
    String(img.id),
  );
}

/**
 * Where a picture sits in its stack, or null while that is not known: a
 * position read off part of a stack would be a wrong number, not a rough one.
 */
function getLightboxStackPlace(item) {
  const stackId = getPictureStackId(item);
  if (!stackId || item?.id == null) return null;
  const count = getLightboxStackCount(item);
  if (count < 2) return null;
  const ids = getLightboxStackOrder(stackId);
  if (ids.length !== count) return null;
  const position = ids.indexOf(String(item.id));
  return position === -1 ? null : { position, count };
}

const lightboxStackPlace = computed(() => getLightboxStackPlace(image.value));
// The stack's own hue, the one its filmstrip band wears, washed into the chip.
const lightboxStackTint = computed(() => getLightboxStackColor(image.value));

/**
 * The stack chip's arrows: the neighbouring member, wrapping like the
 * toolbar's own arrows. A folded stack is unfolded in the filmstrip first,
 * which is where the member is looked up and where it would land anyway.
 *
 * @param {1|-1} direction
 */
function stepStack(direction) {
  const target = memberStepTarget(image.value?.id, direction);
  if (!target) return;
  unfoldStackForReader(getPictureStackId(image.value));
  stepTo(target, direction);
}

/**
 * Where a member step from `fromId`, a picture of the stack on screen, lands.
 * Only looks: the stack stays folded.
 */
function memberStepTarget(fromId, direction) {
  const stackId = getPictureStackId(image.value);
  if (!stackId || !lightboxStackPlace.value) return null;
  const rows = buildLightboxExpandedStackImages(stackId, null, 0).filter(
    (row) => !pendingDeletes.value.has(String(row.id)),
  );
  const index = rows.findIndex((row) => String(row.id) === String(fromId));
  if (index < 0 || rows.length < 2) return null;
  return rows[(index + direction + rows.length) % rows.length];
}

// The header chip and the menu need the order of the picture on screen even
// when its stack is folded in the filmstrip.
watch(
  () => getPictureStackId(image.value),
  (stackId) => {
    if (stackId && getLightboxStackCount(image.value) > 1) {
      void ensureLightboxStackMembersLoaded(stackId, image.value);
    }
  },
  { immediate: true },
);

function applyLightboxStackOrder(stackId, orderedIds) {
  const positions = new Map(orderedIds.map((id, idx) => [String(id), idx]));
  const reposition = (img) =>
    img?.id != null &&
    getPictureStackId(img) === stackId &&
    positions.has(String(img.id))
      ? { ...img, stack_position: positions.get(String(img.id)) }
      : img;
  const entry = lightboxExpandedStackMembers.value.get(stackId);
  if (entry) {
    const nextMembers = new Map(lightboxExpandedStackMembers.value);
    nextMembers.set(stackId, {
      ids: orderedIds.slice(),
      images: (entry.images || []).map(reposition),
    });
    lightboxExpandedStackMembers.value = nextMembers;
  }
  if (Array.isArray(frozenAllImages.value)) {
    frozenAllImages.value = frozenAllImages.value.map(reposition);
  }
  if (image.value) image.value = reposition(image.value);
}

const lightboxOrderSaves = new Map();

/**
 * One step of reordering the stack a picture is in, saved straight away. The
 * lightbox stays on the same picture; only its place changes.
 *
 * @param {string|number} pictureId
 * @param {"cover"|"earlier"|"later"} where
 */
async function moveStackMember(pictureId, where) {
  if (isReadOnly.value || pictureId == null) return;
  const item =
    String(image.value?.id) === String(pictureId)
      ? image.value
      : filmstripImages.value.find((img) => String(img?.id) === String(pictureId));
  const stackId = getPictureStackId(item);
  if (!stackId) return;
  await ensureLightboxStackMembersLoaded(stackId, item);
  if (!getLightboxStackPlace(item)) return;
  const currentIds = getLightboxStackOrder(stackId);
  const nextIds = moveStackMemberInOrder(currentIds, pictureId, where);
  if (!nextIds) return;
  applyLightboxStackOrder(stackId, nextIds);
  // Only the latest save may roll back; see useStackOrdering's persistStackMove,
  // also for why one picture's place is sent and not the whole order.
  const token = (lightboxOrderSaves.get(stackId) || 0) + 1;
  lightboxOrderSaves.set(stackId, token);
  try {
    const saved = await setStackMemberPosition(
      stackId,
      Number(pictureId),
      nextIds.indexOf(String(pictureId)),
    );
    emit("lightbox-change", {
      imageId: pictureId,
      fields: { stack: true },
      stackId,
    });
    const savedIds = saved?.picture_ids;
    if (
      lightboxOrderSaves.get(stackId) === token &&
      Array.isArray(savedIds) &&
      !arraysEqualByString(savedIds.slice(0, nextIds.length), nextIds)
    ) {
      // The strip showed an old order: place every member again.
      void placeStackChangeFromElsewhere([pictureId]);
    }
  } catch (err) {
    console.error(`Failed to save the order of stack ${stackId}`, err);
    if (lightboxOrderSaves.get(stackId) === token) {
      applyLightboxStackOrder(stackId, currentIds);
    }
    noticeStore.error(
      `Couldn't save the stack order. ${errorDetail(err) || "The previous order was restored."}`,
      { key: "stack-order-save" },
    );
  }
}

const filmstripImages = computed(() => {
  const items = collapseLightboxStackImages(lightboxImages.value);
  return pendingDeletes.value.size
    ? items.filter((item) => !pendingDeletes.value.has(String(item.id)))
    : items;
});

watch(
  () => initialImageId.value,
  (newId) => {
    // The grid catching up with a move this lightbox made (the watch below):
    // the picture is already on screen, and setting it again from the snapshot
    // would only redo the work.
    if (newId != null && String(newId) === String(image.value?.id ?? "")) {
      return;
    }
    setLightboxImageById(newId);
    void ensureLightboxFilmstripForImage();
  },
  { immediate: true },
);

// Every move the lightbox makes by itself (arrow keys, the filmstrip, a
// delete that steps on, *Show it*) is told to the grid, so `?overlay=` names
// the picture on screen. Without it the URL kept the first picture and a
// reload went back to it.
watch(
  () => image.value?.id,
  (id) => {
    if (!open.value || id == null) return;
    if (String(id) === String(initialImageId.value ?? "")) return;
    emit("show-picture", id);
  },
);

const pendingAllImagesUpdate = ref(false);

async function applyAllImagesUpdate() {
  const currentId = image.value?.id ?? initialImageId.value;
  if (currentId != null && currentId !== "") {
    setLightboxImageById(currentId);
  }
  void ensureLightboxFilmstripForImage();

  const stackId = getPictureStackId(image.value);
  if (!stackId) return;
  const nextSignature = getLightboxStackSignature(stackId);
  if (!nextSignature) return;

  const previousSignature = lightboxStackSignatures.value.get(stackId) || "";
  const nextSignatures = new Map(lightboxStackSignatures.value);
  nextSignatures.set(stackId, nextSignature);
  lightboxStackSignatures.value = nextSignatures;

  if (previousSignature === nextSignature) return;

  if (previousSignature) {
    emit("lightbox-change", {
      imageId: image.value?.id ?? null,
      fields: { stack: true },
      stackId,
    });
  }

  const nextMembers = new Map(lightboxExpandedStackMembers.value);
  nextMembers.delete(stackId);
  lightboxExpandedStackMembers.value = nextMembers;

  const reloadToken = lightboxStackReloadToken.value + 1;
  lightboxStackReloadToken.value = reloadToken;

  await ensureLightboxStackMembersLoaded(stackId, image.value, {
    force: true,
  });
  if (lightboxStackReloadToken.value !== reloadToken) return;

  // Only navigate to the new stack leader when the stack structure genuinely
  // changed while we were already watching it (previousSignature is truthy).
  // When previousSignature is "" this is just the first time we record the
  // signature; navigating away from the user's deliberate non-leader selection
  // here would be wrong (and is the root cause of the tag-change nav bug).
  if (!previousSignature) return;

  const refreshed = lightboxExpandedStackMembers.value.get(stackId);
  const ids = Array.isArray(refreshed?.ids) ? refreshed.ids : [];
  const localMembers = getLightboxLocalStackMembers(stackId);
  const topId =
    ids.length > 0
      ? ids[0]
      : localMembers[0]?.id != null
        ? String(localMembers[0].id)
        : null;
  if (topId && String(image.value?.id ?? "") !== String(topId)) {
    setLightboxImageById(topId);
  }
}

async function refreshFromAllImages() {
  // Don't disturb the DOM while the user is actively typing - the reactive
  // update to image.value causes a DOM patch that can blur the focused input.
  // Set a flag so we apply the update as soon as editing finishes.
  if (isAddingTag.value || isDescriptionEditing.value) {
    pendingAllImagesUpdate.value = true;
    return;
  }
  await applyAllImagesUpdate();
}

watch(() => allImages.value, refreshFromAllImages);

// A grid streaming in writes each batch's rows into the array it already
// handed down, so the row of the picture on screen can land without
// `allImages` being replaced. Re-read the picture when its row turns up, as
// the replacement would have; a move to another picture is not an arrival.
// Opened mid-stream, the snapshot frozen on open holds only the rows loaded
// by then, so while it lacks the picture the live list is searched too; the
// re-read then re-freezes the snapshot with the row in it.
watch(
  [
    () => (open.value ? (image.value?.id ?? null) : null),
    () => {
      if (!open.value || image.value?.id == null) return false;
      const key = String(image.value.id);
      if (allImageById.value.has(key)) return true;
      return (Array.isArray(allImages.value) ? allImages.value : []).some(
        (item) => item?.id != null && String(item.id) === key,
      );
    },
  ],
  ([shownId, hasRow], [shownBefore, hadRow]) => {
    if (shownId == null || String(shownId) !== String(shownBefore)) return;
    if (hasRow && !hadRow) void refreshFromAllImages();
  },
);

// Flush any deferred allImages update as soon as the user finishes editing.
watch(
  () => isAddingTag.value || isDescriptionEditing.value,
  async (isEditing) => {
    if (!isEditing && pendingAllImagesUpdate.value) {
      pendingAllImagesUpdate.value = false;
      await applyAllImagesUpdate();
    }
  },
);

watch(showStacks, (value) => {
  if (value) {
    // Ensure the current image is visible; if it's a non-leader stack member
    // that isn't in the filmstrip, ensureLightboxFilmstripForImage will expand
    // just that stack as needed.
    void ensureLightboxFilmstripForImage();
  } else {
    lightboxExpandedStackIds.value = new Set();
    lightboxAutoExpandedStackIds.clear();
  }
});

watch(open, (isOpen) => {
  pressSeenSinceOpen = false;
  pressCarriedIn = false;
  if (!isOpen) {
    descriptionPanelRef.value?.cancelEditDescription();
    descriptionPanelRef.value?.resetCopyState();
    closeFallbackSaveDialog();
  }
});

/** The rating a picture shows: a guest sees their own, over the owner's. */
function shownScore(item) {
  if (isReadOnly.value) {
    return guestScores.value.get(Number(item?.id)) ?? item?.score ?? 0;
  }
  return item?.score || 0;
}

/** Why a picture cannot be rated, or "". A guest's own rating always can. */
function ratingBlock(item) {
  if (isReadOnly.value) return "";
  // The server leaves a deleted picture's score alone, and says nothing.
  if (props.inScrapheap) return "Restore this picture to rate it";
  // Score is label/curation data: a locked picture can't be re-scored.
  return lockedSetsStore.isLocked(item?.id)
    ? lockedSetsStore.lockReason(item.id)
    : "";
}

/** Rate the picture on screen. */
function setScore(n) {
  ratePicture(image.value, n);
}

/** Favourite, or unfavourite, the picture on screen. */
function toggleFavourite() {
  favouritePicture(image.value);
}

/**
 * Rate a picture this Lightbox holds: the one on screen, or a neighbour from
 * its stars in the filmstrip.
 */
function ratePicture(item, n) {
  if (!item) return;
  if (isReadOnly.value) {
    emit("set-guest-score", item, n);
    return;
  }
  if (ratingBlock(item)) return;
  const previous = item.score;
  const score = toggleScore(previous, n);
  writeRatings(new Map([[String(item.id), { score }]]));
  emit("apply-score", item, score, previous);
}

// The owner's heart is not label data, so a locked picture can still take one.
function favouritePicture(item) {
  if (!item || isReadOnly.value || !props.favouritable) return;
  const favourite = !item.favourite;
  writeRatings(new Map([[String(item.id), { favourite }]]));
  emit("apply-favourite", item, favourite);
}

/**
 * Put new ratings or hearts on every copy held here.
 *
 * @param {Map<string, {score?: number, favourite?: boolean}>} changes - by id.
 */
function writeRatings(changes) {
  for (const key of changes.keys()) ratingReads.delete(key);
  const shown = changes.get(String(image.value?.id));
  if (shown) Object.assign(image.value, shown);
  patchHeldCopies([...changes.keys()], (item) => ({
    ...item,
    ...changes.get(String(item.id)),
  }));
}

/**
 * Patch pictures' ratings and hearts in the snapshot frozen on open (or over the
 * live list, while that is empty) and in the stack members read for the
 * filmstrip: all of them in one pass, as an undo can name thousands. `patch`
 * answers the same object to change nothing.
 */
function patchHeldCopies(ids, patch) {
  const keys = new Set(ids.map(String));
  const apply = (item) => (keys.has(String(item?.id)) ? patch(item) : item);
  const changes = (list) =>
    Array.isArray(list) && list.some((item) => apply(item) !== item);
  if (changes(frozenAllImages.value)) {
    frozenAllImages.value = frozenAllImages.value.map(apply);
  } else if (open.value && !frozenAllImages.value?.length) {
    const ratings = new Map(liveRatings.value);
    for (const key of keys) {
      const row = allImageById.value.get(key);
      const next = row && patch(row);
      if (next === row) continue;
      ratings.set(key, { score: next.score, favourite: next.favourite });
    }
    liveRatings.value = ratings;
  }
  let membersChanged = false;
  const nextMembers = new Map();
  for (const [stackId, entry] of lightboxExpandedStackMembers.value) {
    const changed = changes(entry?.images);
    membersChanged ||= changed;
    nextMembers.set(
      stackId,
      changed ? { ...entry, images: entry.images.map(apply) } : entry,
    );
  }
  if (membersChanged) lightboxExpandedStackMembers.value = nextMembers;
}

// Picture id → its newest rating read still out. A rating made here meanwhile
// drops it, so a slow answer never puts the older value back.
const ratingReads = new Map();
// `GET /pictures` takes its ids in the query string.
const RATING_READ_IDS = 500;

/**
 * Read the rating and heart of pictures somebody changed, and show them: the
 * undo of a rating made here, or one made in another tab or window. The
 * snapshot never hears of either (the grid's own refresh waits for close).
 */
async function refreshRatings(pictureIds) {
  const ids = [...new Set((pictureIds ?? []).map(String))].filter((id) =>
    filmstripRow(id),
  );
  for (let at = 0; at < ids.length; at += RATING_READ_IDS) {
    const chunk = ids.slice(at, at + RATING_READ_IDS);
    const read = Symbol("rating read");
    for (const id of chunk) ratingReads.set(id, read);
    let rows;
    try {
      rows = await listPicturesByIds(chunk, {
        fields: "grid",
        onlyDeleted: props.inScrapheap,
      });
    } catch (err) {
      console.warn(
        `Could not re-read the ratings of ${chunk.length} pictures; the lightbox keeps the old ones until it closes`,
        err,
      );
      continue;
    }
    const changes = new Map();
    for (const row of Array.isArray(rows) ? rows : []) {
      const key = String(row?.id);
      if (ratingReads.get(key) !== read) continue;
      ratingReads.delete(key);
      const held = filmstripRow(key);
      const same =
        (held?.score || 0) === (row.score || 0) &&
        Boolean(held?.favourite) === Boolean(row.favourite);
      if (!same) {
        changes.set(key, { score: row.score, favourite: row.favourite });
      }
    }
    if (changes.size) writeRatings(changes);
  }
}

// A rating or heart changed here lives on `image.value`, a copy. Moving to
// another picture and back rebuilds that copy from the snapshot frozen on open
// or, for a stack member, from the members read for the filmstrip - both
// still holding the old values, and the metadata merge lets them win (#3339).
// So write the change back into both. Watching rather than patching in
// setScore/toggleFavourite also carries back a refused heart's revert that
// lands while the reader is still on the picture (one that lands after they
// moved on mutates the old copy, which this cannot see).
watch(
  [
    () => image.value?.id,
    () => image.value?.score,
    () => image.value?.favourite,
  ],
  ([id, score, favourite], [previousId] = []) => {
    if (id == null || String(id) !== String(previousId ?? "")) return;
    patchHeldCopies([id], (item) =>
      item.score !== score || item.favourite !== favourite
        ? { ...item, score, favourite }
        : item,
    );
  },
);

/**
 * Put back a rating or heart the server refused, wherever this Lightbox holds
 * the picture: on screen, in the frozen snapshot, in a stack's members. Only
 * where it still shows the refused value, so a later change the reader made
 * on top is kept. The grid calls this once the save has failed, which is
 * often after the reader has moved on to another picture.
 *
 * @param {number|string} id - the picture.
 * @param {"score"|"favourite"} field
 * @param {*} refused - the value the save tried to store.
 * @param {*} previous - the value to put back.
 */
function restoreRating(id, field, refused, previous) {
  const key = String(id);
  if (String(image.value?.id) === key && image.value[field] === refused) {
    image.value[field] = previous;
  }
  patchHeldCopies([id], (item) =>
    item[field] === refused ? { ...item, [field]: previous } : item,
  );
}

function showPrevImage() {
  return navigateLightboxImage(-1);
}

// Where each way of stepping lands is asked twice: by the step itself, and by
// `lightboxWindow`, which loads that picture ahead. One rule for both, so they
// cannot disagree. Each returns a row, or null with nowhere to go.

// The way the reader last stepped, so more is loaded ahead of them than behind.
const stepDirection = ref(1);

function stepTo(target, direction) {
  if (!target) return;
  stepDirection.value = direction;
  setLightboxImageById(target.id);
}

function navigateLightboxImage(direction) {
  stepTo(pictureStepTarget(image.value?.id, direction), direction);
}

/** Where ← or → from `fromId` lands. */
function pictureStepTarget(fromId, direction) {
  const sorted = filmstripImages.value;
  let idx = filmstripIndexById.value.get(String(fromId)) ?? -1;
  if (idx === -1) return null;
  // A stack unfolded only to show this member is still folded to ← and →:
  // step from the end of its run, so the step leaves the stack.
  const stackId = getPictureStackId(sorted[idx]);
  if (stackId && lightboxAutoExpandedStackIds.has(stackId)) {
    const inStack = (i) => getPictureStackId(sorted[i]) === stackId;
    let first = idx;
    let last = idx;
    while (inStack(first - 1)) first -= 1;
    while (inStack(last + 1)) last += 1;
    // The stack is the whole strip: folded, there is nowhere to step.
    if (first === 0 && last === sorted.length - 1) return null;
    idx = direction > 0 ? last : first;
  }
  return sorted[(idx + direction + sorted.length) % sorted.length] ?? null;
}

/**
 * Ctrl+← and Ctrl+→: the cover of the neighbouring stack, open or folded,
 * wrapping like ← and →. A picture outside a stack counts as a stack of one.
 *
 * @param {1|-1} direction
 */
function navigateLightboxStack(direction) {
  stepTo(stackStepTarget(image.value?.id, direction), direction);
}

/** Where Ctrl+← or Ctrl+→ from `fromId` lands. */
function stackStepTarget(fromId, direction) {
  const sorted = filmstripImages.value;
  const idx = filmstripIndexById.value.get(String(fromId)) ?? -1;
  if (idx === -1) return null;
  const count = sorted.length;
  const runStart = (i) => {
    const stackId = getPictureStackId(sorted[i]);
    while (stackId && i > 0 && getPictureStackId(sorted[i - 1]) === stackId) {
      i -= 1;
    }
    return i;
  };
  const stackId = getPictureStackId(sorted[idx]);
  let last = idx;
  while (stackId && getPictureStackId(sorted[last + 1]) === stackId) last += 1;
  const first = runStart(idx);
  // The stack is the whole strip: there is no other stack to go to.
  if (first === 0 && last === count - 1) return null;
  const target =
    direction > 0 ? (last + 1) % count : runStart((first - 1 + count) % count);
  return sorted[target] ?? null;
}

/** Is a menu open over the picture? Its keys are its own. Not any active
 * overlay: a tooltip and the guest banner are overlays too. */
function menuOverPicture() {
  return !!document.querySelector(
    ".v-overlay--active.v-menu, .lightbox .ate.open, .image-ctx-menu",
  );
}

/**
 * The sideways step a press asks for: -1 for ← or A, 1 for → or D, 0 for any
 * other key (#3898). A and D are the arrows under the left hand, so every
 * test for a sideways arrow asks here. They are letters first: in a text
 * field, under a menu, or with Alt or two modifiers, they are no step.
 *
 * @param {KeyboardEvent} e
 * @returns {-1|0|1}
 */
function sideStep(e) {
  if (["ArrowLeft", "Left"].includes(e.key)) return -1;
  if (["ArrowRight", "Right"].includes(e.key)) return 1;
  const direction = { a: -1, d: 1 }[letterFromEvent(e)] ?? 0;
  if (
    !direction ||
    e.altKey ||
    [e.ctrlKey, e.metaKey, e.shiftKey].filter(Boolean).length > 1 ||
    isTypingTarget(e.target) ||
    menuOverPicture()
  ) {
    return 0;
  }
  return direction;
}

/**
 * The step an arrow key takes, and A or D in place of ← or →. ← and → step by stack with Ctrl (⌘ on a Mac,
 * where Ctrl+← and Ctrl+→ switch desktops), and through the stack on screen
 * with Shift; Shift, not Alt, because Alt+← is the browser's Back. ↑ and ↓
 * always step one picture.
 *
 * @param {KeyboardEvent} e - an arrow key, A or D.
 */
function stepByArrow(e) {
  const sideways = sideStep(e);
  const direction = sideways || (["ArrowUp", "Up"].includes(e.key) ? -1 : 1);
  if (sideways && (e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey) {
    navigateLightboxStack(direction);
  } else if (sideways && e.shiftKey && !e.ctrlKey && !e.metaKey && !e.altKey) {
    stepStack(direction);
  } else {
    navigateLightboxImage(direction);
  }
}

function selectImageByIndex(idx) {
  const list = filmstripImages.value;
  if (!Array.isArray(list)) return;
  const target = list[idx];
  if (target) {
    setLightboxImageById(target.id ?? null);
  }
}

function showNextImage() {
  return navigateLightboxImage(1);
}

// ── A delete moves on (#2346) ────────────────────────────────────────────
// The sequence as it stood before each delete made here, newest last, so an
// undo puts the picture back exactly where it was and shows it again.
let deletedHere = [];

watch(open, () => {
  deletedHere = [];
  pendingDeletes.value = new Map();
  deletePreview.value = null;
});

const ARRIVED_CLASSES = [
  "lightbox-media-inner--arrived-next",
  "lightbox-media-inner--arrived-prev",
];

/**
 * The picture that takes a deleted one's place comes in from the side it came
 * from. Set by hand, not bound, so a held Delete restarts it on each picture.
 * @param {"next"|"prev"} from
 */
function playArrival(from) {
  const el = mediaInnerRef.value;
  if (!el) return;
  el.classList.remove(...ARRIVED_CLASSES);
  void el.offsetWidth; // a reflow between, or the animation does not restart
  el.classList.add(`lightbox-media-inner--arrived-${from}`);
}

/** The next survivor after `currentId` in `list`, else the previous one. */
function pickSurvivor(list, currentId, gone) {
  const at = list.findIndex((item) => String(item?.id) === currentId);
  if (at === -1) return null;
  for (let i = at + 1; i < list.length; i += 1) {
    if (!gone.has(String(list[i]?.id))) return { id: list[i].id, from: "next" };
  }
  for (let i = at - 1; i >= 0; i -= 1) {
    if (!gone.has(String(list[i]?.id))) return { id: list[i].id, from: "prev" };
  }
  return null;
}

function deleteSuccessor(list, currentId, gone) {
  const stackId = getPictureStackId(image.value);
  const stackList =
    stackId && lightboxExpandedStackIds.value.has(stackId)
      ? list.filter((item) => getPictureStackId(item) === stackId)
      : [];
  return (
    pickSurvivor(stackList, currentId, gone) ??
    pickSurvivor(list, currentId, gone)
  );
}

// Hide pending pictures only in navigation. The frozen rows and Undo history
// change on confirmation, so a refusal simply reveals the original rows.
function previewDelete(ids) {
  if (!open.value) return;
  const gone = new Set(ids.map(String));
  const currentId = String(image.value?.id);
  const target = gone.has(currentId)
    ? deleteSuccessor(filmstripImages.value, currentId, gone)
    : null;
  // Keep the last picture up until we know whether to close.
  if (gone.has(currentId) && !target) return;
  const pending = pendingDeletes.value;
  // Show the next thumb immediately. Keep full-size media and its controls
  // for the committed step, so rapid deletes don't compete with original
  // downloads and a preview is distinguishable from a completed move.
  const id = target && String(target.id);
  const src = target && filmstripCanvasData.value.items.find(
    (item) => String(item.id) === id,
  )?.thumbSrc;
  for (const id of gone) pending.set(id, currentId);
  if (target) {
    deletePreview.value = src ? { id, src, from: currentId } : null;
    setLightboxImageById(target.id);
    playArrival(target.from);
    void ensureLightboxFilmstripForImage();
  }
  return () => {
    if (target && deletePreview.value?.from === currentId) {
      deletePreview.value = null;
    }
    for (const id of gone) pending.delete(id);
  };
}

/**
 * Pictures deleted from here, or removed elsewhere, have left the view: drop
 * them from the sequence and step to the next one in the lightbox's order, or
 * the previous one at the end. A member of a stack opened here steps within its
 * stack first.
 *
 * @param {Array<number|string>} ids - every picture the delete removed. A
 *   removal made elsewhere can name pictures this sequence never held; those
 *   are ignored, so an undo of them cannot send the lightbox to one.
 * @returns {boolean} false when nothing is left to show; the caller closes.
 */
function removePictures(ids) {
  const held = new Set(lightboxImages.value.map((item) => String(item?.id)));
  held.add(String(image.value?.id ?? ""));
  for (const entry of lightboxExpandedStackMembers.value.values()) {
    for (const id of entry?.ids ?? []) held.add(String(id));
    for (const member of entry?.images ?? []) held.add(String(member?.id));
  }
  const gone = new Set(
    (ids ?? []).map(String).filter((id) => held.has(id)),
  );
  if (!gone.size) return true;
  if (compare.value?.versions?.some((v) => gone.has(v.id))) compare.value = null;
  filmstripPicks.value = filmstripPicks.value.filter((id) => !gone.has(id));
  const currentId = String(image.value?.id ?? "");
  // The reader may have stepped on while the delete was in flight: then the
  // picture on screen stays, and only the sequence loses the deleted one.
  const stays = !gone.has(currentId);
  const list = filmstripImages.value;
  const target = stays ? null : deleteSuccessor(list, currentId, gone);
  if (!stays && !target) return false;

  const members = lightboxExpandedStackMembers.value;
  const firstId = gone.values().next().value;
  const shownId = pendingDeletes.value.get(firstId) ?? currentId;
  deletedHere.push({
    ids: gone,
    shownId: gone.has(shownId) ? shownId : firstId,
    images: lightboxImages.value,
    members,
  });

  // A stack opened here may hold its members only in `members`, with just the
  // leader in the sequence: a deleted leader hands its place to the next
  // member, or the whole stack would leave the filmstrip with it.
  const present = new Set(lightboxImages.value.map((item) => String(item?.id)));
  const next = [];
  for (const item of lightboxImages.value) {
    if (!gone.has(String(item?.id))) {
      next.push(item);
      continue;
    }
    const heir = (members.get(getPictureStackId(item))?.images ?? []).find(
      (m) => !gone.has(String(m?.id)) && !present.has(String(m?.id)),
    );
    if (heir) {
      next.push(heir);
      present.add(String(heir.id));
    }
  }
  frozenAllImages.value = next;
  const nextMembers = new Map();
  for (const [key, entry] of members) {
    nextMembers.set(key, {
      ids: (entry?.ids ?? []).filter((id) => !gone.has(String(id))),
      images: (entry?.images ?? []).filter((m) => !gone.has(String(m?.id))),
    });
  }
  lightboxExpandedStackMembers.value = nextMembers;
  // Re-record each stack's signature, or the next grid repaint reads the
  // shrunken stack as a restructure and sends the reader to its leader.
  const signatures = new Map(lightboxStackSignatures.value);
  for (const key of signatures.keys()) {
    signatures.set(key, getLightboxStackSignature(key));
  }
  lightboxStackSignatures.value = signatures;

  if (stays) return true;
  setLightboxImageById(target.id);
  playArrival(target.from);
  void ensureLightboxFilmstripForImage();
  return true;
}

// An undo of the newest delete made here puts the sequence back as it was and
// shows the picture again. An older one, behind a delete that still stands,
// is left to the grid's reconcile on close.
watch(
  () => operationStore.lastRestore,
  (restore) => {
    const entry = deletedHere[deletedHere.length - 1];
    if (!open.value || !entry) return;
    const restored = new Set((restore?.ids ?? []).map(String));
    if (![...entry.ids].some((id) => restored.has(id))) return;
    deletedHere.pop();
    // The order from before the delete, with each picture that stayed as it
    // is now: a rating or heart given since then is kept.
    const byId = (list) =>
      new Map((list ?? []).map((item) => [String(item?.id), item]));
    const rows = byId(lightboxImages.value);
    frozenAllImages.value = entry.images.map(
      (item) => rows.get(String(item?.id)) ?? item,
    );
    const nextMembers = new Map();
    for (const [stackId, members] of entry.members) {
      const now = byId(lightboxExpandedStackMembers.value.get(stackId)?.images);
      nextMembers.set(stackId, {
        ...members,
        images: (members?.images ?? []).map(
          (m) => now.get(String(m?.id)) ?? m,
        ),
      });
    }
    lightboxExpandedStackMembers.value = nextMembers;
    const signatures = new Map(lightboxStackSignatures.value);
    for (const key of signatures.keys()) {
      signatures.set(key, getLightboxStackSignature(key));
    }
    lightboxStackSignatures.value = signatures;
    // A removal made elsewhere can hand over several operations at once. An
    // undo of one of them brings back only its own pictures: the rest leave
    // again, with a snapshot of their own for their own undo.
    const still = [...entry.ids].filter((id) => !restored.has(id));
    setLightboxImageById(
      restored.has(entry.shownId)
        ? entry.shownId
        : [...entry.ids].find((id) => restored.has(id)),
    );
    if (still.length) removePictures(still);
  },
);

function handleKeydown(e) {
  if (!open.value) return;
  // A menu over the lightbox takes its own Escape: the title bar's, which sits
  // beside the lightbox now (#2163), or one of the lightbox's own. Vuetify
  // listens on `window` only once a menu opens, after this listener, so the
  // stop below would otherwise close the picture under an open menu. Menus
  // and dialogs only: a snackbar is persistent and ignores Escape, and the
  // read-only guest banner is one that stays up.
  if (
    e.key === "Escape" &&
    document.querySelector(
      ".v-overlay--active.v-menu, .v-overlay--active.v-dialog",
    )
  ) {
    return;
  }
  // `?` is the app's: the keyboard help opens over the lightbox too, and the
  // shortcuts button above it says so. The lightbox has no `?` of its own.
  if (e.key === "?" && !e.ctrlKey && !e.metaKey && !e.altKey) return;
  // Prevent other window keydown listeners (e.g. ImageGrid) from seeing this
  // event while the lightbox is open. Lightbox mounts before ImageGrid so
  // its handler runs first; without this, ImageGrid would process the same
  // keypress (e.g. Escape) after the lightbox has already handled it.
  e.stopImmediatePropagation();
  // The Run popup the Edit tab opened sits over the lightbox: its keys are its
  // own, and an arrow or Escape must not step or close the lightbox below.
  if (runDialogStore.source || runDialogStore.makeMore) return;
  // The bar's ⋯ menu moves between its rows with the arrows and presses one
  // with Enter or Space: those keys are the menu's, not a step or the chrome
  // toggle. Its Escape never gets here (`TbOverflowMenu` stops it).
  if (e.target?.closest?.(".lightbox-topbar .tbo-panel")) return;
  // So does a dialog over it (the Scrapheap's Delete forever confirm): an
  // arrow under it would move the picture its confirm is about.
  if (document.querySelector(".v-overlay--active.v-dialog")) return;
  if (filmstripMenu.value) {
    if (e.key === "Escape") closeFilmstripMenu();
    return;
  }
  // A key pressed inside an open menu or popover (History) is the menu's: an
  // arrow there moves between its rows, and Delete or a digit on a row must
  // not act on the picture behind it. A menu has no scrim, so the dialog
  // check above misses it. The grid and the global shortcuts already stand
  // down here; Escape was let through to Vuetify before the stop above.
  if (e.target?.closest?.(".v-overlay__content")) return;
  if (facePick.state.active && !isEditableElement(e.target)) {
    if (e.key === "Escape") {
      e.preventDefault();
      facePick.stop();
      return;
    }
    if (e.key === "Enter" && !e.ctrlKey && !e.metaKey && !e.repeat) {
      e.preventDefault();
      facePick.confirm();
      return;
    }
  }

  // Ctrl+Enter is the Edit tab's Run wherever focus is while the tab is on
  // screen, not only in its instruction box: after marking with the tools the
  // focus is on the picture or a tool. Not under an open menu or dialog: in
  // the workflow picker the highlighted row is not yet the chosen one.
  // With What on Change, Ctrl+Enter is Run edit, or Detail face… while its
  // button is in Run's place. On Skin it does nothing.
  if (
    e.key === "Enter" &&
    (e.ctrlKey || e.metaKey) &&
    !e.repeat &&
    editWhat.value === "change" &&
    editPanelRef.value &&
    inspectorShown.value &&
    sidebarTab.value === "edit" &&
    !document.querySelector(
      ".v-overlay--active.v-menu, .v-overlay--active.v-dialog",
    )
  ) {
    e.preventDefault();
    if (facePick.state.active) facePick.confirm();
    else void editPanelRef.value.submit();
    return;
  }

  // Shift alone does nothing (#3811). It is the first half of Shift+← or
  // Shift+wheel, which leave a hidden chrome hidden, so it must not reveal it.
  if (e.key === "Shift") return;

  // B held draws every box; a b typed into a field does not, and on the Edit
  // tab B is the Brush (handlePaintKey, below). Above the hidden-chrome code on
  // purpose: the boxes show on a bare picture without bringing the chrome back.
  if (
    bareLetter(e) === "b" &&
    !paintActive.value &&
    !isTypingTarget(e.target) &&
    !menuOverPicture()
  ) {
    boxesHeld.value = true;
    return;
  }

  // Full screen is left before anything else Escape does, as the browser's
  // own Escape would.
  if (e.key === "Escape" && fullscreen.value && !isEditableElement(e.target)) {
    e.preventDefault();
    void toggleFullscreen();
    return;
  }

  // Keyboard access to the media context menu (Shift+F10 / ContextMenu key),
  // available regardless of chrome visibility. Suppressed while typing so the
  // native menu (paste / spellcheck) still works in the tag and description
  // fields.
  if (e.key === "ContextMenu" || (e.shiftKey && e.key === "F10")) {
    if (!isEditableElement(e.target)) {
      e.preventDefault();
      handleUserActivity();
      openContextMenuFromKeyboard();
      return;
    }
  }

  // Undo / redo, handled HERE rather than by App's global binding.
  //
  // App's handler stands down while `.lightbox` is in the DOM (an
  // explicit guard at its top). Do NOT rely on the stopImmediatePropagation()
  // above to silence it: that only works when this listener registered first,
  // and the Duplicates view's grid remount re-registers this one LAST - that
  // ordering flip is exactly how one Ctrl+Z once ran two undos. The owner
  // ruled that undo must work here, fitted to the lightbox's own GUI:
  // `LightboxActionReceipt` narrates the result inside the lightbox chrome, so
  // the action is never taken blind.
  //
  // Above the `chromeHidden` bail on purpose. The narration is a transient HUD
  // like the progress cards and the swipe hint, none of which hide with the
  // chrome, so undo stays reachable on a bare image and still reports itself.
  if (
    (e.ctrlKey || e.metaKey) &&
    !e.altKey &&
    !e.repeat &&
    !isTypingTarget(e.target)
  ) {
    const commandKey = e.key?.toLowerCase();
    if (!e.shiftKey && commandKey === "s" && image.value?.id) {
      e.preventDefault();
      saveMedia(buildContextMenuImage());
      return;
    }
    // Chips selected in Info take Ctrl+C before this (RailTags' capture
    // listener), so it copies those tags, not the media.
    if (
      !e.shiftKey &&
      commandKey === "c" &&
      !hasNativeCopyContext(e.target) &&
      copyAvailability().available
    ) {
      e.preventDefault();
      copyMedia(buildContextMenuImage());
      return;
    }
    // A guest still steps by stack with Ctrl+← and Ctrl+→ (below): only the
    // keys after this change the library.
    if (isReadOnly.value && !sideStep(e)) return;
    if (commandKey === "v" && !e.shiftKey) {
      // Ctrl+V pastes the copied tags onto the picture, wherever focus is;
      // a text field keeps its own paste (the guard on this block).
      if (tagsEditable.value) {
        e.preventDefault();
        pasteClipboardToImage();
      }
      return;
    }
    if (commandKey === "z" && !e.shiftKey) {
      e.preventDefault();
      // The selection's own steps first, while there are any to take back.
      if (paintActive.value && paint.hasSelection.value) paint.undo();
      else operationStore.undo();
      return;
    }
    if (commandKey === "y" || (commandKey === "z" && e.shiftKey)) {
      e.preventDefault();
      // As undo: while there is a selection, or a step of one to bring back,
      // redo is the selection's, never a library change out of sight.
      if (
        paintActive.value &&
        (paint.hasSelection.value || paint.canRedo.value)
      ) {
        paint.redo();
      } else {
        operationStore.redo();
      }
      return;
    }
  }

  // Space on a focused clip is the clip's own play and pause. Toggling the
  // chrome as well made one press do two things.
  if (
    (e.key === " " || e.key === "Spacebar") &&
    !(e.ctrlKey || e.metaKey || e.altKey) &&
    e.target?.closest?.("video")
  ) {
    return;
  }

  // With the chrome hidden, Space and Escape only bring it back and the arrows
  // step without it. Every other key is a hotkey: the chrome comes back first,
  // then the key does its job below (T, E, S, a digit...). A key held with
  // Ctrl, Alt or Meta is the browser's or the system's and leaves it hidden.
  if (chromeHidden.value) {
    if (e.key === " " || e.key === "Spacebar") {
      e.preventDefault();
      handleUserActivity();
      return;
    }
    // Let navigation keys work silently without revealing chrome
    if (
      sideStep(e) ||
      [
        "ArrowUp",
        "Up",
        "ArrowDown",
        "Down",
      ].includes(e.key)
    ) {
      // The step is the key's whole job: left to its default, Chromium also
      // scrolls the last-clicked scroller (the filmstrip) 40px, after the
      // strip has centred the picture. A text field keeps its caret, and an
      // arrow with a modifier is its own (word jump, select).
      if (!isEditableElement(e.target)) e.preventDefault();
      else if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
      stepByArrow(e);
      return;
    }
    if (e.key === "Escape") {
      handleUserActivity();
      return;
    }
    if (e.ctrlKey || e.metaKey || e.altKey) return;
  }

  handleUserActivity();

  // The tag field takes its own Escape (RailTags), one layer per press.
  if (isDescriptionEditing.value || isAddingTag.value) {
    if (e.key === "Escape" && isDescriptionEditing.value && !isImeKey(e)) {
      descriptionPanelRef.value?.cancelEditDescription();
    }
    return;
  }

  // Block shortcuts when any other editable element (e.g. plugin parameter inputs) has focus.
  // Still allow ESC to close the plugin menu if open.
  const target = e.target;
  if (isEditableElement(target)) {
    if (e.key === "Escape") {
      if (pluginMenuOpen.value) {
        pluginMenuOpen.value = false;
        e.preventDefault();
      } else if (target.tagName === "SELECT") {
        // Close the select dropdown on ESC, since it doesn't do that by default.
        target.blur();
      } else if (target.type === "range" || target.type === "checkbox") {
        // Nothing is typed into a slider or a checkbox: a Refine slider
        // just let go of must not stop Escape clearing the selection.
        target.blur();
      } else if (target.closest(".edit-pane") && !isImeKey(e)) {
        // A text field in the Edit tab (the instruction box) lets go on Escape
        // and nothing more: the next Escape carries on down the order below.
        e.preventDefault();
        target.blur();
        return;
      } else {
        return;
      }
    } else {
      return;
    }
  }

  // Space is a focused control's own key, in the pane (a Tasks row's Stop, the
  // Edit tab's Run) and in the top bar (zoom, full screen) alike. Without this
  // the chrome toggle below took it, so none of them could be pressed with it.
  // No `:focus-visible` test: Chromium makes a just-clicked button match it
  // from the first keydown on, so it never told mouse focus apart. Space with
  // focus on the picture or the page still hides the chrome.
  if (
    (e.key === " " || e.key === "Spacebar") &&
    focusedControlOwnsKey(e) &&
    e.target.closest(".lightbox")
  ) {
    return;
  }

  // Tag chips selected in Info: RailTags takes Escape and Delete first.

  if (
    paintActive.value &&
    // Under a comparison the selection is out of sight: keys must not change it.
    !compareShown.value &&
    !e.ctrlKey &&
    !e.metaKey &&
    !e.altKey &&
    handlePaintKey(e.key)
  ) {
    e.preventDefault();
    return;
  }

  if (e.key === "Escape") {
    // Focus is inside the receipt: retire it and hand the keyboard back to the
    // canvas, without closing the lightbox. A keyboard user who tabbed into the
    // pill needs an exit that is not "leave the whole surface". Escape is NOT a
    // general receipt dismissal - the pill blocks nothing and expires on its
    // own, and making Escape-to-close depend on an invisible countdown would be
    // a worse failure than a pill that outlived its welcome.
    if (receiptRef.value?.containsFocus?.()) {
      receiptRef.value.dismiss();
      lightboxCanvasRef.value?.focus?.();
      return;
    }
    if (compareShown.value) {
      // The comparison, not the lightbox.
      closeCompare();
      return;
    }
    if (paintActive.value && (paint.draft.value || paint.cropBox.value)) {
      // The gesture or the crop frame, not the lightbox.
      paint.cancel();
      paint.cropBox.value = null;
    } else if (paintActive.value && paint.tool.value) {
      // The tool goes down before anything closes.
      paint.setTool(null);
    } else if (
      paintActive.value &&
      (paint.hasSelection.value || paint.hasExtension.value)
    ) {
      // The selection or extension goes first; the next Escape closes the
      // lightbox.
      paint.clear();
    } else if (filmstripPicks.value.length) {
      filmstripPicks.value = [];
    } else if (drawMode.value) {
      clearDrawMode();
    } else if (pluginMenuOpen.value) {
      pluginMenuOpen.value = false;
    } else if (namingFaces.value) {
      // The Faces panel, not the lightbox, wherever focus was left.
      namingFaces.value = false;
      railPictureRef.value?.focusPencil();
    } else if (props.dismissable) {
      emit("close");
    }
  } else if (
    sideStep(e) ||
    ["ArrowUp", "Up", "ArrowDown", "Down"].includes(e.key)
  ) {
    // As with the chrome hidden: no native scroll on top of the step. And
    // Ctrl+A and Ctrl+D do not select the page or bookmark it.
    e.preventDefault();
    stepByArrow(e);
  } else if (
    (e.key === "Delete" || e.key === "Backspace") &&
    !e.ctrlKey &&
    !e.metaKey &&
    !e.altKey
  ) {
    // As in the grid, which decides what a held key may do (one delete at a
    // time, never a repeat in the Scrapheap).
    if (!isReadOnly.value && image.value?.id != null) {
      e.preventDefault();
      // Between versions only the trays' button moves a picture.
      if (!versionsShown.value) deleteSelectedHere(e.repeat);
    }
  } else if ((e.key === "z" || e.key === "Z") && !e.ctrlKey && !e.metaKey) {
    // Modifier-blind `z` would make Ctrl+Z and Ctrl+Shift+Z (which reports
    // `e.key === "Z"`) zoom instead of undo: the worst kind of collision,
    // because it does something visible and wrong.
    toggleZoomSnap();
  } else if (e.key === " " || e.key === "Spacebar") {
    e.preventDefault();
    if (!chromeHidden.value) {
      chromeHidden.value = true;
    }
  } else if (e.key === "s" || e.key === "S") {
    toggleSidebar();
  } else if (
    (e.key === "i" || e.key === "I") &&
    fullscreen.value &&
    !e.ctrlKey &&
    !e.metaKey &&
    !e.altKey
  ) {
    // The inspector, called back over the full-screen picture.
    fullscreenInspector.value = !fullscreenInspector.value;
  } else if (
    (e.key === "f" || e.key === "F") &&
    !e.repeat &&
    !e.ctrlKey &&
    !e.metaKey &&
    !e.altKey
  ) {
    void toggleFullscreen();
  } else if (["x", "q", "r", "g"].includes(bareLetter(e))) {
    if (e.repeat || isReadOnly.value || menuOverPicture()) return;
    if (image.value?.id == null) return;
    e.preventDefault();
    pressSortingKey(bareLetter(e));
  } else if (e.key === "[" || e.key === "]") {
    // One press is one 90° step, same as the toolbar buttons; two presses make
    // 180°. Unmodified only - Ctrl+[ / Cmd+[ is the browser's own Back on
    // several platforms, and a bracket that both navigated history and turned
    // the picture would be the worst kind of collision.
    if (!e.ctrlKey && !e.metaKey && !e.altKey && canRotateCurrent.value) {
      e.preventDefault();
      void rotateCurrentImage(e.key === "[" ? ROTATE_CCW : ROTATE_CW);
    }
  } else if (e.key === "t" || e.key === "T") {
    if (!isReadOnly.value) {
      e.preventDefault();
      beginTagEntry();
    }
  } else if (isEditKey(e) && editTabOffered.value) {
    // On the Edit tab E is the Eraser (handlePaintKey, above).
    e.preventDefault();
    openEditTab();
  } else if ([1, 2, 3, 4, 5].includes(bareDigit(e))) {
    // A bare digit only: Ctrl+2 is not two stars.
    if (!isReadOnly.value) {
      if (image.value) setScore(bareDigit(e));
    }
  } else if (
    e.key.toLowerCase() === FAVOURITE_KEY &&
    !e.ctrlKey &&
    !e.metaKey &&
    !e.altKey
  ) {
    toggleFavourite();
  }
}

const isMobile = ref(false);
const MOBILE_BREAKPOINT = 900;
// The rail (and its toggle) goes only below the desktop app's smallest window
// (800 px), so a small desktop window keeps its inspector. Lightbox.css drops
// the rail at the same width.
const railDropped = ref(false);
const RAIL_BREAKPOINT = 720;
// Teleport target, found on mount (see `onMounted`); null in a test that
// mounts the lightbox on its own, which then draws it in place.
const lightboxHost = ref(null);
const lightboxMainRef = ref(null);
const filmstripRef = ref(null);
const touchStart = ref({ x: 0, y: 0, time: 0 });
const touchLatest = ref({ x: 0, y: 0 });
const swipeHintVisible = ref(false);
let swipeHintTimer = null;
let touchTapConsumed = false;
let lastTouchEndTime = 0;

function updateViewportMetrics() {
  if (typeof window !== "undefined") {
    isMobile.value = window.innerWidth <= MOBILE_BREAKPOINT;
    railDropped.value = window.innerWidth <= RAIL_BREAKPOINT;
  }
}

function showSwipeHint() {
  if (!isMobile.value) return;
  swipeHintVisible.value = true;
  if (swipeHintTimer) {
    clearTimeout(swipeHintTimer);
  }
  swipeHintTimer = window.setTimeout(() => {
    swipeHintVisible.value = false;
  }, 3000);
}

// Where the last press started and whether it has moved since, so a click that
// ended a pan or a drag-out is never read as a click on the dark area or the
// picture.
let pressStart = null;
const PRESS_MOVE_TOLERANCE_PX = 5;
const TAP_MOVE_TOLERANCE_PX = 10; // a finger is less steady than a mouse

function noteRootPointerDown(event) {
  pressCarriedIn = false;
  pressStart = {
    x: event.clientX,
    y: event.clientY,
    touch: event.pointerType === "touch",
    // A second finger makes it a gesture, never a still tap.
    moved: event.isPrimary === false,
  };
}

// Remembered during the press: a pan can end back where it started.
function noteRootPointerMove(event) {
  if (pressStart && pressMoved(event)) pressStart.moved = true;
}

function pressMoved(event) {
  if (!pressStart) return false;
  return (
    pressStart.moved ||
    Math.hypot(event.clientX - pressStart.x, event.clientY - pressStart.y) >
      (pressStart.touch ? TAP_MOVE_TOLERANCE_PX : PRESS_MOVE_TOLERANCE_PX)
  );
}

function notePressOrigin(event) {
  pressCarriedIn = !pressSeenSinceOpen && event.detail > 1;
  pressSeenSinceOpen = true;
}

function handleBackdropClick() {
  if (pressCarriedIn) return;
  // A right-click context menu open over the lightbox is dismissed by this same
  // click. Swallow it so click-away closes the MENU ONLY, never the lightbox.
  // The menu was still in the DOM at pointerdown time (captured in
  // handleLightboxPointerDown), even though it removes itself before this click.
  if (menuWasOpenOnPointerDown) {
    menuWasOpenOnPointerDown = false;
    return;
  }
  emit("close");
}

// Middle click anywhere closes, except where it means something else: Linux
// pastes into a text field with it, and a link opens in a new tab.
function middleClickKept(event) {
  const target = event?.target;
  return (
    event.button !== 1 ||
    !(target instanceof Element) ||
    isEditableElement(target) ||
    !!target.closest("a[href]")
  );
}

/** Chromium starts autoscroll on the middle press; the close needs it not to. */
function preventMiddleAutoscroll(event) {
  if (middleClickKept(event)) return;
  event.preventDefault();
}

function handleMiddleClick(event) {
  if (middleClickKept(event)) return;
  if (menuWasOpenOnPointerDown) return;
  event.preventDefault();
  if (props.dismissable) emit("close");
}

// ── Media context menu (right-click / keyboard) ────────────────────────────
// Right-click over the media surface opens the custom overlay context menu
// (owned by ImageGrid, which scopes every action to this one picture). The
// sidebar panels and filmstrip are siblings of `.lightbox-canvas`, so a
// right-click there is never seen here and keeps the native menu (copy / paste
// / spellcheck in the description and tag fields).
function buildContextMenuImage() {
  if (!image.value?.id) return null;
  const copy = copyAvailability();
  const video = isSupportedVideoFile(getLightboxFormat(image.value));
  return {
    ...image.value,
    format: getLightboxFormat(image.value),
    faces: Array.isArray(faceBboxes.value) ? faceBboxes.value : [],
    mediaKind: video ? "video" : "picture",
    stackPlace: lightboxStackPlace.value,
    copyAvailable: copy.available,
    copyUnavailableReason: copy.reason,
  };
}

function handleMediaContextMenu(event) {
  const ctxImage = buildContextMenuImage();
  if (!ctxImage) return; // no image loaded → fall through to the native menu
  event.preventDefault();
  emit("request-context-menu", {
    clientX: event.clientX,
    clientY: event.clientY,
    image: ctxImage,
  });
}

function openContextMenuFromKeyboard() {
  const ctxImage = buildContextMenuImage();
  if (!ctxImage) return;
  // Focus the canvas first so the menu captures it as the invoker and returns
  // focus here on Escape. Anchor the menu over the centre of the media.
  const el = lightboxCanvasRef.value;
  el?.focus();
  const rect = el?.getBoundingClientRect();
  const x = rect ? Math.round(rect.left + rect.width / 2) : 0;
  const y = rect ? Math.round(rect.top + rect.height / 2) : 0;
  emit("request-context-menu", { clientX: x, clientY: y, image: ctxImage });
}

function handleUserActivity() {
  if (chromeHidden.value) {
    chromeRevealTimestamp.value = Date.now();
  }

  chromeHidden.value = false;
}

function handleMouseActivity(event) {
  if (event) noteFullscreenPointer(event);
  if (chromeHidden.value) return; // mouse movement never reveals chrome
  if (Date.now() - lastTouchEndTime < 600) return;
  handleUserActivity();
}

function handleWheelActivity() {
  // Scroll always reveals chrome (deliberate interaction)
  handleUserActivity();
}

function handleLightboxPointerDown(event) {
  menuWasOpenOnPointerDown = !!(
    document.querySelector(".v-overlay--active") ||
    document.querySelector(".lightbox .ate.open") ||
    document.querySelector(".lightbox-topbar .tbo-panel") ||
    // Our own right-click context menu (teleported to <body>). It closes itself
    // on this pointerdown, so it must be detected now, not at click time.
    document.querySelector(".image-ctx-menu") ||
    filmstripMenu.value
  );
  if (filmstripMenu.value && !event?.target?.closest?.(".filmstrip-ctx-menu")) {
    filmstripMenu.value = null;
  }
}

const OVERLAY_INTERACTIVE_SELECTOR =
  "button, a, input, select, textarea, label, summary, details";
const OVERLAY_INTERACTIVE_CONTAINER_SELECTOR =
  ".lightbox-sidebar, .lightbox-rail, .lightbox-nav, .paint-toolbox, .paint-options";

/** A still mouse click on the canvas outside the picture's on-screen bounds.
 * Never true on a mis-measured rect: no media element, or one with no size
 * yet (still loading, a video before its metadata), is not a dark area. */
function isDarkAreaClick(event, target) {
  if (menuWasOpenOnPointerDown || paintActive.value || drawMode.value) {
    return false;
  }
  // Touch keeps tap-to-toggle-chrome: on a phone the letterbox is most of
  // the screen.
  if (pressStart?.touch || pressMoved(event)) return false;
  if (!target.closest(".lightbox-canvas")) return false;
  if (
    target.closest(OVERLAY_INTERACTIVE_SELECTOR) ||
    target.closest(OVERLAY_INTERACTIVE_CONTAINER_SELECTOR)
  ) {
    return false;
  }
  const media = mediaInnerRef.value?.querySelector("img, video");
  const rect = media?.getBoundingClientRect?.();
  if (!rect || rect.width <= 0 || rect.height <= 0) return false;
  return (
    event.clientX < rect.left ||
    event.clientX > rect.right ||
    event.clientY < rect.top ||
    event.clientY > rect.bottom
  );
}

function handleLightboxClick(event) {
  if (pressCarriedIn) return;
  if (touchTapConsumed) {
    touchTapConsumed = false;
    return;
  }
  const target = event?.target;
  // A control whose own click re-rendered it away (Run edit becoming the
  // run's progress) is detached by now, so `closest` below finds nothing: it
  // was a control, not the picture.
  if (!target || !(target instanceof HTMLElement) || !target.isConnected) {
    handleUserActivity();
    return;
  }
  // Ahead of the chrome branches: the dark area closes whether the chrome is
  // shown or hidden.
  if (isDarkAreaClick(event, target)) {
    if (props.dismissable) emit("close");
    return;
  }
  if (chromeHidden.value) {
    handleUserActivity();
    return;
  }
  if (Date.now() - chromeRevealTimestamp.value < 500) {
    return;
  }
  if (menuWasOpenOnPointerDown) {
    menuWasOpenOnPointerDown = false;
    return;
  }
  if (
    target.closest(OVERLAY_INTERACTIVE_SELECTOR) ||
    target.closest(OVERLAY_INTERACTIVE_CONTAINER_SELECTOR)
  ) {
    handleUserActivity();
    return;
  }
  // The Edit tab's tools live in the chrome. While a tool is in hand, a click
  // that gets past the paint input layer (a stroke the layer did not take)
  // must not hide the toolbox mid-edit; Space still can. With no tool held a
  // click hides the chrome as on any other tab (#3776).
  if (paintActive.value && paint.tool.value) {
    handleUserActivity();
    return;
  }
  // A pan or a drag ends in a click too; only a still one hides the chrome.
  if (pressMoved(event)) return;
  // In full screen there is no chrome left to hide: a tap does what pointing
  // at the top does, for touch.
  if (fullscreen.value) {
    if (pressStart?.touch) {
      fullscreenBarShown.value = true;
      scheduleFullscreenBarHide(FULLSCREEN_TAP_BAR_MS);
    }
    return;
  }
  chromeHidden.value = true;
}

/**
 * The keys that sort a picture with the left hand (#3898), once per press.
 * On the Edit tab X and R are tools. `handlePaintKey` takes them first but not
 * always (under a comparison, or without ComfyUI), and then they do nothing:
 * never the delete or the tag they mean elsewhere.
 *
 * @param {"x"|"q"|"r"|"g"} key
 */
function pressSortingKey(key) {
  if (key === "g") {
    addToLastSet();
  } else if (paintActive.value) {
    return;
  } else if (key === "x") {
    if (!versionsShown.value) emit("delete-picture", image.value, { repeat: false });
  } else if (tagsEditable.value) {
    pressTagKey(key === "q" ? 0 : 1);
  }
}

/** G: add to the set last added to, or open the Set menu when there is none. */
function addToLastSet() {
  // No Set control there: the server adds no deleted picture to a set.
  if (props.inScrapheap) return;
  const control = addToSetControlRef.value;
  if (stackGroupingLockReason.value) {
    // The Set control is greyed for the same reason, with this as its tooltip.
    noticeStore.info(stackGroupingLockReason.value, { key: "g-stacked" });
  } else if (control?.lastUsedSet) {
    void control.addToLastSet();
  } else if (!fullscreen.value || fullscreenBarShown.value) {
    control?.toggleMenu();
  } else {
    // The menu hangs from the bar, so the bar comes down first.
    fullscreenBarShown.value = true;
    scheduleFullscreenBarHide(FULLSCREEN_TAP_BAR_MS);
    setTimeout(
      () => menuOverPicture() || addToSetControlRef.value?.toggleMenu(),
      cssDurationMs(getComputedStyle(document.documentElement), "--dur-2", 200),
    );
  }
}

/** Q (0) and R (1): switch the key's tag on this picture, wherever the pane is.
 * With no tag yet, the pane opens on the field that chooses one. */
function pressTagKey(index) {
  if (!userPrefsStore.tagShortcutsLoaded) return;
  const tag = userPrefsStore.tagShortcuts[index];
  if (tag) {
    void railPictureRef.value?.switchTag(image.value.id, tag);
    return;
  }
  openSidebar();
  sidebarTab.value = "info";
  void railPictureRef.value?.chooseKeyTag(index, image.value.id);
}

/** T: the tag field, on Info, in a pane opened for it if the rail was shut.
 * A reader sitting on Recipe is brought back to Info rather than given an
 * invisible cursor. The field focuses after the next render, by which the
 * pane and the Info group are shown. */
function beginTagEntry() {
  openSidebar();
  sidebarTab.value = "info";
  railPictureRef.value?.focusTags();
}

/** A bare E: Ctrl+E and friends are the browser's. */
function isEditKey(e) {
  return (
    (e.key === "e" || e.key === "E") && !e.ctrlKey && !e.metaKey && !e.altKey
  );
}

/** Whether E and the canvas's Edit chip lead anywhere: not on the Edit tab
 * (there E is the Eraser), and not in a narrow window, whose inspector is
 * `display: none` - opening the tab there would arm the Paint layer over the
 * picture with no toolbox in sight. */
const editTabOffered = computed(
  () => editTabShown.value && !paintActive.value && !railDropped.value,
);

/** E and the canvas's Edit chip: the Edit tab, in a pane opened for it if the
 * rail was shut, as the grid's *Edit…* does. A press, so the closed-inspector
 * rule (never open by itself) holds. */
function openEditTab() {
  openSidebar();
  sidebarTab.value = "edit";
  handleUserActivity();
}

// S: the reader's own toggle, kept like the toolbar's. In full screen it is
// the full-screen inspector's, which nothing remembers.
function toggleSidebar() {
  if (fullscreen.value) fullscreenInspector.value = !fullscreenInspector.value;
  else sidebarStore.toggleLightboxRail();
  handleUserActivity();
}

const edgeTabShown = computed(
  () => !!image.value && !inspectorShown.value && !railDropped.value,
);
/** What the closed inspector's edge tab names: the tab it reopens on. */
const edgeTabLabel = computed(
  () =>
    sidebarTabs.value.find((tab) => tab.value === sidebarTab.value)?.label ||
    "Info",
);

// The same act as S, so outside full screen it is remembered.
function openInspectorFromEdge() {
  toggleSidebar();
}

/** The pointer position relative to the zoom viewport (`.lightbox-canvas`),
 * the anchor space every zoom change works in. */
function canvasCursorFromEvent(event) {
  const rect = lightboxCanvasRef.value?.getBoundingClientRect?.();
  if (!rect || !Number.isFinite(event?.clientX)) return null;
  const pad = stagePadding();
  return {
    x: event.clientX - rect.left - pad.left,
    y: event.clientY - rect.top - pad.top,
  };
}

/** The stage's margin round the fitted picture (`.lightbox-canvas` padding):
 * the zoom core measures, and anchors in, the box inside it. */
function stagePadding() {
  const canvas = lightboxCanvasRef.value;
  const style = canvas ? window.getComputedStyle(canvas) : null;
  const px = (value) => parseFloat(value) || 0;
  return {
    left: px(style?.paddingLeft),
    top: px(style?.paddingTop),
    x: px(style?.paddingLeft) + px(style?.paddingRight),
    y: px(style?.paddingTop) + px(style?.paddingBottom),
  };
}

/** Z and the toolbar button: toggle between the snap stops, fit ↔ 100%,
 * centre-anchored. */
function toggleZoomSnap() {
  if (extendView.value) return;
  zoom.toggleSnap();
  afterOwnZoom();
}

/** Double-click: the same fit ↔ 100% toggle, anchored at the click point. */
function onCanvasDblClick(event) {
  if (pressCarriedIn) return;
  const target = event?.target;
  if (target instanceof HTMLElement && target.closest(".lightbox-nav")) {
    return;
  }
  if (extendView.value) return;
  zoom.toggleSnap(canvasCursorFromEvent(event));
  afterOwnZoom();
}

function onPanStart(event) {
  if (drawMode.value) return;
  if (!isZoomed.value) return;
  event.preventDefault();
  isPanning.value = true;
  lastPointer.value = { x: event.clientX, y: event.clientY };
  if (event.currentTarget?.setPointerCapture) {
    event.currentTarget.setPointerCapture(event.pointerId);
  }
}

function onPanMove(event) {
  if (!isPanning.value || !isZoomed.value) return;
  const dx = event.clientX - lastPointer.value.x;
  const dy = event.clientY - lastPointer.value.y;
  zoom.panBy(dx, dy);
  viewAdjusted = true;
  lastPointer.value = { x: event.clientX, y: event.clientY };
}

function onPanEnd(event) {
  isPanning.value = false;
  try {
    event?.currentTarget?.releasePointerCapture(event.pointerId);
  } catch {
    /* pointer already released */
  }
}

function handleMediaDragStart(event) {
  if (isZoomed.value || pressOnControls) {
    event.preventDefault();
    return;
  }
  const data = image.value;
  const id = data?.id;
  const dt = event.dataTransfer;
  if (id == null || !dt) return;
  try {
    // Internal-drag marker (same payload the grid thumbnails use): lets the
    // open image be dropped onto a sidebar character/set/project to assign it,
    // and stops the window-level handler from mistaking the drag for an
    // external file import. See isInternalImageDrag().
    setInternalDragPayload(dt, { type: "image-ids", imageIds: [id] });
    // Deterministic drag-out to the OS file manager. The browser's native
    // <img>/<video> drag only yields a real file for some formats (and never
    // for a <video>), which is why drag-out worked for some files and not
    // others. The DownloadURL hint tells Chromium/Electron to fetch and save
    // the actual media file wherever it is dropped, for every media type.
    // Format: "<mime>:<filename>:<absolute-url>".
    const url = getFullImageUrl(data);
    if (url) {
      const absoluteUrl = new URL(url, window.location.href).href;
      const ext = MediaFormat(data);
      const fallbackName = `${id}${ext ? `.${ext}` : ""}`;
      // original_file_name is user-controlled (set at import); sanitise it so a
      // path separator / colon / newline can't redirect or break the saved file
      // through the "<mime>:<filename>:<url>" DownloadURL hint.
      const filename = safeDownloadName(data.original_file_name, fallbackName);
      dt.setData(
        "DownloadURL",
        `${mediaMimeType(data)}:${filename}:${absoluteUrl}`,
      );
    }
  } catch (err) {
    console.error("[ERROR] Failed to set overlay drag data:", err);
  }
}

/** The canvas wheel. Ctrl/Meta+wheel always zooms (a trackpad pinch arrives
 * as Ctrl+wheel), Shift+wheel or Alt+wheel always browses, painting always
 * zooms, and the plain wheel follows the user's "Mouse wheel in the viewer"
 * setting. Zoom is the shared continuous cursor-anchored model: exponential in
 * the normalized delta, the point under the pointer stays put, wheel-out
 * clamps at fit. */
function onCanvasWheel(event) {
  if (!open.value) return;
  handleUserActivity();
  const browse =
    !event.ctrlKey &&
    !event.metaKey &&
    (event.shiftKey ||
      event.altKey ||
      (!paintActive.value && userPrefsStore.viewerWheelAction === "browse"));
  if (browse) {
    wheelBrowse(event);
    return;
  }
  // Extend holds the view at its own fit, so the frame stays in sight.
  if (extendView.value) return;
  zoom.wheelZoom(event, canvasCursorFromEvent(event));
  afterOwnZoom();
}

// One mouse notch (~100px) is one picture; a trackpad swipe adds up instead of
// racing through twenty. The pause that ends a zoom gesture ends this one too.
// ponytail: fixed 100px threshold, tune if trackpads feel sluggish
const WHEEL_BROWSE_STEP_PX = 100;
let wheelBrowseAcc = 0;
let wheelBrowseLastTs = 0;

function wheelBrowse(event) {
  const now = Date.now();
  if (now - wheelBrowseLastTs > ZOOM_EXIT_GESTURE_GAP_MS) wheelBrowseAcc = 0;
  wheelBrowseLastTs = now;
  // Chromium delivers Shift+wheel as a horizontal deltaX with deltaY 0.
  const delta = normalizeWheelDelta({
    deltaMode: event.deltaMode,
    deltaY: event.deltaY || event.deltaX,
  });
  // A line- or page-mode event (Firefox's wheel) is one notch whatever its
  // size, so it is one step rather than a fraction of 100px.
  wheelBrowseAcc +=
    event.deltaMode === 0 ? delta : Math.sign(delta) * WHEEL_BROWSE_STEP_PX;
  if (Math.abs(wheelBrowseAcc) < WHEEL_BROWSE_STEP_PX) return;
  // Down or right is next. Same path as the arrow keys, so it inherits their
  // guards (the frozen sequence, stacks, the ends of the sequence).
  if (wheelBrowseAcc > 0) showNextImage();
  else showPrevImage();
  wheelBrowseAcc = 0;
}

// The transform transport (translate+scale) is load-bearing for the
// face-bbox overlays, draw-mode rectangle, and video, which all ride inside
// `.lightbox-media`. Transform scale 1 IS fit: the un-transformed layout
// already renders the fitted image, so the CSS scale is scale/fitScale.
const mediaTransformStyle = computed(() => {
  const { x, y } = zoom.offset.value;
  const view = extendView.value;
  return {
    transform: view
      ? `translate(${x + view.x}px, ${y + view.y}px) scale(${mediaScale.value})`
      : `translate(${x}px, ${y}px) scale(${zoom.transformScale.value})`,
  };
});

/** Above the fit floor: drag means pan (clamped), not drag-out. */
const isZoomed = zoom.aboveFit;

/** The button's live readout: whole percent of natural size - at fit this is
 * the computed fit percentage (e.g. "37%"), never the word "Fit". Empty only
 * until the image has measured; the reserved width absorbs it. */
const zoomButtonLabel = zoom.percentLabel;

const zoomButtonTitle = computed(() => {
  const pct = zoom.percentLabel.value;
  if (!pct) return "Zoom (Z)";
  return zoom.atFit.value
    ? `Zoom ${pct} (fit) - click for 100% (Z)`
    : `Zoom ${pct} - click to fit (Z)`;
});

// The filmstrip scrolls on its own, natively, as the grid does: the wheel, a
// trackpad and a mouse drag move it by the pixel, and clicking a thumb leaves it where it is,
// so the second thumb stays second. It follows the picture on screen only when
// that picture would leave view (LightboxFilmstrip `reveal`), and every open
// starts centred, even on the picture it was closed on.
//
// A band under the stage (#2163): each thumb as tall as the band allows and as
// wide as its picture's own shape, clamped so a panorama does not fill the
// strip and a sliver can still be hit.
const FILMSTRIP_THUMB_H = 96; // LightboxFilmstrip's --filmstrip-thumb-h
const FILMSTRIP_GAP = 2;
const FILMSTRIP_MIN_W = 40;
const FILMSTRIP_MAX_W = 240;
const FILMSTRIP_RENDER_BUFFER = 20;
// The thumbs in view, as the strip last reported them.
const filmstripVisible = ref({ first: 0, last: 0 });
let filmstripPlaced = false;
let filmstripRevealPending = false;

const filmstripLayout = computed(() => {
  const images = filmstripImages.value;
  const offsets = new Array(images.length);
  const widths = new Array(images.length);
  let x = 0;
  let prevStackId = null;
  images.forEach((img, idx) => {
    const stackId = getPictureStackId(img);
    // Members of a stack opened here sit flush, so the run reads as one.
    const joined =
      !!stackId &&
      stackId === prevStackId &&
      lightboxExpandedStackIds.value.has(stackId);
    if (idx > 0 && !joined) x += FILMSTRIP_GAP;
    offsets[idx] = x;
    widths[idx] = Math.min(
      FILMSTRIP_MAX_W,
      Math.max(
        FILMSTRIP_MIN_W,
        Math.round(FILMSTRIP_THUMB_H * displayedAspectRatio(img)),
      ),
    );
    x += widths[idx];
    prevStackId = stackId;
  });
  return { offsets, widths };
});

const filmstripCurrentIndex = computed(() =>
  image.value ? filmstripIndexById.value.get(String(image.value.id)) : undefined,
);

// "5 of 111" in the toolbar: the order ← and → walk, which counts a stack
// opened here member by member. The walk wraps, so one picture is all it
// takes to have nowhere to go.
const positionLabel = computed(() => {
  const idx = filmstripCurrentIndex.value;
  const total = filmstripImages.value.length;
  if (!(idx >= 0) || !total) return "";
  return `${(idx + 1).toLocaleString()} of ${total.toLocaleString()}`;
});
const canStep = computed(() => filmstripImages.value.length > 1);

function revealInFilmstrip() {
  // Once per tick (an open also moves the picture), and after the render so
  // the strip's spacer already counts every thumb.
  if (filmstripRevealPending) return;
  filmstripRevealPending = true;
  nextTick(() => {
    filmstripRevealPending = false;
    const idx = filmstripCurrentIndex.value;
    if (!(idx >= 0)) return;
    filmstripRef.value?.reveal?.(idx, { centre: !filmstripPlaced });
    filmstripPlaced = true;
  });
}

watch(filmstripCurrentIndex, revealInFilmstrip, { immediate: true });
watch(open, (value) => {
  if (!value) return;
  filmstripPlaced = false;
  revealInFilmstrip();
});

// Picture id -> the batch read's thumbnail URL, for filmstrip items that came
// without one (stack members read here, rows the grid has not drawn); null
// while the read is out. The read's `?v=` moves when a thumbnail is rebuilt,
// which a plain URL the browser keeps for an hour would not show.
const filmstripThumbs = ref(new Map());

// A picture whose thumbnail was rebuilt while this Lightbox stays open (the
// detached window never closes it): its cached URL goes, so the next draw
// reads the new `?v=`.
function forgetFilmstripThumbs(ids) {
  for (const id of ids ?? []) filmstripThumbs.value.delete(String(id));
}

const filmstripCanvasData = computed(() => {
  const images = filmstripImages.value;
  const safeCurrentIndex = filmstripCurrentIndex.value ?? -1;
  if (!images.length || safeCurrentIndex === -1) {
    return { items: [], start: 0 };
  }

  // What is in view plus a buffer either side, so a thumb is loaded well
  // before it scrolls in.
  const lastIndex = images.length - 1;
  const first = Math.min(filmstripVisible.value.first, lastIndex);
  const last = Math.min(
    Math.max(first, filmstripVisible.value.last),
    lastIndex,
  );
  const canvasStart = Math.max(0, first - FILMSTRIP_RENDER_BUFFER);
  const canvasEnd = Math.min(lastIndex, last + FILMSTRIP_RENDER_BUFFER);

  const indices = [];
  for (let idx = canvasStart; idx <= canvasEnd; idx += 1) {
    indices.push(idx);
  }
  const items = indices.map((idx) => {
    const item = images[idx];
    const stackId = getPictureStackId(item);
    const prevItem = idx > 0 ? images[idx - 1] : null;
    const prevStackId = getPictureStackId(prevItem);
    const isStackExpanded = stackId
      ? lightboxExpandedStackIds.value.has(stackId)
      : false;

    // Pre-compute all display fields for LightboxFilmstrip
    const thumbSrc = (() => {
      const thumbnail = String(
        item.thumbnail || filmstripThumbs.value.get(String(item.id)) || "",
      );
      if (!thumbnail) return "";
      if (thumbnail.startsWith("http")) return appendShareToken(thumbnail);
      if (thumbnail.startsWith("/")) {
        return appendShareToken(
          backendUrl.value ? `${backendUrl.value}${thumbnail}` : thumbnail,
        );
      }
      return appendShareToken(thumbnail);
    })();
    // Drawn as the grid draws it: the open band in the grid's mat colour and
    // the badge glyph in its badge tint, both from the stack's hue alone.
    const stackColor = getLightboxStackColor(item);
    const stackHue = getStackHue(stackColor);
    const stackTint = applyStackBadgeTint(stackColor);
    const stackTileStyle =
      isStackExpanded && stackHue !== null
        ? {
            "--filmstrip-stack-bg": `hsl(${stackHue} var(--stack-mat-saturation) var(--stack-mat-lightness))`,
          }
        : {};

    return {
      ...item,
      index: idx,
      isActive: idx === safeCurrentIndex,
      thumbSrc,
      isVideo: isSupportedVideoFile(getLightboxFormat(item)),
      stackBadgeVisible: getLightboxStackCount(item) > 1,
      isStackLead: stackId !== prevStackId,
      // Only in a stack opened in the filmstrip: the move handles need the
      // neighbours on screen.
      stackPlace: isStackExpanded ? getLightboxStackPlace(item) : null,
      stackBadgeTitle: (() => {
        const count = getLightboxStackCount(item);
        return count <= 1 ? "" : `Stack of ${count} images`;
      })(),
      problemBadgeVisible:
        showProblemIcon.value &&
        !!thumbSrc &&
        Array.isArray(item?.penalised_tags) &&
        item.penalised_tags.length > 0,
      problemTitle: (() => {
        const tags = Array.isArray(item?.penalised_tags)
          ? item.penalised_tags
          : [];
        return tags.length ? `Penalised tags: ${tags.join(", ")}` : "";
      })(),
      stackIconStyle: stackTint ? { color: stackTint } : {},
      stackTileStyle,
      onStackMat: isStackExpanded && stackHue !== null,
      rating: shownScore(item),
      ratingLock: ratingBlock(item),
    };
  });

  return { items, start: canvasStart };
});

const filmstripCanvasWindow = computed(() => filmstripCanvasData.value.items);

watch(
  () => (open.value ? filmstripCanvasWindow.value : null),
  (items) => {
    if (!items) {
      // A fresh map per open: the next open reads current versions, and a read
      // still out lands in a map nothing draws from.
      filmstripThumbs.value = new Map();
      return;
    }
    const thumbs = filmstripThumbs.value;
    const ids = [
      ...new Set(
        items
          .filter((item) => !item.thumbnail && item.id != null)
          .map((item) => String(item.id)),
      ),
    ].filter((id) => !thumbs.has(id));
    if (!ids.length) return;
    for (const id of ids) thumbs.set(id, null);
    getThumbnails(ids)
      .catch((e) => {
        console.warn("Couldn't read the filmstrip thumbnails", ids, e);
        return {};
      })
      .then((answer) => {
        // An id the read has no URL for keeps the plain one.
        for (const id of ids) {
          thumbs.set(
            id,
            answer[id]?.thumbnail ?? `/pictures/thumbnails/${id}.webp`,
          );
        }
      });
  },
);

// ── Boxes on demand ────────────────────────────────────────────────────────
//
// A box is drawn while the reader asks about what it outlines. Pointing at a
// face crop in Info draws that face's box, and clicking the crop keeps it on
// until clicked again or the picture changes; pointing at a tag the object
// detector found draws its box; holding B draws every box. The one global
// switch is the toolbar's Segmentation boxes, which keeps the detection boxes
// on. Pointing at a face on the picture rings its crop in Info.
const boxesHeld = ref(false);
const hoveredFaceIdx = ref(null);
const pinnedFaceIdxs = ref(new Set());
const pictureFaceIdx = ref(null);
const hoveredTagLabel = ref(null);
// The pencil on Faces: the panel of person pickers, one per face.
const namingFaces = ref(false);

function closeFacesPanel() {
  // A press in the new-person dialog a face row opened lands outside the
  // panel; the panel stays so focus can return to that row's picker.
  if (createPersonOpen.value) return;
  namingFaces.value = false;
}

function drawFaceFromPanel() {
  namingFaces.value = false;
  beginDrawMode("face");
}

/** Skin detail's "Name the person…": the faces panel lives on Info. */
function nameFacesFromSkinDetail() {
  sidebarTab.value = "info";
  namingFaces.value = true;
}
// Boxes stand down while the selection tools are out, also when the Edit tab
// opens with B still held: B is the Brush there.
const boxesAll = computed(() => boxesHeld.value && !paintActive.value);
// The toolbar's Segmentation boxes toggle: every detection box, left on.
const showDetections = ref(false);
// Detection reads still images only, and the server refuses a deleted one.
const canSegment = computed(
  () =>
    !isReadOnly.value &&
    !props.inScrapheap &&
    !!image.value &&
    !isSupportedVideoFile(getLightboxFormat(image.value)),
);
// Pictures a Segment run was started on. The note says "started", not
// "running": a run that fails sends no signal to take an id out again.
const segmentStartedIds = ref(new Set());
// Reopening offers Segment again, also after a run that failed.
watch(open, () => segmentStartedIds.value.clear());

/** The labels the object detector found, folded for matching against tags. */
const detectionLabels = computed(
  () =>
    new Set(
      detectionBboxes.value
        .map((det) => String(det?.label ?? "").trim().toLowerCase())
        .filter(Boolean),
    ),
);

function detectionMatchesTag(det, tag) {
  if (!tag) return false;
  return (
    String(det?.label ?? "").trim().toLowerCase() ===
    String(tag).trim().toLowerCase()
  );
}

/** The face under the pointer on the picture, whose crop Info rings. */
function onStagePointerMove(event) {
  const faces = faceBboxes.value;
  if (!faces.length || paintActive.value || drawMode.value || isPanning.value) {
    pictureFaceIdx.value = null;
    return;
  }
  const media = mediaInnerRef.value?.querySelector("img");
  const rect = media?.getBoundingClientRect?.();
  const inside =
    !!rect &&
    event.clientX >= rect.left &&
    event.clientX <= rect.right &&
    event.clientY >= rect.top &&
    event.clientY <= rect.bottom;
  const at = inside ? getDrawPoint(event) : null;
  const idx = at
    ? faces.findIndex(
        (face) =>
          isValidOverlayBBox(face.bbox) &&
          at.x >= face.bbox[0] &&
          at.x <= face.bbox[2] &&
          at.y >= face.bbox[1] &&
          at.y <= face.bbox[3],
      )
    : -1;
  pictureFaceIdx.value = idx >= 0 ? idx : null;
}

// A box asked about on one picture is not asked about on the next, nor once
// the crop or chip that asked has gone out of sight (no mouseleave comes then).
watch(
  () => [image.value?.id, inspectorShown.value, sidebarTab.value],
  () => {
    hoveredFaceIdx.value = null;
    pictureFaceIdx.value = null;
    hoveredTagLabel.value = null;
  },
);

function togglePinnedFace(idx) {
  const pinned = new Set(pinnedFaceIdxs.value);
  // Letting go also drops its hover: a tap brings no mouseleave, so the box
  // would otherwise stay up after the second tap.
  if (pinned.delete(idx)) {
    if (hoveredFaceIdx.value === idx) hoveredFaceIdx.value = null;
  } else {
    pinned.add(idx);
  }
  pinnedFaceIdxs.value = pinned;
}

// Face indices name this picture's faces only.
watch(
  () => image.value?.id,
  () => {
    pinnedFaceIdxs.value = new Set();
  },
);

function onBoxesKeyup(event) {
  // Whatever is held by now: Shift or Caps Lock may have changed since the
  // press. And Meta, because macOS sends no keyup for a letter let go while ⌘
  // is down, which would leave the boxes on.
  if (letterFromEvent(event) === "b" || event.key === "Meta") releaseBoxes();
}

function releaseBoxes() {
  boxesHeld.value = false;
}

const drawMode = ref(null);
const drawState = ref({
  active: false,
  startX: 0,
  startY: 0,
  currentX: 0,
  currentY: 0,
});
const drawSubmitInFlight = ref(false);

const drawModeLabel = computed(() => {
  if (drawMode.value === "face") return "face";
  return "";
});

function beginDrawMode(mode) {
  if (!mode) return;
  drawMode.value = mode;
  drawState.value = {
    active: false,
    startX: 0,
    startY: 0,
    currentX: 0,
    currentY: 0,
  };
}

function clearDrawMode() {
  drawMode.value = null;
  drawSubmitInFlight.value = false;
  drawState.value = {
    active: false,
    startX: 0,
    startY: 0,
    currentX: 0,
    currentY: 0,
  };
}

const imgRef = ref(null);
const videoRef = ref(null);
const lightboxCanvasRef = ref(null);
const mediaInnerRef = ref(null);
const videoMeta = ref({ duration: null });
// The time of the video's first frame on its own timeline: 0 for most clips,
// later for a stream that starts after 0 s, which the browser keeps (a seek to
// t shows the frame stamped t). The storyboard's tiles count from it. Null
// until the loaded clip shows its first frame.
const videoOrigin = ref(null);
let videoOriginLoad = 0;
const videoError = ref(null); // set to MediaError when browser can't play the video

// The lightbox covers the grid, so the keyboard must not stay behind it:
// opening moves focus to the stage, the lightbox's focus home, and Tab and
// Shift+Tab wrap inside it while it is open. On the host as well as `open`,
// because the teleport into the host moves the element and drops its focus.
// Focus already inside (a field the open was asked from) stays put.
const lightboxRootRef = ref(null);
watch(
  [open, lightboxHost],
  ([isOpen]) => {
    if (!isOpen) {
      document.removeEventListener("focusin", keepFocusOffCoveredGrid);
      return;
    }
    document.addEventListener("focusin", keepFocusOffCoveredGrid);
    if (lightboxRootRef.value?.contains(document.activeElement)) return;
    lightboxCanvasRef.value?.focus({ preventScroll: true });
  },
  { flush: "post" },
);
onUnmounted(() => {
  document.removeEventListener("focusin", keepFocusOffCoveredGrid);
});

/**
 * The title bar and the sidebar stay in view beside the lightbox, and Tab
 * from them walks on in page order into the grid under it. Focus that lands
 * in the covered part of the frame (the host's parent) goes to the stage.
 * The grid is not made `inert` instead: its status region must still speak.
 */
function keepFocusOffCoveredGrid(event) {
  const covered = lightboxHost.value?.parentElement;
  const root = lightboxRootRef.value;
  const target = event.target;
  if (!covered || !root || !(target instanceof Element)) return;
  if (!covered.contains(target) || root.contains(target)) return;
  lightboxCanvasRef.value?.focus({ preventScroll: true });
}

// A <details>' summary is a native stop too (the Recipe tab's Workflow JSON).
// Any other <summary> reports tabIndex -1, and the filter below drops it.
const TAB_STOPS =
  'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), summary, [tabindex]:not([tabindex="-1"])';

/** The tab stops inside the lightbox, in document order. */
function lightboxTabStops(root) {
  return [...root.querySelectorAll(TAB_STOPS)].filter(
    (el) =>
      el.tabIndex >= 0 &&
      !el.closest("[inert]") &&
      (el.checkVisibility?.({ visibilityProperty: true }) ?? true),
  );
}

/**
 * Wrap Tab at the lightbox's edges: past the last stop to the first, before
 * the first to the last. Inside, the browser's own order runs. Menus the
 * lightbox teleports out are not inside it, so their keys never come here.
 * A native player's controls are the exception: focus on any of them reports
 * as the <video>, so the browser walks them and then the stops after it.
 */
function keepTabInside(event) {
  const root = lightboxRootRef.value;
  if (!root) return;
  const active = document.activeElement;
  if (active instanceof HTMLMediaElement && active.controls) return;
  const stops = lightboxTabStops(root);
  const at = stops.indexOf(document.activeElement);
  const atEdge = event.shiftKey ? at <= 0 : at === stops.length - 1 || at < 0;
  if (!atEdge) return;
  event.preventDefault();
  const ordered = event.shiftKey ? [...stops].reverse() : stops;
  // A stop the browser refuses (hidden in a way the check above misses) is
  // skipped: ask whether focus landed, as GridActionPill's focusFirstIn does.
  for (const candidate of ordered) {
    candidate.focus();
    if (document.activeElement === candidate) return;
  }
  lightboxCanvasRef.value?.focus({ preventScroll: true });
}

// On a video the filmstrip's band shows the clip's frames instead (#2147),
// one switch away from the set's pictures. The choice holds while the
// lightbox steps: pictures always show the filmstrip, videos what was last
// chosen. A clip whose storyboard cannot be made keeps the filmstrip.
const BAND_PICTURES = {
  id: "pictures",
  label: "Pictures in this view",
  icon: "image-multiple",
};
const BAND_CLIP = { id: "clip", label: "Frames of this clip", icon: "movie" };
const bandShows = ref("clip");
const storyboardMissingId = ref(null);
const storyboardShown = computed(
  () =>
    Boolean(image.value?.id) &&
    isSupportedVideoFile(getLightboxFormat(image.value)) &&
    storyboardMissingId.value !== image.value.id,
);
// The thumbnail's cache-buster, so a rewritten file's frames are fetched anew.
const storyboardSrc = computed(() => {
  const version = String(image.value?.thumbnail || "").match(/[?&]v=([^&]+)/);
  return pictureStoryboardUrl(image.value?.id, {
    version: version ? decodeURIComponent(version[1]) : undefined,
  });
});

const bandOptions = computed(() => [
  BAND_PICTURES,
  ...(storyboardShown.value ? [BAND_CLIP] : []),
]);
/** What the band shows now: the choice, where this picture offers it. */
const band = computed({
  get: () => {
    if (bandShows.value === "clip" && storyboardShown.value) return "clip";
    return "pictures";
  },
  set: (value) => {
    bandShows.value = value;
  },
});

// Back on the pictures, show where this one sits: the strip was hidden, so
// nothing revealed it while the lightbox stepped.
watch(
  () => band.value !== "pictures",
  (other) => {
    if (other) return;
    nextTick(() => {
      const idx = filmstripCurrentIndex.value;
      if (idx !== undefined) filmstripRef.value?.reveal?.(idx, { centre: true });
    });
  },
);
// Derive the video src from id + format only - deliberately excludes pixel_sha
// so the URL stays stable across metadata merges (which would otherwise abort
// the in-progress download). Returns '' while format is not yet known, which
// also keeps the <video> element from being created prematurely via v-if.
const originalVideoSrc = computed(() => {
  const id = image.value?.id;
  const fmt = image.value?.format;
  if (!id || !fmt || !isSupportedVideoFile(`file.${fmt}`)) return "";
  return appendShareToken(
    `${backendUrl.value}/pictures/${id}.${fmt.toLowerCase()}`,
  );
});
const videoSrc = computed(() =>
  originalVideoSrc.value && videoCopy.value?.state === "ready"
    ? pictureVideoCopyUrl(image.value.id)
    : originalVideoSrc.value,
);

// ── Playable copies and the waveform (#2807) ──────────────────────────────
// The browser says it cannot play the original (MEDIA_ERR_SRC_NOT_SUPPORTED)
// and only then is a copy asked for: made at once when it is quick, offered
// with its estimate when not, polled while it is made. The copy carries on on
// the server when the lightbox steps away; coming back asks again and is told
// `preparing` or `ready`. A copy that will not play either ends at the plain
// box: it never asks again.
const COPY_POLL_MS = 2000;
const videoCopy = ref(null);
const videoErrorRef = ref(null);
const videoDownloadRef = ref(null);
const copyNotice = computed(() => videoCopyNotice(videoCopy.value));
// Bumped whenever the clip's copy is no longer this lightbox's business
// (stepped away, closed, asked afresh), so a late answer or tick is dropped.
let copyRun = 0;
let copyPollTimer = 0;

function stopVideoCopy() {
  copyRun += 1;
  window.clearTimeout(copyPollTimer);
  copyPollTimer = 0;
  videoCopy.value = null;
}

async function askForCopy(confirm) {
  const id = image.value?.id;
  if (!id) return;
  stopVideoCopy();
  const run = copyRun;
  videoCopy.value = { state: "asking" };
  // The offer's button goes with the offer: keep the keyboard in the box.
  if (confirm) nextTick(() => videoDownloadRef.value?.focus?.());
  await settleVideoCopy(id, run, () =>
    requestVideoCopy(id, { confirm }).catch((err) => {
      // A read-only share token may not start a copy (the POST is refused),
      // but it may watch one that exists or is being made.
      if (err?.response?.status !== 403) throw err;
      return fetchVideoCopyStatus(id);
    }),
  );
}

async function settleVideoCopy(id, run, read) {
  let status;
  try {
    status = await read();
  } catch (err) {
    console.warn(`Could not get a playable copy of picture ${id}`, err);
    status = { state: "failed" };
  }
  if (run !== copyRun) return;
  videoCopy.value = status;
  if (status?.state === "ready") {
    // The box goes and the <video> comes back on the copy; focus that was in
    // the box moves to the stage holding it rather than dropping to the page.
    const hadFocus = videoErrorRef.value?.contains(document.activeElement);
    videoError.value = null;
    if (hadFocus) nextTick(() => lightboxCanvasRef.value?.focus());
  } else if (status?.state === "preparing") {
    copyPollTimer = window.setTimeout(
      () => settleVideoCopy(id, run, () => fetchVideoCopyStatus(id)),
      COPY_POLL_MS,
    );
  }
}

function downloadOriginalVideo() {
  const link = document.createElement("a");
  link.href = originalVideoSrc.value;
  link.download = "";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

// Any answer but a 200 with peaks means no lane: never an error state.
const waveform = ref(null);
watch(
  () => storyboardShown.value && image.value?.id,
  async (id) => {
    waveform.value = null;
    if (!id) return;
    try {
      const data = await fetchWaveform(id);
      if (image.value?.id === id && data?.peaks?.length) waveform.value = data;
    } catch (err) {
      console.info(
        `No waveform for picture ${id} (${err?.response?.status ?? err})`,
      );
    }
  },
  { immediate: true },
);
// A cold overlay route initially knows only the picture id. An extension-less
// `/pictures/{id}` is the JSON detail endpoint, not media: mounting it as an
// <img> yields a successful HTTP response followed by a decode error. Wait for
// the metadata/grid record to provide the real format before creating the
// native image element.
function buildFullImageSrc(data) {
  const id = data?.id;
  const fmt = MediaFormat(data);
  if (!id || !fmt || isSupportedVideoFile(`file.${fmt}`)) return "";
  return getFullImageUrl(data);
}

function knownOrientation(value) {
  if (value === null || value === undefined || value === "") return null;
  const orientation = Number(value);
  return Number.isFinite(orientation) ? orientation : null;
}

// A cold-opened row can still arrive with `orientation: null` while the
// backfill catches up. In that case metadata may later confirm a known
// orientation for the same bytes; switching `fullImageSrc` at that moment would
// remount the keyed <img> and flash blank. Keep rendering the first URL until
// orientation moves between two known values (the actual in-place rotate case).
const pinnedOrientation = ref(undefined);
watch(
  () => [image.value?.id, image.value?.orientation],
  ([id, orientation], [previousId, previousOrientation] = []) => {
    if (!id) {
      pinnedOrientation.value = undefined;
      return;
    }
    const currentKnown = knownOrientation(orientation);
    const previousKnown = knownOrientation(previousOrientation);
    if (id !== previousId) {
      const hasInitialUrl = Boolean(buildFullImageSrc(image.value));
      pinnedOrientation.value =
        currentKnown === null && hasInitialUrl ? null : undefined;
      return;
    }
    if (
      pinnedOrientation.value === null &&
      currentKnown !== null &&
      (isRotateMetadataInFlight(String(id)) ||
        (previousKnown !== null && currentKnown !== previousKnown))
    ) {
      pinnedOrientation.value = undefined;
    }
  },
  { immediate: true },
);
// Per picture, moves when the server says that picture's pixels changed (`refreshPicturePixels`): new pixels change
// the bitmap under the same id and orientation, so the URL alone would be read from the browser's cache. Stepping to
// another picture moves none, so every other picture is still read from the cache. Nor does a new thumbnail address:
// the grid swaps its placeholder for the server's own soon after it draws, which says nothing about the pixels.
const pixelStamps = ref({});
function bumpPixelStamp(id) {
  if (id == null) return;
  pixelStamps.value = { ...pixelStamps.value, [id]: (pixelStamps.value[id] ?? 0) + 1 };
}
const fullImageSrc = computed(() => {
  if (!image.value) return "";
  const src =
    pinnedOrientation.value === null
      ? buildFullImageSrc({ ...image.value, orientation: null })
      : buildFullImageSrc(image.value);
  const stamp = pixelStamps.value[image.value.id];
  if (!src || !stamp) return src;
  return `${src}${src.includes("?") ? "&" : "?"}p=${stamp}`;
});

// How long the outgoing picture stays up while the next one loads (#3774).
// ponytail: one flat ceiling; past it the new picture shows as it streams in.
const LIGHTBOX_SWAP_WAIT_MS = 2000;

// Every picture held off-screen: the one being stepped to, and the ones
// `lightboxWindow` says to keep ready.
const imageWindow = useImageWindow({ parallel: 2 });

// The URL the <img> shows. Stepping to the next picture used to swap the keyed
// <img> at once, so the stage stood empty until the new file arrived and
// decoded. Now the picture on screen stays until the next one is decoded, and
// the two change in one frame. With nothing decoded on screen (first open,
// after a video, a broken or half-loaded picture) there is nothing to hold, so
// the new URL goes in at once and streams in as before.
const shownImageSrc = ref("");
// Picture to video: the picture stays up, the video hidden behind it, until
// the video has its first frame (`loadeddata`), fails, or the ceiling passes.
const heldImageSrc = ref("");
let videoHoldTimer = null;
function releaseVideoHold() {
  clearTimeout(videoHoldTimer);
  videoHoldTimer = null;
  if (!heldImageSrc.value) return;
  heldImageSrc.value = "";
  // The video was measured hidden; measure it where it now stands.
  scheduleLightboxDimsUpdate();
}
watch(
  fullImageSrc,
  (src) => {
    const el = imgRef.value;
    const decoded = Boolean(el?.complete && el.naturalWidth);
    if (!src && decoded && videoSrc.value) {
      clearTimeout(videoHoldTimer);
      heldImageSrc.value = el.getAttribute("src");
      videoHoldTimer = setTimeout(releaseVideoHold, LIGHTBOX_SWAP_WAIT_MS);
    } else if (src) {
      releaseVideoHold();
    }
    if (!src || !decoded) {
      shownImageSrc.value = src;
      return;
    }
    if (src === shownImageSrc.value) return;
    void imageWindow.ready(src, LIGHTBOX_SWAP_WAIT_MS).then(() => {
      // Overtaken: the reader stepped on again meanwhile.
      if (fullImageSrc.value === src) shownImageSrc.value = src;
    });
  },
  { immediate: true },
);
// Closed during a hold: the next open must not mount the outgoing URL.
watch(open, (isOpen) => {
  if (isOpen) return;
  shownImageSrc.value = fullImageSrc.value;
  releaseHolds();
});

// Leaving a video (to a picture or another video): its element goes or is
// emptied, so its last frame is copied onto a canvas first and stays up, the
// incoming media hidden behind it, until that media loads, fails, or the
// ceiling passes. Copying is a GPU blit; no encoding, and a cross-origin video
// only taints the canvas, which is never read back.
const heldFrame = shallowRef(null);
let frameHoldTimer = null;
let paintedFrame = null;
function releaseFrameHold() {
  clearTimeout(frameHoldTimer);
  frameHoldTimer = null;
  if (!heldFrame.value) return;
  heldFrame.value = null;
  paintedFrame = null;
  scheduleLightboxDimsUpdate();
}
function releaseHolds() {
  releaseVideoHold();
  releaseFrameHold();
}
// Each load of the <video> (a new picture, a copy, a reopen) reads its first
// shown frame's time. The app does not seek the video before then, so that
// frame is the clip's first; only a place handed over by the other window is
// sought earlier, and it brings the start with it (`applyPendingVideo`). Neither `currentTime` at load (0) nor `seekable`
// (from 0) says where the stream starts. A seek from the video's own controls
// before that frame shows puts the sought frame first, so the time it reports
// is not the start, and the strip stays unseekable for this load.
function watchVideoOrigin(event) {
  const el = event.target;
  const load = ++videoOriginLoad;
  videoOrigin.value = null;
  if (typeof el.requestVideoFrameCallback !== "function") {
    console.warn(
      "This browser cannot report a video frame's time; the storyboard shows the clip's frames but does not seek",
    );
    return;
  }
  let sought = false;
  const onSeeking = () => {
    sought = true;
  };
  el.addEventListener("seeking", onSeeking, { once: true });
  el.requestVideoFrameCallback((_now, frame) => {
    el.removeEventListener("seeking", onSeeking);
    if (load !== videoOriginLoad) return;
    if (sought) {
      if (videoOrigin.value !== null) return;
      console.warn(
        "The video was sought before its first frame was shown, so where it starts is unknown; the storyboard does not seek until the video loads again",
      );
      return;
    }
    videoOrigin.value = frame.mediaTime;
  });
}
function captureVideoFrame(el) {
  if (!el || el.readyState < 2 || !el.videoWidth || !el.videoHeight) {
    return null;
  }
  const canvas = document.createElement("canvas");
  canvas.width = el.videoWidth;
  canvas.height = el.videoHeight;
  try {
    canvas.getContext("2d").drawImage(el, 0, 0);
  } catch (err) {
    console.warn(
      "Could not copy the video's last frame; the stage is empty until the next picture loads",
      err,
    );
    return null;
  }
  return canvas;
}
watch(videoSrc, (src, previousSrc) => {
  // A close empties the video too; nothing is held for the next open.
  if (!previousSrc || !open.value) return;
  const frame = captureVideoFrame(videoRef.value);
  if (!frame) return;
  clearTimeout(frameHoldTimer);
  paintedFrame = null;
  heldFrame.value = frame;
  frameHoldTimer = setTimeout(releaseFrameHold, LIGHTBOX_SWAP_WAIT_MS);
});
function paintHeldFrame(el) {
  if (!el || !heldFrame.value || paintedFrame === heldFrame.value) return;
  try {
    el.getContext("2d").drawImage(heldFrame.value, 0, 0);
    paintedFrame = heldFrame.value;
  } catch (err) {
    console.warn("Could not draw the held video frame", err);
  }
}

/** The <img> only once it shows the open picture, never the outgoing one. */
function openPictureImgEl() {
  const el = imgRef.value;
  return el && el.getAttribute("src") === fullImageSrc.value ? el : null;
}
const lightboxDims = ref({
  width: 1,
  height: 1,
  naturalWidth: 1,
  naturalHeight: 1,
  offsetX: 0,
  offsetY: 0,
});
const lightboxReady = computed(() => {
  const dims = lightboxDims.value;
  return (
    Number.isFinite(dims.width) &&
    Number.isFinite(dims.height) &&
    Number.isFinite(dims.naturalWidth) &&
    Number.isFinite(dims.naturalHeight) &&
    dims.width > 1 &&
    dims.height > 1 &&
    dims.naturalWidth > 1 &&
    dims.naturalHeight > 1
  );
});

function clamp(value, min, max) {
  return Math.max(min, Math.min(max, value));
}

function getDrawPoint(event) {
  if (!lightboxReady.value) return null;
  const innerEl = mediaInnerRef.value;
  if (!innerEl) return null;
  const rect = innerEl.getBoundingClientRect();
  const dims = lightboxDims.value;
  // The bounding rect is the TRANSFORMED box (pan + continuous scale), while
  // dims are layout-space, so the cursor divides through the CSS scale before
  // the layout-space mapping. At fit the scale is 1 and this is a no-op.
  const cssScale = mediaScale.value || 1;
  const localX = (event.clientX - rect.left) / cssScale - (dims.offsetX || 0);
  const localY = (event.clientY - rect.top) / cssScale - (dims.offsetY || 0);
  const clampedX = clamp(localX, 0, dims.width);
  const clampedY = clamp(localY, 0, dims.height);
  const imgX = (clampedX * dims.naturalWidth) / dims.width;
  const imgY = (clampedY * dims.naturalHeight) / dims.height;
  return {
    x: clamp(imgX, 0, dims.naturalWidth),
    y: clamp(imgY, 0, dims.naturalHeight),
  };
}

const drawRectStyle = computed(() => {
  if (!drawMode.value) return null;
  const state = drawState.value;
  if (!state.active) return null;
  const dims = lightboxDims.value;
  const x1 = Math.min(state.startX, state.currentX);
  const y1 = Math.min(state.startY, state.currentY);
  const x2 = Math.max(state.startX, state.currentX);
  const y2 = Math.max(state.startY, state.currentY);
  const left = (dims.offsetX || 0) + (x1 * dims.width) / dims.naturalWidth;
  const top = (dims.offsetY || 0) + (y1 * dims.height) / dims.naturalHeight;
  const width = ((x2 - x1) * dims.width) / dims.naturalWidth;
  const height = ((y2 - y1) * dims.height) / dims.naturalHeight;
  return {
    left: `${left || 0}px`,
    top: `${top || 0}px`,
    width: `${width || 0}px`,
    height: `${height || 0}px`,
  };
});

function onDrawStart(event) {
  if (!drawMode.value) return;
  const point = getDrawPoint(event);
  if (!point) return;
  drawState.value = {
    active: true,
    startX: point.x,
    startY: point.y,
    currentX: point.x,
    currentY: point.y,
  };
  if (event.currentTarget?.setPointerCapture) {
    event.currentTarget.setPointerCapture(event.pointerId);
  }
}

function onDrawMove(event) {
  if (!drawMode.value || !drawState.value.active) return;
  const point = getDrawPoint(event);
  if (!point) return;
  drawState.value = {
    ...drawState.value,
    currentX: point.x,
    currentY: point.y,
  };
}

async function onDrawEnd(event) {
  if (!drawMode.value || !drawState.value.active) return;
  if (drawSubmitInFlight.value) return;
  drawSubmitInFlight.value = true;
  const state = drawState.value;
  const x1 = Math.min(state.startX, state.currentX);
  const y1 = Math.min(state.startY, state.currentY);
  const x2 = Math.max(state.startX, state.currentX);
  const y2 = Math.max(state.startY, state.currentY);
  drawState.value = { ...drawState.value, active: false };
  try {
    event?.currentTarget?.releasePointerCapture(event.pointerId);
  } catch {
    /* pointer already released */
  }
  if (Math.abs(x2 - x1) < 5 || Math.abs(y2 - y1) < 5) {
    clearDrawMode();
    return;
  }
  if (!image.value?.id || !backendUrl.value) {
    clearDrawMode();
    return;
  }
  const capturedImageId = image.value.id;
  const payload = { bbox: [x1, y1, x2, y2], frame_index: 0 };
  try {
    if (drawMode.value === "face") {
      await addPictureFace(capturedImageId, payload);
      await fetchFaceBboxes(capturedImageId);
      emit("lightbox-change", {
        imageId: capturedImageId,
        fields: { faces: true },
      });
    }
  } catch (e) {
    console.error("Failed to create box", e);
    noticeStore.error(
      `Couldn't create that ${drawModeLabel.value} box. ${errorDetail(e) || e?.message || "Please try again."}`,
      { key: "lightbox-create-box" },
    );
  } finally {
    clearDrawMode();
  }
}

function onDrawCancel(event) {
  try {
    event?.currentTarget?.releasePointerCapture(event.pointerId);
  } catch {
    /* pointer already released */
  }
  clearDrawMode();
}
// ── Paint: the Edit tab's selection and crop ───────────────────────────────
//
// Here and not with the Edit block above: it reads `lightboxDims`. The tools
// are out only while the Edit tab is the one on screen, so every other tab
// keeps the lightbox's own pointer and keys.
const paint = usePaintSelection({
  pictureId: computed(() => image.value?.id ?? null),
  dims: lightboxDims,
});
const paintActive = computed(
  () =>
    editTabShown.value && inspectorShown.value && sidebarTab.value === "edit",
);
// ── Detail face: pick a face, then the Run popup on the face detailer ─────
/** The Edit tab's What: change or skin. */
const editWhat = ref("change");
const skinFoot = ref(null);
/** A skin-detail result: the picture it was made from and the people spec it was drawn with. */
const resultSkin = ref(null);
/** Then: a Detail face run also draws the result's skin detail on each output. On by default. */
const thenOn = ref(true);
watch(
  () => image.value?.id,
  async (id) => {
    resultSkin.value = null;
    if (!id) return;
    try {
      const origin = await getSkinDetailOriginal(id);
      if (image.value?.id !== id) return;
      if (origin?.original_id && origin.people && Object.keys(origin.people).length) {
        resultSkin.value = { originalId: origin.original_id, people: origin.people };
      }
    } catch (err) {
      // Then is only offered on a result; a picture whose skin detail cannot be read has none to offer.
      console.warn(`Couldn't read the skin detail of picture ${id}`, err);
    }
  },
  { immediate: true },
);
const facePick = useFacePick({
  pictureId: computed(() => image.value?.id ?? null),
  pictureUrl: fullImageSrc,
  runDialogStore,
  // The Edit tab's checkbox, right above the button that opens the popup.
  stack: () => editPanelRef.value?.stack() ?? true,
  // Then: the run goes on the original, and the result's skin detail rides along.
  skinDetailThen: () =>
    thenOn.value && resultSkin.value
      ? { pictureId: resultSkin.value.originalId, people: resultSkin.value.people }
      : null,
});
const detailFaceBlocked = computed(
  () =>
    !image.value ||
    isSupportedVideoFile(getLightboxFormat(image.value)) ||
    paint.hasSelection.value,
);
const detailFaceTitle = computed(() => {
  if (image.value && isSupportedVideoFile(getLightboxFormat(image.value))) {
    return "Detail faces works on still pictures";
  }
  if (paint.hasSelection.value) return SELECTION_BLOCKS_REASON;
  return facePick.state.active
    ? "Stop picking faces"
    : "Redraw one or more faces, each with its person's LoRA";
});
const addKey = isApplePlatform() ? "⌘" : "Ctrl";
const facePickBarText = computed(() => {
  const [face, ...more] = facePick.picked.value;
  if (facePick.state.loading) return "Finding the faces…";
  if (!face) return facePick.confirmReason.value;
  if (more.length) return `${more.length + 1} faces picked`;
  const who = facePick.nameOf(face);
  return who ? `${who}'s face` : "This face";
});
function toggleFacePick() {
  // One mode at a time: the paint tools are put down, as Crop puts them down.
  if (!facePick.state.active) paint.setTool(null);
  facePick.toggle();
}
/** A face's box on the media, in the space the face overlays use. */
function facePickBoxStyle(face) {
  const { width, height } = facePick.state;
  const dims = lightboxDims.value;
  if (!width || !height || !dims?.naturalWidth) return { display: "none" };
  // The detail boxes are in the picture as shown; the overlay maps pixels of
  // the natural size, which is the same picture at another scale.
  const sx = dims.naturalWidth / width;
  const sy = dims.naturalHeight / height;
  const [x1, y1, x2, y2] = face.bbox;
  const { left, top, width: w, height: h, display } = getOverlayBoxStyle(
    [x1 * sx, y1 * sy, x2 * sx, y2 * sy],
    "",
  );
  return { left, top, width: w, height: h, display };
}
// Another picture, or the Edit tab off screen, puts the mode down.
watch(
  () => [image.value?.id, paintActive.value],
  () => {
    if (facePick.state.active) facePick.stop();
  },
);
watch(
  () => paint.tool.value,
  (tool) => {
    if (tool && facePick.state.active) facePick.stop();
  },
);
watch(editWhat, (what) => {
  if (what !== "change" && facePick.state.active) facePick.stop();
});
watch(
  () => runDialogStore.facePickAgain,
  () => {
    if (!paintActive.value) return;
    paint.setTool(null);
    void facePick.start({ keep: true });
  },
);
// ── Extend: the view holds the extended canvas ─────────────────────────────
// The layout already fits the picture to the stage, so the canvas is fitted
// by scaling the media down: the picture at EXTEND_FIT of the stage with
// nothing added, the extended canvas at EXTEND_FIT of it as it grows, centred.
// Refitted when a drag ends, never during one: a refit moves the edge under
// the pointer, and the next move would read that as more drag.
const EXTEND_FIT = 0.6;
// How near an edge, in screen pixels, a press takes hold of it.
const EXTEND_GRAB_PX = 12;
const extendFitted = ref(null);
const extendView = computed(() =>
  paintActive.value && paint.extending.value ? extendFitted.value : null,
);
/** The CSS scale the media is drawn at: the zoom's, or Extend's. */
const mediaScale = computed(
  () => extendView.value?.scale ?? zoom.transformScale.value,
);
// The sides under the pointer with Extend in hand, as `left,top`.
const extendHot = ref("");
const extendCursor = computed(() => {
  const hot = extendHot.value;
  if (hot === "left,top" || hot === "right,bottom") return "nwse";
  if (hot === "right,top" || hot === "left,bottom") return "nesw";
  return hot === "left" || hot === "right" ? "ew" : "ns";
});

function fitExtendView() {
  const canvas = lightboxCanvasRef.value;
  const pad = stagePadding();
  const stageWidth = (canvas?.clientWidth || 0) - pad.x;
  const stageHeight = (canvas?.clientHeight || 0) - pad.y;
  const { width, height, naturalWidth, naturalHeight } = lightboxDims.value;
  if (stageWidth <= 1 || stageHeight <= 1 || !(naturalWidth > 1)) {
    extendFitted.value = null;
    return;
  }
  const { left, top, right, bottom } = paint.extension;
  // The new area in layout pixels, where the picture is `width` wide.
  const l = (left * width) / naturalWidth;
  const r = (right * width) / naturalWidth;
  const t = (top * height) / naturalHeight;
  const b = (bottom * height) / naturalHeight;
  const scale =
    EXTEND_FIT *
    Math.min(stageWidth / (width + l + r), stageHeight / (height + t + b));
  extendFitted.value = {
    scale,
    x: ((l - r) / 2) * scale,
    y: ((t - b) / 2) * scale,
  };
}

watch(
  [
    () => paintActive.value && paint.extending.value,
    () => paint.draft.value?.tool === "extend",
    () => [paint.extension.left, paint.extension.top],
    () => [paint.extension.right, paint.extension.bottom],
    () => [lightboxDims.value.width, lightboxDims.value.height],
  ],
  ([on, dragging]) => {
    if (!on) {
      extendHot.value = "";
      return;
    }
    if (dragging) return;
    // Out of any zoom first: the view is Extend's own fit.
    if (!zoom.atFit.value) zoom.snapTo(zoom.fitScale.value);
    afterOwnZoom();
    fitExtendView();
  },
  { immediate: true },
);

// A stage resize along the axis the bare picture is not fitted by leaves its
// layout size, and so the watch above, unchanged, while the extended canvas's
// fit has changed: refit on the stage's own size too, between drags.
let extendStageObserver = null;
watch(
  () =>
    paintActive.value && paint.extending.value ? lightboxCanvasRef.value : null,
  (canvas) => {
    extendStageObserver?.disconnect();
    extendStageObserver = null;
    if (!canvas || typeof ResizeObserver === "undefined") return;
    extendStageObserver = new ResizeObserver(() => {
      if (paint.draft.value?.tool !== "extend") fitExtendView();
    });
    extendStageObserver.observe(canvas);
  },
);
onUnmounted(() => extendStageObserver?.disconnect());

/** A press point in fractions of the picture, past its edges too. */
function extendPoint(event) {
  if (!lightboxReady.value) return null;
  const rect = mediaInnerRef.value?.getBoundingClientRect();
  if (!rect) return null;
  const dims = lightboxDims.value;
  const cssScale = mediaScale.value || 1;
  const x = (event.clientX - rect.left) / cssScale - (dims.offsetX || 0);
  const y = (event.clientY - rect.top) / cssScale - (dims.offsetY || 0);
  return { x: x / dims.width, y: y / dims.height };
}

function extendTolerance() {
  const { width, height } = lightboxDims.value;
  const scale = mediaScale.value || 1;
  return {
    x: EXTEND_GRAB_PX / (width * scale),
    y: EXTEND_GRAB_PX / (height * scale),
  };
}

// The floating options strip, for the tools whose options act on the picture.
const paintOptionsShown = computed(
  () => MODE_TOOLS.has(paint.tool.value) || paint.tool.value === "crop",
);

// The pictures *Apply to* offers, from the grid's *Edit…* on a selection.
const applyToIds = ref([]);
watch(editRequest, (request) => {
  const ids = (request?.pictureIds || []).map(Number).filter(Boolean);
  applyToIds.value = ids.length > 1 ? ids : [];
  if (!request) return;
  openSidebar();
  chosenSidebarTab.value = "edit";
}, { immediate: true });
watch(open, (isOpen) => {
  if (isOpen) return;
  applyToIds.value = [];
  compare.value = null;
  filmstripPicks.value = [];
});

// The largest stored face, which Square on face frames.
const cropFramingsHere = computed(() => {
  const { naturalWidth, naturalHeight } = lightboxDims.value;
  const area = (box) => (box[2] - box[0]) * (box[3] - box[1]);
  const face = faceBboxes.value
    .map((row) => row.bbox)
    .reduce((best, box) => (!best || area(box) > area(best) ? box : best), null);
  return cropFramings(naturalWidth, naturalHeight, face);
});

/** Crop runs as the built-in `crop` plugin: a new picture in this stack. */
function applyCrop(box) {
  if (!image.value?.id || !box) return;
  const [left, top, width, height] = box;
  emit("run-plugin", {
    pluginName: "crop",
    pictureIds: [image.value.id],
    parameters: { left, top, width, height },
    stack: true,
  });
  paint.cropBox.value = null;
  paint.setTool(null);
}

function paintPoint(event) {
  const at = getDrawPoint(event);
  if (!at) return null;
  const { naturalWidth, naturalHeight } = lightboxDims.value;
  return { x: at.x / naturalWidth, y: at.y / naturalHeight };
}

function releasePaintPointer(event) {
  const target = event?.currentTarget;
  if (target?.hasPointerCapture?.(event.pointerId)) {
    target.releasePointerCapture(event.pointerId);
  }
}

function onPaintStart(event) {
  if (event.button !== 0) return;
  const extending = paint.tool.value === "extend";
  const at = extending ? extendPoint(event) : paintPoint(event);
  if (!at) return;
  paint.begin(at, {
    shift: event.shiftKey,
    alt: event.altKey,
    tolerance: extending ? extendTolerance() : undefined,
  });
  event.currentTarget?.setPointerCapture?.(event.pointerId);
}

function onPaintMove(event) {
  if (paint.tool.value === "extend") {
    const at = extendPoint(event);
    if (!at) return;
    if (paint.draft.value) {
      paint.move(at);
    } else {
      extendHot.value = extendSidesAt(
        at,
        paint.extension,
        {
          width: lightboxDims.value.naturalWidth,
          height: lightboxDims.value.naturalHeight,
        },
        extendTolerance(),
      ).join(",");
    }
    return;
  }
  if (!paint.draft.value) return;
  const at = paintPoint(event);
  if (at) paint.move(at);
}

/** Off the stage, no handle is under the pointer any more. */
function onPaintLeave() {
  if (!paint.draft.value) extendHot.value = "";
}

function onPaintEnd(event) {
  releasePaintPointer(event);
  paint.end();
}

function onPaintCancel(event) {
  releasePaintPointer(event);
  paint.cancel();
}

const PAINT_KEYS = new Map(
  PAINT_TOOLS.map((tool) => [tool.key.toLowerCase(), tool.id]),
);

/** A Paint tool's key, I to invert, or − / + for the size of the brush or
 * eraser in hand (= is + without Shift). True when the key was the toolbox's. */
function handlePaintKey(key) {
  const lower = String(key || "").toLowerCase();
  if (SIZED_TOOLS.has(paint.tool.value) && ["-", "+", "="].includes(lower)) {
    paint.stepBrushSize(lower === "-" ? -1 : 1);
    return true;
  }
  // Without a ComfyUI nothing reads a selection: only crop is a tool here.
  const keyTool = PAINT_KEYS.get(lower);
  if (keyTool && keyTool !== "crop" && !comfyuiConfigured.value) return false;
  if (PAINT_KEYS.has(lower)) {
    paint.tool.value = PAINT_KEYS.get(lower);
    return true;
  }
  if (lower === "i" && paint.hasSelection.value) {
    paint.invert();
    return true;
  }
  return false;
}

// ── Before / after: the original over an edit's result ─────────────────────
// Set by *Show it* (or a run's own result) when the lightbox steps from the
// original to what was made from it, and shown while that result is on screen.
const compare = ref(null);
const comparePosition = ref(50);
const compareShown = computed(
  () =>
    !!compare.value &&
    // Between versions, which are one size, it stays up while the next one loads.
    (lightboxReady.value || !!compare.value.versions) &&
    String(image.value?.id) === String(compare.value.resultId),
);
// The last measure of a picture that had loaded, for the same reason.
const compareDims = ref({ ...lightboxDims.value });
watch(
  [lightboxReady, lightboxDims],
  ([ready, dims]) => {
    if (ready) compareDims.value = { ...dims };
  },
  { deep: true, immediate: true, flush: "sync" },
);

// The cut follows the pointer anywhere on the picture. A native range spread
// over the whole picture only answers a press on its thumb in some browsers;
// it stays underneath for the keyboard.
function compareAt(event) {
  const rect = event.currentTarget.getBoundingClientRect();
  if (!rect.width) return;
  const at = ((event.clientX - rect.left) / rect.width) * 100;
  comparePosition.value = Math.round(Math.min(100, Math.max(0, at)));
}

function onCompareStart(event) {
  if (event.button !== 0) return;
  event.currentTarget.focus?.();
  event.currentTarget.setPointerCapture?.(event.pointerId);
  compareAt(event);
}

function onCompareMove(event) {
  if (event.currentTarget.hasPointerCapture?.(event.pointerId)) compareAt(event);
}

function onCompareEnd(event) {
  releasePaintPointer(event);
}

// The one way into a comparison: cut down the middle, the inspector on Info.
// A shut inspector stays shut. The Edit tab stays only while its next
// instruction is being typed: hiding the box would turn the rest of the
// sentence into lightbox shortcuts.
function openCompare(next) {
  compare.value = next;
  comparePosition.value = 50;
  void readCompareVersions(next);
  if (editPanelRef.value?.isDrafting?.()) return;
  if (document.activeElement?.closest?.(".edit-pane, .lightbox-skin-foot")) focusLightboxCanvas();
  sidebarTab.value = "info";
}

// Back to the result alone; the keyboard goes back to the picture.
function closeCompare() {
  compare.value = null;
  lightboxCanvasRef.value?.focus?.();
}

const COMPARE_SIDES = ["before", "after"];

const compareSideId = (side) =>
  side === "before" ? compare.value?.beforeId : compare.value?.resultId;

function compareLabel(side) {
  const current = compare.value || {};
  const version = current.versions?.find((v) => v.id === compareSideId(side));
  if (version) return version.name;
  return side === "before"
    ? current.beforeLabel || "Before"
    : current.afterLabel || "After";
}

// Out of the comparison onto one side: the picture under it (after) or the
// one laid over it (before).
function leaveCompare(side) {
  const beforeId = compare.value?.beforeId;
  closeCompare();
  if (side === "before" && beforeId) setLightboxImageById(beforeId);
}

// ── Versions: every try made from one original ────────────────────────────
// A comparison of two of them lists them all, in the trays that take the
// filmstrip's place (LightboxVersionTrays). `compare.versions` holds them and
// `compare.going` the ids on their way to the Scrapheap: nothing moves until
// the trays' button, and every other way out keeps them all.
const versionsShown = computed(() => compareShown.value && !!compare.value.versions);

// Left by an arrow key: the comparison is over, and nothing its trays held goes.
watch(
  () => String(image.value?.id ?? ""),
  (id) => {
    if (compare.value?.versions && id !== String(compare.value.resultId)) compare.value = null;
  },
);

// The filmstrip is drawn anew after the trays: it starts on the picture now on screen.
watch(versionsShown, (shown) => {
  if (shown) return;
  filmstripPlaced = false;
  revealInFilmstrip();
});

/** Reads the versions of the two pictures of a comparison just opened, when they are two of one picture's. */
async function readCompareVersions(opened) {
  const { resultId, beforeId } = opened;
  if (!beforeId || isReadOnly.value || props.inScrapheap) return;
  let versions;
  try {
    const answer = await getSkinDetailVersions(resultId);
    const listed = answer?.versions ?? [];
    const ids = listed.map((v) => String(v.picture_id));
    if (!ids.includes(String(resultId)) || !ids.includes(String(beforeId))) return;
    const names = versionNames(listed, answer.original_id);
    // The stack's own listing: a read of several members by id folds them under their cover.
    const rows = new Map(
      (await listStackPictures(answer.stack_id)).map((row) => [String(row.id), row]),
    );
    versions = listed
      .filter((v) => rows.has(String(v.picture_id)))
      .map((v) => {
        const id = String(v.picture_id);
        return {
          id,
          name: names.get(v.picture_id),
          original: v.picture_id === answer.original_id,
          locked: lockedSetsStore.isLocked(v.picture_id),
          thumb: pictureThumbnailUrl(v.picture_id),
          row: rows.get(id),
        };
      });
  } catch (err) {
    // The comparison stays the plain one, which moves no picture.
    console.warn(`Could not read the versions of picture ${resultId} to compare them:`, err);
    return;
  }
  // Closed, or another comparison opened, meanwhile.
  if (toRaw(compare.value) !== opened) return;
  compare.value = { ...opened, versions, going: [] };
}

/** The newest pick for each side, counted: an older one still loading gives way to it. */
const newestPick = { before: 0, after: 0 };

/** Puts a version on one side. The one already there, when it is the other side's, trades places with it. */
async function showVersion(id, side) {
  const pick = ++newestPick[side];
  const versions = compare.value?.versions;
  if (!versions || compareSideId(side) === id) return;
  const rowOf = (versionId) => versions.find((v) => v.id === versionId).row;
  // Read anew after the wait below: the other side may have got another version meanwhile.
  const sides = () => {
    const { beforeId, resultId } = compare.value;
    if (id === (side === "before" ? resultId : beforeId)) return [resultId, beforeId];
    return side === "before" ? [id, resultId] : [beforeId, id];
  };
  // Decoded first, so the picture on screen goes straight from one version to the next.
  const [, loadId] = sides();
  if (loadId !== compare.value.resultId) {
    const next = new Image();
    next.src = buildFullImageSrc(rowOf(loadId));
    await next.decode?.().catch((err) =>
      console.warn(`Could not load version ${loadId} ahead of showing it:`, err),
    );
    if (compare.value?.versions !== versions || pick !== newestPick[side]) return;
  }
  const shownId = compare.value.resultId;
  const [beforeId, resultId] = sides();
  if (resultId !== shownId) slotRowIn(rowOf(resultId), shownId);
  compare.value = {
    ...compare.value,
    beforeId,
    resultId,
    beforeSrc: buildFullImageSrc(rowOf(beforeId)),
  };
  if (resultId !== shownId) setLightboxImageById(resultId);
}

/** A version picked from a name's menu: the keyboard goes back to the name. */
async function pickVersion(id, side) {
  await showVersion(id, side);
  await nextTick();
  lightboxCanvasRef.value?.querySelector(`.paint-compare-tag--${side}`)?.focus();
}

/** The trays' button: leaves on After, or the first version kept, and moves the going ones to the Scrapheap. */
function tidyVersions() {
  const { versions, going, resultId } = compare.value;
  closeCompare();
  if (!going.length) return;
  if (going.includes(resultId)) {
    const kept = versions.find((v) => !going.includes(v.id));
    slotRowIn(kept.row, resultId);
    setLightboxImageById(kept.id);
  }
  operationStore.noteNextReceipt(
    SCRAPHEAP_MOVE_OP_TYPE,
    `Kept ${versions.length - going.length}`,
  );
  emit("delete-picture", null, { ids: [...going], exact: true });
}

/** A picture's row, from the lightbox's lists or else read by id. */
async function pictureRowById(id) {
  const key = String(id);
  const known = allImageById.value.get(key) || filmstripImageById.value.get(key);
  if (known) return known;
  try {
    const rows = await listPicturesByIds([key], { fields: "grid" });
    return Array.isArray(rows) ? rows[0] || null : null;
  } catch (err) {
    console.warn(`Could not read picture ${key} to compare it:`, err);
    return null;
  }
}

/**
 * Lay *beforeId* over *afterId*, cut at the slider, and show *afterId*. Any
 * two pictures: picked in the grid or the filmstrip. They are A and B, the
 * first picked on the left.
 */
async function startCompare(beforeId, afterId) {
  const [before, after] = await Promise.all([
    pictureRowById(beforeId),
    pictureRowById(afterId),
  ]);
  // Both read now: a pick the button could only guess at may be a video.
  const refusal = before && after ? compareBlockReason([before, after]) : null;
  if (refusal) {
    noticeStore.error(refusal, { key: "compare-start" });
    return false;
  }
  const beforeSrc = before ? buildFullImageSrc(before) : "";
  if (!beforeSrc) {
    noticeStore.error("Couldn't open the first picture to compare.", {
      key: "compare-start",
    });
    return false;
  }
  openCompare({
    resultId: String(afterId),
    beforeId: String(beforeId),
    beforeSrc,
    beforeLabel: "A",
    afterLabel: "B",
  });
  // From the filmstrip; the grid opens the lightbox on it itself.
  if (open.value && String(image.value?.id) !== String(afterId)) {
    setLightboxImageById(afterId);
  }
  return true;
}

watch(
  compareRequest,
  (request) => {
    if (request?.beforeId == null || request?.afterId == null) return;
    startCompare(request.beforeId, request.afterId);
  },
  { immediate: true },
);

// ── Filmstrip picks: Ctrl/Cmd-click, Shift-click ─────────────────────────
// Ids, in the order picked, as many as the reader picks: the grid's selection
// model. The picture on screen counts as the one selected until then, so the
// first Ctrl-click adds to it. Ctrl-click it to leave it out.
const filmstripPicks = ref([]);

// Going to another picture selects that one alone, as a plain click or an
// arrow does in the grid. Otherwise Delete would take picks made earlier, and
// not the picture being looked at.
watch(
  () => String(image.value?.id ?? ""),
  () => {
    if (filmstripPicks.value.length) filmstripPicks.value = [];
  },
);

function onFilmstripPick(item) {
  const id = item?.id == null ? "" : String(item.id);
  if (!id) return;
  const picks = filmstripPicks.value;
  const current = String(image.value?.id ?? "");
  if (picks.includes(id)) {
    filmstripPicks.value = picks.filter((pick) => pick !== id);
  } else if (!picks.length && current && current !== id) {
    filmstripPicks.value = [current, id];
  } else {
    filmstripPicks.value = [...picks, id];
  }
}

// Shift-click adds the run of thumbs from the last pick, or from the picture
// on screen when nothing is picked, up to this one. They are added in the
// direction of the run, so the thumb clicked is the last pick and the next
// Shift-click carries on from it.
function onFilmstripPickRange(item) {
  const id = item?.id == null ? "" : String(item.id);
  if (!id) return;
  const picks = filmstripPicks.value;
  const anchor = picks.length
    ? picks[picks.length - 1]
    : String(image.value?.id ?? "");
  const order = filmstripIndexById.value;
  const from = order.get(anchor);
  const to = order.get(id);
  if (from == null || to == null) {
    if (!picks.includes(id)) filmstripPicks.value = [...picks, id];
    return;
  }
  const run = filmstripImages.value
    .slice(Math.min(from, to), Math.max(from, to) + 1)
    .map((item) => (item?.id == null ? "" : String(item.id)))
    .filter((runId) => runId && !picks.includes(runId));
  if (to < from) run.reverse();
  if (run.length) filmstripPicks.value = [...picks, ...run];
}

const FILMSTRIP_PICK_REASON =
  "Ctrl-click a picture in the filmstrip to compare it with this one";
const FILMSTRIP_PICK_TWO_REASON =
  "Compare takes two pictures, or one to lay over this one";
const FILMSTRIP_COMPARE_NOTES = {
  ...COMPARE_NOTES,
  [FILMSTRIP_PICK_TWO_REASON]: "Pick two",
};

/** A filmstrip picture's row by id, or null when the lightbox has none. */
function filmstripRow(id) {
  return (
    filmstripImageById.value.get(String(id)) ||
    allImageById.value.get(String(id)) ||
    null
  );
}

/** What Compare lays over what for these ids: two as they are, one over the
 * picture on screen, else null. */
function filmstripComparePair(ids) {
  if (ids.length === 2) return ids;
  const current = image.value?.id == null ? "" : String(image.value.id);
  if (ids.length === 1 && current && ids[0] !== current) {
    return [current, ids[0]];
  }
  return null;
}

function filmstripCompareReasonFor(ids) {
  const pair = filmstripComparePair(ids);
  if (!pair) {
    return ids.length > 2 ? FILMSTRIP_PICK_TWO_REASON : FILMSTRIP_PICK_REASON;
  }
  // A pick whose row is not in the lightbox's lists is taken for a picture
  // here; `startCompare` reads both by id and refuses a video there.
  return compareBlockReason(
    pair.map((id) => filmstripRow(id) || { id, format: "png" }),
  );
}

const FILMSTRIP_STACK_PICK_REASON =
  "Ctrl-click or Shift-click thumbs to pick the pictures to stack";
const FILMSTRIP_STACK_SAME_REASON = "These pictures are already one stack";
const FILMSTRIP_STACK_NOTES = {
  [FILMSTRIP_STACK_PICK_REASON]: "Pick two or more",
  [FILMSTRIP_STACK_SAME_REASON]: "Already stacked",
};

function filmstripStackReasonFor(ids) {
  if (ids.length < 2) return FILMSTRIP_STACK_PICK_REASON;
  const stackIds = new Set(
    ids.map((id) => getPictureStackId(filmstripRow(id))),
  );
  if (stackIds.size === 1 && !stackIds.has(null)) {
    return FILMSTRIP_STACK_SAME_REASON;
  }
  return null;
}

const filmstripCompareReason = computed(() =>
  filmstripCompareReasonFor(filmstripPicks.value),
);

async function compareFilmstrip(ids) {
  if (filmstripCompareReasonFor(ids)) return false;
  const [beforeId, afterId] = filmstripComparePair(ids);
  return startCompare(beforeId, afterId);
}

async function compareFilmstripPicks() {
  // Kept on a refusal (a video among them), so a pick can be swapped out.
  if (await compareFilmstrip(filmstripPicks.value)) filmstripPicks.value = [];
}

// The filmstrip's right-click menu: `{x, y, invoker, ids, picked}` while
// open. It acts on the picks when the thumb is one of them, else on that
// thumb alone, as a file manager does.
const filmstripMenu = ref(null);
const filmstripMenuRef = ref(null);

const filmstripMenuView = computed(() => {
  const menu = filmstripMenu.value;
  if (!menu) return null;
  const count = menu.ids.length;
  const many = count > 1;
  const noun = mediaActionInfo(filmstripRow(menu.ids[0]))?.noun || "picture";
  const pictures = many ? `${count} pictures` : noun;
  // A stack shut in the strip shows its cover alone, and the grid's delete
  // takes every member of it: say so in the count.
  const doomed = menu.ids.reduce((sum, id) => {
    const row = filmstripRow(id);
    const stackId = getPictureStackId(row);
    const shut = stackId && !lightboxExpandedStackIds.value.has(stackId);
    return sum + (shut ? Math.max(1, getLightboxStackCount(row)) : 1);
  }, 0);
  const doomedPictures = doomed > 1 ? `${doomed} pictures` : noun;
  return {
    heading: menu.picked
      ? `${count} ${count === 1 ? "picture" : "pictures"} picked`
      : "",
    compareLabel: count === 1 ? "Compare with the picture on screen" : "Compare",
    compareReason: filmstripCompareReasonFor(menu.ids),
    saveLabel: `Save ${pictures}`,
    // The server merges a shut stack whole, so count its members too.
    stackLabel: doomed > 1 ? `Stack ${doomedPictures}` : "Stack",
    stackReason: filmstripStackReasonFor(menu.ids),
    deleteLabel: props.inScrapheap
      ? `Delete ${many ? `${pictures} ` : ""}forever…`
      : doomed > 1
        ? `Delete ${doomedPictures}`
        : "Delete",
  };
});

function onFilmstripContextMenu(item, event) {
  if (item?.id == null) return;
  const id = String(item.id);
  const picked = filmstripPicks.value.includes(id);
  filmstripMenu.value = {
    x: event.clientX,
    y: event.clientY,
    invoker: event.currentTarget,
    ids: picked ? [...filmstripPicks.value] : [id],
    picked,
  };
  nextTick(() => {
    const el = filmstripMenuRef.value;
    const menu = filmstripMenu.value;
    if (!el || !menu) return;
    // Opened from the strip at the foot of the screen: keep it all on screen.
    const rect = el.getBoundingClientRect();
    menu.x = Math.max(0, Math.min(menu.x, window.innerWidth - rect.width));
    menu.y = Math.max(0, Math.min(menu.y, window.innerHeight - rect.height));
    el.focus();
  });
}

function closeFilmstripMenu() {
  const invoker = filmstripMenu.value?.invoker;
  filmstripMenu.value = null;
  invoker?.focus?.();
}

async function compareFromFilmstripMenu() {
  const menu = filmstripMenu.value;
  filmstripMenu.value = null;
  if (!menu) return;
  if ((await compareFilmstrip(menu.ids)) && menu.picked) {
    filmstripPicks.value = [];
  }
}

function clearFilmstripPicks() {
  filmstripPicks.value = [];
  closeFilmstripMenu();
}

async function saveFromFilmstripMenu() {
  const ids = filmstripMenu.value?.ids ?? [];
  closeFilmstripMenu();
  // Keep rows that are not loaded: `savePictures` counts them as failures.
  const rows = ids.map(filmstripRow);
  if (rows.length === 1 && rows[0]) await saveMedia(rows[0]);
  else if (rows.length) await savePictures(rows);
}

// Stacks the pictures in the strip's order: a merge of stacks keeps the one
// that comes first there. The server picks the cover itself, by score.
async function stackFromFilmstripMenu() {
  const menu = filmstripMenu.value;
  filmstripMenu.value = null;
  // Most of the thumbs are about to fold under the cover.
  lightboxCanvasRef.value?.focus?.();
  if (!menu || isReadOnly.value || filmstripStackReasonFor(menu.ids)) return;
  const order = filmstripIndexById.value;
  const at = (id) => order.get(id) ?? Infinity;
  const ids = [...menu.ids].sort((a, b) => at(a) - at(b));
  let stack;
  try {
    stack = await createStack(ids.map(Number));
  } catch (err) {
    console.error(
      `Failed to stack pictures ${ids.join(", ")} from the filmstrip`,
      err,
    );
    noticeStore.error(
      `Couldn't stack those pictures. ${errorDetail(err) || "Try again."}`,
      { key: "filmstrip-stack" },
    );
    return;
  }
  const stacked = new Set(ids);
  filmstripPicks.value = filmstripPicks.value.filter((id) => !stacked.has(id));
  placeNewLightboxStack(stack);
  emit("lightbox-change", {
    imageId: image.value?.id ?? null,
    fields: { stack: true },
    stackId: String(stack.id),
  });
}

/**
 * Show a stack made here at once. The strip draws the snapshot frozen on
 * open, which the grid's refetch does not reach until the lightbox closes, so
 * every member takes its new place there: the stack folds under the cover the
 * server chose, and a picture on screen that folded away stays shown with its
 * stack opened for it.
 *
 * @param {Object} stack - the `POST /stacks` response, members in stack order.
 */
function placeNewLightboxStack(stack) {
  const memberIds = Array.isArray(stack?.picture_ids)
    ? stack.picture_ids.map(String)
    : [];
  if (stack?.id == null || memberIds.length < 2) return;
  const count = memberIds.length;
  placeLightboxStackMembers(
    new Map(
      memberIds.map((id, position) => [
        id,
        stackPlace(stack.id, position, count),
      ]),
    ),
  );
  // A read of a change from elsewhere still out may predate this stack: read
  // again, after it.
  if (stackChangesWaiting.size) void placeStackChangeFromElsewhere([]);
}

/** A picture's stack fields, in both spellings; a null stack unstacks it. */
function stackPlace(stackId, position, count) {
  return {
    stack_id: stackId,
    stackId,
    stack_position: position,
    stackPosition: position,
    stack_count: count,
    stackCount: count,
  };
}

/**
 * Give pictures their new stack places in the frozen snapshot and on screen.
 *
 * @param {Map<string, Object>} placeById - picture id to its `stackPlace`.
 */
function placeLightboxStackMembers(placeById) {
  // The stacks pictures went into, each with a member to read its count from.
  const memberByStack = new Map();
  for (const [id, where] of placeById) {
    const stackId = getPictureStackId(where);
    if (stackId && !memberByStack.has(stackId)) memberByStack.set(stackId, id);
  }
  // Stacks merged into these, or left, leave their cached members behind.
  const touched = new Set(memberByStack.keys());
  const place = (item) => {
    const where = placeById.get(String(item?.id));
    if (!where) return item;
    const before = getPictureStackId(item);
    if (before) touched.add(before);
    return { ...item, ...where };
  };
  const frozen = frozenAllImages.value;
  if (Array.isArray(frozen)) frozenAllImages.value = frozen.map(place);
  const shown = placeById.get(String(image.value?.id));
  if (shown) {
    const before = getPictureStackId(image.value);
    if (before) touched.add(before);
    Object.assign(image.value, shown);
  }
  const nextMembers = new Map(lightboxExpandedStackMembers.value);
  for (const key of touched) nextMembers.delete(key);
  lightboxExpandedStackMembers.value = nextMembers;
  // Re-record each stack's signature, or the next grid repaint reads the new
  // stack as a restructure and sends the reader to its cover.
  const signatures = new Map(lightboxStackSignatures.value);
  for (const key of signatures.keys()) {
    signatures.set(key, getLightboxStackSignature(key));
  }
  lightboxStackSignatures.value = signatures;
  for (const [stackId, memberId] of memberByStack) {
    if (!lightboxExpandedStackIds.value.has(stackId)) continue;
    void ensureLightboxStackMembersLoaded(
      stackId,
      allImageById.value.get(memberId) ?? null,
      { force: true },
    );
  }
  void ensureLightboxFilmstripForImage();
}

// Held pictures named by stack changes from elsewhere and not yet placed, and
// the newest read of them (see placeStackChangeFromElsewhere).
const stackChangesWaiting = new Set();
let stackChangeRead = 0;

/**
 * Fold a stack change made in another tab or window (#3773): the grid in the
 * main window while this is the detached Lightbox, or the other way round.
 * Like a stack made here, it cannot wait for close: the detached window's
 * Lightbox never closes while the reader works in the grid. The event names
 * the pictures, not their stacks, so the ones this Lightbox holds are re-read
 * for their stack, and each stack for its members in order and its count
 * (a `fields=grid` row carries no count).
 *
 * Only the newest read is applied, and it reads every picture still waiting,
 * so a slow read can neither undo a newer change nor lose an older one.
 *
 * A result shown here that stacked itself with its original (showEditResult)
 * goes through this too: the server moved the other members, not this window.
 *
 * @param {Array<number|string>} pictureIds - every picture the change moved.
 */
async function placeStackChangeFromElsewhere(pictureIds) {
  const held = new Set(lightboxImages.value.map((item) => String(item?.id)));
  if (image.value?.id != null) held.add(String(image.value.id));
  for (const id of pictureIds ?? []) {
    if (held.has(String(id))) stackChangesWaiting.add(String(id));
  }
  const ids = [...stackChangesWaiting];
  if (!ids.length) return;
  const read = ++stackChangeRead;
  const placeById = new Map();
  try {
    const rows = await listPicturesByIds(ids, { fields: "grid" });
    const stackIds = new Set();
    for (const row of Array.isArray(rows) ? rows : []) {
      if (row?.id == null) continue;
      const stackId = getPictureStackId(row);
      if (stackId) stackIds.add(stackId);
      else placeById.set(String(row.id), stackPlace(null, null, null));
    }
    // Each stack on its own: one merged away meanwhile (a 404) costs only its
    // own pictures, and the change that removed it sends its own event.
    const stacks = await Promise.all(
      [...stackIds].map((stackId) =>
        getStack(stackId).catch((err) => {
          console.error(
            `Could not re-read stack ${stackId} after a stack change elsewhere; its pictures keep their old stack in the filmstrip`,
            err,
          );
          return null;
        }),
      ),
    );
    for (const stack of stacks) {
      if (!stack) continue;
      const memberIds = Array.isArray(stack?.picture_ids)
        ? stack.picture_ids
        : [];
      memberIds.forEach((id, position) => {
        placeById.set(
          String(id),
          stackPlace(stack.id ?? stack.stack_id, position, memberIds.length),
        );
      });
    }
  } catch (err) {
    console.error(
      `Could not re-read pictures ${ids.join(", ")} after a stack change elsewhere; the filmstrip keeps their old stacks until the next change or close`,
      err,
    );
    return;
  }
  // Overtaken by a newer read, which covers these pictures too.
  if (read !== stackChangeRead) return;
  stackChangesWaiting.clear();
  if (open.value && placeById.size) placeLightboxStackMembers(placeById);
}

/** The Delete key: every pick, else the picture on screen. */
function deleteSelectedHere(repeat) {
  const ids = filmstripPicks.value.filter(
    (id) => !pendingDeletes.value.has(id),
  );
  if (ids.length) emit("delete-picture", null, { ids, repeat });
  else emit("delete-picture", image.value, { repeat });
}

// The picks leave the picks as the grid removes them (`removePictures`): a
// locked one, which stays, stays picked.
function deleteFromFilmstripMenu() {
  const ids = filmstripMenu.value?.ids ?? [];
  filmstripMenu.value = null;
  // The thumb it was opened on may be about to go.
  lightboxCanvasRef.value?.focus?.();
  if (ids.length) emit("delete-picture", null, { ids });
}

// The stage resizes with the window and when the rail opens or shuts beside
// it (#2163): re-measure, so the fit and the zoom readout follow. Watched
// rather than observed on mount: the stage only exists while the lightbox is
// open.
let lightboxResizeObserver = null;
watch(lightboxMainRef, (el, oldEl) => {
  if (oldEl) lightboxResizeObserver?.unobserve(oldEl);
  if (el) lightboxResizeObserver?.observe(el);
});

function scheduleLightboxDimsUpdate() {
  nextTick(() => {
    requestAnimationFrame(() => {
      requestAnimationFrame(updateLightboxDims);
    });
  });
}

function updateLightboxDims() {
  // The outgoing picture is not measured: the boxes and the zoom wait for the
  // open one's load event.
  const held = Boolean(heldImageSrc.value || heldFrame.value);
  const img = held ? null : openPictureImgEl();
  if (img) {
    const rect = img.getBoundingClientRect();
    const width = img.clientWidth || rect.width || 1;
    const height = img.clientHeight || rect.height || 1;
    lightboxDims.value.width = width;
    lightboxDims.value.height = height;
    lightboxDims.value.naturalWidth = img.naturalWidth;
    lightboxDims.value.naturalHeight = img.naturalHeight;
    lightboxDims.value.offsetX = img.offsetLeft || 0;
    lightboxDims.value.offsetY = img.offsetTop || 0;
  } else if (videoRef.value && !held) {
    const rect = videoRef.value.getBoundingClientRect();
    const width = videoRef.value.clientWidth || rect.width || 1;
    const height = videoRef.value.clientHeight || rect.height || 1;
    lightboxDims.value.width = width;
    lightboxDims.value.height = height;
    lightboxDims.value.naturalWidth = videoRef.value.videoWidth;
    lightboxDims.value.naturalHeight = videoRef.value.videoHeight;
    lightboxDims.value.offsetX = videoRef.value.offsetLeft || 0;
    lightboxDims.value.offsetY = videoRef.value.offsetTop || 0;
    const duration = Number.isFinite(videoRef.value.duration)
      ? videoRef.value.duration
      : null;
    videoMeta.value = { duration };
  } else {
    videoMeta.value = { duration: null };
  }
  syncZoomMeasurements();
}

/** Feed the zoom core its fit measurement whenever the media or the viewport
 * re-measures: entry lands at fit, a resize keeps a fit-parked scale on the
 * new fit (the button percentage follows), a navigation keeps the scale and
 * re-clamps it (and the pan) to the new image's floor. */
function syncZoomMeasurements() {
  if (!lightboxReady.value) return;
  const canvas = lightboxCanvasRef.value;
  const pad = stagePadding();
  const containerWidth = (canvas?.clientWidth || 0) - pad.x;
  const containerHeight = (canvas?.clientHeight || 0) - pad.y;
  if (containerWidth <= 1 || containerHeight <= 1) return;
  zoom.setMeasurements({
    containerWidth,
    containerHeight,
    naturalWidth: lightboxDims.value.naturalWidth,
    naturalHeight: lightboxDims.value.naturalHeight,
  });
  stageSize.value = {
    width: containerWidth + pad.x,
    height: containerHeight + pad.y,
  };
  const img = openPictureImgEl();
  mapPicture.value = {
    id: String(image.value?.id),
    src: img?.getAttribute("src") ?? "",
    // As laid out: a picture smaller than the stage is not blown up to fit.
    width: lightboxDims.value.width,
    height: lightboxDims.value.height,
    video: !img,
  };
}

watch(image, () => scheduleLightboxDimsUpdate());

// Record the URL that failed rather than a picture-wide boolean. Metadata and
// pixel updates can revise the media URL without changing the picture id; an
// error from the superseded URL must not hide the replacement image.
const fullImageErrorSrc = ref("");
const fullImageError = computed(
  () =>
    Boolean(fullImageSrc.value) &&
    fullImageErrorSrc.value === fullImageSrc.value,
);

// The URL the stage has finished with, loaded or failed. Nothing is loaded
// ahead until it is the open picture's.
const stageLoadedSrc = ref("");

function mediaEventSrc(event) {
  return event?.target?.getAttribute?.("src") || "";
}

function handleFullImageLoad(event) {
  // Ignore a late event from the element replaced by a reactive src change.
  if (mediaEventSrc(event) !== fullImageSrc.value) return;
  stageLoadedSrc.value = fullImageSrc.value;
  fullImageErrorSrc.value = "";
  releaseFrameHold();
  updateLightboxDims();
}

function handleFullImageError(event) {
  const failedSrc = mediaEventSrc(event);
  if (!failedSrc || failedSrc !== fullImageSrc.value) return;
  console.warn("Full image load error for", event?.target?.src || failedSrc);
  releaseFrameHold();
  fullImageErrorSrc.value = failedSrc;
  stageLoadedSrc.value = failedSrc;
}

function handleVideoError(event) {
  const err = event.target?.error;
  const code = err?.code ?? -1;
  const msg = err?.message ?? String(event);
  // MEDIA_ERR_SRC_NOT_SUPPORTED (code 4) is the most common - browser doesn't
  // support the container/codec (e.g. Firefox + .mov/ProRes).
  console.warn(`Video load error (code ${code}): ${msg}`);
  refuseVideo(err ?? { code, message: msg });
}

// A browser with no decoder for the clip's picture (ProRes in Chromium, HEVC
// without a system decoder) but one for its sound does not refuse the file: it
// plays the sound under a 0 x 0 picture. The library knows the clip has a
// picture, so this is the same refusal as MEDIA_ERR_SRC_NOT_SUPPORTED.
function handleVideoMetadata(event) {
  const video = event.target;
  const known = image.value;
  if (video?.videoWidth === 0 && video?.videoHeight === 0 && known?.width > 0) {
    console.warn(
      `Video ${known.id} (${video.currentSrc || video.src}) loaded without its ` +
        `${known.width}x${known.height} picture: the browser cannot decode it`,
    );
    refuseVideo({ code: 4, message: "No decoder for the video's picture" });
    return;
  }
  updateLightboxDims();
}

function refuseVideo(err) {
  releaseHolds();
  videoError.value = err;
  if (err.code === 4 && !videoCopy.value) void askForCopy(false);
}

// A mouse click on the clip's own controls (play, the seek bar, volume) leaves
// focus on that control, inside the browser's part of the <video>. In Chromium,
// and so in the desktop app, keys pressed there never reach the page: Escape did
// not close the lightbox and the arrows moved the seek bar. The browser keeps
// the press itself from the page too (no pointerdown or click comes out of the
// controls), but the pointer's movement over them reaches the <video>, and so
// does the media event the press fires. On that pair focus moves back to the
// <video> itself, so keys reach handleKeydown again and Space still plays the
// clip. Focus alone never moves it: a screen reader can put focus on the seek
// bar with no key the page sees (WCAG F55). Focus that came by Tab stays on the
// control until the pointer is on the clip again, so keyboard seeking works.
//
// A drag that starts on a control is the control's own drag, such as moving the
// seek bar, and not a drag of the clip out of the lightbox. Chromium starts both,
// and its drag of the clip ends the seek. The page cannot see where the press
// landed, but a press on a control fires a media event before the pointer moves
// on, and a press on the picture does not.
let pointerOnClip = false;
let pressOnControls = false;

function notePointerOnClip(event) {
  pointerOnClip = true;
  if (event.buttons === 0) pressOnControls = false;
}

function notePointerOffClip() {
  pointerOnClip = false;
  pressOnControls = false;
}

function noteTabFocus(event) {
  if (event.key === "Tab") pointerOnClip = false;
}

function takeKeysFromVideoControls(event) {
  const video = event.currentTarget;
  if (pointerOnClip) pressOnControls = true;
  if (!pointerOnClip || document.activeElement !== video) return;
  video.focus({ preventScroll: true });
}

// ── The map of a zoomed picture (#3880) ────────────────────────────────────
// What is on the stage, which is not always `image`: stepping keeps the
// outgoing picture up until the next one is ready, and a delete shows the next
// one's thumbnail first. So this changes only as the stage does.
const mapPicture = ref(null);
/** `.lightbox-canvas`, padding included: what the picture is seen through. */
const stageSize = ref({ width: 0, height: 0 });

const zoomMapShown = computed(
  () =>
    (isZoomed.value || !!facePin.value) &&
    !!mapPicture.value &&
    !chromeHidden.value,
);

/** Up, and not folded to its button. */
const zoomMapOpen = computed(
  () => zoomMapShown.value && !sidebarStore.zoomMapCollapsed,
);

const zoomMapFrame = computed(() =>
  visiblePart({
    stageWidth: stageSize.value.width,
    stageHeight: stageSize.value.height,
    width: mapPicture.value?.width ?? 0,
    height: mapPicture.value?.height ?? 0,
    transformScale: zoom.transformScale.value,
    offsetX: zoom.offset.value.x,
    offsetY: zoom.offset.value.y,
  }),
);

/** The open picture's faces for the map, or null until they and the names of
 * their people are read, so its button never changes its text. None on a
 * video: its boxes belong to the first frame. */
const zoomMapFaces = computed(() => {
  if (!lightboxReady.value) return null;
  if (!mapPicture.value || namedFacesOf.value !== mapPicture.value.id) {
    return null;
  }
  if (mapPicture.value.video) return [];
  return faceBboxes.value.map(({ bbox, character_name: name }, idx) => ({
    label: name ? `${name}’s face` : `Face ${idx + 1}`,
    named: !!name,
    box: partOf(bbox),
  }));
});

function boxOf([left, top, right, bottom]) {
  return { left, top, right, bottom };
}

/** A face box as fractions of the picture. */
function partOf(bbox) {
  const { naturalWidth, naturalHeight } = lightboxDims.value;
  return {
    left: bbox[0] / naturalWidth,
    top: bbox[1] / naturalHeight,
    right: bbox[2] / naturalWidth,
    bottom: bbox[3] / naturalHeight,
  };
}

function onDeletePreviewLoad(event) {
  const { naturalWidth, naturalHeight } = event.target;
  if (!deletePreview.value || !naturalWidth || !naturalHeight) return;
  // Laid out to fill the stage's room, keeping its shape.
  const pad = stagePadding();
  const fitted = Math.min(
    (stageSize.value.width - pad.x) / naturalWidth,
    (stageSize.value.height - pad.y) / naturalHeight,
  );
  mapPicture.value = {
    id: deletePreview.value.id,
    src: deletePreview.value.src,
    width: naturalWidth * fitted,
    height: naturalHeight * fitted,
    video: false,
  };
}

function zoomOutFromMap() {
  zoom.snapTo(zoom.fitScale.value);
  afterOwnZoom();
  // The map is gone, so the second press of a double-click on it lands on the
  // picture: not a press of its own, or it would zoom straight back in.
  pressSeenSinceOpen = false;
  focusLightboxCanvas();
}

function zoomToFace(index) {
  zoom.zoomToBox(boxOf(faceBboxes.value[index].bbox), { drawn: drawnRatio() });
  viewAdjusted = true;
}

// ── A pinned face ───────────────────────────────────────────────────────────
/** The face every picture opens on: `{faceId, characterId, name, framing,
 * match}`, or null. `framing` is the size and place on the stage the reader
 * gave it. `match` says what the picture on screen had to offer: `same`,
 * `closest` or `none`. */
const facePin = ref(null);
// The picture `faceBboxes` belongs to, before its people's names are in.
const facesOf = ref(null);
// Where the pin was last applied: `{id, faceId}`, the picture and the face in
// it. Once a picture: a re-read of its faces must not take the view away from
// a reader who has moved on it.
let pinAppliedTo = null;
// The reader has zoomed or panned since, so the framing is theirs to keep.
let viewAdjusted = false;

const facePinText = computed(() => {
  if (!facePin.value) return "";
  const { name, match } = facePin.value;
  if (match === "none") return "No face here";
  if (match === "closest") return name ? `Closest to ${name}` : "Closest face";
  return `Pinned to ${name || "this face"}`;
});

/** A picture smaller than the stage is laid out at its own size, where the
 * zoom's scale takes it as filling the stage: the one over the other. */
function drawnRatio() {
  const { width, naturalWidth } = lightboxDims.value;
  return width / naturalWidth / zoom.fitScale.value;
}

function pinFace(index) {
  const { id, character_id: characterId, character_name: name, bbox } =
    faceBboxes.value[index];
  facePin.value = {
    faceId: id,
    characterId,
    name,
    framing: zoom.framingOf(boxOf(bbox), { drawn: drawnRatio() }),
    match: "same",
  };
  pinAppliedTo = { id: String(image.value?.id), faceId: id };
  viewAdjusted = false;
}

/** After the reader's own zooming, which at the whole picture ends the pin.
 * Not asked of a picture the pin itself left at fit. */
function afterOwnZoom() {
  if (zoom.atFit.value) facePin.value = null;
  else viewAdjusted = true;
}

/** The framing to take along: the reader's latest, if they have changed it and
 * have not left the face. */
function currentFraming() {
  const { framing } = facePin.value;
  const face = faceBboxes.value.find(({ id }) => id === pinAppliedTo?.faceId);
  if (!viewAdjusted || !face || !lightboxReady.value) return framing;
  const box = partOf(face.bbox);
  const part = zoomMapFrame.value;
  // At any size: a wider view is a framing too.
  return Math.max(shareInside(box, part), shareInside(part, box)) >= 0.5
    ? zoom.framingOf(boxOf(face.bbox), { drawn: drawnRatio() })
    : framing;
}

/** The pinned face in `faces`: the same person's, or else the one most like
 * the face pinned. */
function matchPinned(faces) {
  const { faceId, characterId } = facePin.value;
  const alike = (a, b) => (b.likeness ?? -2) - (a.likeness ?? -2);
  const same = faces.filter(
    (face) =>
      face.id === faceId ||
      (characterId != null && face.character_id === characterId),
  );
  if (same.length) return { face: same.sort(alike)[0], match: "same" };
  const closest = faces.filter((face) => face.likeness != null).sort(alike)[0];
  return closest ? { face: closest, match: "closest" } : { match: "none" };
}

// Leaving a picture. Ahead of the watcher that starts the next one's reads and
// clears the measurements, which the framing still needs.
watch(
  () => image.value?.id,
  () => {
    if (facePin.value) {
      facePin.value = {
        ...facePin.value,
        framing: currentFraming(),
        match: "same",
      };
    }
    pinAppliedTo = null;
    viewAdjusted = false;
    facesOf.value = null;
  },
);

// Both have to be in, in either order: the picture on the stage, and its faces.
watch([mapPicture, facesOf], () => {
  const id = String(image.value?.id);
  if (!facePin.value || !lightboxReady.value || pinAppliedTo?.id === id) return;
  if (mapPicture.value?.id !== id || facesOf.value !== id) return;
  const { face, match } = matchPinned(
    mapPicture.value.video ? [] : [...faceBboxes.value],
  );
  pinAppliedTo = { id, faceId: face?.id };
  viewAdjusted = false;
  facePin.value = {
    ...facePin.value,
    // Likeness is measured from the last sure sight of the person, so a
    // deleted first picture does not end it, and a look-alike never leads on.
    faceId: match === "same" ? face.id : facePin.value.faceId,
    match,
  };
  if (!face) {
    zoom.snapTo(zoom.fitScale.value);
    return;
  }
  zoom.zoomToBox(boxOf(face.bbox), {
    ...facePin.value.framing,
    limit: ZOOM_MAX_SCALE,
    drawn: drawnRatio(),
  });
});

// Nothing of the picture is on the stage, so there is nothing to map.
watch([fullImageError, videoError], ([pictureFailed, videoFailed]) => {
  if (pictureFailed || videoFailed) mapPicture.value = null;
});

onMounted(() => {
  updateViewportMetrics();
  window.addEventListener("resize", updateViewportMetrics);
  window.addEventListener("keydown", handleKeydown);
  window.addEventListener("keyup", onBoxesKeyup);
  window.addEventListener("blur", releaseBoxes);
  document.addEventListener("fullscreenchange", onFullscreenChange);
  document.addEventListener("keydown", onCreatePersonKeydownCapture, true);
  window.addEventListener("pointerdown", handleLightboxPointerDown, true);
  window.addEventListener("keydown", noteTabFocus, true);
  // Mounted hooks run once App.vue's tree is in the document, so the host is
  // findable here and not during setup.
  lightboxHost.value = document.getElementById(LIGHTBOX_HOST_ID);
  if (typeof ResizeObserver !== "undefined") {
    lightboxResizeObserver = new ResizeObserver(() => {
      scheduleLightboxDimsUpdate();
    });
    if (lightboxMainRef.value) lightboxResizeObserver.observe(lightboxMainRef.value);
  }
});
onUnmounted(() => {
  window.removeEventListener("resize", updateViewportMetrics);
  window.removeEventListener("keydown", handleKeydown);
  window.removeEventListener("keyup", onBoxesKeyup);
  window.removeEventListener("blur", releaseBoxes);
  document.removeEventListener("fullscreenchange", onFullscreenChange);
  leaveFullscreen();
  document.documentElement.classList.remove(FULLSCREEN_CLASS);
  clearTimeout(fullscreenBarTimer);
  clearTimeout(fullscreenNoticeTimer);
  clearTimeout(fullscreenIdleTimer);
  document.removeEventListener("keydown", onCreatePersonKeydownCapture, true);
  window.removeEventListener("pointerdown", handleLightboxPointerDown, true);
  window.removeEventListener("keydown", noteTabFocus, true);
  if (lightboxResizeObserver) {
    lightboxResizeObserver.disconnect();
    lightboxResizeObserver = null;
  }
  if (swipeHintTimer) {
    clearTimeout(swipeHintTimer);
    swipeHintTimer = null;
  }
  closeFallbackSaveDialog();
  stopVideoCopy();
});

watch(open, (isOpen) => {
  if (!isOpen) {
    // The <video> goes with the lightbox; reopened, it asks afresh.
    videoError.value = null;
    stopVideoCopy();
    swipeHintVisible.value = false;
    if (swipeHintTimer) {
      clearTimeout(swipeHintTimer);
      swipeHintTimer = null;
    }
    return;
  }
  showSwipeHint();
  handleUserActivity();
});

function onTouchStart(event) {
  if (!isMobile.value) return;
  const touch = event.touches?.[0];
  if (!touch) return;
  touchStart.value = {
    x: touch.clientX,
    y: touch.clientY,
    time: Date.now(),
  };
  touchLatest.value = { x: touch.clientX, y: touch.clientY };
}

function onTouchMove(event) {
  if (!isMobile.value) return;
  const touch = event.touches?.[0];
  if (!touch) return;
  touchLatest.value = { x: touch.clientX, y: touch.clientY };
  handleUserActivity();
}

function onTouchEnd(event) {
  if (!isMobile.value) return;
  const dx = touchLatest.value.x - touchStart.value.x;
  const dy = touchLatest.value.y - touchStart.value.y;
  const absX = Math.abs(dx);
  const absY = Math.abs(dy);
  const elapsed = Date.now() - touchStart.value.time;
  const swipeThreshold = 50;
  const maxVertical = 80;
  const maxTime = 600;

  if (absX >= swipeThreshold && absY <= maxVertical && elapsed <= maxTime) {
    if (dx > 0) {
      showPrevImage();
    } else {
      showNextImage();
    }
    return;
  }

  // Tap: toggle chrome visibility
  if (
    !pressStart?.moved &&
    absX < TAP_MOVE_TOLERANCE_PX &&
    absY < TAP_MOVE_TOLERANCE_PX
  ) {
    lastTouchEndTime = Date.now();
    touchTapConsumed = true;
    const target = event?.changedTouches?.[0]
      ? document.elementFromPoint(
          event.changedTouches[0].clientX,
          event.changedTouches[0].clientY,
        )
      : null;
    const interactiveSelector =
      "button, a, input, select, textarea, label, summary, details";
    const interactiveContainerSelector =
      ".lightbox-sidebar, .lightbox-rail, .lightbox-nav, .paint-toolbox, .paint-options";
    if (
      target &&
      (target.closest(interactiveSelector) ||
        target.closest(interactiveContainerSelector))
    ) {
      handleUserActivity();
      return;
    }
    // As a click: the Edit tab keeps its chrome while a tool is in hand.
    if (chromeHidden.value || (paintActive.value && paint.tool.value)) {
      handleUserActivity();
    } else {
      chromeHidden.value = true;
    }
  }
}

const faceBboxes = ref([]);
// The picture `faceBboxes` belongs to, once its people's names are in too.
const namedFacesOf = ref(null);
// The Edit tab's skin detail preview ({url, label}), drawn over the picture.
const skinPreview = ref(null);
const skinPreviewBusy = ref(false);
// A preview belongs to the picture it was drawn for; another picture starts without one.
watch(
  () => image.value?.id,
  () => {
    skinPreview.value = null;
    skinPreviewBusy.value = false;
  },
);
const detectionBboxes = ref([]);
const characters = ref([]);
const charactersLoading = ref(false);
let metadataRequestId = 0;
// The picture whose last metadata read failed or did not carry the
// description, as a string id. Until a read lands, a picture opened from the
// grid has no description at all (the grid rows do not carry it), and an
// empty box there would let a save write over the one on the server.
const metadataReadFailedId = ref(null);
const descriptionUnread = computed(
  () =>
    metadataReadFailedId.value !== null &&
    metadataReadFailedId.value === String(image.value?.id) &&
    image.value?.description === undefined,
);
// The server rating a superseded history read still owes: `{ id, fields,
// before }`, taken over by the next read of the same picture.
let pendingServerRating = null;
let faceBboxesRequestId = 0;
let detectionBboxesRequestId = 0;
let comfyWorkflowRequestId = 0;

async function fetchComfyWorkflow(imageId) {
  if (!imageId || !backendUrl.value) return;
  // Cleared before the request, not after it. This component is not rebuilt as
  // the lightbox walks the filmstrip, so leaving the last picture's recipe in
  // place means the Recipe tab reads picture N-1's prompt, models and seed
  // under picture N until the response lands - and, for a picture with no
  // workflow, until a 404 that never replaces it.
  comfyMetadata.value = null;
  const requestId = (comfyWorkflowRequestId += 1);
  const requestedImageId = imageId;
  try {
    const data = await getPictureRecipe(imageId, { preflight: false });
    if (comfyWorkflowRequestId !== requestId) return;
    if (!image.value || image.value.id !== requestedImageId) {
      // The picture went away under the read. `comfyMetadata` was cleared
      // before it started, so leaving the tab shown would leave it shown over
      // nothing until some later read lands.
      recipeTabShown.value = false;
      return;
    }
    comfyMetadata.value = recipeForPanel(data);
    recipeTabShown.value = comfyMetadata.value !== null;
  } catch (e) {
    // The recipe read answers 200 for a picture with no recipe, so a 404 here
    // means the picture or its file is gone, which is worth a line.
    console.error("Failed to fetch the picture's recipe:", e);
    if (comfyWorkflowRequestId !== requestId) return;
    comfyMetadata.value = null;
    recipeTabShown.value = false;
  }
}

/**
 * Re-read the open picture's metadata and merge it into `image.value`.
 *
 * @param {number|string} imageId - the open picture.
 * @param {Object} [options]
 * @param {string[]} [options.serverRating=[]] - the rating fields (`score`,
 *   `favourite`) to take from the server too. Only the fields an undo or redo
 *   set: everywhere else the local value may be an edit not stored yet.
 */
async function fetchLightboxMetadata(imageId, { serverRating = [] } = {}) {
  if (!imageId || !backendUrl.value) return;
  const requestId = (metadataRequestId += 1);
  // A newer read of the same picture supersedes this one, so it takes over the
  // server rating this read still owes, with the rating as this read found it.
  const carried =
    pendingServerRating?.id === String(imageId) ? pendingServerRating : null;
  // A rating or heart given while the read is in flight is newer than the
  // read, so the server value replaces only one that has not moved since.
  // A field this read is asked for starts from the rating shown now: a newer
  // undo of it replaces whatever an older read found.
  const ratingBefore = {
    score: image.value?.score,
    favourite: image.value?.favourite,
  };
  for (const field of carried?.fields ?? []) {
    if (!serverRating.includes(field)) {
      ratingBefore[field] = carried.before[field];
    }
  }
  const ratingFields = new Set([...(carried?.fields ?? []), ...serverRating]);
  pendingServerRating = ratingFields.size
    ? { id: String(imageId), fields: ratingFields, before: ratingBefore }
    : null;
  // Reading again: the description is loading, not failed, until this read
  // lands. A second failure is then a new message, which is said again.
  metadataReadFailedId.value = null;
  try {
    const data = await getPictureMetadata(imageId, {
      smartScore: true,
    });
    if (metadataRequestId !== requestId) return;
    if (!image.value || image.value.id !== imageId) return;
    if (!data || typeof data !== "object" || Array.isArray(data)) {
      // An empty or malformed answer says nothing about the description.
      console.error(
        `Picture ${imageId}'s metadata read returned no metadata:`,
        data,
      );
      metadataReadFailedId.value = String(imageId);
      return;
    }
    // Every metadata answer carries the description, `null` when the picture
    // has none. One without it leaves the description unknown.
    if (data.description === undefined) {
      console.error(
        `Picture ${imageId}'s metadata read did not carry its description.`,
      );
    }
    const merged = { ...data, ...image.value };
    // The picture's own BYTES, where the server is unconditionally
    // authoritative and this component never holds an optimistic value. The
    // local-wins default above is right for everything the lightbox can edit and
    // wrong for these: `frame_count` and `duration_seconds` go stale on an
    // in-place edit, and `orientation` is what `mediaVersion` builds the
    // cache-buster from, so
    // keeping a stale copy leaves `fullImageSrc` pointing at the file the
    // `<img>` has already decoded. An in-place rotate moves it
    // and nothing else, which is exactly the case a local-wins merge would
    // swallow whole.
    for (const field of [
      "pixel_sha",
      "orientation",
      "frame_count",
      "duration_seconds",
      "file_path",
    ]) {
      if (data[field] !== undefined && data[field] !== null) {
        merged[field] = data[field];
      }
    }
    const existingSmartScore =
      typeof image.value?.smartScore === "number"
        ? image.value.smartScore
        : typeof image.value?.smart_score === "number"
          ? image.value.smart_score
          : null;
    if (Object.prototype.hasOwnProperty.call(data, "smartScore")) {
      // Prefer the server's freshly-committed value. After a tag or penalised-tag
      // settings edit the backend NULLs the cached score and recomputes, so an
      // authoritative NON-NULL fetch is the corrected number and MUST replace the
      // stale value currently shown (the panel used to keep the old value here,
      // which is why the score stayed stale until a full reload).
      // Only fall back to the currently-displayed value when the fetch returns
      // null/absent: the brief post-invalidation window before the recompute
      // lands, and grid-sourced images that don't carry a smartScore at all - so
      // we never flash "unscored" during the transient.
      const freshSmartScore = data.smartScore;
      merged.smartScore =
        freshSmartScore !== null && freshSmartScore !== undefined
          ? freshSmartScore
          : existingSmartScore;
    }
    const dataTags = getTagList(data.tags);
    if (data.tags !== undefined) {
      merged.tags = dedupeTagList(dataTags);
    }
    if (data.description !== undefined) {
      // The server is authoritative for the description, same reasoning as
      // smartScore above: this fetch is how an undo/redo (whose WS
      // descriptions_changed event triggers it) reaches an open lightbox, and
      // the old local-wins rule kept the field stale until reopen. The one
      // race - a fetch that left before a local save - is closed at the
      // source: handleDescriptionUpdate invalidates in-flight requests.
      merged.description = data.description ?? null;
    }
    for (const field of ratingFields) {
      const unmoved = image.value[field] === ratingBefore[field];
      if (data[field] !== undefined && unmoved) merged[field] = data[field];
    }
    pendingServerRating = null;
    const currentMeta = image.value?.metadata;
    const dataMeta = data.metadata ?? {};
    if (currentMeta == null || Object.keys(currentMeta).length === 0) {
      merged.metadata = dataMeta;
    } else if (Object.keys(dataMeta).length) {
      merged.metadata = { ...currentMeta, ...dataMeta };
    }
    image.value = merged;
    metadataReadFailedId.value =
      merged.description === undefined ? String(imageId) : null;
    // Carry the orientation into the snapshot frozen on open as well. Every
    // re-resolve of the picture reads that snapshot - the grid's list refresh
    // after a rotate, and moving to a neighbour and back - so a stale entry
    // there puts the pre-rotate `?v=` back on the <img>.
    const frozen = frozenAllImages.value;
    const frozenIndex = Array.isArray(frozen)
      ? frozen.findIndex((item) => String(item?.id) === String(imageId))
      : -1;
    if (
      frozenIndex >= 0 &&
      merged.orientation != null &&
      frozen[frozenIndex].orientation !== merged.orientation
    ) {
      const next = frozen.slice();
      next[frozenIndex] = {
        ...frozen[frozenIndex],
        orientation: merged.orientation,
      };
      frozenAllImages.value = next;
    }
    void ensureLightboxFilmstripForImage();
  } catch (e) {
    console.error(`Failed to fetch lightbox metadata for picture ${imageId}:`, e);
    if (metadataRequestId !== requestId) return;
    if (String(image.value?.id) !== String(imageId)) return;
    // The reopened live stream's resync reads it again.
    metadataReadFailedId.value = String(imageId);
  }
}

async function fetchFaceBboxes(imageId) {
  if (!imageId || !backendUrl.value) {
    faceBboxes.value = [];
    return;
  }
  const requestId = (faceBboxesRequestId += 1);
  const requestedImageId = imageId;
  try {
    const faces = await listPictureFaces(imageId, {
      sourceFaceId: facePin.value?.faceId,
    });
    if (faceBboxesRequestId !== requestId) return;
    if (!image.value || image.value.id !== requestedImageId) return;
    const faceArray = Array.isArray(faces) ? faces : faces.faces;
    const firstFrameFaces = dedupeDetections(faceArray).filter(
      (f) =>
        f.frame_index === 0 && Array.isArray(f.bbox) && f.bbox.length === 4,
    );
    if (faceBboxesRequestId !== requestId) return;
    if (!image.value || image.value.id !== requestedImageId) return;
    faceBboxes.value = firstFrameFaces;
    namedFacesOf.value = null;
    facesOf.value = String(requestedImageId);
    // Fetch character names asynchronously to avoid delaying tag loading
    Promise.all(
      firstFrameFaces.map(async (face) => {
        if (face.character_id) {
          try {
            const data = await getCharacterName(face.character_id);
            face.character_name = data.name || null;
          } catch (e) {
            // Non-fatal: the box still renders, just without a name. Log it so
            // a systematically failing lookup is not invisible.
            console.debug(
              `Failed to resolve the name of character ${face.character_id}`,
              e,
            );
            face.character_name = null;
          }
        } else {
          face.character_name = null;
        }
      }),
    ).then(() => {
      if (faceBboxesRequestId !== requestId) return;
      if (!image.value || image.value.id !== requestedImageId) return;
      faceBboxes.value = [...firstFrameFaces];
      namedFacesOf.value = String(requestedImageId);
    });
  } catch (e) {
    console.error("Error in fetchFaceBboxes:", e);
    faceBboxes.value = [];
    // A pinned face has nothing to wait for here.
    if (faceBboxesRequestId === requestId) facesOf.value = String(imageId);
  }
}

async function fetchDetections(imageId) {
  if (!imageId || !backendUrl.value) {
    detectionBboxes.value = [];
    return;
  }
  const requestId = (detectionBboxesRequestId += 1);
  const requestedImageId = imageId;
  try {
    const rows = await listPictureDetections(imageId);
    if (detectionBboxesRequestId !== requestId) return;
    if (!image.value || image.value.id !== requestedImageId) return;
    // The endpoint returns a bare array of detection rows.
    const detections = Array.isArray(rows) ? rows : [];
    detectionBboxes.value = dedupeDetections(detections).filter(
      (d) =>
        d.frame_index === 0 && Array.isArray(d.bbox) && d.bbox.length === 4,
    );
  } catch (e) {
    console.error("Error in fetchDetections:", e);
    if (detectionBboxesRequestId !== requestId) return;
    detectionBboxes.value = [];
  }
}

// Map each distinct detection label to a stable colour index so boxes sharing a
// label share a colour (reuses the face-bbox palette).
const detectionColorIndex = computed(() => {
  const map = new Map();
  let next = 0;
  for (const det of detectionBboxes.value) {
    const label = det?.label ?? "";
    if (!map.has(label)) map.set(label, next++);
  }
  return map;
});

function detectionBoxColor(det) {
  return faceBoxColor(detectionColorIndex.value.get(det?.label ?? "") ?? 0);
}

// The people list is read for the names only (the create-person flow picks the
// next free default name from it); the lightbox shows no person's thumbnail.
async function fetchCharacters() {
  if (!backendUrl.value || charactersLoading.value) return;
  charactersLoading.value = true;
  try {
    const data = await listCharacters();
    characters.value = Array.isArray(data) ? data : [];
  } catch (e) {
    console.error("Failed to fetch characters:", e);
    characters.value = [];
  } finally {
    charactersLoading.value = false;
  }
}

// ── Create a person from a face row (#645) ───────────────────────────────────
// The face id and the invoking select are captured at flow start so they
// survive the dialog: on save the new person is assigned to exactly that face,
// and either outcome returns focus to the select that opened the dialog.
const projectStore = useProjectStore();
const createPersonOpen = ref(false);
const createPersonCharacter = ref(null);
const createPersonProjects = ref([]);
let createPersonFaceId = null;
let createPersonFaceKey = null;

async function openCreatePersonForFace(face, query) {
  if (!face?.id || isReadOnly.value) return;
  createPersonFaceId = face.id;
  // The faces panel keys its rows by face id.
  createPersonFaceKey = face.id;
  const typed = typeof query === "string" ? query.trim() : "";
  const projects = await listProjects().catch(
    (e) => {
      console.warn("Couldn't list projects for the person editor", e);
      return [];
    },
  );
  createPersonProjects.value = Array.isArray(projects) ? projects : [];
  createPersonCharacter.value = {
    id: null,
    // The menu has a search box, so an unmatched query is the name the user
    // just typed; with nothing typed, the default series the sidebar and the
    // grid flow use.
    name: typed || nextFreeCharacterName(characters.value),
    description: "",
    extra_metadata: "",
    // Same project pre-fill as the grid flow, read from the store rather than
    // prop-drilled (frontend_architecture.md §4: Pinia for cross-component
    // state).
    project_id:
      projectStore.projectViewMode === "project"
        ? projectStore.selectedProjectId
        : null,
  };
  createPersonOpen.value = true;
}

/**
 * Own Escape while the person dialog is open, so it closes the dialog and
 * never the lightbox underneath.
 *
 * Verified rather than assumed. `AppDialog` calls `stopPropagation()` on its
 * own subtree, so an Escape from a focused field inside the dialog already
 * never reaches this component's window handler. But an Escape whose target is
 * OUTSIDE that subtree (focus resting on `<body>`) bubbles document → window
 * straight into `handleKeydown`, which emits "close" and drops the whole
 * lightbox behind the still-open dialog. A bubble-phase guard cannot fix that
 * one: `CharacterEditor`'s own document listener runs first and has already
 * flipped `createPersonOpen` to false by the time the window handler reads it.
 * So the key is taken in the CAPTURE phase, ahead of every bubble listener,
 * exactly as `ImageGridContextMenu` does, and the dialog is closed here.
 *
 * An input method's Escape in the name field cancels its composition and is
 * left to it: `AppDialog` stops that one without closing.
 */
function onCreatePersonKeydownCapture(e) {
  if (!createPersonOpen.value || e.key !== "Escape" || isImeKey(e)) return;
  e.stopImmediatePropagation();
  e.preventDefault();
  handleCreatePersonClose();
}

function restoreCreatePersonFocus() {
  const key = createPersonFaceKey;
  createPersonFaceKey = null;
  if (key == null) return;
  nextTick(() => railPictureRef.value?.focusFaceRow(key));
}

function handleCreatePersonClose() {
  createPersonOpen.value = false;
  createPersonCharacter.value = null;
  createPersonFaceId = null;
  restoreCreatePersonFocus();
}

async function handleCreatePersonSaved(savedCharacter) {
  createPersonOpen.value = false;
  createPersonCharacter.value = null;
  const faceId = createPersonFaceId;
  createPersonFaceId = null;
  restoreCreatePersonFocus();
  const characterId = savedCharacter?.id;
  const name = savedCharacter?.name || "person";
  if (characterId == null || faceId == null) {
    // Defensive only: CharacterEditor unwraps `CharacterMutationResponse` and
    // withholds `saved` unless the record has an id, so this must never fire in
    // normal operation. If it does, the payload shape is wrong.
    console.error(
      "create-person: cannot assign the face. Expected the unwrapped record " +
        "{id, name, ...}; if the payload looks like {status, character} the " +
        "CharacterMutationResponse unwrap in CharacterEditor has regressed.",
      {
        payloadKeys:
          savedCharacter && typeof savedCharacter === "object"
            ? Object.keys(savedCharacter)
            : typeof savedCharacter,
        savedCharacter,
        faceId,
      },
    );
    noticeStore.error(
      `Created ${name}, but the face couldn't be assigned. Pick the person from the face menu.`,
      { key: "lightbox-create-person" },
    );
    await fetchCharacters();
    emit("character-created");
    return;
  }
  const capturedImageId = image.value?.id ?? null;
  try {
    // Always the face-level path: the user pointed at one specific detection,
    // so a picture-level assignment would claim faces they did not choose.
    await addCharacterFacesByFaceId(characterId, [faceId]);
    if (Array.isArray(faceBboxes.value)) {
      faceBboxes.value = faceBboxes.value.map((entry) =>
        entry?.id === faceId
          ? { ...entry, character_id: characterId, character_name: name }
          : entry,
      );
    }
    noticeStore.success(`Created ${name}, assigned to this face.`, {
      key: "lightbox-create-person",
    });
    if (capturedImageId) {
      emit("lightbox-change", {
        imageId: capturedImageId,
        fields: { faces: true },
      });
    }
  } catch (e) {
    console.error("Failed to assign the new person to the face", e);
    noticeStore.error(
      `Created ${name}, but couldn't assign this face. ${errorDetail(e) || e?.message || "Please try again."}`,
      { key: "lightbox-create-person" },
    );
  }
  // Either way the person now exists: refresh the lightbox's own list so every
  // face select offers them, and tell the grid to refresh the sidebar.
  await fetchCharacters();
  emit("character-created");
}

// ── Pictures loaded ahead (#3879) ────────────────────────────────────────
// The pictures around the open one in the filmstrip, and the ones an arrow key
// leads to, so a step or a click shows its picture at once. `useImageWindow`
// loads them, in this order, once the open picture is up.

// The filmstrip is held for one strip length ahead of the open picture, and
// this much of one behind it.
const WINDOW_BEHIND = 2 / 3;
// ponytail: megapixels stand in for memory, as a row carries no file size.
// The files held, at about 2 bytes a pixel for a PNG, come to some 600 MB and
// 200 MB. Decoded pixels are the browser's to keep or drop, and not counted.
const WINDOW_MEGAPIXELS = { desktop: 300, phone: 100 };
const WINDOW_COVERS = { desktop: 2, phone: 1 };
const WINDOW_MEMBERS = { desktop: 3, phone: 2 };
// How long the strip has to stand still before a scroll counts.
const FILMSTRIP_REST_MS = 200;

// The strip as it last stood still. `away` is the reader having scrolled the
// open picture out of view; a step brings it back, so it ends there.
const filmstripRest = ref({ first: 0, last: 0, away: false });
// The thumb under the pointer, and after it left, the last one that was: what
// has been loaded for it stays until the reader moves on.
const filmstripPoint = ref({ id: null, over: false });
let latestPoint = null;
let filmstripRestTimer = null;

// A strip sliding under a resting pointer points at every thumb that passes,
// so a point counts only once the strip stands still.
function onFilmstripPoint(item) {
  latestPoint = item ? String(item.id) : null;
  if (!filmstripRestTimer) applyFilmstripPoint();
}

function applyFilmstripPoint() {
  const id = latestPoint ?? filmstripPoint.value.id;
  filmstripPoint.value = { id, over: latestPoint !== null };
}

function onFilmstripRange(range) {
  filmstripVisible.value = range;
  clearTimeout(filmstripRestTimer);
  filmstripRestTimer = setTimeout(() => {
    filmstripRestTimer = null;
    applyFilmstripPoint();
    // A strip that is not drawn (fullscreen, a clip's frames in its place)
    // reports one thumb at most, which says nothing about its length.
    if (range.last <= range.first) return;
    const idx = filmstripCurrentIndex.value;
    const away = idx < range.first || idx > range.last;
    filmstripRest.value = { ...range, away };
  }, FILMSTRIP_REST_MS);
}

watch(
  () => [open.value, image.value?.id],
  ([isOpen], [wasOpen] = []) => {
    filmstripRest.value = { ...filmstripRest.value, away: false };
    if (isOpen !== wasOpen) {
      stepDirection.value = 1;
      latestPoint = null;
    }
    if (latestPoint === null) filmstripPoint.value = { id: null, over: false };
  },
);

/** Up to `count` rows reached by taking `step` again and again. */
function walkSteps(step, direction, count) {
  const rows = [];
  let row = image.value;
  while (rows.length < count) {
    row = step(row.id, direction);
    if (!row || String(row.id) === String(image.value.id)) break;
    rows.push(row);
  }
  return rows;
}

/** The filmstrip's rows worth holding, the likeliest first. */
function filmstripRowsToHold() {
  const rows = filmstripImages.value;
  if (band.value !== "pictures" || !rows.length) return [];
  const { offsets, widths } = filmstripLayout.value;
  const end = (i) => offsets[i] + widths[i];
  const first = Math.min(filmstripRest.value.first, rows.length - 1);
  const last = Math.min(filmstripRest.value.last, rows.length - 1);
  const idx = filmstripCurrentIndex.value;
  const picked = [];
  if (filmstripRest.value.away) {
    const middle = (first + last) / 2;
    for (let i = first; i <= last; i += 1) picked.push(i);
    picked.sort((a, b) => Math.abs(a - middle) - Math.abs(b - middle));
  } else if (idx >= 0) {
    const ahead = stepDirection.value;
    const length = end(last) - offsets[first];
    // From the open picture's edge, not the view's: holding → keeps it at the
    // right edge, with nothing ahead of it in view.
    const within = (i, reach) =>
      i >= 0 &&
      i < rows.length &&
      (i > idx ? offsets[i] - end(idx) : offsets[idx] - end(i)) < reach;
    let more = true;
    for (let k = 1; more; k += 1) {
      const front = within(idx + k * ahead, length);
      const back = within(idx - k * ahead, length * WINDOW_BEHIND);
      if (front) picked.push(idx + k * ahead);
      if (back) picked.push(idx - k * ahead);
      more = front || back;
    }
  }
  return picked.map((i) => rows[i]);
}

/** What to hold, in loading order: `[{ url, decode }]`. */
const lightboxWindow = computed(() => {
  if (!open.value || image.value?.id == null) return [];
  const size = isMobile.value ? "phone" : "desktop";
  const ahead = stepDirection.value;
  const nearest = [];
  const further = [];
  for (const direction of [ahead, -ahead]) {
    const members = walkSteps(
      memberStepTarget,
      direction,
      WINDOW_MEMBERS[size],
    );
    const covers = walkSteps(stackStepTarget, direction, WINDOW_COVERS[size]);
    nearest.push(
      ...walkSteps(pictureStepTarget, direction, 1),
      ...members.slice(0, 1),
      ...covers.slice(0, 1),
    );
    further.push(...members.slice(1), ...covers.slice(1));
  }
  const { id: pointId, over } = filmstripPoint.value;
  const pointed =
    band.value === "pictures" && pointId
      ? [filmstripImageById.value.get(pointId)].filter(Boolean)
      : [];

  const seen = new Set([String(image.value.id)]);
  const wanted = [];
  let room = WINDOW_MEGAPIXELS[size] * 1e6;
  // `always` is held whatever it weighs; the rest until the budget is spent.
  const add = (rows, { always = false, decode = false } = {}) => {
    for (const row of rows) {
      if (seen.has(String(row.id))) continue;
      // Still pictures only: a video has no such URL.
      const url = buildFullImageSrc(row);
      if (!url) continue;
      const pixels = Number(row.width) * Number(row.height) || 0;
      if (!always && !pixels) continue;
      if (!always && pixels > room) return;
      room -= pixels;
      seen.add(String(row.id));
      wanted.push({ url, decode });
    }
  };
  if (over) add(pointed, { always: true, decode: true });
  // Only these are decoded: the browser keeps few decoded pictures, and a
  // whole strip of them would push out the one needed next.
  add(nearest, { always: true, decode: true });
  add([...further, ...filmstripRowsToHold()]);
  add(pointed, { always: true });
  return wanted;
});

// The open picture goes first; a video streams on its own.
const stageSettled = computed(() =>
  fullImageSrc.value
    ? stageLoadedSrc.value === fullImageSrc.value
    : Boolean(videoSrc.value),
);

watch(
  [open, lightboxWindow, fullImageSrc, stageSettled],
  ([isOpen, wanted, current, settled]) => {
    if (!isOpen) {
      stageLoadedSrc.value = "";
      imageWindow.clear();
      return;
    }
    imageWindow.plan(current, wanted);
    if (settled) imageWindow.start();
  },
);
onUnmounted(() => {
  clearTimeout(filmstripRestTimer);
  imageWindow.clear();
});

const comfyMetadata = ref(null);

// The panel names one picture's faces; stepping to the next shuts it, as the
// rail's does.
watch(
  () => image.value?.id,
  () => {
    namingFaces.value = false;
  },
);

watch(
  () => image.value?.id,
  (newId) => {
    if (newId) {
      lightboxDims.value = {
        width: 1,
        height: 1,
        naturalWidth: 1,
        naturalHeight: 1,
        offsetX: 0,
        offsetY: 0,
      };
      videoError.value = null;
      stopVideoCopy();
      fullImageErrorSrc.value = "";
      scheduleLightboxDimsUpdate();
      fetchFaceBboxes(newId);
      fetchDetections(newId);
      fetchLightboxMetadata(newId);
      fetchComfyWorkflow(newId);
    } else {
      faceBboxes.value = [];
      detectionBboxes.value = [];
      videoError.value = null;
      stopVideoCopy();
      fullImageErrorSrc.value = "";
      comfyMetadata.value = null;
      recipeTabShown.value = false;
    }
  },
  { immediate: true },
);

/**
 * Act on a realtime signal once per distinct `key`, while the lightbox is open
 * on a picture, with that picture's id. `gate` says which signals count:
 * `"any"`, `"named"` (only one naming the open picture) or `"named-or-all"`
 * (also one that names no picture at all).
 */
function onPictureSignal(signal, gate, act) {
  let lastKey = 0;
  watch(signal, (payload) => {
    if (!payload || typeof payload !== "object") return;
    const nextKey = payload.key || 0;
    if (!nextKey || nextKey === lastKey) return;
    lastKey = nextKey;
    if (!open.value || !image.value?.id) return;
    if (gate !== "any") {
      const ids = Array.isArray(payload.pictureIds)
        ? payload.pictureIds.map(String)
        : [];
      const named = ids.includes(String(image.value.id));
      if (!named && !(gate === "named-or-all" && !ids.length)) return;
    }
    act(image.value.id);
  });
}

onPictureSignal(tagUpdate, "named-or-all", fetchLightboxMetadata);

onPictureSignal(descriptionUpdate, "named-or-all", fetchLightboxMetadata);

// An undo or redo made in this window changed the open picture in place. Its
// echo is suppressed as this window's own, and the ordinary merge keeps the
// local rating and heart, which are the values the undo just replaced.
watch(
  () => operationStore.lastHistoryChange,
  (change) => {
    const id = image.value?.id;
    if (!open.value || id == null) return;
    const ids = (change?.ids ?? []).map(String);
    if (!ids.includes(String(id))) return;
    const serverRating = change?.ratingFields?.[String(id)] ?? [];
    void fetchLightboxMetadata(id, { serverRating });
  },
);

// A smart_score recompute landed somewhere (after a tag edit or a penalised-tag
// settings change). Re-fetch the open card's metadata so the panel shows the
// freshly-committed score. Deliberately NOT gated on the open card's id being in
// payload.pictureIds: unlike the tag/description watchers (whose events name the
// exact pictures they touched), a smart_score signal can legitimately omit the
// open card even when that card WAS rescored -
//   • the bulk-drain event carries a whole task batch's ids (vault.py, the
//     remaining==0 emit), which need not contain the open card;
//   • an interactive rescore that overflowed the registry is demoted onto that
//     same bulk path (smart_score_invalidation.py), losing its origin/id;
//   • Vue coalesces two signals written before the watcher flushes into the
//     latest value, dropping an intermediate one that named the open card.
// Any of those left the score stale until a full reload. Re-fetching on every
// distinct signal is safe and cheap: fetchLightboxMetadata is requestId-deduped
// and keeps the current value on a still-null read (recompute pending), so a
// redundant fetch for an unrelated batch neither flickers nor hammers.
onPictureSignal(smartScoreUpdate, "any", fetchLightboxMetadata);

// A Segment run finished. The boxes come from /pictures/{id}/detections, which
// is only read when the displayed card changes, so without this the lightbox kept
// the pre-segment boxes until it was closed and reopened. Re-fetch on every
// distinct signal rather than gating on the payload's ids: two detection tasks
// completing in one Vue flush coalesce to the later payload, which can omit the
// open card. fetchDetections is requestId-deduped and drops a response for a card
// that is no longer displayed, so a redundant fetch is one cheap call, not a race.
let detectionsRead = null;
onPictureSignal(detectionUpdate, "any", (id) => {
  detectionsRead = fetchDetections(id);
});

/** A Segment run answered for these pictures: the note stops saying "started". */
async function segmentationFinished(ids) {
  // Boxes first, so the note does not say "No objects found" in between.
  await nextTick();
  await detectionsRead;
  for (const id of ids) segmentStartedIds.value.delete(String(id));
}

// OCR finished (or was cleared for a re-read) for some pictures. Unlike the
// detection signal this one is gated on the open picture: a text read is one
// picture's own task, and its frame names that picture.
onPictureSignal(textUpdate, "named", () => pictureText.refresh());

// Detect faces again landed: the face boxes are read only when the card
// changes, so re-read them for the open picture.
onPictureSignal(facesUpdate, "named", fetchFaceBboxes);

// The open picture was TURNED somewhere else: an undo or redo of a rotate
// (Ctrl+Z, the receipt's Undo, the toolbar), or a rotate made in another tab.
// Any of those leaves this lightbox holding the pre-rotate `orientation`, which
// is the only thing `fullImageSrc` has to tell the browser the file it already
// decoded is now sideways - so the picture stayed the wrong way up until the
// lightbox was closed and reopened.
//
// It re-reads through the same `refreshAfterTurn` a rotate made HERE does, so
// the two origins cannot drift apart. The rotate made here receives its own
// echo like any other and pays one extra round of requestId-deduped reads for
// it; suppressing that would need a record of what this tab has already
// applied, and the `restored` branch in useGridRealtimeSync documents why that
// bookkeeping is the thing to avoid rather than the duplicate.
//
// Gated on the payload's ids, like the text watcher above and unlike the score
// and detection ones. Their ungating is about two signals coalescing into one
// watcher flush, which cannot happen to a socket-driven ref: `wsOrientationUpdate`
// is written at most once per `ws.onmessage`, each message is its own
// macrotask, and Vue drains the pre-flush queue on the microtask between them.
onPictureSignal(orientationUpdate, "named", (id) => {
  void refreshAfterTurn(id);
});

// New pixels, or a moved file (`updated` with `fields: ["file_path", "pixels"]`), from this tab or another: the
// metadata carries the new file_path, and the `<img>` is read again under a new `p=` stamp.
onPictureSignal(pixelsUpdate, "named", (id) => {
  void refreshPicturePixels(id);
});

/** The picture's bytes changed under the same id: re-read its metadata, then show the new bitmap. */
async function refreshPicturePixels(imageId) {
  await fetchLightboxMetadata(imageId);
  if (String(image.value?.id) !== String(imageId)) return;
  bumpPixelStamp(image.value.id);
}

// Stacked, merged or unstacked in another tab or window. Every picture the
// strip holds counts, not only the one on screen.
let lastStackUpdateKey = 0;
watch(stackUpdate, (payload) => {
  const key = payload?.key || 0;
  if (!key || key === lastStackUpdateKey) return;
  lastStackUpdateKey = key;
  if (!open.value) return;
  void placeStackChangeFromElsewhere(payload.pictureIds);
});

// Rated or hearted elsewhere, or undone: every picture the strip holds counts.
let lastRatingUpdateKey = 0;
watch(ratingUpdate, (payload) => {
  const key = payload?.key || 0;
  if (!key || key === lastRatingUpdateKey) return;
  lastRatingUpdateKey = key;
  if (open.value) void refreshRatings(payload.pictureIds);
});

// The live stream reopened without replaying what it missed, which can be any
// of the changes above: re-read all of it.
onPictureSignal(resync, "any", (id) => {
  void refreshAfterTurn(id);
});

// The Info tab names the picture by its description's first sentence; one
// still being written has none.
const pictureName = computed(() => {
  const text = String(image.value?.description || "").trim();
  if (!text || isDescriptionSentinel(text)) return "";
  return text.split(/(?<=[.!?])\s/)[0].replace(/[.!?]+$/, "");
});

function isValidOverlayBBox(bbox) {
  return Array.isArray(bbox) && bbox.length === 4;
}

function getOverlayBoxStyle(bbox, color) {
  if (!lightboxReady.value || !isValidOverlayBBox(bbox)) {
    return { display: "none" };
  }
  const dims = lightboxDims.value;
  const x1 = bbox[0];
  const y1 = bbox[1];
  const x2 = bbox[2];
  const y2 = bbox[3];
  const left = (dims.offsetX || 0) + (x1 * dims.width) / dims.naturalWidth;
  const top = (dims.offsetY || 0) + (y1 * dims.height) / dims.naturalHeight;
  const width = ((x2 - x1) * dims.width) / dims.naturalWidth;
  const height = ((y2 - y1) * dims.height) / dims.naturalHeight;
  return {
    border: `1px solid ${color}`,
    background: `${color}22`,
    left: `${left || 0}px`,
    top: `${top || 0}px`,
    width: `${width || 0}px`,
    height: `${height || 0}px`,
  };
}

/** Clicking a box selects its word (shift adds) and brings it into view. */
function onTextBoxClick(index, event) {
  pictureText.selectWord(index, Boolean(event?.shiftKey));
  descriptionPanelRef.value?.revealWord?.(index);
}

/** Return the keyboard to the overlay once a sidebar edit ends. */
function focusLightboxCanvas() {
  lightboxCanvasRef.value?.focus?.();
}

/** The panel dropped an edit for the stored description: read it again. */
function rereadDescription(imageId) {
  if (String(imageId) === String(image.value?.id)) {
    void fetchLightboxMetadata(image.value.id);
  }
}

function handleDescriptionUpdate(imageId, newDescription) {
  // Invalidate any in-flight metadata fetch: it left before this save and
  // would land carrying the pre-save description, which the merge below now
  // treats as authoritative.
  metadataRequestId += 1;
  // Compare as strings: a lightbox reopened from the URL holds the id as a
  // string until the grid row (a number) replaces it, which can happen while
  // the save is in flight. A strict match then dropped the reset's null.
  if (image.value && String(image.value.id) === String(imageId)) {
    image.value = { ...image.value, description: newDescription };
  }
  if (Array.isArray(allImages.value)) {
    const idx = allImages.value.findIndex(
      (img) => img && String(img.id) === String(imageId),
    );
    if (idx !== -1) {
      allImages.value[idx] = {
        ...allImages.value[idx],
        description: newDescription,
      };
    }
  }
  // The snapshot frozen on open too: a grid repaint re-resolves the picture
  // from it, and a reset's null does not survive that (only a non-null
  // description is kept), so an old copy there would bring the text back.
  const frozen = frozenAllImages.value;
  if (Array.isArray(frozen)) {
    frozenAllImages.value = frozen.map((item) =>
      String(item?.id) === String(imageId)
        ? { ...item, description: newDescription }
        : item,
    );
  }
  emit("update-description", imageId, newDescription);
}

function mediaActionInfo(target = null) {
  const media = target || image.value;
  const format = MediaFormat(media);
  if (!media?.id || !format) return null;
  const video = isSupportedVideoFile(`file.${format}`);
  return {
    ...media,
    format,
    mediaKind: video ? "video" : "picture",
    noun: video ? "video" : "picture",
    filename: safeDownloadName(
      media.original_file_name,
      `${media.id}.${format}`,
    ),
  };
}

function mediaActionError(err, fallback = "Please try again.") {
  return errorDetail(err) || err?.message || String(err || fallback);
}

function triggerMediaDownload(blob, filename) {
  const link = document.createElement("a");
  const objectUrl = URL.createObjectURL(blob);
  link.href = objectUrl;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  window.setTimeout(() => {
    URL.revokeObjectURL(objectUrl);
    link.remove();
  }, 2000);
}

async function fetchOriginalMedia(info) {
  return downloadPicture(info.id, info.format, {
    version: info.pixel_sha,
  });
}

async function saveMedia(target = null) {
  const info = mediaActionInfo(target);
  if (!info) return false;
  try {
    const blob = await fetchOriginalMedia(info);
    triggerMediaDownload(blob, info.filename);
    noticeStore.success(`Download started for ${info.filename}.`, {
      key: "save-lightbox-media",
    });
    return true;
  } catch (err) {
    console.error("Failed to save lightbox media", err);
    noticeStore.error(
      `Couldn't save that ${info.noun}. ${mediaActionError(err)}`,
      { key: "save-lightbox-media" },
    );
    return false;
  }
}

/** Save several pictures at once: one download each, one notice for all. */
async function savePictures(rows) {
  // `row &&`: mediaActionInfo(null) means the picture on screen.
  const infos = rows.map((row) => row && mediaActionInfo(row)).filter(Boolean);
  let saved = 0;
  for (const info of infos) {
    try {
      triggerMediaDownload(await fetchOriginalMedia(info), info.filename);
      saved += 1;
    } catch (err) {
      console.error("Failed to save a picture from the filmstrip", info.id, err);
    }
  }
  // Count against every row the menu offered, so one with no known format
  // reads as a failure rather than dropping out of the total.
  if (saved === rows.length) {
    noticeStore.success(`Download started for ${saved} pictures.`, {
      key: "save-lightbox-media",
    });
  } else {
    noticeStore.error(
      `Saved ${saved} of ${rows.length} pictures. The rest could not be read.`,
      { key: "save-lightbox-media" },
    );
  }
}

function savePickerOptions(info) {
  const mime = mediaMimeType(info);
  const validType =
    /^[a-z0-9.+-]+\/[a-z0-9.+-]+$/i.test(mime) &&
    /^[a-z0-9]{1,16}$/i.test(info.format);
  return {
    suggestedName: info.filename,
    ...(validType
      ? {
          types: [
            {
              description: info.mediaKind === "video" ? "Video" : "Picture",
              accept: { [mime]: [`.${info.format}`] },
            },
          ],
        }
      : {}),
  };
}

async function saveMediaAs(target = null) {
  const info = mediaActionInfo(target);
  if (!info) return false;
  const desktop = window.pixlstashDesktop;
  let pickerOpened = false;
  try {
    if (desktop?.beginMediaSaveAs && desktop?.completeMediaSaveAs) {
      const choice = await desktop.beginMediaSaveAs(info.filename);
      if (choice?.canceled) return false;
      if (!choice?.saveId)
        throw new Error(
          "The desktop save dialog did not return a save request.",
        );
      try {
        const blob = await fetchOriginalMedia(info);
        const result = await desktop.completeMediaSaveAs(
          choice.saveId,
          await blob.arrayBuffer(),
        );
        if (!result?.saved)
          throw new Error("The desktop app did not write the file.");
      } catch (err) {
        await desktop.cancelMediaSaveAs?.(choice.saveId);
        throw err;
      }
      noticeStore.success(`Saved ${info.filename}.`, {
        key: "save-lightbox-media-as",
      });
      return true;
    }

    if (typeof window.showSaveFilePicker === "function") {
      // The picker must be opened before the media fetch: the web API requires
      // transient user activation, while the later writable stream does not.
      const handle = await window.showSaveFilePicker(savePickerOptions(info));
      pickerOpened = true;
      const savedFilename = safeDownloadName(handle?.name, info.filename);
      const blob = await fetchOriginalMedia(info);
      const writable = await handle.createWritable();
      await writable.write(blob);
      await writable.close();
      noticeStore.success(`Saved ${savedFilename}.`, {
        key: "save-lightbox-media-as",
      });
      return true;
    }

    const fallbackFilename = await requestFallbackSaveFilename(info);
    if (!fallbackFilename) return false;
    // A direct backend URL can override the anchor's download name through its
    // response headers (observed in Firefox). Reuse regular Save's authenticated
    // blob path so the filename chosen in our dialog remains authoritative.
    const blob = await fetchOriginalMedia(info);
    triggerMediaDownload(blob, fallbackFilename);
    noticeStore.info(
      `Download started as ${fallbackFilename}. Your browser controls the download folder.`,
      { key: "save-lightbox-media-as" },
    );
    return true;
  } catch (err) {
    // Dismissing the picker is not an error. Once a handle exists, an AbortError
    // can instead mean the write was interrupted and should be reported.
    if (!pickerOpened && err?.name === "AbortError") return false;
    console.error("Failed to save lightbox media as", err);
    noticeStore.error(
      `Couldn't save that ${info.noun}. ${mediaActionError(err)}`,
      { key: "save-lightbox-media-as" },
    );
    return false;
  }
}

function copyAvailability() {
  const desktopCapable =
    typeof window.pixlstashDesktop?.copyPngToClipboard === "function";
  const browserCapable = Boolean(
    navigator?.clipboard?.write && typeof window.ClipboardItem === "function",
  );
  if (!desktopCapable && !browserCapable) {
    return {
      available: false,
      reason: "This browser cannot copy image pixels. Save the media instead.",
    };
  }
  const video = isSupportedVideoFile(getLightboxFormat(image.value));
  if (video) {
    const el = videoRef.value;
    if (!el || el.readyState < 2 || !el.videoWidth || !el.videoHeight) {
      return {
        available: false,
        reason: "The video frame is still loading and cannot be copied yet.",
      };
    }
  } else {
    const el = openPictureImgEl();
    if (!el?.complete || !el.naturalWidth || !el.naturalHeight) {
      return {
        available: false,
        reason: "The picture is still loading and cannot be copied yet.",
      };
    }
  }
  return { available: true, reason: "" };
}

async function renderMediaPng(target = null) {
  const info = mediaActionInfo(target);
  if (!info || String(info.id) !== String(image.value?.id)) {
    throw new Error("That media is no longer displayed.");
  }
  const source =
    info.mediaKind === "video" ? videoRef.value : openPictureImgEl();
  const width =
    info.mediaKind === "video" ? source?.videoWidth : source?.naturalWidth;
  const height =
    info.mediaKind === "video" ? source?.videoHeight : source?.naturalHeight;
  if (!source || !width || !height) {
    throw new Error(
      info.mediaKind === "video"
        ? "The current video frame is not ready."
        : "The picture is not ready.",
    );
  }
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("This browser cannot create a PNG image.");
  try {
    ctx.drawImage(source, 0, 0, width, height);
  } catch (err) {
    throw new Error(
      `The media pixels could not be read. ${mediaActionError(err)}`,
      { cause: err },
    );
  }
  const blob = await canvasToBlob(canvas, "image/png");
  if (!blob)
    throw new Error("This browser could not encode the pixels as PNG.");
  return blob;
}

async function copyMedia(target = null) {
  const info = mediaActionInfo(target);
  if (!info) return false;
  const availability = copyAvailability();
  if (!availability.available) {
    noticeStore.error(availability.reason, { key: "copy-lightbox-media" });
    return false;
  }
  try {
    const pngPromise = renderMediaPng(info);
    if (window.pixlstashDesktop?.copyPngToClipboard) {
      const png = await pngPromise;
      const result = await window.pixlstashDesktop.copyPngToClipboard(
        await png.arrayBuffer(),
      );
      if (!result?.copied)
        throw new Error("The desktop clipboard rejected the image.");
    } else {
      // Pass the pending PNG promise to ClipboardItem and call write immediately;
      // this preserves the transient user activation required by some browsers.
      const item = new ClipboardItem({ "image/png": pngPromise });
      await navigator.clipboard.write([item]);
    }
    noticeStore.success(
      info.mediaKind === "video"
        ? "Copied the current frame as PNG."
        : "Copied the picture as PNG.",
      { key: "copy-lightbox-media" },
    );
    return true;
  } catch (err) {
    console.warn("Failed to copy lightbox media pixels", err);
    noticeStore.error(
      `Couldn't copy the ${info.mediaKind === "video" ? "current frame" : "picture"}. ${mediaActionError(err, "Check clipboard permission and try again.")}`,
      { key: "copy-lightbox-media" },
    );
    return false;
  }
}

function canvasToBlob(canvas, type) {
  return new Promise((resolve) => {
    if (!canvas?.toBlob) {
      resolve(null);
      return;
    }
    canvas.toBlob(
      (blob) => {
        resolve(blob || null);
      },
      type,
      0.95,
    );
  });
}

/**
 * The frame on screen as a new picture: the built-in `extract_frame` plugin
 * reads it from the original at the video's current time, as a JPEG dated
 * like the video, in this video's stack. The plugin counts that time from the
 * clip's first frame, so the time sent is from `videoOrigin`; without it the
 * frame on screen cannot be named, and nothing is extracted. A browser that
 * never reports a frame's time counts from 0, where most clips start.
 */
function extractFrame(target = null) {
  const info = mediaActionInfo(target);
  if (info?.mediaKind !== "video") return;
  if (String(info.id) !== String(image.value?.id)) return;
  const video = videoRef.value;
  let origin = videoOrigin.value;
  if (origin === null && video && !("requestVideoFrameCallback" in video)) {
    console.warn(
      "Extract frame: this browser cannot report a video frame's time, so the clip is taken to start at 0 s; if it starts later, a later frame is extracted",
    );
    origin = 0;
  }
  if (origin === null) {
    console.warn(
      "Extract frame: the video's first frame time is not known, so the frame on screen cannot be named",
    );
    noticeStore.error(
      "Couldn't extract the frame. Close and reopen the video, then try again.",
      { key: "extract-lightbox-frame" },
    );
    return;
  }
  const time = Math.max(0, (video?.currentTime || 0) - origin);
  emit("run-plugin", {
    pluginName: "extract_frame",
    pictureIds: [info.id],
    parameters: { time },
    stack: true,
  });
}

// The sound the person chose last goes to the next clip too. Clip to clip the
// <video> is reused and keeps it, but a still picture or a refused clip
// between them drops the element, and a new one starts unmuted at full volume.
// It is saved in this browser too, so the next Lightbox starts with it.
const VIDEO_SOUND_KEY = "pixlstash.lightboxVideoSound";
const videoSound = { muted: false, volume: 1 };
/**
 * Takes the good parts of a saved or handed-over sound, the volume clamped to
 * 0..1, and returns the names of the parts it could not take as they were.
 */
function adoptVideoSound(sound) {
  const bad = [];
  if (typeof sound?.muted === "boolean") videoSound.muted = sound.muted;
  else if (sound?.muted !== undefined) bad.push("muted");
  if (Number.isFinite(sound?.volume)) {
    videoSound.volume = Math.min(1, Math.max(0, sound.volume));
    if (videoSound.volume !== sound.volume) bad.push("volume");
  } else if (sound?.volume !== undefined) bad.push("volume");
  return bad;
}
function loadVideoSound() {
  let stored;
  try {
    stored = localStorage.getItem(VIDEO_SOUND_KEY);
  } catch (e) {
    console.warn("Could not read the saved clip sound:", e);
    return;
  }
  if (stored == null) return;
  let saved;
  try {
    saved = JSON.parse(stored);
  } catch (e) {
    console.warn(`Ignoring the saved clip sound ${stored}:`, e);
    return;
  }
  if (!saved || typeof saved !== "object") {
    console.warn(`Ignoring the saved clip sound ${stored}: not an object`);
    return;
  }
  const bad = adoptVideoSound(saved);
  if (bad.length) {
    console.warn(
      `Saved clip sound ${stored} has a bad ${bad.join(" and ")}; using ${JSON.stringify(videoSound)}`,
    );
  }
}
loadVideoSound();
function rememberVideoSound(event) {
  videoSound.muted = event.target.muted;
  videoSound.volume = event.target.volume;
  try {
    localStorage.setItem(VIDEO_SOUND_KEY, JSON.stringify(videoSound));
  } catch (e) {
    console.warn("Could not save the clip sound:", e);
  }
}
function applyVideoSound(el) {
  if (!el) return;
  el.muted = videoSound.muted;
  el.volume = videoSound.volume;
}
watch(videoRef, (el) => {
  if (!el) return;
  applyVideoSound(el);
  el.addEventListener("volumechange", rememberVideoSound);
  el.addEventListener("loadedmetadata", applyPendingVideo);
});

/**
 * What travels with the Lightbox between windows (#3331): the inspector's
 * tab, the Edit tab's typed instruction, the sound chosen for clips and, on a
 * clip, where it was and whether it was playing. A description being typed is
 * not here: the field drops its draft on blur, which clicking Detach or Attach
 * already is.
 */
function handoffState() {
  const el = videoRef.value;
  return {
    tab: chosenSidebarTab.value,
    instruction: editPanelRef.value?.instruction?.() ?? "",
    sound: { ...videoSound },
    ...(el &&
      image.value && {
        video: {
          id: image.value.id,
          time: el.currentTime,
          playing: !el.paused && !el.ended,
          origin: videoOrigin.value,
        },
      }),
  };
}

// A clip handed over waits for its <video> to know its length, then seeks
// and plays or pauses as it was. Stepping to another picture first, or
// closing, drops it.
let pendingVideo = null;
watch(
  () => image.value?.id,
  (id) => {
    if (pendingVideo && id != null && String(id) !== String(pendingVideo.id)) {
      pendingVideo = null;
    }
  },
);
watch(open, (isOpen) => {
  if (!isOpen) pendingVideo = null;
});
function applyPendingVideo() {
  const el = videoRef.value;
  const want = pendingVideo;
  if (!el || !want || String(want.id) !== String(image.value?.id)) return;
  if (el.readyState < HTMLMediaElement.HAVE_METADATA) return;
  pendingVideo = null;
  // This seek comes before the first frame, whose time would say where the
  // clip starts, so the start comes from the window that showed it.
  if (videoOrigin.value === null && Number.isFinite(want.origin)) {
    videoOrigin.value = want.origin;
  }
  // The window may already show this clip, playing or elsewhere in it.
  if (Number.isFinite(want.time) && want.time >= 0) el.currentTime = want.time;
  if (!want.playing) {
    el.pause();
    return;
  }
  Promise.resolve(el.play()).catch((err) => {
    // A window the person has not clicked in yet may not start sound.
    console.warn(
      `Could not resume picture ${want.id} after the move; it waits at ${want.time} s`,
      err,
    );
  });
}

// The Edit tab may mount after the handoff lands (the picture still loading).
let pendingInstruction = "";
watch(editPanelRef, (panel) => {
  if (!panel || !pendingInstruction) return;
  panel.setInstruction(pendingInstruction);
  pendingInstruction = "";
});

function restoreHandoff(state) {
  if (!state) return;
  if (state.tab) chosenSidebarTab.value = state.tab;
  adoptVideoSound(state.sound);
  applyVideoSound(videoRef.value);
  if (state.video?.id != null) {
    pendingVideo = state.video;
    applyPendingVideo();
  }
  // Only a reload onto the same picture carries this (`editDraft` below).
  if (state.editDraft) paint.restoreDraft(state.editDraft);
  pendingInstruction = state.instruction || "";
  if (editPanelRef.value && pendingInstruction) {
    editPanelRef.value.setInstruction(pendingInstruction);
    pendingInstruction = "";
  }
}

defineExpose({
  // The picture on screen, which the grid selects when the reader closes.
  currentPicture: () => image.value,
  handoffState,
  restoreHandoff,
  // The detached window keeps it over a reload onto a new listing.
  editDraft: () => paint.draftState(),
  saveMedia,
  saveMediaAs,
  copyMedia,
  extractFrame,
  showRunResult,
  // A picture just made from this one (a crop, a filter), without a compare.
  showPicture: (id) => showEditResult(id, null),
  moveStackMember,
  removePictures,
  previewDelete,
  // Stacks opened here: a delete of one of their members takes just that one.
  expandedStackIds: () => new Set(lightboxExpandedStackIds.value),
  // A Segment run started: press the toggle so its boxes show when they land.
  showSegmentation: (ids = []) => {
    showDetections.value = true;
    for (const id of ids) segmentStartedIds.value.add(String(id));
  },
  segmentationFinished,
  restoreRating,
  forgetFilmstripThumbs,
});
</script>
<style scoped src="./Lightbox.css"></style>
