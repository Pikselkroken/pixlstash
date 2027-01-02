<template>
  <!-- `@close` is CALLED, not bound bare. `closeLightbox`'s first argument
       decides whether the close returns to the view named by `?from=`, and a
       bare binding would hand that decision to whatever a future `close` emit
       happened to carry: a truthy payload would silently send the reader to
       the shelf, a falsy one silently stop it, with nothing red anywhere. -->
  <Lightbox
    ref="lightboxRef"
    :open="lightboxOpen"
    :initialImageId="lightboxImageId"
    :initialExpandedStackIds="lightboxInitialExpandedStackIds"
    :allImages="allGridImages"
    :tagUpdate="wsStore.wsTagUpdate"
    :descriptionUpdate="wsStore.wsDescriptionUpdate"
    :smartScoreUpdate="wsStore.wsSmartScoreUpdate"
    :detectionUpdate="wsStore.wsDetectionUpdate"
    :textUpdate="wsStore.wsTextUpdate"
    :orientationUpdate="wsStore.wsOrientationUpdate"
    :pixelsUpdate="wsStore.wsPixelsUpdate"
    :facesUpdate="wsStore.wsFacesUpdate"
    :stackUpdate="wsStore.wsStackUpdate"
    :ratingUpdate="wsStore.wsRatingUpdate"
    :resync="wsStore.wsResync"
    :showStacks="gridStore.showStacks"
    :folds-stacks="loadFoldsStacks"
    :stackColorFor="getStackCardColor"
    :showProblemIcon="gridStore.showProblemIcon"
    :favouritable="!isScrapheapView"
    :in-scrapheap="isScrapheapView"
    :availablePlugins="availablePlugins"
    :comfyuiProgress="comfyuiProgress"
    :comfyuiProgressPercent="comfyuiProgressPercent"
    :pluginProgress="pluginProgress"
    :pluginProgressPercent="pluginProgressPercent"
    :comfyuiConfigured="filterStore.comfyuiConfigured"
    :guestScores="guestScoreMap"
    :editRequest="lightboxEditRequest"
    :compareRequest="lightboxCompareRequest"
    :view-label="activeCategoryLabel"
    :dismissable="!detachedLightbox.store.isLightboxWindow"
    @close="closeLightbox()"
    @apply-score="applyLightboxScore"
    @apply-favourite="applyLightboxFavourite"
    @set-guest-score="(img, n) => setGuestScore(img, n)"
    @update-description="updateDescriptionForImage"
    @lightbox-change="handleLightboxChange"
    @added-to-set="handleLightboxAddedToSet"
    @set-project="handleSetProjectForSelected"
    @run-plugin="handlePluginRunRequest"
    @request-context-menu="handleLightboxContextMenuRequest"
    @character-created="emit('refresh-sidebar')"
    @run-recipe="openRunForPicture"
    @use-as-input="runWorkflowOnPicture"
    @show-picture="followLightboxStep"
    @delete-picture="handleLightboxDelete"
    @edit-more-options="openRunFromEditTab"
    @segment="openLightboxSegmentDialog"
  />
  <ImageImporter
    ref="imageImporterRef"
    @import-started="handleImportStarted"
    @import-finished="handleImagesUploaded"
    @import-cancelled="handleImportCancelled"
    @import-error="handleImportErrored"
  />
  <div :style="wrapperStyle" class="grid-content-area">
    <Toolbar
      :selectedCharacter="String(selectionStore.selectedCharacter)"
      :selectedSort="sortStore.selectedSort"
      :allPicturesId="String(ALL_PICTURES_ID)"
      :comfyui-configured="filterStore.comfyuiConfigured"
      :filter-count-base-query="filterCountBaseQuery"
      @expand-all-stacks="expandAllStacks"
      @collapse-all-stacks="collapseAllStacks"
      @open-duplicates="emit('open-duplicates')"
    />
    <FilterStrip
      :count-base-query="filterCountBaseQuery"
      :all-pictures-view="isAllPicturesFilterView"
      :owns-escape="escapeClearsFilters"
      :on-save-smart-set="canSaveSmartSet ? handleSaveSmartSet : null"
    />
    <!-- ── Visible range pill ── -->
    <transition name="grid-range-fade">
      <span v-if="visibleRangeLabel" class="grid-range-pill">{{
        visibleRangeLabel
      }}</span>
    </transition>
    <!-- ── Breadcrumb: current-view path (bottom-left overlay) ──
         In both shells: the title bar holds the workspace switch (#2158). -->
    <nav
      v-if="breadcrumb.length"
      ref="breadcrumbEl"
      class="grid-breadcrumb"
      :class="{
        'grid-breadcrumb--above-bar': isMultiCharacterView || isSetOverlapView,
      }"
      aria-label="Current view"
    >
      <template v-for="(crumb, i) in breadcrumb" :key="i">
        <span v-if="i > 0" class="grid-breadcrumb-sep" aria-hidden="true"
          >›</span
        >
        <button
          v-if="crumb.to"
          type="button"
          class="grid-breadcrumb-crumb is-link"
          @click="navigateBreadcrumb(crumb)"
        >
          <Tooltip :text="`Go to ${crumb.label}`" activator="parent" />
          {{ crumb.label }}
        </button>
        <span v-else class="grid-breadcrumb-crumb" :title="crumb.label">{{
          crumb.label
        }}</span>
      </template>
    </nav>
    <ImageGridContextMenu
      :visible="contextMenuVisible"
      :x="contextMenuX"
      :y="contextMenuY"
      :selected-image-ids="selectedImageIds"
      :selected-media-support="selectedMediaSupport"
      :selected-character="String(selectionStore.selectedCharacter)"
      :selected-group-name="selectedGroupName"
      :selected-sort="sortStore.selectedSort"
      :scrapheap-pictures-id="String(SCRAPHEAP_PICTURES_ID)"
      :comfyui-configured="filterStore.comfyuiConfigured"
      :stack-edit="stackEdit"
      :keep-cover-only-stack-count="keepCoverOnlyStackCount"
      :keep-cover-only-lock-reason="keepCoverOnlyLockReason"
      :grouping-lock-reason="partialStackGroupingReason"
      :rotate-block-reason="selectionRotateBlockReason"
      :compare-block-reason="selectionCompareBlockReason"
      :seed-cluster-reason="seedClusterReason"
      :seed-person-name="seedPerson?.name ?? null"
      :lock-reason="selectionLockReason"
      :locked-set-ids="lockedSetsStore.lockedSetIds"
      :available-plugins="availablePlugins"
      :tagger-plugins="taggerPlugins"
      :captioner-plugins="captionerPlugins"
      :context-image="contextMenuImage"
      :context-clicked-face="contextMenuClickedFace"
      :is-shared="
        contextMenuImage ? sharedPictureIds.has(contextMenuImage.id) : false
      "
      @close="contextMenuVisible = false"
      @added-to-set="handleLightboxAddedToSet"
      @add-to-character="handleAddToCharacter"
      @remove-from-character="handleRemoveFromCharacter"
      @create-character="handleCreateCharacterFromMenu"
      @create-set="handleCreateSetFromMenu"
      @set-project="handleSetProjectForSelected"
      @remove-from-stack="removeSelectedFromStack"
      @dissolve-stacks="dissolveSelectedStacks"
      @stack-move="moveSelectedStackMember"
      @open-stack="openSelectedStack"
      @create-stack="createStackFromSelection"
      @create-stacks-from-groups="createStacksFromSelectedGroups"
      @remove-from-group="removeFromGroup"
      @keep-cover-only="openKeepCoverOnly"
      @delete-selected="deleteSelected"
      @move-to-library="moveSelectedToLibrary"
      @open-tag-panel="handleContextMenuOpenTagPanel"
      @open-plugin-panel="handleContextMenuOpenPluginPanel"
      @make-more="makeMoreLikeSelection"
      @run-workflow="runWorkflowOnSelection"
      @edit-pictures="editSelection"
      @compare-pictures="compareSelection"
      @start-cluster="startClusterFromSelection"
      @segment="openSegmentDialog"
      @detect-faces="detectFacesOnSelection"
      @auto-tag="handleAutoTag"
      @generate-description="handleGenerateDescription"
      @share-picture="sharePicture"
      @remove-picture-shares="openRevokeSharesDialog"
      @reverse-image-search="handleReverseImageSearch"
      @find-similar-faces="handleFindSimilarFaces"
      @rotate-left="rotateSelectedPictures(ROTATE_CCW)"
      @rotate-right="rotateSelectedPictures(ROTATE_CW)"
      @open-with="openPictureInApp"
      @show-in-folder="showPictureInFolder"
    />

    <!-- ── Lightbox context menu ─────────────────────
         A second, dedicated instance so grid-menu and lightbox-menu state stay
         cleanly separated. It runs in lightbox-mode (restricted action set +
         dark skin) and every action is scoped to the single lightbox picture via
         lightbox-specific handlers - never the grid selection. -->
    <ImageGridContextMenu
      lightbox-mode
      :visible="lightboxCtxVisible"
      :x="lightboxCtxX"
      :y="lightboxCtxY"
      :selected-image-ids="lightboxCtxSelectedIds"
      :selected-character="String(selectionStore.selectedCharacter)"
      :scrapheap-pictures-id="String(SCRAPHEAP_PICTURES_ID)"
      :lock-reason="lightboxCtxLockReason"
      :context-image="lightboxCtxImage"
      :stack-edit="lightboxCtxStackEdit"
      :comfyui-configured="filterStore.comfyuiConfigured"
      @close="lightboxCtxVisible = false"
      @stack-move="moveLightboxStackMember"
      @save-picture="handleLightboxSave"
      @save-picture-as="handleLightboxSaveAs"
      @copy-picture="handleLightboxCopy"
      @extract-frame="handleLightboxExtractFrame"
      @share-picture="handleLightboxShare"
      @find-similar-faces="handleLightboxFindSimilarFaces"
      @reverse-image-search="handleLightboxReverseImageSearch"
      @segment="openLightboxSegmentDialog(lightboxCtxImage)"
      @delete-selected="handleLightboxDelete()"
      @remove-from-group="handleLightboxScrapheapRestore"
      @use-as-input="runWorkflowOnPicture"
      @open-with="openPictureInApp"
      @show-in-folder="showPictureInFolder"
    />

    <!-- ── New person from the context menu (#645) ─────────────
         Grid-local instance of the person editor so the create-and-assign
         flow's state (the captured selection) stays owned by the grid.
         SideBar keeps its own instance for its own entry points. -->
    <CharacterEditor
      :open="createPersonOpen"
      :character="createPersonCharacter"
      :projects="createPersonProjects"
      @close="handleCreatePersonClose"
      @saved="handleCreatePersonSaved"
    />
    <!-- ── New set from the selection (#2124): the Set picker's "New set in
         <Person>…" and "New set…". Grid-local for the same reason. -->
    <PictureSetEditor
      :open="createSetOpen"
      :set="createSetDraft"
      :projects="createPersonProjects"
      @close="handleCreateSetClose"
      @saved="handleCreateSetSaved"
    />

    <!-- ── Revoke picture shares confirm dialog ───────────────── -->
    <AppDialog
      :open="revokeSharesDialogOpen"
      title="Remove all shares"
      size="sm"
      @close="revokeSharesDialogOpen = false"
    >
      <p class="grid-dialog-text">
        This will revoke all active share links for this image. Anyone with an
        existing link will lose access immediately.
      </p>
      <template #footer>
        <AppButton variant="secondary" @click="revokeSharesDialogOpen = false">
          Cancel
        </AppButton>
        <AppButton variant="danger" @click="confirmRevokePictureShares">
          Remove all shares
        </AppButton>
      </template>
    </AppDialog>

    <!-- ── Segment (object detection) dialog ─────────────────── -->
    <AppDialog
      :open="segmentDialogOpen"
      title="Detect objects"
      size="sm"
      @close="segmentDialogOpen = false"
      @accept="confirmSegment"
    >
      <p class="grid-dialog-text">
        Leave the label empty for dense object detection, or type a phrase to
        detect only that (e.g. "dog").
      </p>
      <AppInput v-model="segmentPrompt" label="Label (optional)" autofocus />
      <template #footer>
        <AppButton variant="secondary" @click="segmentDialogOpen = false">
          Cancel
        </AppButton>
        <AppButton variant="primary" @click="confirmSegment">
          Detect
        </AppButton>
      </template>
    </AppDialog>

    <!-- ── Share picture dialog ──────────────────────────────── -->
    <ShareDialog
      v-model="sharePicDialogOpen"
      resource-type="picture"
      :resource-id="contextMenuImage?.id"
      :resource-format="contextMenuImage?.format"
      :embed-watermark="userPrefsStore.embedWatermark"
      :public-url="userPrefsStore.publicUrl"
      @update:embed-watermark="userPrefsStore.embedWatermark = $event"
      @created="onSharePicCreated"
    />
    <EmptyScrapHeap
      v-if="showScrapheapBar"
      :visible="showScrapheapBar"
      :disabled="scrapheapEmptyDisabled"
      :restoreDisabled="scrapheapRestoreDisabled"
      :retention-label="scrapheapRetentionLabel"
      @empty-scrapheap="confirmEmptyScrapheap"
      @restore-scrapheap="confirmRestoreScrapheap"
      @open-retention-settings="emit('open-settings', 'scrapheap')"
    />
    <SnapshotsWithDeletedDialog
      v-model="snapshotsWithDeletedOpen"
      :snapshots="snapshotsWithDeleted"
      :dont-show-again="userPrefsStore.hidePurgeSnapshotWarning"
      @update:dont-show-again="
        userPrefsStore.setHidePurgeSnapshotWarning($event)
      "
    />
    <DeleteForeverDialog
      v-model:open="deleteForeverOpen"
      :total-count="deleteForeverTotalCount"
      :protected-count="deleteForeverProtectedCount"
      :unprotected-count="deleteForeverUnprotectedCount"
      :protected-paths="deleteForeverProtectedPaths"
      :locked-count="deleteForeverLockedCount"
      :busy="deleteForeverBusy"
      @confirm="confirmDeleteForever"
      @cancel="cancelDeleteForever"
    />
    <!-- The one consent for collapsing stacks to their covers. Deliberately NOT
         a sibling of DeleteForeverDialog's ceremony: no confirm token and no
         type-to-confirm, because this is the same recoverable soft delete the
         grid's Delete performs. -->
    <KeepCoverOnlyDialog
      :open="keepCoverOnlyOpen"
      :preview="keepCoverOnlyPreview"
      :loading="keepCoverOnlyLoading"
      :preview-failed="keepCoverOnlyPreviewFailed"
      :busy="keepCoverOnlyBusy"
      @close="closeKeepCoverOnly"
      @confirm="runKeepCoverOnly"
    />
    <div
      v-if="isMultiCharacterView || isSetOverlapView"
      class="multi-select-toolbar"
    >
      <select
        class="multi-select-toolbar__mode"
        :value="
          isMultiCharacterView
            ? selectionStore.characterMultiMode
            : selectionStore.setMultiMode
        "
        @change="
          (e) =>
            isMultiCharacterView
              ? selectionStore.setCharacterMultiMode(e.target.value)
              : selectionStore.setSetMultiMode(e.target.value)
        "
      >
        <option value="union">Union</option>
        <option value="intersection">Overlap</option>
        <option value="difference">Difference</option>
        <option value="xor">Unique (XOR)</option>
      </select>
      <template
        v-if="
          !isMultiCharacterView && selectionStore.setMultiMode === 'difference'
        "
      >
        <span class="multi-select-toolbar__separator">|</span>
        <label class="multi-select-toolbar__base-label">Base:</label>
        <select
          class="multi-select-toolbar__base"
          :value="
            selectionStore.setDifferenceBaseId ?? normalizedSelectedSetIds[0]
          "
          @change="
            (e) => selectionStore.setSetDifferenceBaseId(Number(e.target.value))
          "
        >
          <option
            v-for="sid in normalizedSelectedSetIds"
            :key="sid"
            :value="sid"
          >
            {{ selectionStore.selectedSetNames[sid] || `Set ${sid}` }}
          </option>
        </select>
      </template>
      <span class="multi-select-toolbar__label">
        {{
          isMultiCharacterView
            ? `${normalizedSelectedCharacterIds.length} people selected`
            : `${normalizedSelectedSetIds.length} sets selected`
        }}
      </span>
      <span class="multi-select-toolbar__spacer"></span>
      <AppBarButton
        class="multi-select-toolbar__clear"
        icon="selection-off"
        tooltip="Clear selection"
        @click="emit('clear-multi-selection')"
      >
        Deselect All
      </AppBarButton>
    </div>
    <ProgressOverlay
      :visible="exportProgress.visible"
      :status="exportProgress.status"
      :message="exportProgress.message"
      :percent="exportProgressPercent"
      :count="exportProgress.processed"
      :total="exportProgress.total"
      :abort-label="
        !['completed', 'failed', 'cancelled'].includes(exportProgress.status)
          ? 'Abort'
          : null
      "
      anchor="top"
      @abort="abortExport"
    />
    <ProgressOverlay
      :visible="pluginProgress.visible"
      :status="pluginProgress.status"
      :message="pluginProgress.message"
      :percent="pluginProgressPercent"
      :count="pluginProgress.current"
      :total="pluginProgress.total"
      anchor="bottom"
    />
    <!-- The sort/search wait is drawn in the title bar, beside the tasks
         pill, through tasksStore.transientProgress (wired below). -->

    <!-- An import's arriving tiles sit above the grid's scroller, pinned
         whatever the sort or filter, and the scroller starts below them, so
         the virtual grid's row maths never sees them (#2512). -->
    <div
      ref="arrivingWrapper"
      class="grid-arriving"
      :style="arrivingWrapperStyle"
      @dragenter.prevent="handleGridDragEnter"
      @dragover.prevent="handleGridDragOver"
      @dragleave.prevent="handleGridDragLeave"
      @drop.capture.prevent="handleArrivingGridDrop"
    >
      <ArrivingTiles
        :columns="gridStore.columns"
        @show-picture="(id) => openLightbox({ id })"
      />
    </div>
    <div
      class="grid-scroll-wrapper"
      ref="scrollWrapper"
      @scroll="onGridScroll"
      @dragenter.prevent="handleGridDragEnter"
      @dragover.prevent="handleGridDragOver"
      @dragleave.prevent="handleGridDragLeave"
      @drop.capture.prevent="handleArrivingGridDrop"
      :style="scrollWrapperStyle"
    >
      <div
        v-if="
          wsStore.pendingExternalImportCount > 0 ||
          wsStore.sortChangedExternalCount > 0
        "
        class="pending-imports-pill-anchor"
      >
        <AppButton
          v-if="wsStore.pendingExternalImportCount > 0"
          class="pending-imports-pill"
          variant="primary"
          icon-left="image-plus-outline"
          data-testid="pending-imports-pill"
          @click="handlePendingImportsPillClick"
        >
          <!-- The click runs the search again, and the new pictures may not
               match it: say what the click does, not that they will show. -->
          <template v-if="searchResultsActive">
            {{ wsStore.pendingExternalImportCount }}
            {{
              wsStore.pendingExternalImportCount === 1 ? "picture" : "pictures"
            }}
            added - Refresh results
          </template>
          <template v-else>
            {{ wsStore.pendingExternalImportCount }}
            {{
              wsStore.pendingExternalImportCount === 1
                ? "new picture"
                : "new pictures"
            }}
            - Load
          </template>
        </AppButton>
        <AppButton
          v-if="wsStore.sortChangedExternalCount > 0"
          class="pending-imports-pill"
          variant="primary"
          icon-left="refresh"
          data-testid="sort-changed-pill"
          @click="handleSortChangedPillClick"
        >
          View changed externally - Refresh
        </AppButton>
      </div>
      <div v-if="dragOverlayVisible" class="drag-overlay">
        <div class="drag-overlay-message">{{ dragOverlayMessage }}</div>
      </div>
      <div v-if="showFolderScanningState" class="empty-state">
        <div class="empty-state-card" role="status" aria-live="polite">
          <div class="empty-state-illustration" aria-hidden="true">
            <img
              src="/Empty.png"
              alt=""
              :style="emptyStateImageStyle"
            />
          </div>
          <div class="empty-state-title">PixlStash is scanning your folder</div>
          <div class="empty-state-subtitle">
            Preparing pictures and thumbnails…
          </div>
        </div>
      </div>
      <!-- All three routes reuse wiring App.vue already had: `local-import`
           reaches `SideBar.startLocalImport`, `open-settings` reaches
           `SideBar.openSettingsDialog`, and `choose-folder` is the one new
           signal, for `SideBar.chooseLibraryFolder`. -->
      <LibraryEmptyState
        v-if="showLibraryEmptyState"
        @choose-folder="emit('choose-folder')"
        @connect-comfyui="emit('open-settings', 'comfyui')"
        @add-files="importChosenFiles"
      />
      <div v-else-if="showEmptyState" class="empty-state">
        <div class="empty-state-card" role="status" aria-live="polite">
          <div class="empty-state-illustration" aria-hidden="true">
            <img
              :src="emptyStateImage"
              alt=""
              :style="emptyStateImageStyle"
            />
          </div>
          <div class="empty-state-title">
            {{ emptyStateTitle }}
          </div>
          <div v-if="emptyStateSubtitle" class="empty-state-subtitle">
            {{ emptyStateSubtitle }}
          </div>
          <!-- An empty Inbox offers the next period that holds anything, so a
               narrow period never hides an older pile of unfiled work. -->
          <AppButton
            v-if="inboxWiderPeriod && !emptyStateLoading"
            class="empty-state-action"
            variant="primary"
            data-testid="inbox-widen"
            @click.stop="inboxStore.setPeriod(inboxWiderPeriod.id)"
          >
            Show {{ inboxWiderPeriod.label.toLowerCase() }}
          </AppButton>
          <AppButton
            v-else-if="imagesError"
            class="empty-state-action"
            variant="primary"
            data-testid="grid-fetch-retry"
            @click.stop="retryGridFetch"
          >
            Try again
          </AppButton>
          <AppButton
            v-else-if="
              canShowAllPicturesButton &&
              !inboxEmptyUnfiltered &&
              !emptyStateLoading
            "
            class="empty-state-action"
            variant="primary"
            data-testid="show-all-pictures"
            @click.stop="handleEmptyStateReset"
          >
            Show all pictures
          </AppButton>
        </div>
      </div>
      <div
        :class="[
          'image-grid',
          {
            'compact-mode': gridStore.compactMode,
            'touch-select-mode': touchSelectMode,
            'image-grid--justified': isJustifiedMode,
            'image-grid--sort-pending': sortPending,
            'image-grid--sort-settled': sortSettled,
          },
        ]"
        :style="gridContainerStyle"
        ref="gridContainer"
        data-testid="image-grid"
        role="grid"
        :aria-label="`${activeCategoryLabel || 'Pictures'} grid`"
        aria-multiselectable="true"
        :aria-busy="imagesLoading ? 'true' : 'false'"
        @click="handleGridBackgroundClick"
      >
        <!-- Top spacer for virtual scroll alignment (width 100% makes it a
             full flex line in justified mode; harmless in grid mode) -->
        <div
          v-if="topSpacerHeight > 0"
          :style="{
            gridColumn: '1 / -1',
            width: '100%',
            height: `${topSpacerHeight}px`,
          }"
        ></div>
        <div
          v-for="(img, idx) in gridImagesToRender"
          :key="cardKeys[idx]"
          :style="getJustifiedCardStyle(img, idx)"
          :class="[
            'image-card',
            {
              'image-card-stack-expanded': isStackExpandedForImage(img),
              'image-card-stack-reorder-target': isStackReorderTarget(img),
              'image-card-stack-add-target':
                img.id != null && stackAddHoverId === String(img.id),
              'image-card-stack-reorder-left': isStackReorderTargetSide(
                img,
                'left',
              ),
              'image-card-stack-reorder-right': isStackReorderTargetSide(
                img,
                'right',
              ),
              'stack-hover-active':
                hoveredStackId !== null &&
                getPictureStackId(img) === hoveredStackId,
              'image-card-cursor': img.idx === cursorIdx,
              'image-card--ghost': isImageGhosted(img),
              'image-card--sort-held':
                sortHeldId !== null && String(img.id) === sortHeldId,
            },
          ]"
          :data-picture-id="img.id"
          :role="img.id && !isImageGhosted(img) ? 'row' : 'presentation'"
          :tabindex="imageCardTabIndex(img)"
          :aria-label="img.id ? imageCardAriaLabel(img) : undefined"
          :aria-selected="
            img.id && !isImageGhosted(img)
              ? selectedImageIds.includes(img.id)
                ? 'true'
                : 'false'
              : undefined
          "
          :aria-hidden="!img.id || isImageGhosted(img) ? 'true' : undefined"
          :inert="isImageGhosted(img) || null"
          @click="handleImageCardClick(img, img.idx, $event)"
          @focus="handleImageCardFocus(img)"
          @mouseenter="handleImageMouseEnter(img)"
          @mouseleave="handleImageMouseLeave(img)"
          @contextmenu.prevent="handleImageContextMenu(img, $event)"
          @touchstart="handleTouchStart(img, img.idx, $event)"
          @touchmove.passive="handleTouchMove"
          @touchend.passive="handleTouchEnd"
        >
          <!-- An open stack's mat: a solid surface in the stack's hue in
               the gap round each member, one owner per gap. -->
          <div
            v-if="stackDecorByLocalIdx[idx]"
            class="stack-run-mark"
            aria-hidden="true"
            v-bind="stackDecorByLocalIdx[idx].mat"
          ></div>
          <div
            :class="[
              'thumbnail-card',
              { 'thumbnail-card-new': isImageRecentlyAdded(img.id) },
            ]"
            :role="img.id && !isImageGhosted(img) ? 'gridcell' : 'presentation'"
            data-guide="browse-inspect.open-lightbox"
            @click.stop="handleThumbnailClick(img, img.idx, $event)"
            @dblclick="handleThumbnailDblClick(img, $event)"
          >
            <!-- The stack count and the deck edges are permanent, not
                 hover-only: how many pictures a tile stands for is a fact
                 about the tile, and hiding it until hover is what made stacks
                 invisible while browsing. The edges sit OUTSIDE the picture's
                 box and before it: a cropped picture's box clips, so inside it
                 the edges could only be drawn over the cover or hidden. -->
            <div
              v-if="shouldShowStackBadge(img) && stackDeckEdgesFit"
              class="thumbnail-stack-edges"
            >
              <StackEdgeTicks
                :count="getStackBadgeCount(img)"
                :hue="getStackMatHue(img)"
              />
            </div>
            <div
              :class="[
                'thumbnail-container',
                {
                  'thumbnail-container-drag-source': isDragSourceImage(img),
                  'thumbnail-container--justified': isJustifiedMode,
                  'thumbnail-container--cropped': isSquareCropActive(img),
                },
              ]"
              :style="getJustifiedThumbStyle(img, idx)"
              :ref="(el) => setThumbnailContainerRef(img.id, el)"
              draggable="true"
              @dragstart.capture="handleContainerDragStart(img, $event)"
              @dragend.capture="handleDragEnd"
              @dragover="
                handleSetDragOver(img, $event) ||
                  handleStackReorderDragOver(img, $event)
              "
              @drop="
                handleSetDrop(img, $event) ||
                  handleStackReorderDrop(img, $event)
              "
              @dragleave="
                handleSetDragLeave(img, $event) ||
                  handleStackReorderDragLeave(img, $event)
              "
            >
              <!-- Top-left permanent badges (top→bottom): stack tab, new run,
                   problem, reference folder, lock, share -->
              <div
                v-if="
                  isThumbnailReady(img.id) &&
                  img.thumbnail &&
                  (stackTabOf(img) ||
                    newBatch.isNew(img.id) ||
                    (gridStore.showProblemIcon && hasPenalisedTags(img)) ||
                    img.reference_folder_id ||
                    lockedSetsStore.isLocked(img.id) ||
                    (!isReadOnly && sharedPictureIds.has(img.id)))
                "
                class="thumbnail-top-left-badges"
              >
                <!-- The stack tab leads: it is permanent, so leading means it
                     never moves, and the top-right corner belongs to the score
                     strip alone. With a stack hue it is the tab in the stack's
                     mat colour: the count on a closed stack, and on every
                     member of an open one its place, "2 / 5". -->
                <StackBadge
                  v-if="stackTabOf(img)"
                  :count="stackTabOf(img).count"
                  :position="stackTabOf(img).position"
                  :hue="getStackMatHue(img)"
                  @activate="toggleStackExpand(img)"
                  @mouseenter.stop="prefetchStackMembers(img)"
                />
                <!-- Made by the last run (#1868), until the next one ends: the
                     batch to pick the keepers from. -->
                <span
                  v-if="newBatch.isNew(img.id)"
                  class="new-run-chip"
                  data-testid="new-run-chip"
                  ><Tooltip text="Made by your last run" activator="parent" />New</span
                >
                <div
                  v-if="gridStore.showProblemIcon && hasPenalisedTags(img)"
                  class="penalised-tag-indicator thumbnail-badge"
                >
                  <Tooltip :text="penalisedTagsTitle(img)" activator="parent" />
                  <v-icon
                    :size="badgeIconSizes.penalised"
                    :color="
                      penalisedTagColor(img, userPrefsStore.penalisedTagWeights)
                    "
                    >{{
                      penalisedTagIcon(
                        img,
                        userPrefsStore.penalisedTagWeights,
                        userPrefsStore.themeMode !== "light",
                      )
                    }}</v-icon
                  >
                </div>
                <button
                  v-if="img.reference_folder_id"
                  type="button"
                  class="thumbnail-reference-badge thumbnail-badge"
                  :aria-label="`Open reference location for ${imageCardAriaLabel(img)}`"
                  @click.stop="showPictureInFolder(img.id)"
                >
                  <Tooltip
                    :text="img.file_path || 'Reference picture'"
                    activator="parent"
                  />
                  <v-icon :size="badgeIconSizes.penalised">mdi-folder</v-icon>
                </button>
                <div
                  v-if="lockedSetsStore.isLocked(img.id)"
                  class="thumbnail-lock-badge thumbnail-badge"
                >
                  <Tooltip
                    :text="lockedSetsStore.lockReason(img.id)"
                    activator="parent"
                  />
                  <v-icon :size="badgeIconSizes.penalised"
                    >mdi-lock-outline</v-icon
                  >
                </div>
                <div
                  v-if="!isReadOnly && sharedPictureIds.has(img.id)"
                  class="thumbnail-share-badge thumbnail-badge"
                >
                  <Tooltip text="Has active share link" activator="parent" />
                  <v-icon :size="badgeIconSizes.penalised"
                    >mdi-link-variant</v-icon
                  >
                </div>
              </div>
              <!-- Scrapheap auto-purge state (permanent, bottom-left).
                   Either a countdown to the server's `purge_at` or, for a
                   protected reference original, the "won't auto-delete" badge.
                   Icon + text, never colour alone. -->
              <div
                v-if="getScrapheapPurgeBadge(img)"
                class="thumbnail-purge-badge"
                :class="`thumbnail-purge-badge--${getScrapheapPurgeBadge(img).kind}`"
              >
                <Tooltip
                  :text="getScrapheapPurgeBadge(img).title"
                  activator="parent"
                />
                <v-icon size="12" class="thumbnail-purge-badge__icon">{{
                  getScrapheapPurgeBadge(img).icon
                }}</v-icon>
                <span class="thumbnail-purge-badge__text">{{
                  getScrapheapPurgeBadge(img).label
                }}</span>
              </div>
              <!-- Resolution overlay (always rendered, visible on hover) -->
              <div
                v-if="
                  img.width &&
                  img.height &&
                  isThumbnailReady(img.id) &&
                  img.thumbnail
                "
                :class="[
                  'resolution-hover-overlay',
                  'thumbnail-badge',
                  'thumbnail-badge--bottom-right',
                ]"
              >
                {{ img.width }}×{{ img.height }}
              </div>
              <template
                v-if="
                  getThumbnailSrc(img) &&
                  isVideo(img) &&
                  getVideoThumbnailSrc(img)
                "
              >
                <video
                  class="thumbnail-img"
                  aria-hidden="true"
                  :src="getVideoThumbnailSrc(img)"
                  :poster="getThumbnailSrc(img)"
                  :ref="
                    (el) => {
                      setVideoRef(img.id, el);
                      setThumbnailRef(img.id, el);
                    }
                  "
                  preload="none"
                  draggable="false"
                  @pointerdown="prepareThumbnailNativeDrag(img, $event)"
                  @pointerup="handleThumbnailPointerRelease($event)"
                  @pointercancel="handleThumbnailPointerRelease($event)"
                  @loadeddata="onThumbnailLoad(img.id, $event)"
                  muted
                  loop
                  playsinline
                  @mouseenter="playVideo(img.id)"
                  @mouseleave="pauseVideo(img.id)"
                ></video>
                <img
                  class="thumbnail-drag-preview"
                  :src="getThumbnailSrc(img)"
                  :ref="(el) => setDragPreviewRef(img.id, el)"
                  alt=""
                />
              </template>
              <template v-else-if="getThumbnailSrc(img)">
                <img
                  v-show="!failedThumbnailIds.has(img.id)"
                  :src="getThumbnailSrc(img)"
                  alt=""
                  class="thumbnail-img"
                  :style="getSquareCropImgStyle(img)"
                  :ref="(el) => setThumbnailRef(img.id, el)"
                  loading="eager"
                  fetchpriority="high"
                  decoding="async"
                  draggable="true"
                  @pointerdown="prepareThumbnailNativeDrag(img, $event)"
                  @pointerup="handleThumbnailPointerRelease($event)"
                  @pointercancel="handleThumbnailPointerRelease($event)"
                  @dragstart="handleThumbnailNativeDragStart(img, $event)"
                  @dragend="handleDragEnd"
                  @error="handleImageError(img, $event)"
                  @load="onThumbnailLoad(img.id, $event)"
                />
                <div
                  v-if="failedThumbnailIds.has(img.id)"
                  class="thumbnail-placeholder"
                >
                  <v-icon class="thumbnail-broken-icon"
                    >mdi-image-broken-variant</v-icon
                  >
                </div>
                <!-- In-flight rotate. Raised the moment the gesture is sent and
                     dropped when the tile actually turns, which is a beat later
                     than the click: the new bitmap is decoded first so the
                     shape and the picture change in one frame. Decorative -
                     the operation receipt is what announces the result. -->
                <div
                  v-if="rotatingIconFor(img)"
                  class="thumbnail-rotating-overlay"
                  data-testid="thumbnail-rotating-overlay"
                  aria-hidden="true"
                >
                  <v-icon class="thumbnail-rotating-icon">{{
                    rotatingIconFor(img)
                  }}</v-icon>
                </div>
                <img
                  v-if="isVideo(img)"
                  class="thumbnail-drag-preview"
                  :src="getThumbnailSrc(img)"
                  :ref="(el) => setDragPreviewRef(img.id, el)"
                  alt=""
                />
                <!-- Face bounding box overlays: must be rendered after the image for correct stacking -->
                <template v-if="isThumbnailReady(img.id) && img.thumbnail">
                  <button
                    v-for="overlay in getFaceBboxOverlays(img, idx)"
                    :key="
                      overlay.faceId +
                      '-' +
                      img.id +
                      '-' +
                      (img.thumbnail ? 1 : 0)
                    "
                    type="button"
                    class="face-bbox-overlay face-bbox-overlay--interactive"
                    :style="overlay.style"
                    :aria-label="`Select face ${overlay.face.character_name || overlay.faceIdx + 1}`"
                    :aria-pressed="
                      isFaceSelected(img.id, overlay.faceIdx) ? 'true' : 'false'
                    "
                    draggable="true"
                    @pointerdown.stop
                    @mousedown.stop
                    @contextmenu.prevent.stop="
                      handleFaceBboxContextMenu(img, overlay, $event)
                    "
                    @click.stop="
                      toggleFaceSelection(
                        img.id,
                        overlay.faceIdx,
                        overlay.faceId,
                      )
                    "
                    @dragstart="
                      (e) => {
                        e.stopPropagation();
                        onFaceBboxDragStart(
                          e,
                          img,
                          overlay.faceIdx,
                          overlay.faceId,
                        );
                      }
                    "
                  >
                    <div
                      :style="{ color: overlay.color }"
                      class="face-bbox-label"
                    >
                      {{ overlay.face.character_name }}
                    </div>
                  </button>
                </template>
                <!-- Object detection (segmentation) overlays -->
                <template v-if="isThumbnailReady(img.id) && img.thumbnail">
                  <div
                    v-for="overlay in getDetectionBboxOverlays(img, idx)"
                    :key="'det-' + overlay.detId + '-' + img.id"
                    class="face-bbox-overlay"
                    :style="overlay.style"
                  >
                    <div
                      :style="{ color: overlay.color }"
                      class="face-bbox-label"
                    >
                      {{ overlay.det.label }}
                    </div>
                  </div>
                </template>
                <div
                  v-if="
                    isThumbnailReady(img.id) &&
                    img.thumbnail &&
                    img.format &&
                    img.format !== 'unknown'
                  "
                  :class="[
                    'thumbnail-bottom-left-badges',
                    {
                      // The scrapheap purge badge is permanent and owns the
                      // bottom-left corner; the hover-only format badge stacks
                      // above it instead of landing on top of it.
                      'thumbnail-bottom-left-badges--raised':
                        !!getScrapheapPurgeBadge(img),
                    },
                  ]"
                >
                  <!-- Format badge: hover-only -->
                  <div class="thumbnail-id-overlay thumbnail-badge">
                    {{ img.format.toUpperCase() }}
                  </div>
                </div>
              </template>
              <template v-else>
                <div
                  class="thumbnail-placeholder thumbnail-placeholder--loading"
                  aria-hidden="true"
                ></div>
              </template>
              <!-- The justified grid's seam above an open stack's member, where
                   no other open stack is across it. -->
              <div
                v-if="stackDecorByLocalIdx[idx]?.seam"
                class="stack-run-seam"
                aria-hidden="true"
                :style="stackDecorByLocalIdx[idx].seam"
              ></div>
              <!-- "← 2 of 5 · Make cover →", on the hovered or focused picture
                   of an open stack only: the place shows here and nowhere at
                   rest. Not tab stops: the keys on each tooltip do the same
                   from the keyboard. -->
              <div
                v-if="!isReadOnly && getOpenStackPlace(img)"
                class="stack-order-bar"
                @click.stop
                @dblclick.stop
              >
                <div
                  class="stack-order-track"
                  role="group"
                  aria-label="Stack order"
                >
                <button
                  type="button"
                  class="stack-order-btn"
                  tabindex="-1"
                  aria-label="Move earlier"
                  :disabled="getOpenStackPlace(img).position === 0"
                  @click="moveStackMember(img.id, 'earlier')"
                >
                  <Tooltip
                    :text="`Move earlier (${stackKeyHints.earlier})`"
                    activator="parent"
                  />
                  <v-icon>mdi-arrow-left</v-icon>
                </button>
                <span class="stack-order-place"
                  >{{ getOpenStackPlace(img).position + 1 }} of
                  {{ getOpenStackPlace(img).count }}</span
                >
                <button
                  v-if="getOpenStackPlace(img).position > 0"
                  type="button"
                  class="stack-order-btn stack-order-btn--cover"
                  tabindex="-1"
                  @click="moveStackMember(img.id, 'cover')"
                >
                  <Tooltip
                    :text="`Make this the cover (${stackKeyHints.cover})`"
                    activator="parent"
                  />
                  <v-icon :icon="COVER_OUTLINE" />
                  <span class="stack-order-btn__label">Make cover</span>
                </button>
                <button
                  type="button"
                  class="stack-order-btn"
                  tabindex="-1"
                  aria-label="Move later"
                  :disabled="
                    getOpenStackPlace(img).position >=
                    getOpenStackPlace(img).count - 1
                  "
                  @click="moveStackMember(img.id, 'later')"
                >
                  <Tooltip
                    :text="`Move later (${stackKeyHints.later})`"
                    activator="parent"
                  />
                  <v-icon>mdi-arrow-right</v-icon>
                </button>
                </div>
              </div>
              <!-- Top-right: the score strip alone, ending in the favourite
                   heart. Hover-only, except that a favourite at rest keeps the
                   strip collapsed to its heart and the stars slide out to the
                   left under the pointer (ImageGrid.css). -->
              <div
                v-if="isThumbnailReady(img.id) && img.thumbnail"
                class="thumbnail-top-right-badges"
                :style="{ '--star-size': `${badgeIconSizes.star}px` }"
              >
                <StarRatingOverlay
                  v-if="gridStore.showStars || (!isReadOnly && !isScrapheapView)"
                  :score="
                    isReadOnly
                      ? (guestScoreMap.get(img.id) ?? img.score ?? 0)
                      : img.score || 0
                  "
                  :icon-size="badgeIconSizes.star"
                  :compact="true"
                  :stars="gridStore.showStars"
                  shortens
                  :readonly="isScrapheapView"
                  :favouritable="!isReadOnly && !isScrapheapView"
                  :favourite="Boolean(img.favourite)"
                  @set-score="setScore(img, $event)"
                  @toggle-favourite="toggleFavourite([img.id])"
                />
              </div>
              <!-- The picture's sets as tabs on the right edge (#3320), and
                   what a set dragged over the card would do. -->
              <SetTabs
                :sets="cardSetTabs(img)"
                :card-idx="img.idx"
                :slot-set="
                  setDropFor(img) && !setDropFor(img).refused
                    ? setDropFor(img).drag
                    : null
                "
                @open="openSetFromTab"
              />
              <div
                v-if="setDropFor(img)"
                class="set-drop-ring"
                :class="{ 'set-drop-ring--refused': setDropFor(img).refused }"
                :style="{ '--set-drop-color': setDropFor(img).drag.color }"
                data-testid="set-drop-ring"
              >
                <span class="set-drop-tip">
                  <v-icon
                    v-if="setDropFor(img).drag.locked"
                    size="14"
                    >mdi-lock</v-icon
                  >{{ setDropFor(img).label }}
                </span>
              </div>
            </div>
          </div>
          <div v-if="isImageSelected(img.id)" class="selection-overlay"></div>
          <!-- Info row absolutely positioned below thumbnail -->
          <div v-if="!gridStore.compactMode" class="thumbnail-info-row">
            <div
              v-for="info in getThumbnailInfoItems(img)"
              :key="`${info.key}-${img.id}`"
              class="thumbnail-info"
              :ref="
                (el) => setThumbnailInfoRef(img.id, info.key, info.text, el)
              "
              :title="getThumbnailInfoTitle(img.id, info.key)"
              @mouseenter="handleThumbnailInfoMouseEnter(img.id, info.key)"
            >
              {{ getThumbnailInfoDisplayText(img.id, info.key, info.text) }}
            </div>
          </div>
        </div>
        <!-- Bottom spacer -->
        <div
          v-if="bottomSpacerHeight > 0"
          :style="{
            gridColumn: '1 / -1',
            width: '100%',
            height: `${bottomSpacerHeight}px`,
          }"
        ></div>
      </div>
    </div>

    <!-- Guest scoring consent banner -->
    <v-snackbar
      v-if="isReadOnly"
      v-model="guestConsentBannerVisible"
      location="bottom"
      :timeout="-1"
      multi-line
      color="surface"
      elevation="4"
    >
      <span>
        To remember your ratings between visits, we need to store a small
        session cookie. Without it, your ratings will be lost when you close the
        browser.
      </span>
      <template #actions>
        <AppButton variant="ghost" @click="handleGuestConsentAccepted">
          Accept
        </AppButton>
        <AppButton variant="ghost" @click="handleGuestConsentRejected">
          No thanks
        </AppButton>
      </template>
    </v-snackbar>

    <!-- The grid's ONE bottom-edge surface (merged-grid-action-pill.md). Before
         the merge the search bar and the selection pill were independent mounts
         that could both be up at once, and only the pill registered a bottom
         anchor - so notice cards landed on top of the search bar. -->
    <GridActionPill
      :search-active="searchResultsActive"
      :selection-active="showSelectionBar"
      @focus-escaped="restoreGridFocus"
    >
      <template #search>
        <SearchResultBar
          :images-loading="imagesLoading"
          :status-count="searchStatus.count"
          :status-label="searchStatus.label"
          :is-all-pictures-active="
            reverseImageSearchPictureIds.length ||
            faceLikenessSearchFaceId ||
            faceSearchCharacter ||
            setSuggestSet
              ? true
              : selectionStore.isAllPicturesActive
          "
          :suggest-kind="suggestBar.kind"
          :threshold="suggestBar.threshold"
          :threshold-min="suggestBar.thresholdMin"
          :threshold-max="suggestBar.thresholdMax"
          :min-refs="suggestBar.minRefs"
          :reference-count="suggestBar.referenceCount"
          :assign-target="faceSearchCharacter?.name ?? setSuggestSet?.name ?? null"
          :assign-count="suggestBar.assignCount"
          :assign-from-selection="faceSearchAssignFromSelection"
          :assign-busy="faceSearchAssignBusy || setSuggestAddBusy"
          :owns-escape="!showSelectionBar"
          :text-match-count="textMatchCount"
          :text-matches-only="searchStore.textMatchesOnly"
          @update:text-matches-only="handleTextMatchesOnly"
          @update:min-refs="suggestBar.setMin"
          @update:threshold="suggestBar.setThreshold"
          @assign="suggestBar.assign()"
          @search-all="emit('search-all')"
          @clear="clearSearchQuery"
        />
      </template>

      <template #selection>
        <SelectionBar
          ref="selectionBarRef"
          :selected-count="selectedImageIds.length"
          :selected-expanded-count="selectedExpandedCount"
          :delete-count="selectedDeleteCount"
          :export-count="selectedExportCount"
          :selected-face-count="selectedFaceIds.length"
          :selected-group-name="selectedGroupName"
          :selected-sort="sortStore.selectedSort"
          :owns-escape="true"
          :compact="searchResultsActive"
          :scrapheap-pictures-id="String(SCRAPHEAP_PICTURES_ID)"
          :selected-image-ids="selectedImageIds"
          :selected-media-support="selectedMediaSupport"
          :comfyui-configured="filterStore.comfyuiConfigured"
          :stack-edit="stackEdit"
          :keep-cover-only-stack-count="keepCoverOnlyStackCount"
          :keep-cover-only-lock-reason="keepCoverOnlyLockReason"
          :grouping-lock-reason="partialStackGroupingReason"
          :rotate-block-reason="selectionRotateBlockReason"
          :compare-block-reason="selectionCompareBlockReason"
          :seed-cluster-reason="seedClusterReason"
          :seed-person-name="seedPerson?.name ?? null"
          :available-plugins="availablePlugins"
          :tagger-plugins="taggerPlugins"
          :captioner-plugins="captionerPlugins"
          :selected-pictures="selectedPictures"
          :selected-character="String(selectionStore.selectedCharacter)"
              :impossible-sources="filterStore.impossibleSources"
          :clearing-impossible="clearingImpossibleTags"
          @clear-impossible-tags="handleClearImpossibleTags"
          @clear-selection="clearSelection"
          @favourite="toggleFavourite(selectedImageIds)"
          @added-to-set="handleLightboxAddedToSet"
          @create-set="handleCreateSetFromMenu"
          @remove-from-group="removeFromGroup"
          @keep-cover-only="openKeepCoverOnly"
          @delete-selected="deleteSelected"
          @move-to-library="moveSelectedToLibrary"
          @set-project="handleSetProjectForSelected"
          @add-to-character="handleAddToCharacter"
          @remove-from-character="handleRemoveFromCharacter"
          @create-stack="createStackFromSelection"
          @remove-from-stack="removeSelectedFromStack"
          @dissolve-stacks="dissolveSelectedStacks"
          @stack-move="moveSelectedStackMember"
          @open-stack="openSelectedStack"
          @create-stacks-from-groups="createStacksFromSelectedGroups"
          @run-plugin="handlePluginRunRequest"
          @auto-tag="handleAutoTag"
          @generate-description="handleGenerateDescription"
          @reverse-image-search="handleReverseImageSearch"
          @segment="openSegmentDialog"
          @detect-faces="detectFacesOnSelection"
          @rotate-left="rotateSelectedPictures(ROTATE_CCW)"
          @rotate-right="rotateSelectedPictures(ROTATE_CW)"
          @selection-menu-open="toolbarSelectionMenuOpen = $event"
          @make-more="makeMoreLikeSelection"
          @run-workflow="runWorkflowOnSelection"
          @edit-pictures="editSelection"
          @compare-pictures="compareSelection"
          @start-cluster="startClusterFromSelection"
          @confirm-export-zip="emit('confirm-export-zip')"
          @confirm-export-folder="emit('confirm-export-folder', $event)"
        />
      </template>
    </GridActionPill>
    <!-- The action receipt shares the selection pill's slot and lifts clear of
         it when both are up. Owner-only, like the toolbar control.

         `pill-hidden` while the lightbox is open, NOT `v-if`: the lightbox has
         its own narration of the same single receipt, so two pills would render
         it at two positions and the grid one would show through the backdrop.
         The component stays mounted because it carries the one app-wide
         `role="status"` region, which the lightbox deliberately does not
         duplicate (the lightbox does not `inert` the grid, so that region still
         speaks and a second one would double-speak). -->
    <ActionReceipt
      v-if="!isReadOnly"
      :lift-px="actionReceiptLift"
      :pill-hidden="lightboxOpen"
    />
  </div>
</template>

<script setup>
import {
  computed,
  onMounted,
  reactive,
  ref,
  watch,
  nextTick,
  onUnmounted,
  toRaw,
} from "vue";
import { storeToRefs } from "pinia";
import { useRoute, useRouter } from "vue-router";
import {
  colourFilterParams,
  useFilterStore,
} from "../../stores/useFilterStore";
import { useGridStore } from "../../stores/useGridStore";
import { useSidebarStore } from "../../stores/useSidebarStore";
import LibraryEmptyState from "./LibraryEmptyState.vue";
import {
  isFileDrag,
  isInternalImageDrag,
  isModelFile,
  isSupportedImportFile,
  UNSUPPORTED_FILES_NOTICE,
} from "../../utils/media";
import { useUserPrefsStore } from "../../stores/useUserPrefsStore";
import { useTasksStore } from "../../stores/useTasksStore";
import { usePublishTransientProgress } from "../../composables/usePublishTransientProgress";
import { useReviewSessionsStore } from "../../stores/useReviewSessionsStore";
import { useLockedSetsStore } from "../../stores/useLockedSetsStore";
import { useRunDialogStore } from "../../stores/useRunDialogStore";
import { useNewBatchStore } from "../../stores/useNewBatchStore";
import { useScrapheapRetentionStore } from "../../stores/useScrapheapRetentionStore";
import {
  GHOST_PENDING,
  useOperationStore,
} from "../../stores/useOperationStore";
import { useNoticeStore, DEFAULT_TIMEOUTS } from "../../stores/useNoticeStore";
import { confirmRetag } from "../../composables/confirmRetag";
import { useBreadcrumb } from "../../composables/useBreadcrumb";
import {
  useAnchorHeight,
  useBottomAnchor,
} from "../../composables/useBottomAnchor";
import { FLOATING_BOTTOM_GAP_PX } from "../../utils/floatingBottom";
import { COVER_OUTLINE } from "../../utils/iconPaths";
import { lightboxCloseTarget } from "../../utils/lightboxRoute";
import { markEnd, markStart } from "../../utils/perfMarks";
import { useScopedNotice } from "../../composables/useScopedNotice";
import { buildPurgeBadge } from "../../utils/retention.js";
import { buildLockedDeleteMessage } from "../../utils/lockedDelete.js";
import { buildLibraryMoveMessage } from "../../utils/libraryMove.js";
import {
  cutFaceSuggestions,
  referenceFaceCount,
} from "../../utils/faceSuggestionCut.js";
import {
  cutSetSuggestions,
  signatureTagCount,
} from "../../utils/setSuggestionCut.js";
import {
  squareCropParams,
  cropImgStyle,
  squareCropBboxRect,
  coverBboxRect,
} from "../../utils/squareCrop.js";
import { errorMessage, noServerAnswer } from "../../utils/apiError.js";
import {
  DETECT_MAX_IDS,
  ROTATE_MAX_IDS,
  requestChunks,
} from "../../utils/requestChunks.js";
import {
  isSupportedImageFile,
  isSupportedVideoFile,
  isVideo,
  getPictureId,
  buildMediaUrl,
  displayedAspectRatio,
} from "../../utils/media.js";
import {
  pictureGridLabel,
  pictureGridTabIndex,
} from "../../utils/gridAccessibility.js";
import ImageImporter from "../io/ImageImporter.vue";
import ArrivingTiles from "./ArrivingTiles.vue";
import { useImportArrivalsStore } from "../../stores/useImportArrivalsStore";
import Lightbox from "./Lightbox.vue";
import EmptyScrapHeap from "../widgets/EmptyScrapHeap.vue";
import { inboxEmptyState, useInboxStore } from "../../stores/useInboxStore";
import FilterStrip from "../panels/FilterStrip.vue";
import { filterChips } from "../../utils/filterChips";
import Toolbar from "../panels/Toolbar.vue";
import SelectionBar from "../panels/SelectionBar.vue";
import GridActionPill from "../panels/GridActionPill.vue";
import ActionReceipt from "../widgets/ActionReceipt.vue";
import AppBarButton from "../widgets/AppBarButton.vue";
import AppButton from "../widgets/AppButton.vue";
import Tooltip from "../widgets/Tooltip.vue";
import AppDialog from "../widgets/AppDialog.vue";
import AppInput from "../widgets/AppInput.vue";
import ImageGridContextMenu from "../widgets/ImageGridContextMenu.vue";
import SearchResultBar from "../widgets/SearchResultBar.vue";
import StarRatingOverlay from "../widgets/StarRatingOverlay.vue";
import StackBadge from "../widgets/StackBadge.vue";
import SetTabs from "../widgets/SetTabs.vue";
import { useGridSetTabs } from "../../composables/useGridSetTabs.js";
import StackEdgeTicks from "../widgets/StackEdgeTicks.vue";
import { useGridComfyuiRuns } from "../../composables/useGridComfyuiRuns";
import { useDetachedLightbox } from "../../composables/useDetachedLightbox";
import ProgressOverlay from "../widgets/ProgressOverlay.vue";
import ShareDialog from "../io/ShareDialog.vue";
import SnapshotsWithDeletedDialog from "../widgets/SnapshotsWithDeletedDialog.vue";
import DeleteForeverDialog from "../widgets/DeleteForeverDialog.vue";
import KeepCoverOnlyDialog from "../widgets/KeepCoverOnlyDialog.vue";
import {
  API_BASE_URL,
  appendShareToken,
  isReadOnly,
  newOperationBatchId,
  onSessionReset,
} from "../../utils/apiClient";
import {
  getPictureMetadata,
  getThumbnails,
  deletePictures,
  movePicturesToLibrary,
  setPicturesProject,
  previewScrapheapDelete,
  purgeScrapheap,
  restoreScrapheap,
  openPictureLocation,
  openPictureWith,
  detectPictures,
  listPicturePlugins,
  runPicturePlugin,
  resetPicturesTags,
  resetPicturesDescriptions,
  clearImpossibleTags,
  restoreImpossibleTags,
  startExport,
  startFolderExport,
  getExportStatus,
  cancelExport,
  downloadExport,
  listPicturesByIds,
  rotatePictures,
} from "../../api/pictures";
import {
  getStack,
  keepCoverOnly,
  previewKeepCoverOnly,
  removeStackMembers,
} from "../../api/stacks";
import {
  keepCoverOnlyLockReason as buildKeepCoverOnlyLockReason,
  keepCoverOnlySkipNote,
  selectedKeepCoverOnlyStacks,
} from "../../utils/keepCoverOnly";
import {
  ROTATE_CCW,
  ROTATE_CW,
  ROTATE_OP_TYPE,
  rotateBlockReason as buildRotateBlockReason,
  rotateSkipNote,
} from "../../utils/rotate";
import { compareBlockReason } from "../../utils/compare";
import {
  seedClusterReason as seedClusterBlockReason,
  seedPersonId,
} from "../../utils/seedCluster";
import { isApplePlatform } from "../../utils/shortcutHints.js";
import {
  getCharacter,
  listCharacters,
  addCharacterFaces,
  addCharacterFaceAssignments,
  addCharacterFacesByFaceId,
  removeCharacterFaces,
  removeCharacterFacesByFaceId,
} from "../../api/characters";
import { listProjects } from "../../api/projects";
import {
  faceAssignmentOutcome,
  idsThatJoined,
  noFaceNote,
  waitingNote,
} from "../../utils/faceAssignment.js";
import {
  chooseCharacterAssignment,
  nextFreeCharacterName,
} from "../../utils/characterCreateFlow.js";
import CharacterEditor from "../editors/CharacterEditor.vue";
import PictureSetEditor from "../editors/PictureSetEditor.vue";
import { nextSetAppearance } from "../../utils/setAppearance.js";
import { smartSetSummary } from "../../utils/smartSets.js";
import { getEntityProjectIds } from "../../utils/projectMembership.js";
import {
  getPictureSet,
  bulkAddPicturesToSet,
  listPictureSets,
  removePictureFromSet,
} from "../../api/pictureSets";
import { getSharedPictureIds, revokeTokensByResource } from "../../api/users";
import { listTaggers } from "../../api/taggers";
import { preflightWorkflowRun } from "../../api/workflows";
import {
  faceBoxColor,
  formatUserDate,
  getInfoFont,
  isRangeOverlap,
  normalizePluginProgressMessage,
  everySlotHasPicture,
  rangeCovers,
  sleep,
  spanGaps,
  stackEdgeStripe,
} from "../../utils/utils.js";
import {
  isLockedRefusal,
  lockedSets,
  lockedSetsSentence,
} from "../../utils/dedup.js";
import {
  hasPenalisedTags,
  penalisedTagsTitle,
  penalisedTagIcon,
  penalisedTagColor,
} from "../../utils/tags.js";
import {
  getStackBadgeCount,
  getPictureStackId,
  getStackPositionValue,
  groupCardsByStackId,
  indexCardsById,
  rawRows,
  selectNewestStackMember,
  shouldShowStackBadge,
} from "../../utils/stack.js";
import { changedOnlyAt } from "../../utils/gridSelection.js";
import { useVirtualScroll } from "../../composables/useVirtualScroll.js";
import {
  rowOfIndex,
  JUSTIFIED_ROW_GAP,
} from "../../composables/useJustifiedLayout.js";
import { useMovedHover } from "../../composables/useMovedHover.js";
import { useMultiSelect } from "../../composables/useMultiSelect.js";
import { useGridDragDrop } from "../../composables/useGridDragDrop.js";
import { useStackOrdering } from "../../composables/useStackOrdering.js";
import { useGridFetch } from "../../composables/useGridFetch.js";
import { useGridScoring } from "../../composables/useGridScoring.js";
import { useSortMotion } from "../../composables/useSortMotion.js";
import { useGridKeyboardNav } from "../../composables/useGridKeyboardNav.js";
import { debounce } from "../../utils/utils";
import {
  captureScrollAnchor,
  resolveScrollAnchor,
} from "../../utils/scrollAnchor";
import { useSelectionStore } from "../../stores/useSelectionStore";
import { useEntityListsStore } from "../../stores/useEntityListsStore";
import { useSortStore } from "../../stores/useSortStore";
import { useProjectStore } from "../../stores/useProjectStore";
import { useWsStore } from "../../stores/useWsStore";
import { useFaceRedetect } from "../../composables/useFaceRedetect";
import { useSearchStore } from "../../stores/useSearchStore";
import {
  ALL_PICTURES_ID,
  SCRAPHEAP_PICTURES_ID,
  UNASSIGNED_PICTURES_ID,
} from "../../stores/useViewStore";

// Store-direct (Phase 3): the picture-query filter facets and the grid's own
// display preferences are read from the stores, not mirrored in through props.
const filterStore = useFilterStore();
const selectionStore = useSelectionStore();
const sortStore = useSortStore();
const projectStore = useProjectStore();
const wsStore = useWsStore();
const searchStore = useSearchStore();
const gridStore = useGridStore();
const sidebarStore = useSidebarStore();
const userPrefsStore = useUserPrefsStore();
// The 2.0 checklist ticks a gesture when it is done for real (#2145).

const emit = defineEmits([
  "update:lightbox-open",
  "refresh-sidebar",
  "reset-to-all",
  "search-all",
  "update:stack-stats",
  "import-started",
  "import-ended",
  "clear-multi-selection",
  "update:visible-range-label",
  "update:match-count",
  "load-pending-imports",
  "load-sort-changed",
  "flag-sort-changed",
  "open-settings",
  "open-duplicates",
  "open-import",
  "local-import",
  "confirm-export-zip",
  "confirm-export-folder",
  // The empty library's folder route. The reference-folder editor is the
  // sidebar's, and App.vue already holds the ref that reaches it.
  "choose-folder",
  // The empty library was shown. The sidebar checks whether the library's own
  // folder holds pictures nothing has indexed and offers to bring them in.
  "library-empty",
  "library-loaded",
  // `{ id, name, seeds, returnFocusTo }`: the person's face clusters, seeded
  // from the selection (App.vue's FaceClustersDialog).
  "face-clusters",
  // `{ id, name }`: a set tab on a card was clicked (#3320).
  "open-set",
]);

// Props
const props = defineProps({
  // Defaulted, not threaded from App.vue. Without the default this is
  // `undefined` and every URL built from it reads "undefined/pictures/…",
  // which is every thumbnail in the grid.
  backendUrl: { type: String, default: () => API_BASE_URL },
  activeCategoryLabel: { type: String, default: "Category" },
});

// ============================================================
// CONSTANTS
// ============================================================
const LIKENESS_GROUPS_SORT_KEY = "LIKENESS_GROUPS";
// Per-column thumbnail width is now driven by `1fr` tracks that fill the grid;
// the 288px upper bound (useViewportLayout.js MAX_THUMBNAIL_SIZE) is enforced
// via the column-count clamp (updateMaxColumns), so no fixed max is applied to
// the track itself here.
const THUMBNAIL_INFO_ROW_HEIGHT = 24;

const normalizedSelectedSetIds = computed(() => {
  const idsFromProp = Array.isArray(selectionStore.selectedSetIds)
    ? selectionStore.selectedSetIds
    : [];
  const normalized = idsFromProp
    .map((id) => Number(id))
    .filter((id) => Number.isFinite(id) && id > 0);
  if (normalized.length > 0) {
    return Array.from(new Set(normalized));
  }
  const single = Number(selectionStore.selectedSet);
  if (Number.isFinite(single) && single > 0) {
    return [single];
  }
  return [];
});

const hasSetSelection = computed(
  () => normalizedSelectedSetIds.value.length > 0,
);
const isSetOverlapView = computed(
  () => normalizedSelectedSetIds.value.length > 1,
);
const primarySelectedSetId = computed(() =>
  normalizedSelectedSetIds.value.length
    ? normalizedSelectedSetIds.value[0]
    : null,
);

const normalizedSelectedCharacterIds = computed(() => {
  const ids = Array.isArray(selectionStore.selectedCharacterIds)
    ? selectionStore.selectedCharacterIds
    : [];
  return ids
    .map((id) => Number(id))
    .filter((id) => Number.isFinite(id) && id > 0)
    .sort((a, b) => a - b);
});
const isMultiCharacterView = computed(
  () => normalizedSelectedCharacterIds.value.length > 1,
);

// True when project membership is part of the grid query, i.e. when the view is
// scoped to a project (or to the "unassigned project" pseudo-view). This mirrors
// useGridFetch._appendSelectionParams, which appends `project_id` only in this
// mode; in the global mode nothing about the query depends on project
// membership. Used to decide whether a project assignment can change what the
// grid shows and therefore warrants a refetch.
const isProjectScopedView = computed(
  () => projectStore.projectViewMode === "project",
);

// ============================================================
// THUMBNAIL SYSTEM STATE
// ============================================================
// Store refs for each thumbnail image (non-reactive to avoid render feedback loops)
const thumbnailRefs = {};
const thumbnailContainerRefs = {};
const dragPreviewRefs = {};
const thumbnailInfoRefs = {};
const thumbnailInfoTitleMap = reactive({});
const thumbnailInfoDisplayMap = reactive({});
const thumbnailInfoFullMap = reactive({});
const textMeasureCanvas =
  typeof document !== "undefined" ? document.createElement("canvas") : null;
const textMeasureContext = textMeasureCanvas
  ? textMeasureCanvas.getContext("2d")
  : null;
const thumbnailLoadedMap = reactive({});
const thumbnailReadyMap = reactive({});
const thumbnailAssignedAtMap = reactive({});

const THUMBNAIL_RETRY_DELAY_MS = 10000;
const THUMBNAIL_RETRY_LIMIT = 1;
const thumbnailRetryTimers = new Map();
const thumbnailRetryCounts = reactive({});
const PREFETCHED_FULL_IMAGE_LIMIT = 12;
const fullImagePrefetchControllers = new Map();
const prefetchedFullImageIds = new Set();
const prefetchedFullImageOrder = [];

// ============================================================
// DOM ELEMENT REFS
// ============================================================
const gridContainer = ref(null);
const scrollWrapper = ref(null);
const selectionBarRef = ref(null);
const toolbarSelectionMenuOpen = ref(false);
const contextMenuVisible = ref(false);
const contextMenuX = ref(0);
const contextMenuY = ref(0);
const contextMenuImage = ref(null);
const contextMenuClickedFace = ref(null);
// ── Lightbox context menu - state kept separate from the grid menu.
// The image object arrives in the request payload from Lightbox (it owns
// the currently-displayed picture + its loaded faces), so this never depends on
// the grid selection.
const lightboxCtxVisible = ref(false);
const lightboxCtxX = ref(0);
const lightboxCtxY = ref(0);
const lightboxCtxImage = ref(null);
const lightboxRef = ref(null);
// The lightbox menu acts on exactly one picture: the one on screen.
const lightboxCtxSelectedIds = computed(() =>
  lightboxCtxImage.value?.id != null ? [lightboxCtxImage.value.id] : [],
);
const lightboxCtxLockReason = computed(() =>
  lightboxCtxImage.value?.id != null
    ? lockedSetsStore.lockReason(lightboxCtxImage.value.id)
    : null,
);
// The searches that stand in for the view live in the search store (#4271), so
// a control outside the grid can end them. The view watcher reloads the grid
// whenever they change.
const {
  imageSearchPictureIds: reverseImageSearchPictureIds,
  faceSearchFaceId: faceLikenessSearchFaceId,
  suggestPerson: suggestPersonSubject,
  suggestSet: suggestSetSubject,
} = storeToRefs(searchStore);
// ── "Suggest more pictures of <person>" (#636) ────────────────────────────────
// The person whose reference faces are the active query. Distinct from
// `selectionStore.selectedCharacter`: this search deliberately runs across the whole
// library, so it must not be mistaken for a character-scoped view.
// The cut starts at the same value the backend's SourceFaceLikenessTask already
// treats as "same person, safe to inherit a character automatically" - a
// second, UI-local number would drift from it.
const FACE_SEARCH_DEFAULT_THRESHOLD = 0.7;
// The fetch floor. Pictures below it are never fetched, so the slider cannot be
// dragged under it without a refetch; that is why it is also the slider's min.
const FACE_SEARCH_FETCH_FLOOR = 0.5;
const FACE_SEARCH_MAX_THRESHOLD = 0.95;
// ranked: { characterId, matches: [{picture_id, likeness, face_id,
// reference_likeness}], rowsById }. The second knob is how many reference faces
// must clear the cut; it starts at 1, which is the behaviour the backend's
// `combine=max` gives on its own, so it only ever tightens.
const faceSuggest = suggestSearch({
  subject: suggestPersonSubject,
  key: "characterId",
  threshold: FACE_SEARCH_DEFAULT_THRESHOLD,
  minFloor: 1,
  cut: cutFaceSuggestions,
  countOf: referenceFaceCount,
  phase: "character-face-search-request",
  noticeKey: "character-face-search-load",
  unnamed: "this person",
});
const {
  subject: faceSearchCharacter,
  ranked: faceSearchRanked,
  threshold: faceSearchThreshold,
  min: faceSearchMinRefs,
  busy: faceSearchAssignBusy,
  matches: faceSearchMatches,
  assignIds: faceSearchAssignIds,
  clear: clearCharacterFaceSearch,
} = faceSuggest;
// ── "Suggest more pictures for <set>" (#1489) ─────────────────────────────────
// The same shape over the set's centroid instead of reference faces.
// Library-wide, like that one, so it is not a set view.
// The fetch floor is zero: cosine-to-centroid has no universal "same thing"
// value, so the useful range is unknown until the set's cohesion comes back.
const SET_SUGGEST_FETCH_FLOOR = 0;
const SET_SUGGEST_MAX_THRESHOLD = 1;
// ranked: { setId, matches: [{picture_id, likeness, cohesion, tags_matched,
// tags_total}], rowsById }. The threshold is null until the ranked list
// arrives, then seated at the set's cohesion (the median similarity of its own
// members to their centroid) by the fetch. The second knob is the signature
// tags a suggestion must carry: zero, off until reached for.
const setSuggest = suggestSearch({
  subject: suggestSetSubject,
  key: "setId",
  threshold: null,
  minFloor: 0,
  cut: cutSetSuggestions,
  countOf: signatureTagCount,
  phase: "set-suggest-search-request",
  noticeKey: "set-suggest-search-load",
  unnamed: "this set",
});
const {
  subject: setSuggestSet,
  ranked: setSuggestRanked,
  threshold: setSuggestThreshold,
  min: setSuggestMinTags,
  busy: setSuggestAddBusy,
  matches: setSuggestMatches,
  assignIds: setSuggestAddIds,
  clear: clearSetSuggestSearch,
} = setSuggest;
// The last text search's response, { key, query, rows }: each row carries
// `text_match`, so the result pill's "In text" switch can narrow the grid
// without searching again.
const textSearchResults = ref(null);
const sharedPictureIds = ref(new Set());
const revokeSharesDialogOpen = ref(false);
const revokeSharesPending = ref(null); // { pictureId }
// Share picture dialog
const sharePicDialogOpen = ref(false);
// Segment (object detection) dialog
const segmentDialogOpen = ref(false);
const segmentPrompt = ref("");
// When set, confirmSegment targets these ids instead of the grid selection.
// Used by the overlay context menu to scope segmentation to the single picture
// on screen. Null → fall back to the grid selection (the normal grid path).
const segmentTargetIds = ref(null);

// ============================================================
// GRID DATA STATE
// ============================================================

// Badge size interpolated continuously across column count (1 = lg, 12+ = sm).
const badgeSizeT = computed(() =>
  Math.min(1, Math.max(0, ((gridStore.columns || 1) - 1) / 11)),
);

const badgeCssVars = computed(() => {
  const t = badgeSizeT.value;
  const fontSize = (0.8 - 0.3 * t).toFixed(3);
  const paddingV = Math.round(2 * (1 - t));
  const paddingH = Math.round(4 - 2 * t);
  return {
    "--badge-font-size": `${fontSize}em`,
    "--badge-padding": `${paddingV}px ${paddingH}px`,
  };
});

/** The reorder keys, as the handle tooltips name them. */
const stackKeyHints = computed(() => {
  const mod = isApplePlatform() ? "⌘" : "Ctrl+";
  return {
    cover: `${mod}Home`,
    earlier: `${mod}←`,
    later: `${mod}→`,
  };
});

const badgeIconSizes = computed(() => {
  const t = badgeSizeT.value;
  return {
    stack: Math.round(24 - 12 * t),
    penalised: Math.round(24 - 12 * t),
    star: Math.round(22 - 12 * t),
  };
});

const allGridImages = ref([]);

// ---- Clear impossible tags (bulk action) ----
const clearingImpossibleTags = ref(false);

async function handleClearImpossibleTags() {
  const pictureIds = selectedPictureIds();
  const filters = Array.isArray(filterStore.impossibleSources)
    ? filterStore.impossibleSources
    : [];
  if (!pictureIds.length || !filters.length || clearingImpossibleTags.value) {
    return;
  }
  clearingImpossibleTags.value = true;
  try {
    const body = await clearImpossibleTags(pictureIds, filters);
    const removed = Array.isArray(body?.removed) ? body.removed : [];
    const count = typeof body?.count === "number" ? body.count : removed.length;
    noticeStore.success(
      count > 0
        ? `Removed ${count} tag${count === 1 ? "" : "s"}`
        : "No impossible tags found",
      {
        key: "impossible-tags",
        action: removed.length
          ? {
              label: "Undo",
              handler: () => {
                handleUndoImpossibleTags(removed);
              },
            }
          : null,
      },
    );
    debouncedFetchAllGridImages({ force: true });
  } catch (e) {
    console.error("[ImageGrid.vue] Failed to clear impossible tags:", e);
    noticeStore.error(`Failed to clear impossible tags. ${errorDetail(e)}`, {
      key: "impossible-tags",
    });
  } finally {
    clearingImpossibleTags.value = false;
  }
}

async function handleUndoImpossibleTags(pairs) {
  try {
    await restoreImpossibleTags(pairs);
    debouncedFetchAllGridImages({ force: true });
  } catch (e) {
    console.error("[ImageGrid.vue] Failed to restore impossible tags:", e);
    noticeStore.error(`Failed to undo. ${errorDetail(e)}`, {
      key: "impossible-tags",
      action: {
        label: "Retry",
        handler: () => {
          handleUndoImpossibleTags(pairs);
        },
      },
    });
  }
}

// ---- Guest scoring state (READ-token users) ----
// null = not yet decided, 'accepted' = cookie consent given, 'rejected' = declined
const guestConsentState = ref(null);
const guestSessionId = ref(null);
// Map<picture_id (number), score (0-5)>
const guestScoreMap = ref(new Map());
const guestConsentBannerVisible = ref(false);
// Intent queued while the consent banner is shown
const pendingGuestScoreIntent = ref(null);
// ------------------------------------------------

const lastFetchedGridImages = ref([]);
// Track loaded batch ranges to avoid duplicate requests (used by thumbnail
// loading and stack composable)
const loadedRanges = ref([]);
let pendingRanges = [];
let thumbnailRequestsOut = 0;

// ============================================================
// PLUGIN / EXPORT STATE
// ============================================================
const exportProgress = reactive({
  visible: false,
  status: "idle",
  processed: 0,
  total: 0,
  message: "",
  cancelRequested: false,
});
// Abort unmounts with the grid, so an export poll that gets no answer stops
// retrying once this is set.
let gridUnmounted = false;

const pluginProgress = reactive({
  visible: false,
  status: "idle",
  current: 0,
  total: 0,
  percent: 0,
  message: "",
  runId: "",
});
let pluginProgressHideTimer = null;

const smartScoreProgress = reactive({
  visible: false,
  percent: 0,
  message: "Calculating smart scores",
  // Real status, not a hardcoded "running": ProgressOverlay derives both its
  // aria-busy and its completion announcement from this, so a sort that never
  // leaves "running" ends in silence for a screen-reader user (#758).
  status: "idle",
});
const SORT_PROGRESS_ESTIMATE_DEFAULT_MS = 2500;
const SORT_PROGRESS_ESTIMATE_SMART_SCORE_MS = 9000;
const SORT_PROGRESS_ESTIMATE_MIN_MS = 900;
const SORT_PROGRESS_ESTIMATE_MAX_MS = 45000;
const SORT_PROGRESS_EWMA_ALPHA = 0.25;
const SORT_PROGRESS_MAX_BEFORE_DONE = 97;
const SORT_PROGRESS_COMPLETION_HOLD_MS = 220;
const SORT_PROGRESS_WARM_RESTART_WINDOW_MS = 1200;
const sortEstimatedDurationMsByKey = reactive({});
let smartScoreProgressTimer = null;
let smartScoreProgressLoadId = 0;
let smartScoreProgressStartedAt = 0;
const smartScoreProgressSortKey = ref("");

const availablePlugins = ref([]);

async function fetchAvailablePlugins() {
  if (!props.backendUrl) {
    availablePlugins.value = [];
    return;
  }
  try {
    const body = await listPicturePlugins();
    const plugins = Array.isArray(body?.plugins) ? body.plugins : [];
    availablePlugins.value = plugins.filter((plugin) => plugin && plugin.name);
  } catch (err) {
    console.warn("Failed to load image plugins:", err);
    availablePlugins.value = [];
  }
}

const allTaggerPlugins = ref([]);
const taggerPlugins = computed(() =>
  allTaggerPlugins.value.filter((p) => p.supports_tags),
);
const captionerPlugins = computed(() =>
  allTaggerPlugins.value.filter((p) => p.supports_descriptions),
);

async function fetchTaggerPlugins() {
  if (!props.backendUrl) return;
  try {
    const body = await listTaggers();
    allTaggerPlugins.value = body?.plugins ?? [];
  } catch (err) {
    console.warn("Failed to load tagger plugins:", err);
    allTaggerPlugins.value = [];
  }
}

async function handleAutoTag({ model } = {}) {
  const ids = selectedPictureIds();
  if (!ids.length || !props.backendUrl) return;
  if (!(await confirmRetag(ids.length))) return;
  try {
    // One request marks the whole selection. No grid reload: the backend's
    // origin-stamped tags_changed event already refreshes a tag-filtered grid,
    // and reloading every card for a change that touches none of their
    // thumbnails is what blanked the grid (#1162).
    await resetPicturesTags(ids, model ? { model } : {});
  } catch (err) {
    console.error("Auto-tag failed:", err);
  }
}

async function handleGenerateDescription({ model } = {}) {
  const ids = selectedPictureIds();
  if (!ids.length || !props.backendUrl) return;
  try {
    // One request marks the whole selection; the rail and the lightbox read
    // each finished caption when descriptions_changed names it. No grid reload:
    // that is what blanked the grid (#1162).
    await resetPicturesDescriptions(ids, model ? { model } : {});
  } catch (err) {
    console.error("Generate description failed:", err);
  }
}

function handlePluginRunRequest(payload) {
  const pluginName = String(payload?.pluginName || "").trim();
  const pictureIds = Array.isArray(payload?.pictureIds)
    ? payload.pictureIds
        .map((id) => Number(id))
        .filter((id) => Number.isFinite(id) && id > 0)
    : [];
  const parameters =
    payload?.parameters && typeof payload.parameters === "object"
      ? payload.parameters
      : {};
  if (!pluginName || !pictureIds.length) return;
  // Stack the derived outputs with their originals unless the caller opted out.
  // Default true keeps the historical behaviour for any other run-plugin source.
  const stack = payload?.stack !== false;
  // The lightbox's filter menu: its result opens as a before / after.
  const compare = payload?.compare === true && pictureIds.length === 1;
  // The picture on screen when it is not the one drawn on (Skin detail draws on
  // the original of a result): the before / after opens from it.
  const shownId = payload?.shownId ?? null;
  runPluginWithParameters(
    pluginName,
    pictureIds,
    parameters,
    stack,
    compare,
    shownId,
  );
}

async function runPluginWithParameters(
  pluginName,
  pictureIds,
  parameters,
  stack = true,
  compare = false,
  shownId = null,
) {
  if (!pluginName || !Array.isArray(pictureIds) || !pictureIds.length) return;
  try {
    // No `captions`: grid rows carry no description, and the server reads each
    // picture's stored one when the request names none.
    const res = await runPicturePlugin(
      pluginName,
      {
        picture_ids: pictureIds,
        parameters: parameters || {},
        stack,
      },
    );
    const createdIds = Array.isArray(res?.created_picture_ids)
      ? res.created_picture_ids
      : [];
    // An animated picture the plugin cannot keep whole is left as it was, and
    // the rest of the selection still runs. One notice per reason, each with its
    // own count, so the key carries the reason as well as the plugin.
    const skippedByReason = new Map();
    for (const { reason } of res?.skipped ?? []) {
      skippedByReason.set(reason, (skippedByReason.get(reason) ?? 0) + 1);
    }
    for (const [reason, count] of skippedByReason) {
      noticeStore.warning(
        `Skipped ${count} animated picture${count === 1 ? "" : "s"}: ${reason}`,
        { key: `plugin-run-skipped:${pluginName}:${reason}` },
      );
    }
    // A deterministic filter re-run produces a byte-identical output, which the
    // importer correctly refuses as a duplicate. Nothing is created and nothing
    // moves on screen, so without this the run is indistinguishable from one
    // that silently did nothing.
    //
    // De-duplicated because the backend builds `duplicate_picture_ids` by
    // walking the output hashes (`image_plugins/service.py`), so two sources
    // that filter down to the same image report the same picture id twice -
    // and the sentence counts pictures in the library, not outputs produced.
    const duplicateIds = Array.isArray(res?.duplicate_picture_ids)
      ? res.duplicate_picture_ids
      : [];
    const duplicateCount = new Set(duplicateIds).size;
    if (duplicateCount) {
      const subject = duplicateCount === 1 ? "image is" : "images are";
      const label =
        availablePlugins.value.find((plugin) => plugin?.name === pluginName)
          ?.display_name || pluginName;
      noticeStore.info(
        `${label}: ${duplicateCount} ${subject} already in your library`,
        // Keyed per plugin, not globally: a second run of the SAME filter is a
        // repeat of this sentence and should coalesce, while a run of a
        // DIFFERENT one is its own report and must not overwrite this text and
        // then wear a count badge that contradicts it.
        { key: `plugin-run-duplicate:${pluginName}` },
      );
    }
    // A run that worked but left something out, such as a video's sound. The
    // server sends each sentence once per run; the key coalesces a repeat run.
    for (const notice of Array.isArray(res?.notices) ? res.notices : []) {
      const text = String(notice?.message || "").trim();
      if (!text) continue;
      noticeStore.info(text, { key: `plugin-run-notice:${pluginName}:${text}` });
    }
    if (createdIds.length) {
      const newIds = createdIds
        .map((id) => getPictureId(id))
        .filter((id) => id != null);
      if (newIds.length) {
        triggerNewImageHighlight(newIds);
        const newest = newIds[newIds.length - 1];
        if (lightboxOpen.value && compare) {
          // Taken only while the reader is still on the source picture.
          lightboxRef.value?.showRunResult?.(
            newest,
            shownId ?? pictureIds[0],
            null,
          );
        } else if (lightboxOpen.value) {
          // Through the lightbox, not the URL alone: the new picture is in
          // neither of its lists yet, and a bare move would find nothing.
          lightboxRef.value?.showPicture?.(newest);
        }
      }
    }
    preserveScrollOnNextFetch.value = true;
    debouncedFetchAllGridImages();
    if (lightboxOpen.value && pictureIds.length) {
      const refreshId =
        createdIds.length > 0
          ? createdIds[createdIds.length - 1]
          : pictureIds[0];
      await refreshGridImage(refreshId, { force: true });
    }
  } catch (err) {
    console.error("Failed to run plugin:", err);
    noticeStore.error(`Plugin run failed. ${errorDetail(err)}`, {
      key: "plugin-run",
    });
  }
}

const pluginProgressPercent = computed(() => {
  const percent = Number(pluginProgress.percent) || 0;
  return Math.min(100, Math.max(0, Math.round(percent)));
});

const smartScoreProgressPercent = computed(() => {
  const percent = Number(smartScoreProgress.percent) || 0;
  return Math.min(100, Math.max(0, Math.round(percent)));
});

const smartScoreProgressMessage = computed(
  () => smartScoreProgress.message || "Calculating smart scores",
);

function getSortProgressLabel(sortKey) {
  const key = String(sortKey || "").toUpperCase();
  if (!key) return "results";
  if (key.includes("SMART_SCORE")) return "smart score";
  if (key.includes("CHARACTER_LIKENESS")) return "character likeness";
  if (key === "TEXT_CONTENT") return "text content";
  if (key === "SCORE") return "score";
  if (key === LIKENESS_GROUPS_SORT_KEY) return "likeness groups";
  return key.replace(/_/g, " ").toLowerCase();
}

function getSortEstimateDefaultMs(sortKey) {
  const key = String(sortKey || "").toUpperCase();
  if (key.includes("SMART_SCORE")) return SORT_PROGRESS_ESTIMATE_SMART_SCORE_MS;
  return SORT_PROGRESS_ESTIMATE_DEFAULT_MS;
}

const exportProgressPercent = computed(() => {
  if (!exportProgress.total) return 0;
  const percent = (exportProgress.processed / exportProgress.total) * 100;
  return Math.min(100, Math.max(0, Math.round(percent)));
});

// ============================================================
// RECENTLY ADDED / WS STATE
// ============================================================
const recentlyAddedIds = ref({});
const recentlyAddedTimers = new Map();
const previousImageIds = new Set();
const hasLoadedOnce = ref(false);
const highlightNextFetch = ref(false);
const lastWsUpdateKey = ref(0);
const lastWsTagUpdateKey = ref(0);
const lastWsDescriptionUpdateKey = ref(0);
const preserveScrollOnNextFetch = ref(false);
const pendingScrollTop = ref(null);
const skipNextWsRefresh = ref(false);
const pauseGridAutoUpdates = ref(false);
const pendingGridRefreshAfterImport = ref(false);

// ============================================================
// FACE BBOX STATE
// ============================================================
// Key to force face bbox overlay recompute.
const faceOverlayRedrawKey = ref(0);
let gridResizeObserver = null;

function triggerFaceOverlayRedraw() {
  faceOverlayRedrawKey.value++;
}

// ============================================================
// COMFYUI
// ============================================================
// ── The Run popup (v1.12 F5) ─────────────────────────────────────────────
// The dialogs themselves are mounted in App.vue - the one parent the grid and
// the Workflows view share - so the grid only says what to run.
//
// **Every close here is `closeLightbox(false)`** (#1446's rule): this component
// is closing the lightbox to reveal its own result, so it must not honour
// `?from=`. Doing so would be worse here than on the other such paths - the
// popup is App's, but the view context is the grid's, and `onUnmounted` closes
// the popup with it. Leaving for the workflow shelf
// would unmount this grid and shut the popup the reader had just opened.

/** Run one picture's own recipe: the lightbox's Recipe tab, and the grid. */
function openRunForPicture(pictureId) {
  const id = Number(getPictureId(pictureId ?? contextMenuImage.value?.id));
  if (!Number.isFinite(id) || id <= 0) return;
  // The detached Lightbox window has no grid to reveal: its popup opens over it.
  if (lightboxOpen.value && !detachedLightbox.store.isLightboxWindow) {
    closeLightbox(false);
  }
  runDialogStore.openRun({ kind: "picture", pictureIds: [id] });
}

/**
 * "Make more like these…" - each picture's own recipe again, with a new seed.
 *
 * Which popup opens is the SERVER's answer, not a guess from the selection:
 * the pre-flight groups the pictures by the card each one is on, and one group
 * is the single Run popup while several are the Make more popup. Asking first
 * is what keeps "these three are all the same recipe" from being decided by a
 * client that cannot see a card.
 */
async function makeMoreLikeSelection() {
  const ids = selectedPictureIds();
  if (!ids.length || isReadOnly.value || decidingMakeMore) return;
  // One look-ahead at a time. The menu closes on the click, so a double press
  // or the entry fired from both menus would otherwise start two pre-flights -
  // two ComfyUI `/object_info` reads - and whichever answered last would decide
  // which popup opened.
  decidingMakeMore = true;
  try {
    const answer = await preflightWorkflowRun({ picture_ids: ids, count: 1 });
    const groups = answer?.groups || [];
    if (groups.length === 1 && groups[0].workflow_id) {
      runDialogStore.openRun({
        kind: "selection",
        pictureIds: groups[0].picture_ids?.length ? groups[0].picture_ids : ids,
        workflowId: groups[0].workflow_id,
      });
      return;
    }
    // The answer goes with it: the popup would otherwise ask the identical
    // question again, and each ask costs the server an /object_info read.
    runDialogStore.openMakeMore({ pictureIds: ids, preflight: answer });
  } catch (err) {
    // The popup asks for itself when it is handed no answer, so a failed
    // look-ahead opens the multi-recipe one rather than swallowing the
    // gesture.
    // Told, not swallowed: the popup that opens next re-asks and will show the
    // real refusal, but the reader pressed a menu entry and deserves to know
    // the first answer never came.
    console.warn("Could not group the selection by recipe:", err);
    noticeStore.warning(
      "Could not tell which recipes these pictures use; showing them all together.",
      { key: "make-more-grouping" },
    );
    runDialogStore.openMakeMore({ pictureIds: ids });
  } finally {
    decidingMakeMore = false;
  }
}

/** One "Make more" look-ahead at a time; see `makeMoreLikeSelection`. */
let decidingMakeMore = false;

/** The Run popup with its workflow picker unset, over these pictures. */
function openRunWithWorkflowPicker(ids) {
  if (isReadOnly.value || !ids.length) return;
  if (lightboxOpen.value && !detachedLightbox.store.isLightboxWindow) {
    closeLightbox(false);
  }
  runDialogStore.openRun({
    kind: "selection",
    pictureIds: ids,
    pickWorkflow: true,
  });
}

/** "Run a workflow on these…", from either grid menu. */
function runWorkflowOnSelection() {
  openRunWithWorkflowPicker(selectedPictureIds());
}

/** The grid's *Edit…*, as the lightbox reads it: `{pictureIds}` per gesture. */
const lightboxEditRequest = ref(null);

/**
 * "Edit…", from either grid menu: the lightbox on the first selected picture,
 * on its Edit tab, where the Paint tools mark where and the instruction says
 * what. With several pictures *Apply to* offers them all, which is the batch
 * edit this row used to open the Run popup for. The built-in edit workflows
 * are cards already (start-up lists every built-in the owner has not removed),
 * so the tab lists them beside the owner's own.
 */
function editSelection() {
  const ids = selectedPictureIds();
  if (isReadOnly.value || !ids.length) return;
  lightboxEditRequest.value = { pictureIds: ids };
  openLightbox({ id: ids[0] }, { docked: true });
}

/**
 * The lightbox's "Use as input for…" — the same popup, over ONE picture.
 *
 * Deliberately not routed through the selection. `openLightbox` never touches
 * `selectedImageIds`, so in the lightbox that selection is invisible, and a
 * control whose tooltip says "this picture" must not hand the run fifty
 * others the reader cannot see. With no id there is nothing to act on, and it
 * falls back to nothing rather than to that invisible selection.
 */
function runWorkflowOnPicture(pictureId) {
  const id = Number(getPictureId(pictureId));
  if (!Number.isFinite(id) || id <= 0) return;
  openRunWithWorkflowPicker([id]);
}

/**
 * The lightbox Edit tab's *More settings…* (#1381): the Run popup on this
 * picture, with the tab's workflow and instruction already filled in. With no
 * instruction typed the popup starts from the picture's own prompt, as *Use as
 * input for…* does: `emptyPrompt` would send `""` over a recipe prompt, which
 * blanks every positive prompt node in the graph.
 */
function openRunFromEditTab({
  pictureId,
  workflowId,
  prompt,
  edit = false,
  stack,
  selection,
} = {}) {
  const id = Number(getPictureId(pictureId));
  if (!Number.isFinite(id) || id <= 0 || isReadOnly.value) return;
  // The lightbox stays: the Edit tab follows the run, as it does its own.
  runDialogStore.openRun({
    // An edit reads none of the picture's recipe: its prompt was for whatever
    // workflow made the picture, not for this one.
    kind: edit ? "edit" : "selection",
    pictureIds: [id],
    workflowId: workflowId || undefined,
    pickWorkflow: true,
    prompt: prompt || undefined,
    stack,
    fromEditTab: true,
    selection: selection || undefined,
  });
}

// What a run with no selection files its output into: the set, project and
// character in view. Fed to the Run popup, which App.vue mounts (#1407): the
// view is the grid's to know, and the popup is not the grid's to own.
const runViewContext = computed(() => {
  const rawChar = selectionStore.selectedCharacter;
  const specialIds = [
    ALL_PICTURES_ID,
    UNASSIGNED_PICTURES_ID,
    SCRAPHEAP_PICTURES_ID,
  ].map((v) => String(v ?? "").toUpperCase());
  const charNum =
    rawChar != null && !specialIds.includes(String(rawChar).toUpperCase())
      ? Number(rawChar)
      : NaN;
  return {
    set_id: primarySelectedSetId.value ?? undefined,
    project_id: projectStore.selectedProjectId ?? undefined,
    character_id: Number.isFinite(charNum) && charNum > 0 ? charNum : undefined,
  };
});

function getNowMs() {
  return typeof performance !== "undefined" ? performance.now() : Date.now();
}

function clampSmartScoreEstimate(ms) {
  const value = Number(ms);
  if (!Number.isFinite(value)) return SORT_PROGRESS_ESTIMATE_DEFAULT_MS;
  return Math.max(
    SORT_PROGRESS_ESTIMATE_MIN_MS,
    Math.min(SORT_PROGRESS_ESTIMATE_MAX_MS, value),
  );
}

function easeEstimatedProgress(ratio) {
  const x = Math.max(0, Math.min(1, ratio));
  return 1 - Math.pow(1 - x, 1.35);
}

function stopSmartScoreProgressTimer() {
  if (smartScoreProgressTimer) {
    clearInterval(smartScoreProgressTimer);
    smartScoreProgressTimer = null;
  }
}

function setSmartScoreProgressPercent(
  nextPercent,
  { allowReset = false } = {},
) {
  const parsed = Number(nextPercent);
  const clamped = Number.isFinite(parsed)
    ? Math.max(0, Math.min(100, parsed))
    : 0;
  if (allowReset) {
    smartScoreProgress.percent = clamped;
    return;
  }
  // Monotonic guard: progress must never move backwards within a run.
  smartScoreProgress.percent = Math.max(smartScoreProgress.percent, clamped);
}

function startSmartScoreProgress(loadId, sortKey) {
  stopSmartScoreProgressTimer();
  const now = getNowMs();
  const incomingSortKey = String(sortKey || "").toUpperCase();
  const sameSortAsCurrent =
    smartScoreProgress.visible &&
    incomingSortKey &&
    incomingSortKey === smartScoreProgressSortKey.value;
  const rapidRestart =
    sameSortAsCurrent &&
    now - smartScoreProgressStartedAt <= SORT_PROGRESS_WARM_RESTART_WINDOW_MS;

  smartScoreProgressLoadId = Number(loadId) || 0;
  smartScoreProgressSortKey.value = incomingSortKey;
  smartScoreProgress.visible = true;
  smartScoreProgress.status = "running";

  const estimateMs = clampSmartScoreEstimate(
    sortEstimatedDurationMsByKey[smartScoreProgressSortKey.value] ??
      getSortEstimateDefaultMs(smartScoreProgressSortKey.value),
  );

  if (rapidRestart) {
    // Keep current progress on quick follow-up fetches so the bar does not
    // visually bounce backwards at startup when multiple refreshes compete.
    const currentRatio = Math.max(
      0,
      Math.min(1, smartScoreProgress.percent / SORT_PROGRESS_MAX_BEFORE_DONE),
    );
    smartScoreProgressStartedAt = now - estimateMs * currentRatio;
  } else {
    smartScoreProgressStartedAt = now;
    setSmartScoreProgressPercent(0, { allowReset: true });
  }

  smartScoreProgress.message =
    searchStore.searchQuery && searchStore.searchQuery.trim()
      ? "Searching"
      : `Sorting by ${getSortProgressLabel(smartScoreProgressSortKey.value)}`;
  smartScoreProgressTimer = setInterval(() => {
    if (!smartScoreProgress.visible) {
      stopSmartScoreProgressTimer();
      return;
    }
    const elapsed = Math.max(0, getNowMs() - smartScoreProgressStartedAt);
    const ratio = elapsed / Math.max(1, estimateMs);
    const smooth = easeEstimatedProgress(ratio);
    const next = Math.min(SORT_PROGRESS_MAX_BEFORE_DONE, smooth * 100);
    setSmartScoreProgressPercent(next);
  }, 120);
}

function completeSmartScoreProgress(loadId, measuredDurationMs, wasSuccessful) {
  if (Number(loadId) !== smartScoreProgressLoadId) return;
  stopSmartScoreProgressTimer();
  if (wasSuccessful) {
    const measured = Number(measuredDurationMs);
    if (Number.isFinite(measured) && measured > 0) {
      const sortKey = String(smartScoreProgressSortKey.value || "");
      const previous = clampSmartScoreEstimate(
        sortEstimatedDurationMsByKey[sortKey] ??
          getSortEstimateDefaultMs(sortKey),
      );
      const nextEstimate =
        (1 - SORT_PROGRESS_EWMA_ALPHA) * previous +
        SORT_PROGRESS_EWMA_ALPHA * clampSmartScoreEstimate(measured);
      sortEstimatedDurationMsByKey[sortKey] =
        clampSmartScoreEstimate(nextEstimate);
      console.debug(
        `[SortProgress] sort=${sortKey || "(none)"} total=${Math.round(measured)}ms estimate=${Math.round(sortEstimatedDurationMsByKey[sortKey] || previous)}ms`,
      );
    }
    setSmartScoreProgressPercent(100);
    smartScoreProgress.status = "completed";
    smartScoreProgress.message =
      searchStore.searchQuery && searchStore.searchQuery.trim()
        ? "Search complete"
        : `Sorted by ${getSortProgressLabel(smartScoreProgressSortKey.value)}`;
    setTimeout(() => {
      if (Number(loadId) !== smartScoreProgressLoadId) return;
      smartScoreProgress.visible = false;
      smartScoreProgress.status = "idle";
      setSmartScoreProgressPercent(0, { allowReset: true });
      smartScoreProgress.message = "Calculating smart scores";
      smartScoreProgressSortKey.value = "";
    }, SORT_PROGRESS_COMPLETION_HOLD_MS);
    return;
  }
  // Deliberately not "failed". This branch is reached for a superseded fetch
  // as often as for a real error (useGridFetch passes wasSuccessful false
  // whenever `lastRequestId` has moved on), and announcing a failure every
  // time a user re-sorts quickly is a worse lie than saying nothing.
  smartScoreProgress.status = "idle";
  smartScoreProgress.visible = false;
  setSmartScoreProgressPercent(0, { allowReset: true });
  smartScoreProgress.message = "Calculating smart scores";
  smartScoreProgressSortKey.value = "";
}

// ============================================================
// THUMBNAIL INFO TEXT-FITTING
// ============================================================
function buildThumbnailInfoKey(imageId, infoKey) {
  return `${imageId}-${infoKey}`;
}

// `font` is the element's resolved CSS font shorthand; pass `undefined` to
// resolve it here. Resolving per CALL means one getComputedStyle per call —
// callers in a loop must hoist it and pass it in, or every measurement forces
// a synchronous style recalculation (see setThumbnailInfoRef's scheduling
// note: these reads must never interleave with Vue's patch mutations).
function measureTextWidth(text, el, font) {
  if (!textMeasureContext || !el) return 0;
  const resolved = font !== undefined ? font : getInfoFont(el);
  if (resolved) {
    textMeasureContext.font = resolved;
  }
  return textMeasureContext.measureText(text).width;
}

function truncateTextToFit(fullText, el) {
  if (!fullText || !el) return "";
  const maxWidth = el.clientWidth || 0;
  if (!maxWidth) return fullText;
  // One getComputedStyle for the whole word loop, not one per word.
  const font = getInfoFont(el);
  if (measureTextWidth(fullText, el, font) <= maxWidth) return fullText;
  const words = fullText.split(/\s+/).filter(Boolean);
  if (!words.length) return "";
  let current = "";
  for (const word of words) {
    const next = current ? `${current} ${word}` : word;
    if (measureTextWidth(next, el, font) <= maxWidth) {
      current = next;
    } else {
      break;
    }
  }
  return current || words[0] || "";
}

function updateThumbnailInfoDisplay(key, fullText, el) {
  if (!el) return;
  const truncated = truncateTextToFit(fullText, el);
  if (truncated && truncated !== fullText) {
    thumbnailInfoDisplayMap[key] = truncated;
    thumbnailInfoTitleMap[key] = fullText;
  } else {
    thumbnailInfoDisplayMap[key] = fullText || "";
    if (thumbnailInfoTitleMap[key]) {
      delete thumbnailInfoTitleMap[key];
    }
  }
}

// Template ref callback: Vue calls function refs unconditionally on EVERY
// patch of every card (an inline arrow is a new identity each render), so a
// single selection change — which re-renders the grid several times over —
// runs this ~300× per render. Measuring the text inside it (getComputedStyle
// + clientWidth per word, interleaved with Vue's DOM mutations) forced a
// synchronous style recalculation per read against an ever-growing dirty set:
// quadratic in selection size, seconds per click (the "deselection is slow"
// hunt, Dec 2026). Keep the callback O(1) bookkeeping and measure in ONE
// coalesced batch on the next frame, when style/layout has settled and the
// reads that follow are cheap.
let thumbnailInfoRefreshScheduled = false;
function scheduleThumbnailInfoRefresh() {
  if (thumbnailInfoRefreshScheduled) return;
  thumbnailInfoRefreshScheduled = true;
  const run = () => {
    thumbnailInfoRefreshScheduled = false;
    refreshAllThumbnailInfoDisplays();
  };
  if (typeof requestAnimationFrame === "function") {
    requestAnimationFrame(run);
  } else {
    setTimeout(run, 16);
  }
}

function setThumbnailInfoRef(imageId, infoKey, fullText, el) {
  const key = buildThumbnailInfoKey(imageId, infoKey);
  if (el) {
    thumbnailInfoRefs[key] = el;
    thumbnailInfoFullMap[key] = fullText || "";
    scheduleThumbnailInfoRefresh();
  } else {
    delete thumbnailInfoRefs[key];
    delete thumbnailInfoFullMap[key];
    delete thumbnailInfoDisplayMap[key];
    if (thumbnailInfoTitleMap[key]) {
      delete thumbnailInfoTitleMap[key];
    }
  }
}

function getThumbnailInfoTitle(imageId, infoKey) {
  const key = buildThumbnailInfoKey(imageId, infoKey);
  return thumbnailInfoTitleMap[key] || "";
}

function getThumbnailInfoDisplayText(imageId, infoKey, fallbackText) {
  const key = buildThumbnailInfoKey(imageId, infoKey);
  return thumbnailInfoDisplayMap[key] ?? fallbackText ?? "";
}

function handleThumbnailInfoMouseEnter(imageId, infoKey) {
  const key = buildThumbnailInfoKey(imageId, infoKey);
  const el = thumbnailInfoRefs[key];
  if (!el) return;
  updateThumbnailInfoDisplay(key, thumbnailInfoFullMap[key] || "", el);
}

function refreshAllThumbnailInfoDisplays() {
  for (const key of Object.keys(thumbnailInfoRefs)) {
    const el = thumbnailInfoRefs[key];
    const fullText = thumbnailInfoFullMap[key];
    if (!el || fullText == null) continue;
    updateThumbnailInfoDisplay(key, fullText, el);
  }
}

let initialFetchTimer = null;

onMounted(() => {
  window.addEventListener("resize", triggerFaceOverlayRedraw);
  window.addEventListener("drop", clearGridDragOverlay, true);
  window.addEventListener("dragend", clearGridDragOverlay, true);
  window.addEventListener("keydown", handleKeyDown);

  // Restore lightbox from URL on initial page load (e.g. after a page refresh).
  const lightboxIdFromUrl = _lightboxRoute.query.overlay;
  if (lightboxIdFromUrl && !lightboxOpen.value) {
    openLightbox({ id: lightboxIdFromUrl });
  }

  fetchAvailablePlugins();
  fetchTaggerPlugins();
  fetchAllPicturesCount();
  initGuestSession();
  const mountFetchKey = buildGridFetchKey();
  if (!hasLoadedOnce.value && !imagesLoading.value) {
    if (
      !Array.isArray(allGridImages.value) ||
      allGridImages.value.length === 0
    ) {
      if (initialFetchTimer) {
        clearTimeout(initialFetchTimer);
      }
      initialFetchTimer = setTimeout(() => {
        initialFetchTimer = null;
        const currentKey = buildGridFetchKey();
        if (currentKey !== mountFetchKey) {
          return;
        }
        if (hasLoadedOnce.value || imagesLoading.value) {
          return;
        }
        if (
          !Array.isArray(allGridImages.value) ||
          allGridImages.value.length === 0
        ) {
          fetchAllGridImages().then(() => {
            updateVisibleThumbnails();
          });
        }
      }, 80);
    }
  }
  nextTick(() => {
    updateRowHeightFromGrid();
    if (typeof ResizeObserver !== "undefined" && gridContainer.value) {
      gridResizeObserver = new ResizeObserver(() => {
        updateRowHeightFromGrid();
      });
      gridResizeObserver.observe(gridContainer.value);
    }
  });
});

watch(
  () => props.backendUrl,
  () => {
    fetchAvailablePlugins();
  },
);

onUnmounted(() => {
  gridUnmounted = true;
  window.removeEventListener("resize", triggerFaceOverlayRedraw);
  window.removeEventListener("drop", clearGridDragOverlay, true);
  window.removeEventListener("dragend", clearGridDragOverlay, true);
  window.removeEventListener("keydown", handleKeyDown);
  if (gridResizeObserver) {
    gridResizeObserver.disconnect();
    gridResizeObserver = null;
  }
  if (initialFetchTimer) {
    clearTimeout(initialFetchTimer);
    initialFetchTimer = null;
  }
  fullImagePrefetchControllers.clear();
  prefetchedFullImageIds.clear();
  prefetchedFullImageOrder.length = 0;
  if (emptyStateDelayTimer) {
    clearTimeout(emptyStateDelayTimer);
    emptyStateDelayTimer = null;
  }
  for (const timer of recentlyAddedTimers.values()) {
    clearTimeout(timer);
  }
  recentlyAddedTimers.clear();
  recentlyAddedIds.value = {};
  if (pluginProgressHideTimer) {
    clearTimeout(pluginProgressHideTimer);
    pluginProgressHideTimer = null;
  }
  stopSmartScoreProgressTimer();
  if (wsTagFullRefreshTimer) {
    clearTimeout(wsTagFullRefreshTimer);
    wsTagFullRefreshTimer = null;
  }
});

watch(
  () => gridStore.wsUpdateKey,
  (nextKey) => {
    if (!nextKey || nextKey === lastWsUpdateKey.value) return;
    lastWsUpdateKey.value = nextKey;
    if (pauseGridAutoUpdates.value) {
      pendingGridRefreshAfterImport.value = true;
      return;
    }
    const scrollTop = scrollWrapper.value?.scrollTop ?? 0;
    const threshold = rowHeight.value * 0.5;
    if (scrollTop > threshold) {
      skipNextWsRefresh.value = true;
      preserveScrollOnNextFetch.value = false;
      return;
    }
    highlightNextFetch.value = true;
    preserveScrollOnNextFetch.value = true;
  },
);

// Count the pill's pictures as seen so the reload its click asks for does not
// flash them as new. An id the New pictures pill also holds is a real import
// (one this pill took before that pill did), so it keeps its flash.
function handleSortChangedPillClick() {
  const imports = new Set(wsStore.pendingExternalImportIds);
  for (const id of wsStore.sortChangedExternalIds) {
    if (imports.has(id)) continue;
    previousImageIds.add(getPictureId(id));
  }
  emit("load-sort-changed");
}

// The insert skips a picture the grid already shows, and a load that was
// running when an import arrived can show it while this pill still holds it:
// the View changed externally reload places it, with any change since.
function handlePendingImportsPillClick() {
  const shown = new Set(
    lastFetchedGridImages.value.map((img) => getPictureId(img?.id)),
  );
  const held = wsStore.pendingExternalImportIds;
  if (held.some((id) => shown.has(getPictureId(id)))) {
    handleSortChangedPillClick();
    return;
  }
  emit("load-pending-imports");
}

watch(
  () => wsStore.wsTagUpdate,
  (payload) => {
    if (!payload || typeof payload !== "object") return;
    const nextKey = payload.key || 0;
    if (!nextKey || nextKey === lastWsTagUpdateKey.value) return;
    lastWsTagUpdateKey.value = nextKey;
    const pictureIds = Array.isArray(payload.pictureIds)
      ? payload.pictureIds
      : [];
    // Only refresh the grid when a tag filter is active - without a filter,
    // tagging doesn't change anything visible in the grid (thumbnails and sort
    // order are unaffected), so refreshing just hammers the DB for no benefit.
    // The hidden-tag filter counts: a hidden tag added takes the picture out.
    // This is the only grid refresh for a rail tag edit or a Ctrl+V paste
    // (#3332); a smart-score change arrives as its own picture event.
    if (
      !(
        userPrefsStore.applyTagFilter &&
        userPrefsStore.hiddenTags &&
        userPrefsStore.hiddenTags.length
      ) &&
      !(filterStore.tagFilter && filterStore.tagFilter.length) &&
      !(
        filterStore.tagRejectedFilter && filterStore.tagRejectedFilter.length
      ) &&
      !(
        filterStore.tagConfidenceAboveFilter &&
        filterStore.tagConfidenceAboveFilter.length
      ) &&
      !(
        filterStore.tagConfidenceBelowFilter &&
        filterStore.tagConfidenceBelowFilter.length
      )
    )
      return;
    if (pauseGridAutoUpdates.value) {
      pendingGridRefreshAfterImport.value = true;
      return;
    }
    if (lightboxOpen.value) {
      // A tag edit under an active tag filter would re-query and drop the
      // now-non-matching picture from the grid mid-view (the streaming refetch
      // replaces allGridImages). Defer the reconcile until the lightbox closes so
      // prev/next stay stable; closeLightbox() applies the filter removal in place.
      pendingLightboxGridRefresh.value = true;
      return;
    }
    if (payload.external) {
      // The tag change came from outside this tab (background tagging, or
      // another owner tab). Don't reshuffle the user's filtered view under them:
      // raise the click-to-refresh pill, the same contract as external picture
      // changes. Only this tab's own edits refresh the filtered grid in place.
      if (pictureIds.length) emit("flag-sort-changed", pictureIds);
      return;
    }
    // Coalesce all task-driven tag updates into an infrequent full refresh to
    // avoid starving the tagger when a large grid is open.
    scheduleWsTagFullRefresh();
  },
);

// Above this many pictures a descriptions_changed event refreshes no cards: it
// is a bulk reset or a folder's sidecar read-in. The rail and the lightbox
// re-read their own picture from the same event.
const MAX_DESCRIPTION_CARD_REFRESH = 50;

// These sorts print a value on the card that is worked out after the import,
// and only the card's own read brings it.
const CARD_READ_SORTS = /SMART_SCORE|TEXT_CONTENT|TAG_UNCERTAINTY/;

// Pictures a descriptions_changed event named and the grid has not read again.
const captionedIds = new Set();

watch(
  () => wsStore.wsDescriptionUpdate,
  (payload) => {
    if (!payload || typeof payload !== "object") return;
    const nextKey = payload.key || 0;
    if (!nextKey || nextKey === lastWsDescriptionUpdateKey.value) return;
    lastWsDescriptionUpdateKey.value = nextKey;
    const pictureIds = Array.isArray(payload.pictureIds)
      ? payload.pictureIds
      : [];
    if (!pictureIds.length) return;
    if (pictureIds.length > MAX_DESCRIPTION_CARD_REFRESH) return;
    for (const id of pictureIds) captionedIds.add(getPictureId(id));
    refreshCaptionedCards();
  },
);

// Cards show no caption, but in an import it comes last, after the faces, the
// crop and the problem mark that no event names. The thumbnail request brings
// those: once for the named cards on screen, and later for the others.
function refreshCaptionedCards() {
  // A thumbnail answer still on its way can be older than the event, and would
  // mark its cards as loaded. Its end calls this again.
  if (!captionedIds.size || thumbnailRequestsOut) return;
  const readCards = CARD_READ_SORTS.test(sortStore.selectedSort);
  const onScreen = [];
  rawRows(allGridImages.value).forEach((row, idx) => {
    if (!captionedIds.delete(getPictureId(row?.id))) return;
    // A card that holds a caption is read too, so the old one does not stay.
    if (readCards || row.description !== undefined) {
      refreshGridImage(row.id);
      return;
    }
    invalidateThumbnailIndex(idx);
    if (idx >= renderStart.value && idx < renderEnd.value) onScreen.push(idx);
  });
  captionedIds.clear();
  if (onScreen.length) {
    fetchThumbnailsBatch(onScreen[0], onScreen.at(-1) + 1, { slots: onScreen });
  }
}

watch(
  () => wsStore.wsPluginProgress,
  (wrapped) => {
    if (!wrapped || typeof wrapped !== "object") return;
    const payload = wrapped.payload;
    if (!payload || typeof payload !== "object") return;
    // A training run's progress is its row in the Tasks tab. Left before the
    // timer below, so its events neither show nor hide another plugin's.
    if (String(payload.plugin || "").toLowerCase() === "ai-toolkit") return;

    if (pluginProgressHideTimer) {
      clearTimeout(pluginProgressHideTimer);
      pluginProgressHideTimer = null;
    }

    const pluginName = String(payload.plugin || "plugin").toLowerCase();
    if (pluginName === "smart_score") {
      // Smart score overlay is driven by local fetch instrumentation,
      // not websocket events, to avoid jitter/out-of-order updates.
      return;
    }
    if (pluginName === "comfyui") {
      // A run's row is in the Tasks tab and its failure is a notice
      // (App.vue): the generic plugin overlay would say it a second time.
      pluginProgress.visible = false;
      return;
    }

    pluginProgress.runId = String(payload.run_id || pluginProgress.runId || "");
    pluginProgress.status = String(payload.status || "running");
    pluginProgress.current = Math.max(0, Number(payload.current || 0));
    pluginProgress.total = Math.max(
      pluginProgress.current,
      Number(payload.total || pluginProgress.total || 0),
    );
    const explicitProgress = Number(payload.progress);
    if (Number.isFinite(explicitProgress)) {
      pluginProgress.percent = explicitProgress;
    } else if (pluginProgress.total > 0) {
      pluginProgress.percent =
        (pluginProgress.current / pluginProgress.total) * 100;
    }
    const pluginNameForMessage = String(payload.plugin || "plugin");
    pluginProgress.message = normalizePluginProgressMessage(
      payload.message,
      `${pluginNameForMessage}: ${pluginProgress.status}`,
    );
    pluginProgress.visible = true;

    if (
      pluginProgress.status === "completed" ||
      pluginProgress.status === "failed"
    ) {
      pluginProgressHideTimer = setTimeout(() => {
        pluginProgress.visible = false;
        pluginProgressHideTimer = null;
      }, 1800);
    }
  },
);

function triggerNewImageHighlight(ids) {
  ids.forEach((id) => {
    if (!id) return;
    if (recentlyAddedTimers.has(id)) {
      clearTimeout(recentlyAddedTimers.get(id));
      recentlyAddedTimers.delete(id);
    }
    recentlyAddedIds.value[id] = true;
    const timeout = setTimeout(() => {
      recentlyAddedIds.value[id] = false;
      recentlyAddedTimers.delete(id);
    }, 2200);
    recentlyAddedTimers.set(id, timeout);
  });
}

function isImageRecentlyAdded(id) {
  return Boolean(id && recentlyAddedIds.value[id]);
}

// ============================================================
// THUMBNAIL HELPERS
// ============================================================
// Thumbnails whose <img> fired @error (e.g. an undecodable source, #585):
// the browser's native broken-image glyph is replaced with a centered icon
// until a later successful load clears the id again.
const failedThumbnailIds = reactive(new Set());

function onThumbnailLoad(id) {
  failedThumbnailIds.delete(id);
  thumbnailLoadedMap[id] = (thumbnailLoadedMap[id] || 0) + 1;
  const assignedAt = Number(thumbnailAssignedAtMap[id]);
  if (Number.isFinite(assignedAt) && assignedAt > 0) {
    delete thumbnailAssignedAtMap[id];
  }
  clearThumbnailRetry(id);
}

function clearThumbnailRetry(id) {
  if (!id) return;
  const timer = thumbnailRetryTimers.get(id);
  if (timer) {
    clearTimeout(timer);
  }
  thumbnailRetryTimers.delete(id);
}

function scheduleThumbnailRetry(id, index, requestEpoch) {
  if (!id || index == null) return;
  if ((thumbnailRetryCounts[id] || 0) >= THUMBNAIL_RETRY_LIMIT) return;
  if (thumbnailRetryTimers.has(id)) return;
  const timer = setTimeout(() => {
    thumbnailRetryTimers.delete(id);
    if (requestEpoch !== thumbnailRequestEpoch.value) return;
    const current = allGridImages.value[index];
    if (!current || current.id !== id) return;
    if (current.thumbnail) return;
    thumbnailRetryCounts[id] = (thumbnailRetryCounts[id] || 0) + 1;
    invalidateThumbnailIndex(index);
    fetchThumbnailsBatch(index, index + 1, {
      reason: "retry-missing-thumbnail",
      triggerId: id,
    });
  }, THUMBNAIL_RETRY_DELAY_MS);
  thumbnailRetryTimers.set(id, timer);
}

function setThumbnailRef(id, el) {
  if (el) {
    thumbnailRefs[id] = el;
    if (!thumbnailReadyMap[id]) {
      thumbnailReadyMap[id] = true;
    }
  } else {
    delete thumbnailRefs[id];
    if (thumbnailReadyMap[id]) {
      delete thumbnailReadyMap[id];
    }
  }
}

const _makeRefSetter = (map) => (id, el) => {
  if (el) {
    map[id] = el;
  } else {
    delete map[id];
  }
};
const setDragPreviewRef = _makeRefSetter(dragPreviewRefs);
const setThumbnailContainerRef = _makeRefSetter(thumbnailContainerRefs);

function isThumbnailReady(id) {
  return Boolean(id && thumbnailReadyMap[id]);
}

function getThumbnailSrc(img) {
  if (!img) return null;
  return img.thumbnail || null;
}

function getVideoThumbnailSrc(img) {
  if (!img || !isVideo(img)) return null;
  if (!img.id || !img.format) return null;
  // Build a stable URL without the pixel_sha cache-buster so the browser treats
  // this as the same resource as the lightbox's videoSrc (which also omits it).
  // Using buildMediaUrl here would add ?v=pixel_sha, causing two concurrent
  // requests to different URLs for the same file - the browser aborts one,
  // leaving the lightbox's <video> element stuck loading.
  return appendShareToken(
    `${props.backendUrl}/pictures/${img.id}.${img.format.toLowerCase()}`,
  );
}

// ============================================================
// FACE BBOX FUNCTIONS
// ============================================================
// selectedFaceIds, isFaceSelected, toggleFaceSelection, clearFaceSelection,
// onFaceBboxDragStart - moved to useMultiSelect composable.

// Square-crop render helpers (thumbnail v2). Square mode sprite-crops the whole
// AR bitmap to the stored face-weighted rectangle; justified mode shows the
// whole bitmap. Videos keep object-fit:cover (the crop rectangle describes the
// still bitmap, not the video frames), and a picture whose crop fields have not
// yet been populated falls back to cover centring until they arrive.
function isSquareCropActive(img) {
  return (
    !isJustifiedMode.value && !isVideo(img) && squareCropParams(img) !== null
  );
}

// Inline <img> style for the sprite crop, or null → CSS object-fit:cover.
function getSquareCropImgStyle(img) {
  if (isJustifiedMode.value || isVideo(img)) return null;
  return cropImgStyle(img);
}

// Helper to calculate face/detection bbox overlay style. Square-crop mode maps
// the bitmap-space bbox through the stored crop; otherwise it mirrors the
// object-fit:cover render (justified whole-bitmap, or the square-mode fallback).
function getFaceBboxStyle(bbox, idx, img, container, isSelected) {
  if (!container) return { display: "none" };
  const { width: containerWidth, height: containerHeight } = container;
  const naturalWidth = img.thumbnail_width || img.width || 1;
  const naturalHeight = img.thumbnail_height || img.height || 1;
  const cropParams = isSquareCropActive(img) ? squareCropParams(img) : null;
  const rect = cropParams
    ? squareCropBboxRect(bbox, cropParams, containerWidth)
    : coverBboxRect(
        bbox,
        naturalWidth,
        naturalHeight,
        containerWidth,
        containerHeight,
      );
  const { left, top, width, height } = rect;
  const borderColor = faceBoxColor(idx);
  return {
    position: "absolute",
    border: `${isSelected ? 3 : 1.5}px solid ${borderColor}`,
    background: `${borderColor}${isSelected ? "44" : "22"}`,
    "--face-frame-color": `${borderColor}${isSelected ? "cc" : "aa"}`,
    left: `${left}px`,
    top: `${top}px`,
    width: `${width}px`,
    height: `${height}px`,
    pointerEvents: "auto",
    // Over the tile's badges (`--z-sticky`), a selected face over its
    // neighbours. Ordering inside one tile: `.image-card` is its own stacking
    // context. The top-right badge column shares the selected face's rung and
    // stays above both by coming later in the template.
    zIndex: isSelected ? "var(--z-dropdown)" : "var(--z-floating)",
    display: "block",
  };
}

// The size of the box a card's picture fills. A packed row knows it, so a card
// that stays when its row is packed again has its boxes right in the same
// render. Measured then, it would still have its old size.
function getThumbBoxSize(img, localIdx, el) {
  const geo = _justifiedItemGeometry(img, localIdx);
  if (geo) {
    return {
      width: geo.width,
      height: geo.cardHeight - justifiedInfoRowExtra.value,
    };
  }
  const box = el.parentElement;
  return box && { width: box.clientWidth, height: box.clientHeight };
}

function getFaceBboxOverlays(img, localIdx) {
  void faceOverlayRedrawKey.value; // depend on redraw key
  void selectedFaceIds.value;
  void thumbnailReadyMap[img.id];
  if (
    !gridStore.showFaceBboxes ||
    !img.faces ||
    !img.faces.length ||
    !(img.thumbnail_width || img.width) ||
    !(img.thumbnail_height || img.height)
  ) {
    return [];
  }
  const el = thumbnailRefs[img.id];
  if (!el) return [];
  const container = getThumbBoxSize(img, localIdx, el);
  const firstFrameFaces = img.faces
    .map((face, faceIdx) => ({ face, faceIdx }))
    .filter((entry) => entry.face.frame_index === 0);
  return firstFrameFaces.map((entry, colorIdx) => ({
    style: getFaceBboxStyle(
      entry.face.bbox,
      colorIdx,
      img,
      container,
      isFaceSelected(img.id, entry.faceIdx),
    ),
    faceIdx: entry.faceIdx,
    faceId: entry.face.id,
    face: entry.face,
    colorIdx,
  }));
}

// Detection (object) bbox overlays - mirror getFaceBboxOverlays, but colour
// each box by its label so boxes sharing a label share a colour.
function getDetectionBboxOverlays(img, localIdx) {
  void faceOverlayRedrawKey.value; // depend on redraw key
  void thumbnailReadyMap[img.id];
  if (
    !gridStore.showDetections ||
    !img.detections ||
    !img.detections.length ||
    !(img.thumbnail_width || img.width) ||
    !(img.thumbnail_height || img.height)
  ) {
    return [];
  }
  const el = thumbnailRefs[img.id];
  if (!el) return [];
  const container = getThumbBoxSize(img, localIdx, el);
  const labelColorIndex = new Map();
  const firstFrameDetections = img.detections
    .map((det, detIdx) => ({ det, detIdx }))
    .filter((entry) => (entry.det.frame_index ?? 0) === 0);
  return firstFrameDetections.map((entry) => {
    const label = entry.det.label ?? "";
    if (!labelColorIndex.has(label)) {
      labelColorIndex.set(label, labelColorIndex.size);
    }
    const colorIdx = labelColorIndex.get(label);
    return {
      style: getFaceBboxStyle(entry.det.bbox, colorIdx, img, container, false),
      detIdx: entry.detIdx,
      detId: entry.det.id,
      det: entry.det,
      colorIdx,
      color: faceBoxColor(colorIdx),
    };
  });
}

// Track which image is currently hovered
// ============================================================
// HOVER STATE + THUMBNAIL INFO DISPLAY ITEMS
// ============================================================
// The picture is what is kept, not its place: an opened stack moves the cards
// behind it while the pointer stands still.
const hoveredImageId = ref(null);
const hoveredImageIdx = computed(() => drawnIdxOf(hoveredImageId.value));
const hoveredStackId = ref(null);

function handleImageMouseEnter(img) {
  // `inert` already blocks the event in supporting browsers; this is the
  // testable half of the same rule. `hoveredImageId` is what the digit-scoring
  // shortcut acts on when nothing is selected, so a ghost must never be hovered.
  if (isImageGhosted(img)) return;
  hoveredImageId.value = img.id ?? null;
  hoveredStackId.value = getPictureStackId(img) ?? null;
}
function handleImageMouseLeave(img) {
  if (hoveredImageId.value === img.id) hoveredImageId.value = null;
  if (hoveredStackId.value && getPictureStackId(img) === hoveredStackId.value) {
    hoveredStackId.value = null;
  }
}
// A new order moves the cards while the pointer rests on one of them.
useMovedHover(gridContainer);

// Number of images before/after viewport to load thumbnails for
// Format date to ISO (YYYY-MM-DD HH:mm:ss)
function getThumbnailInfoItems(img) {
  if (!img) return [];
  const items = [];
  const selectedSort =
    typeof sortStore.selectedSort === "string" ? sortStore.selectedSort : "";

  if (
    selectedSort.includes("CHARACTER_LIKENESS") &&
    img.character_likeness !== undefined
  ) {
    items.push({
      key: "character_likeness",
      text: `Likeness: ${img.character_likeness.toFixed(2)}`,
    });
  }

  const smartScore = getGridSmartScoreValue(img);
  if (selectedSort.includes("SMART_SCORE") && smartScore !== null) {
    items.push({
      key: "smart_score",
      text: `Smart Score: ${smartScore.toFixed(2)}`,
    });
  }

  if (selectedSort === "TEXT_CONTENT" && typeof img.text_score === "number") {
    items.push({
      key: "text_score",
      text: `Text: ${(img.text_score * 100).toFixed(0)}%`,
    });
  }

  if (
    typeof searchStore.searchQuery === "string" &&
    img.likeness_score !== undefined
  ) {
    items.push({
      key: "search_likeness",
      text: `Search likeness: ${img.likeness_score.toFixed(2)}`,
    });
  } else if (selectedSort === "IMPORTED_AT" && img.imported_at) {
    items.push({
      key: "imported_at",
      text: formatUserDate(img.imported_at, userPrefsStore.dateFormat),
    });
  } else if (selectedSort.includes("DATE") && img.created_at) {
    items.push({
      key: "created_at",
      text: formatUserDate(img.created_at, userPrefsStore.dateFormat),
    });
  } else if (
    selectedSort === LIKENESS_GROUPS_SORT_KEY &&
    (typeof img.stackIndex === "number" || typeof img.stack_index === "number")
  ) {
    if (!gridStore.showStacks) {
      return items;
    }
    const stackIndex =
      typeof img.stackIndex === "number" ? img.stackIndex : img.stack_index;
    items.push({
      key: "stack_index",
      text: `Group ${stackIndex + 1}`,
    });
  }
  return items;
}

function formatCompactDate(dateStr) {
  if (!dateStr) return "";
  const d = new Date(dateStr);
  if (isNaN(d.getTime())) return dateStr;
  const now = new Date();
  const sameYear = d.getFullYear() === now.getFullYear();
  const fmt =
    typeof userPrefsStore.dateFormat === "string"
      ? userPrefsStore.dateFormat
      : "locale";
  const y = d.getFullYear();
  const day = d.getDate();
  const MONTHS = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
  ];
  const mon = MONTHS[d.getMonth()];
  switch (fmt) {
    case "eu":
    case "british":
    case "iso":
      return sameYear ? `${day} ${mon}` : `${day} ${mon} ${y}`;
    case "us":
      return sameYear ? `${mon} ${day}` : `${mon} ${day}, ${y}`;
    case "ymd-slash":
    case "ymd-dot":
      return sameYear ? `${mon} ${day}` : `${y} ${mon} ${day}`;
    case "ymd-jp":
      return sameYear
        ? `${d.getMonth() + 1}月${day}日`
        : `${y}年${d.getMonth() + 1}月${day}日`;
    case "locale":
    default:
      return d.toLocaleDateString(
        undefined,
        sameYear
          ? { month: "short", day: "numeric" }
          : { year: "numeric", month: "short", day: "numeric" },
      );
  }
}

function formatCompactDatetime(dateStr) {
  if (!dateStr) return "";
  const d = new Date(dateStr);
  if (isNaN(d.getTime())) return dateStr;
  const now = new Date();
  const sameYear = d.getFullYear() === now.getFullYear();
  const fmt =
    typeof userPrefsStore.dateFormat === "string"
      ? userPrefsStore.dateFormat
      : "locale";
  const y = d.getFullYear();
  const day = d.getDate();
  const MONTHS = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
  ];
  const mon = MONTHS[d.getMonth()];
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const time24 = `${hh}:${mm}`;
  function ampmTime() {
    let h = d.getHours();
    const ampm = h >= 12 ? "PM" : "AM";
    h = h % 12 || 12;
    return `${h}:${mm} ${ampm}`;
  }
  switch (fmt) {
    case "eu":
    case "british":
    case "iso":
      return sameYear
        ? `${day} ${mon} ${time24}`
        : `${day} ${mon} ${y} ${time24}`;
    case "us":
      return sameYear
        ? `${mon} ${day} ${ampmTime()}`
        : `${mon} ${day}, ${y} ${ampmTime()}`;
    case "ymd-slash":
    case "ymd-dot":
      return sameYear
        ? `${mon} ${day} ${time24}`
        : `${y} ${mon} ${day} ${time24}`;
    case "ymd-jp":
      return sameYear
        ? `${d.getMonth() + 1}月${day}日 ${time24}`
        : `${y}年${d.getMonth() + 1}月${day}日 ${time24}`;
    case "locale":
    default:
      return d.toLocaleString(
        undefined,
        sameYear
          ? {
              month: "short",
              day: "numeric",
              hour: "2-digit",
              minute: "2-digit",
            }
          : {
              year: "numeric",
              month: "short",
              day: "numeric",
              hour: "2-digit",
              minute: "2-digit",
            },
      );
  }
}

// ── Visible range label (emitted to SelectionBar) ──────────────
function getImageSortLabel(img) {
  if (!img) return null;
  const isSearchMode = !!(
    searchStore.searchQuery && searchStore.searchQuery.trim()
  );
  const sort =
    typeof sortStore.selectedSort === "string" ? sortStore.selectedSort : "";
  if (isSearchMode && typeof img.likeness_score === "number")
    return `≈ ${img.likeness_score.toFixed(2)}`;
  if (sort === "IMPORTED_AT" && img.imported_at)
    return formatCompactDatetime(img.imported_at);
  if (sort.includes("DATE") && img.created_at)
    return formatCompactDate(img.created_at);
  const smartScore = getGridSmartScoreValue(img);
  if (sort.includes("SMART_SCORE") && smartScore !== null)
    return `★ ${(Math.round(smartScore * 10) / 10).toFixed(1)}`;
  if (
    sort.includes("CHARACTER_LIKENESS") &&
    typeof img.character_likeness === "number"
  )
    return `≈ ${(img.character_likeness * 100).toFixed(0)}%`;
  if (sort === "TEXT_CONTENT" && typeof img.text_score === "number")
    return `${(img.text_score * 100).toFixed(0)}%`;
  if (sort === "TAG_UNCERTAINTY" && typeof img.tag_uncertainty === "number")
    return `${(img.tag_uncertainty * 100).toFixed(0)}%`;
  if (
    sort === "ANOMALY_TAG_UNCERTAINTY" &&
    typeof img.anomaly_tag_uncertainty === "number"
  )
    return `${(img.anomaly_tag_uncertainty * 100).toFixed(0)}%`;
  if (sort === "SCORE" && typeof img.score === "number")
    return `★ ${img.score}`;
  return null;
}

const visibleRangeLabel = computed(() => {
  const images = allGridImages.value;
  if (!images.length) return null;
  const firstImg = images[visibleStart.value] ?? images[0];
  const lastImg = images[Math.max(0, (visibleEnd.value || 1) - 1)];
  const first = getImageSortLabel(firstImg);
  if (!first) return null;
  const last =
    lastImg && lastImg !== firstImg ? getImageSortLabel(lastImg) : null;
  if (!last || last === first) return first;
  return `${first} – ${last}`;
});

const tasksStore = useTasksStore();
const reviewSessionsStore = useReviewSessionsStore();
const lockedSetsStore = useLockedSetsStore();
const scrapheapRetentionStore = useScrapheapRetentionStore();
const operationStore = useOperationStore();
// Every failure path in this component reports through the notice surface. A
// native alert() is unstyled, blocking and focus-stealing; a bare `catch` that
// only logs is worse, because the user is never told at all.
const noticeStore = useNoticeStore();

/**
 * Human-readable reason from an axios/HTTP error, for a one-sentence notice.
 * @param {unknown} err
 * @param {string} fallback - used when the server sent nothing useful.
 */
function errorDetail(err, fallback = "Please try again.") {
  // Delegates: this used to be a verbatim copy of `errorMessage`'s body under a
  // name that shadowed the `errorDetail` it meant to call, so it recursed until
  // the stack blew - and every failure path in this component reports through
  // it, which turned each of them from "a notice explaining what went wrong"
  // into a RangeError with no notice at all. Caught by a test that made a
  // rotate fail on purpose.
  return errorMessage(err, fallback);
}
// Live "is the Review Sessions overlay up" signal. It stays mounted over the
// grid as a modal review surface with its own keyboard/drag handling, so the
// grid's keyboard shortcuts and native drag must go inert while it is open.
// Authoritative source: the store ref the Toolbar sets true and App.vue's
// close handler sets false (NOT the retired local reviewOverlayOpen ref).
const reviewOverlayOpen = computed(() => reviewSessionsStore.overlayOpen);

// ── Breadcrumb (current-view path) ──────────────────────────────────────
// The trail logic lives in useBreadcrumb. It renders here in both shells: the
// title bar holds the workspace switch instead (#2158).
const { breadcrumb, navigateBreadcrumb } = useBreadcrumb();

// Below 600px the centred notice card widens over the bottom-left breadcrumb, so
// there it joins the bottom-edge contract (notice-surface.md §2.4). Above that
// width it sits outside the notice column's footprint and contributes nothing -
// which is what `narrowOnly` encodes.
const breadcrumbEl = ref(null);
useBottomAnchor("grid-breadcrumb", breadcrumbEl, { narrowOnly: true });

// The action receipt shares the selection pill's slot, so when the pill is up
// the receipt sits above it. The lift is the pill's MEASURED height plus the
// standard gap, never a constant, because the pill wraps and grows on coarse
// pointers (the 56px in floatingBottom.js is a first-frame fallback, not a
// design token).
const { height: selectionBarHeight } = useAnchorHeight("selection-bar");
const actionReceiptLift = computed(() =>
  selectionBarHeight.value > 0
    ? selectionBarHeight.value + FLOATING_BOTTOM_GAP_PX
    : 0,
);

watch(
  visibleRangeLabel,
  (label) => {
    emit("update:visible-range-label", label);
  },
  { immediate: true },
);

// ────────────────────────────────────────────────────────────────

function prefetchFullImage(img) {
  if (!img || !img.id) return;
  if (isVideo(img)) return;
  const id = img.id;
  if (prefetchedFullImageIds.has(id) || fullImagePrefetchControllers.has(id)) {
    return;
  }
  const url = appendShareToken(
    buildMediaUrl({ backendUrl: props.backendUrl, image: img }),
  );
  if (!url) return;
  const preloader = new Image();
  fullImagePrefetchControllers.set(id, preloader);
  preloader.onload = () => {
    fullImagePrefetchControllers.delete(id);
    prefetchedFullImageIds.add(id);
    prefetchedFullImageOrder.push(id);
    while (prefetchedFullImageOrder.length > PREFETCHED_FULL_IMAGE_LIMIT) {
      const oldest = prefetchedFullImageOrder.shift();
      if (oldest !== undefined) {
        prefetchedFullImageIds.delete(oldest);
      }
    }
  };
  preloader.onerror = () => {
    fullImagePrefetchControllers.delete(id);
  };
  preloader.decoding = "async";
  preloader.loading = "eager";
  preloader.src = url;
}

// ============================================================
// SELECTION + DRAG HELPERS
// ============================================================
function handleImageError(img, event) {
  if (img?.id != null) {
    failedThumbnailIds.add(img.id);
  }
  const imgEl = event?.target;
  if (imgEl instanceof HTMLImageElement) {
    const src = imgEl.src || "";
    if (src.endsWith(".mp4") || src.endsWith(".webm") || src.endsWith(".mov")) {
      return;
    }
    if (imgEl.dataset.errorLogged === "1") {
      return;
    }
    imgEl.dataset.errorLogged = "1";
    console.error("[ImageGrid.vue] Image load error for:", src);
  }
  const src = imgEl?.src || "";
  if (!src) {
    return;
  }
  console.error("[ImageGrid] Image load error for", src);
}

// clearSelection - moved to useMultiSelect composable.
// getDragSelectionIds/setupMultiExportDrag/prepareThumbnailNativeDrag/handleThumbnailPointerRelease - moved to useGridDragDrop composable.

// Video refs for hover play/pause in grid
// ============================================================
// VIDEO
// ============================================================
const videoRefs = {};
function setVideoRef(id, el) {
  if (el) {
    videoRefs[id] = el;
  } else {
    delete videoRefs[id];
  }
}
function playVideo(id) {
  const v = videoRefs[id];
  if (!v) return;
  // Trigger load on-demand only when hovered; do nothing if already loading/playing.
  v.preload = "auto";
  v.play().catch(() => {});
}
function pauseVideo(id) {
  const v = videoRefs[id];
  if (!v) return;
  v.pause();
  v.currentTime = 0;
  // Abort any in-progress network fetch so idle tiles consume no bandwidth.
  v.preload = "none";
  v.load();
}

// ============================================================
// GROUP / SET MEMBERSHIP
// ============================================================
// A restore the server carried out, after which the grid failed to update.
// The desktop app has no reload key, so the way out is another view.
const RESTORED_BUT_GRID_STALE =
  "Restored, but the grid didn't update. Open another view and come back to see the change.";

async function removeFromGroup() {
  if (!selectedImageIds.value.length && !selectedFaceIds.value.length) return;
  const faceIds = selectedFaceIds.value
    .map((entry) => entry.faceId)
    .filter((id) => id !== undefined && id !== null);
  const pictureIds = selectedImageIds.value.slice();
  if (isScrapheapView.value) {
    if (!pictureIds.length) {
      clearFaceSelection();
      return;
    }
    // A failed restore keeps the tiles and the selection, so the pictures
    // stay where the person can try again.
    try {
      await restoreScrapheap(pictureIds);
    } catch (err) {
      console.error("Failed to restore pictures from the scrapheap", err);
      noticeStore.error(
        `Couldn't restore those pictures. ${errorDetail(err)}`,
        { key: "scrapheap-restore-selection" },
      );
      return;
    }
    // The pictures are restored from here on: a fault in the grid's own
    // update must not report the restore as failed.
    try {
      allGridImages.value = allGridImages.value.filter(
        (img) => !pictureIds.includes(img.id),
      );
      selectedImageIds.value = [];
      clearFaceSelection();
      lastSelectedImageId.value = null;
      fetchAllGridImages().then(() => {
        loadedRanges.value = [];
        updateVisibleThumbnails();
        emit("refresh-sidebar");
      });
      updateVisibleThumbnails();
    } catch (err) {
      console.error(
        `The grid did not update after restoring pictures ${pictureIds.join(", ")} from the scrapheap`,
        err,
      );
      noticeStore.warning(RESTORED_BUT_GRID_STALE, {
        key: "scrapheap-restore-selection",
      });
    }
    return;
  }
  // Remove from character
  if (
    selectionStore.selectedCharacter &&
    selectionStore.selectedCharacter !== ALL_PICTURES_ID &&
    selectionStore.selectedCharacter !== UNASSIGNED_PICTURES_ID
  ) {
    const requests = [];
    if (pictureIds.length) {
      requests.push(
        removeCharacterFaces(selectionStore.selectedCharacter, pictureIds),
      );
    }
    if (faceIds.length) {
      requests.push(
        removeCharacterFacesByFaceId(
          selectionStore.selectedCharacter,
          faceIds,
        ),
      );
    }
    if (!requests.length) return;
    Promise.all(requests)
      .catch((err) => {
        console.error("Failed to remove faces from character", err);
        noticeStore.error(
          `Couldn't remove those faces from the person. ${errorDetail(err)}`,
          { key: "faces-remove-character" },
        );
      })
      .finally(() => {
        if (pictureIds.length) {
          // Remove affected images from grid immediately
          allGridImages.value = allGridImages.value.filter(
            (img) => !pictureIds.includes(img.id),
          );
        }
        selectedImageIds.value = [];
        clearFaceSelection();
        lastSelectedImageId.value = null;
        fetchAllGridImages().then(() => {
          loadedRanges.value = [];
          updateVisibleThumbnails();
          emit("refresh-sidebar");
        });
        updateVisibleThumbnails();
      });
    return;
  }
  // Remove from set
  if (
    selectionStore.selectedSet &&
    selectionStore.selectedSet !== ALL_PICTURES_ID &&
    selectionStore.selectedSet !== UNASSIGNED_PICTURES_ID
  ) {
    if (!pictureIds.length) {
      clearFaceSelection();
      return;
    }

    // Read once: another set can be opened while the stacks below are read.
    const setId = selectionStore.selectedSet;

    // Build a fast lookup of id → grid image for stack info.
    const imageById = new Map(
      (allGridImages.value || [])
        .filter((img) => img && img.id != null)
        .map((img) => [String(img.id), img]),
    );

    // Classify each selected picture:
    //   No stack        → remove only that picture from the set.
    //   Collapsed stack → remove ALL members of that stack from the set;
    //                     leave the stack structure intact (the whole stack
    //                     leaves the set as an atomic unit).
    //   Expanded stack  → remove only that picture from the set AND
    //                     remove it from the stack (unstack it).
    const idsToRemoveFromSet = new Set();
    const stackRemovalsForExpanded = new Map(); // stackId → [pictureId, ...]
    const collapsedStackIds = new Set();

    for (const id of pictureIds) {
      const img = imageById.get(String(id));
      const stackId = getPictureStackId(img);
      if (!stackId) {
        idsToRemoveFromSet.add(id);
      } else if (expandedStackIds.value.has(stackId)) {
        idsToRemoveFromSet.add(id);
        const arr = stackRemovalsForExpanded.get(stackId) ?? [];
        arr.push(id);
        stackRemovalsForExpanded.set(stackId, arr);
      } else {
        collapsedStackIds.add(stackId);
      }
    }

    // For each collapsed stack fetch all member IDs so they can all be
    // removed from the set in one pass.
    for (const stackId of collapsedStackIds) {
      const cached = expandedStackMembers.value.get(stackId);
      let memberIds;
      if (cached?.ids?.length) {
        memberIds = cached.ids;
      } else {
        try {
          const stack = await getStack(stackId);
          memberIds = stack?.picture_ids ?? [];
        } catch (err) {
          // Fallback: only remove the originally-selected picture(s). That is a
          // narrower result than the user asked for (a collapsed stack tile
          // stands for the whole stack), so it is reported rather than swallowed.
          console.warn(
            `Failed to fetch members of stack ${stackId}; removing only the selected pictures from it.`,
            err,
          );
          noticeStore.warning(
            "Couldn't read a stack's members, so only the selected pictures were removed from it.",
            { key: "stack-members-fetch" },
          );
          memberIds = pictureIds.filter((id) => {
            const img = imageById.get(String(id));
            return getPictureStackId(img) === stackId;
          });
        }
      }
      for (const id of memberIds) idsToRemoveFromSet.add(id);
    }

    try {
      // Remove from picture set (all affected IDs in parallel). A refusal waits
      // for the others, so the refresh below reads what the server ended with.
      const removalIds = [...idsToRemoveFromSet];
      const removals = await Promise.allSettled(
        removalIds.map((id) => removePictureFromSet(setId, id)),
      );
      const refused = removals.find((r) => r.status === "rejected");
      const left = new Set(
        removalIds
          .filter((_, i) => removals[i].status === "fulfilled")
          .map(String),
      );

      // For expanded stacks: also remove the selected picture(s) that left the
      // set from the stack itself, so they become standalone images. A refusal
      // of another picture does not keep these in their stack.
      const unstacks = [...stackRemovalsForExpanded.entries()]
        .map(([stackId, ids]) => [stackId, ids.filter((id) => left.has(String(id)))])
        .filter(([, ids]) => ids.length);
      if (unstacks.length) {
        await Promise.all(
          unstacks.map(([stackId, ids]) =>
            removeStackMembers(stackId, ids).catch(
              (err) => {
                console.error("Failed to remove from stack:", err);
                // The set removal below still runs, so the user sees the
                // pictures leave the set while the stack detach silently did
                // not happen. A locked set is the one refusal nobody can
                // diagnose without being told which set froze it.
                if (isLockedRefusal(err)) {
                  const sets = lockedSetsSentence(lockedSets(err));
                  noticeStore.error(
                    sets
                      ? `They left the set, but could not leave their stack: ${sets}`
                      : "They left the set, but could not leave their stack: a locked set freezes it.",
                  );
                }
              },
            ),
          ),
        );
      }

      // Optimistic grid update: remove everything that left the set.
      allGridImages.value = allGridImages.value.filter(
        (img) => !left.has(String(img?.id)),
      );
      if (refused) throw refused.reason;
    } catch (err) {
      console.error("Failed to remove pictures from set", err);
      noticeStore.error(
        `Couldn't remove those pictures from the set. ${errorDetail(err)}`,
        { key: "set-remove-pictures" },
      );
    }

    selectedImageIds.value = [];
    clearFaceSelection();
    lastSelectedImageId.value = null;
    await fetchAllGridImages();
    loadedRanges.value = [];
    updateVisibleThumbnails();
    emit("refresh-sidebar");
    return;
  }
}

function handleLightboxAddedToSet(payload) {
  const pictureIds = Array.isArray(payload?.pictureIds)
    ? payload.pictureIds
    : [];
  if (!pictureIds.length) return;
  const changedSetId = Number(payload?.setId);
  const action = String(payload?.action || "added");

  if (
    isSetOverlapView.value &&
    Number.isFinite(changedSetId) &&
    normalizedSelectedSetIds.value.includes(changedSetId)
  ) {
    // In overlap view, removing membership from one selected set means the
    // picture no longer belongs to the intersection and should disappear.
    if (action === "removed") {
      if (lightboxOpen.value) {
        // Defer grid removal until the lightbox closes so the current picture
        // doesn't vanish from the filmstrip mid-viewing.
        pendingLightboxGridRefresh.value = true;
      } else {
        removeImagesById(pictureIds);
        selectedImageIds.value = selectedImageIds.value.filter(
          (id) => !pictureIds.includes(id),
        );
        clearFaceSelection();
        lastSelectedImageId.value = null;
      }
    }
  } else if (
    hasSetSelection.value &&
    !isSetOverlapView.value &&
    action === "removed" &&
    Number.isFinite(changedSetId) &&
    changedSetId === primarySelectedSetId.value
  ) {
    if (lightboxOpen.value) {
      pendingLightboxGridRefresh.value = true;
    } else {
      removeImagesById(pictureIds);
    }
  }

  if (
    (selectionStore.selectedCharacter === UNASSIGNED_PICTURES_ID ||
      isInboxView.value) &&
    !hasSetSelection.value
  ) {
    if (lightboxOpen.value) {
      pendingLightboxGridRefresh.value = true;
    } else {
      removeImagesById(pictureIds);
    }
  }
  emit("refresh-sidebar");
}

function handleAddToCharacter(payload) {
  const pictureIds = Array.isArray(payload?.pictureIds)
    ? payload.pictureIds
    : [];
  if (!pictureIds.length) return;
  if (
    (selectionStore.selectedCharacter === UNASSIGNED_PICTURES_ID ||
      isInboxView.value) &&
    !hasSetSelection.value
  ) {
    removeImagesById(pictureIds);
    selectedImageIds.value = [];
    clearFaceSelection();
    lastSelectedImageId.value = null;
    updateVisibleThumbnails();
  }
  emit("refresh-sidebar");
}

// ── Create a person from the context menu (#645) ─────────────────────────────
// The Person flyout's "New person…" / Create "query" rows land here (via the
// menu's delegate pattern). The selection is captured at flow start
// (pendingCreatePersonAssign) so it survives the dialog; on save the captured
// selection is assigned to the new person, on cancel nothing is created or
// assigned and the grid selection is untouched.
const createPersonOpen = ref(false);
const createPersonCharacter = ref(null);
const createPersonProjects = ref([]);
let pendingCreatePersonAssign = null;

async function handleCreateCharacterFromMenu(query) {
  pendingCreatePersonAssign = chooseCharacterAssignment({
    pictureIds: selectedImageIds.value.slice(),
    faceEntries: selectedFaceIds.value.slice(),
  });
  const typed = typeof query === "string" ? query.trim() : "";
  // Projects feed the dialog's project select; the character list is only
  // needed to derive the next free default name when nothing was typed.
  const [projects, characters] = await Promise.all([
    listProjects().catch((e) => {
      console.warn("Couldn't list projects for the person editor", e);
      return [];
    }),
    typed
      ? Promise.resolve([])
      : listCharacters().catch((e) => {
          console.warn(
            "Couldn't list characters to derive a default person name",
            e,
          );
          return [];
        }),
  ]);
  createPersonProjects.value = Array.isArray(projects) ? projects : [];
  createPersonCharacter.value = {
    id: null,
    name: typed || nextFreeCharacterName(characters),
    description: "",
    extra_metadata: "",
    // Same pre-fill as SideBar.createCharacter: the active project when the
    // sidebar is in project view, otherwise none.
    project_id:
      projectStore.projectViewMode === "project"
        ? projectStore.selectedProjectId
        : null,
  };
  createPersonOpen.value = true;
}

function handleCreatePersonClose() {
  createPersonOpen.value = false;
  createPersonCharacter.value = null;
  pendingCreatePersonAssign = null;
}

async function handleCreatePersonSaved(savedCharacter) {
  createPersonOpen.value = false;
  createPersonCharacter.value = null;
  const pending = pendingCreatePersonAssign;
  pendingCreatePersonAssign = null;
  const characterId = savedCharacter?.id;
  const name = savedCharacter?.name || "person";
  if (characterId == null) {
    // The editor reported success without a usable record; the person may
    // exist server-side, but there is nothing to assign to. Surface it rather
    // than failing silently, and refresh so the sidebar shows the truth.
    // Defensive only: CharacterEditor unwraps `CharacterMutationResponse` and
    // does not emit `saved` at all unless the record has an id, so this must
    // never fire in normal operation. If it does, the payload shape is wrong.
    console.error(
      "create-person: `saved` payload carried no character id, so the " +
        "selection was not assigned. Expected the unwrapped record " +
        "{id, name, ...}; if this looks like {status, character} the " +
        "CharacterMutationResponse unwrap in CharacterEditor has regressed.",
      {
        payloadKeys:
          savedCharacter && typeof savedCharacter === "object"
            ? Object.keys(savedCharacter)
            : typeof savedCharacter,
        savedCharacter,
      },
    );
    noticeStore.error(
      `Created ${name}, but the selection couldn't be assigned. Assign it from the Person menu.`,
      { key: "create-person-assign" },
    );
    emit("refresh-sidebar");
    return;
  }
  if (!pending || pending.mode === "none") {
    noticeStore.success(`Created ${name}.`, { key: "create-person-assign" });
    emit("refresh-sidebar");
    return;
  }
  try {
    let outcome = null;
    if (pending.mode === "faces") {
      await addCharacterFacesByFaceId(characterId, pending.ids);
    } else {
      outcome = faceAssignmentOutcome(
        await addCharacterFaces(characterId, pending.ids),
      );
    }
    const n = pending.ids.length;
    const unit = pending.mode === "faces" ? "face" : "picture";
    const waiting = outcome?.pending ? `; ${waitingNote(outcome)}` : "";
    if (outcome?.noFace && !outcome.joined) {
      noticeStore.warning(`Created ${name}. ${noFaceNote(outcome)}.`, {
        key: "create-person-assign",
      });
    } else if (outcome?.noFace) {
      noticeStore.success(
        `Created ${name}, assigned ${outcome.joined} of ${outcome.total} pictures; ${noFaceNote(outcome)}${waiting}.`,
        { key: "create-person-assign" },
      );
    } else {
      noticeStore.success(
        `Created ${name}, assigned ${n} ${unit}${n === 1 ? "" : "s"}${waiting}.`,
        { key: "create-person-assign" },
      );
    }
    // A picture with no face was not assigned, so the Unassigned view keeps
    // its tile. The new person still needs the sidebar refresh.
    const assignedPictureIds = outcome
      ? idsThatJoined(pending.pictureIds, outcome)
      : pending.pictureIds;
    if (assignedPictureIds.length) {
      // Standard post-assign bookkeeping: prunes the Unassigned view when
      // relevant and emits refresh-sidebar (characters, sets, sort options).
      handleAddToCharacter({ characterId, pictureIds: assignedPictureIds });
    } else {
      emit("refresh-sidebar");
    }
  } catch (e) {
    console.error("Failed to assign the selection to the new person", e);
    noticeStore.error(
      `Created ${name}, but couldn't assign the selection. ${errorDetail(e)}`,
      { key: "create-person-assign" },
    );
    emit("refresh-sidebar");
  }
}

// ── New set from the selection (#2124) ───────────────────────────────────────
const createSetOpen = ref(false);
const createSetDraft = ref(null);
let pendingCreateSetPictureIds = [];

/**
 * The Set picker's create row: name a new set (under the person it was asked
 * for, if any) in the set editor, then file the captured selection into it.
 */
async function handleCreateSetFromMenu({
  characterId = null,
  name = "",
  smart = null,
} = {}) {
  // A smart set fills itself from its filter, not from the selection.
  pendingCreateSetPictureIds = smart ? [] : selectedImageIds.value.slice();
  const [projects, sets, person] = await Promise.all([
    listProjects().catch((e) => {
      console.warn("Couldn't list projects for the set editor", e);
      return [];
    }),
    listPictureSets().catch((e) => {
      console.warn("Couldn't list sets to pick a new set's icon and colour", e);
      return [];
    }),
    characterId == null
      ? Promise.resolve(null)
      : getCharacter(characterId).catch((e) => {
          console.warn(
            `Couldn't read person ${characterId} for the new set's projects; it starts in the open project`,
            e,
          );
          return null;
        }),
  ]);
  createPersonProjects.value = Array.isArray(projects) ? projects : [];
  const userSets = (Array.isArray(sets) ? sets : []).filter(
    (s) => !s?.reference_character,
  );
  // A set under a person joins the person's projects, so it shows wherever
  // they do (as SideBar.createChildSet does); otherwise the open project.
  const personProjectIds = person ? getEntityProjectIds(person) : [];
  createSetDraft.value = {
    ...nextSetAppearance(userSets),
    ...(personProjectIds.length
      ? { project_ids: personProjectIds }
      : projectStore.projectViewMode === "project" &&
          projectStore.selectedProjectId != null
        ? { project_ids: [projectStore.selectedProjectId] }
        : {}),
    parent_character_id: characterId,
    parent_name: name,
    ...(smart || {}),
  };
  createSetOpen.value = true;
}

// ── Save the view as a smart set (#2148) ─────────────────────────────────────
// Not while searching (a search is not a filter the set can keep), in the
// Scrapheap, or for a share link, which cannot make sets.
const canSaveSmartSet = computed(
  () =>
    !isReadOnly.value &&
    !isScrapheapView.value &&
    !(searchStore.searchQuery || "").trim(),
);

/**
 * The filter strip's "Save as smart set…": the set editor, filled in with the
 * grid's own query (captured now, as the grid shows it) and its words.
 */
function handleSaveSmartSet() {
  const crumbs = breadcrumb.value || [];
  handleCreateSetFromMenu({
    smart: {
      smart_filter: buildPictureIdsQueryParams(),
      smart_summary: smartSetSummary({
        view: isAllPicturesFilterView.value
          ? null
          : (crumbs[crumbs.length - 1]?.label ?? null),
        chips: activeFilterChips.value,
      }),
    },
  });
}

// The ids stay as captured at the click: the row promised those N pictures.
// `saved` reads them before the editor's `close`, so closing can drop them.
function handleCreateSetClose() {
  createSetOpen.value = false;
  createSetDraft.value = null;
  pendingCreateSetPictureIds = [];
}

async function handleCreateSetSaved(savedSet) {
  const ids = pendingCreateSetPictureIds;
  pendingCreateSetPictureIds = [];
  const name = savedSet?.name || "the new set";
  if (savedSet?.id == null || !ids.length) {
    emit("refresh-sidebar");
    return;
  }
  try {
    // One bulk call: one operation-log entry and one Undo.
    await bulkAddPicturesToSet(savedSet.id, ids);
    noticeStore.success(
      `Created ${name}, added ${ids.length} picture${ids.length === 1 ? "" : "s"}.`,
      { key: "create-set-add" },
    );
    operationStore.refresh();
    handleLightboxAddedToSet({
      pictureIds: ids,
      setId: savedSet.id,
      action: "added",
    });
  } catch (e) {
    console.error("Failed to add the selection to the new set", e);
    noticeStore.error(
      `Created ${name}, but couldn't add the selection. ${errorDetail(e)}`,
      { key: "create-set-add" },
    );
  }
  emit("refresh-sidebar");
}

function handleRemoveFromCharacter(payload) {
  const pictureIds = Array.isArray(payload?.pictureIds)
    ? payload.pictureIds
    : [];
  if (!pictureIds.length) return;
  const removedCharId = payload?.characterId;
  const currentChar = selectionStore.selectedCharacter;
  const isInRemovedCharView =
    removedCharId != null &&
    currentChar != null &&
    String(currentChar) === String(removedCharId) &&
    currentChar !== ALL_PICTURES_ID &&
    currentChar !== UNASSIGNED_PICTURES_ID &&
    currentChar !== SCRAPHEAP_PICTURES_ID;
  if (isInRemovedCharView) {
    removeImagesById(pictureIds);
    selectedImageIds.value = [];
    clearFaceSelection();
    lastSelectedImageId.value = null;
    updateVisibleThumbnails();
  }
  emit("refresh-sidebar");
}

// ── "Frozen by a locked set" outcome ─────────────────────────────────────────
// The bulk delete skips locked pictures and reports them in `skipped_locked`.
// Surfacing that is the whole point: a 200 that deleted nothing must never look
// like success.
//
// This was a dialog only because no notice host existed. It is a `warning`
// notice now (notice-surface.md §1): it reports an outcome already committed,
// needs no consent, and enumerates nothing - so it fails all three dialog tests.
// The dialog's title + body collapse to the one sentence the surface allows,
// and its `hint` becomes the action, which routes to the locked set the user has
// to unlock.
//
// Both cards are scoped (notice-surface.md §9.6) - see `lockedDeleteNotice`,
// declared with the selection state it watches.
/**
 * Report the locked-set outcome, if there is one to report.
 * @param {{title: string, body: string, hint: string}|null} message - from
 *   `buildLockedDeleteMessage`; `null` means nothing was skipped, so stay quiet.
 */
function showLockedDeleteNotice(message) {
  if (!message) return;
  noticeStore.warning(message.body, {
    // One key for both the pre-flight block and the post-response outcome: a
    // user retrying a locked selection gets one card with a count, not a stack.
    key: "delete-skipped-locked",
    // The ordinary `warning` window, restated explicitly for one reason: to opt
    // out of the longer action window (§6 rule 1). This card reports what just
    // happened to the current selection; it is not a companion to the unlock,
    // which is several clicks deep in a sidebar context menu and will outlast
    // any sane notice. It should be long gone by then. The reading-time floor
    // still applies, and hover/focus still pauses it for a slow reader.
    timeout: DEFAULT_TIMEOUTS.warning,
    action: {
      label: "Help",
      handler: () => {
        // Follow-up carrying the lever (how to unlock), too long for the
        // one-sentence rule on the first card. No explicit window: the `info`
        // default raised by the reading-time floor is exactly the right rule for
        // a long sentence, and the same copy lives on the lock badge tooltip, so
        // nothing is lost when it goes.
        noticeStore.push({
          level: "info",
          text: message.hint,
          key: "delete-skipped-locked-help",
        });
      },
    },
  });
  // After the flush this operation's own selection edit schedules - see
  // useScopedNotice: arming any earlier would let the delete dismiss its own
  // report.
  lockedDeleteNotice.arm();
}

/**
 * Move the selection into another library. To this library that is a delete -
 * the same stack expansion, the same ghosted tiles, the same one undo - so it
 * is the delete with a different request.
 * @param {{uuid: string, name: string}} library - from the libraries list.
 */
function moveSelectedToLibrary(library) {
  if (!library?.uuid || isScrapheapView.value) return;
  return deleteSelected(null, library);
}

/**
 * Report a move's outcome on the card its "Moving…" notice opened, or take that
 * card away when there is nothing to say.
 */
function showLibraryMoveNotice(library, counts) {
  const message = buildLibraryMoveMessage({
    libraryName: library.name,
    ...counts,
  });
  if (!message) {
    noticeStore.dismissByKey("pictures-move");
    return;
  }
  noticeStore[message.level](message.body, { key: "pictures-move" });
}

/**
 * Whether deleting this tile takes its whole stack: a collapsed stack's cover
 * stands for every member. A loose picture, a stack opened in the grid or in
 * `expandedStacks`, or a load that keeps every member as its own tile (the
 * Random sort, #3822) takes the tile alone. The Scrapheap button's count asks
 * the same question, so it names what the delete will take.
 */
function deleteTakesWholeStack(img, expandedStacks = null) {
  const stackId = getPictureStackId(img);
  return Boolean(
    stackId &&
      loadFoldsStacks.value &&
      !expandedStackIds.value.has(stackId) &&
      !expandedStacks?.has(stackId),
  );
}

// `idsOverride` scopes the delete to an explicit picture list (the lightbox
// passes the picture on screen). When set, the grid selection is neither read
// for the target NOR mutated as a side effect - the lightbox owns its own
// post-delete step (it moves on). Default (null) is the grid path: act on, and
// update, `selectedImageIds`.
// `moveTo` is a library: the request becomes the move, and the outcome is
// worded by `buildLibraryMoveMessage` instead of the delete's own notice.
// `expandedStacks` adds stacks the lightbox opened, so deleting one of their
// members takes that member, not the whole stack.
// Resolves to the ids the server removed ([] when none did); the Scrapheap's
// purge only opens its confirm here and resolves to [].
async function deleteSelected(
  idsOverride = null,
  moveTo = null,
  expandedStacks = null,
  lightboxDelete = null,
) {
  const scoped = Array.isArray(idsOverride) && idsOverride.length > 0;
  const baseIds = scoped ? idsOverride : selectedImageIds.value;
  if (!baseIds.length) return [];
  const isScrapheapSelection = isScrapheapView.value;

  // For non-scrapheap deletions, expand collapsed stacks to all their members
  // while only deleting the selected pictures from expanded stacks.
  let idsToRemove;
  // Set when an expanded stack's leader is deleted: the backend promotes the
  // next live member to leader, but our base fetch (lastFetchedGridImages)
  // holds only leaders, so we refetch to bring the promoted leader/members back.
  let deletedExpandedStackLeader = false;
  if (!isScrapheapSelection) {
    const imageById = indexCardsById(rawRows(allGridImages.value));

    const resolved = new Set();
    const collapsedStackIds = new Set();

    for (const id of baseIds) {
      const img = imageById.get(String(id));
      const stackId = getPictureStackId(img);
      if (!deleteTakesWholeStack(img, expandedStacks)) {
        // No stack, or stack is expanded: delete only this picture.
        resolved.add(id);
        if (stackId && getStackPositionValue(img) === 0) {
          // Deleting the leader of an expanded stack: a refetch is needed so the
          // backend-promoted new leader (absent from the leaders-only base list)
          // and the stack's remaining members reappear.
          deletedExpandedStackLeader = true;
        }
      } else {
        // Collapsed stack: delete all members.
        collapsedStackIds.add(stackId);
      }
    }

    for (const stackId of collapsedStackIds) {
      try {
        const stack = await getStack(stackId);
        const memberIds = stack?.picture_ids;
        if (Array.isArray(memberIds) && memberIds.length) {
          for (const mid of memberIds) resolved.add(mid);
        }
      } catch (e) {
        console.error(
          "Failed to fetch stack members for delete, falling back to selected ids:",
          e,
        );
        // Fallback: delete the originally-targeted picture(s) from this stack.
        for (const id of baseIds) {
          const img = imageById.get(String(id));
          if (getPictureStackId(img) === stackId) resolved.add(id);
        }
      }
    }

    idsToRemove = [...resolved];
  } else {
    idsToRemove = baseIds.slice();
  }

  if (isScrapheapSelection) {
    // Destructive & irreversible: route through the tokenized Delete-forever
    // confirm, which names any reference-folder ORIGINALS being destroyed. The
    // scrapheap purge runs on @confirm (runScrapheapSelectionPurge).
    openDeleteForeverForSelection(idsToRemove, scoped);
    return [];
  }

  // Pictures frozen by a locked set are SKIPPED by the bulk delete - the server
  // returns 200 with `skipped_locked`. If every id in the batch is one of those,
  // the request provably cannot delete anything, so don't send it: explain
  // instead. (Attempting and silently no-op'ing is what produced the reported
  // bug.) The client-side lock map is the same source the grid already gates its
  // context menu on; the server stays authoritative for every mixed batch below.
  const lockedInBatch = idsToRemove.filter((id) =>
    lockedSetsStore.isLocked(id),
  );
  if (idsToRemove.length && lockedInBatch.length === idsToRemove.length) {
    if (moveTo) {
      showLibraryMoveNotice(moveTo, { lockedCount: lockedInBatch.length });
    } else {
      showLockedDeleteNotice(
        buildLockedDeleteMessage({
          lockedCount: lockedInBatch.length,
          deletedCount: 0,
        }),
      );
    }
    return [];
  }

  if (moveTo) {
    // Copying can take time, so say that it started.
    // Same key as the outcome, which replaces this card when it lands.
    noticeStore.info(`Moving to ${moveTo.name}…`, { key: "pictures-move" });
  }

  // The lightbox can advance once stack membership and local locks are known.
  if (lightboxDelete) {
    if (lightboxDelete.cancelled) return [];
    lightboxDelete.preview(idsToRemove);
    await lightboxDelete.previous;
    if (lightboxDelete.cancelled) return [];
  }

  // Retain confirmed successes if a later chunk fails or loses its response.
  // Named by the server, never inferred from a missing skip/failure outcome.
  const movedIds = new Set();
  // A delete chunk commits as one operation and names only what it skipped,
  // so an answered chunk's other ids are confirmed deleted.
  const deletedIds = new Set();
  let chunk;
  try {
    // Soft-delete via the bulk endpoint instead of one DELETE per id, which
    // floods the browser/Electron per-host connection pool on large selections
    // (excess sockets get reset and surface as axios "Network Error"). Chunk to
    // the server's per-request id cap so a huge selection is a handful of
    // requests, not thousands; each chunk broadcasts a single ``removed`` event.
    const BULK_DELETE_CHUNK = 1000;
    // Ids the server refused because a locked set freezes them. Collected across
    // every chunk so the outcome message counts the whole operation.
    const skippedLocked = new Set();
    // A move's other ways of leaving a picture here: the other library already
    // has it, live or in its Scrapheap, or the file could not be copied.
    const alreadyThere = new Set();
    const inOtherScrapheap = new Set();
    const notCopied = new Set();
    const copiedButLocked = new Set();
    const copiedButNotMoved = new Set();
    const copiedSourceUnknown = new Set();
    // One selection remains one undo batch across request chunks.
    const batchId = newOperationBatchId();
    for (let i = 0; i < idsToRemove.length; i += BULK_DELETE_CHUNK) {
      chunk = idsToRemove.slice(i, i + BULK_DELETE_CHUNK);
      const resp = moveTo
        ? await movePicturesToLibrary(chunk, moveTo.uuid, batchId)
        : await deletePictures(chunk, batchId);
      if (lightboxDelete?.cancelled) return [];
      const skipped = resp?.skipped_locked;
      if (Array.isArray(skipped)) {
        for (const id of skipped) skippedLocked.add(String(id));
      }
      if (!moveTo) {
        for (const id of chunk) {
          if (!skippedLocked.has(String(id))) deletedIds.add(String(id));
        }
      }
      for (const id of resp?.moved ?? []) movedIds.add(String(id));
      for (const id of resp?.skipped_already_there ?? []) {
        alreadyThere.add(String(id));
      }
      for (const id of resp?.skipped_scrapheaped ?? []) {
        inOtherScrapheap.add(String(id));
      }
      for (const id of resp?.failed ?? []) notCopied.add(String(id));
      for (const id of resp?.copied_but_locked ?? []) {
        copiedButLocked.add(String(id));
      }
      for (const id of resp?.copied_but_not_moved ?? []) {
        copiedButNotMoved.add(String(id));
      }
      for (const id of resp?.copied_source_unknown ?? []) {
        copiedSourceUnknown.add(String(id));
      }
    }

    // Only drop the tiles the server actually deleted. Removing the skipped ones
    // too would hide pictures that are still in the library until the next
    // refetch - a second, quieter version of the same lie.
    const stillHere = (id) =>
      moveTo ? !movedIds.has(String(id)) : skippedLocked.has(String(id));
    const removedIds = idsToRemove.filter((id) => !stillHere(id));
    // Keep the tiles mounted and greyed while the undo is still one click away,
    // and let the receipt's own clock decide when the grid closes the gap.
    // `markGhosted` declines when there is no undo window to hold them open for
    // (a read-only session), in which case they go immediately, as they always
    // did. The own-origin `removed` echo of this same delete is suppressed by
    // the realtime decision table, so nothing else races to drop them.
    if (!operationStore.markGhosted(removedIds)) {
      removeImagesById(removedIds, { leftLibrary: true });
    }
    // Overlay path: don't touch the grid selection. removeImagesById already
    // drops any deleted id from it (a no-op when the overlay picture wasn't
    // grid-selected), so the user's grid selection is left exactly as it was.
    if (!scoped) {
      // Keep the frozen pictures selected: they are still there, and the user's
      // next move (after unlocking the set) is to delete exactly them.
      selectedImageIds.value = selectedImageIds.value.filter(stillHere);
      // Drop the range-selection anchor unless it is one of the survivors -
      // otherwise a later shift-click would anchor on a deleted picture.
      const stillSelected = new Set(selectedImageIds.value.map(String));
      if (!stillSelected.has(String(lastSelectedImageId.value))) {
        lastSelectedImageId.value = null;
      }
    }
    if (deletedExpandedStackLeader || copiedSourceUnknown.size > 0) {
      // Repopulate so the promoted stack leader and remaining members reappear
      // (same pattern as create/dissolve/remove-from-stack), or reconcile a
      // source deletion the server could not verify after a database failure.
      preserveScrollOnNextFetch.value = true;
      debouncedFetchAllGridImages();
    }
    // Lightbox deletes ask once per run of them (`handleLightboxDelete`).
    if (!lightboxDelete) emit("refresh-sidebar");
    if (moveTo) {
      showLibraryMoveNotice(moveTo, {
        movedCount: movedIds.size,
        lockedCount: skippedLocked.size,
        alreadyThereCount: alreadyThere.size,
        inOtherScrapheapCount: inOtherScrapheap.size,
        notCopiedCount: notCopied.size,
        copiedButLockedCount: copiedButLocked.size,
        copiedButNotMovedCount: copiedButNotMoved.size,
        copiedSourceUnknownCount: copiedSourceUnknown.size,
      });
    } else {
      showLockedDeleteNotice(
        buildLockedDeleteMessage({
          lockedCount: skippedLocked.size,
          deletedCount: removedIds.length,
        }),
      );
    }
    return removedIds;
  } catch (err) {
    if (lightboxDelete?.cancelled) {
      // Keep the failure diagnosable without logging the old request headers
      // or reconciling its results into the new session.
      console.warn("Lightbox delete failed after session reset", {
        ids: chunk,
        error: err?.code ?? err?.name,
        status: err?.response?.status,
      });
      return [];
    }
    console.error(moveTo ? "Move to library failed" : "Bulk delete failed", err);
    // Earlier chunks may have committed, and even the failed request may have
    // committed before its response was lost: re-read the grid and sidebar
    // for the actual state. Drop the confirmed ones at once, selection too,
    // rather than waiting for the re-read, which leaves the selection alone.
    const confirmedIds = moveTo ? movedIds : deletedIds;
    removeImagesById([...confirmedIds], { leftLibrary: true });
    if (confirmedIds.has(String(lastSelectedImageId.value))) {
      lastSelectedImageId.value = null;
    }
    preserveScrollOnNextFetch.value = true;
    debouncedFetchAllGridImages();
    emit("refresh-sidebar");
    noticeStore.error(
      moveTo
        ? `Couldn't move those pictures to ${moveTo.name}. ${errorDetail(err)}`
        : `Couldn't delete those pictures. ${errorDetail(err)}`,
      { key: moveTo ? "pictures-move" : "pictures-delete" },
    );
    return [];
  }
}

// ── Keep cover only ─────────────────────────────────────────────────────────
// One preview over one selection, then one call. The dialog is the only consent
// (no type-to-confirm: this is a recoverable soft delete, not the destruction of
// an on-disk original). See docs/design/keep-cover-only.md.

/** The dotted op type the backend records, so the receipt note can match it. */
const KEEP_COVER_ONLY_OP_TYPE = "stack.keep_cover_only";

const keepCoverOnlyOpen = ref(false);
const keepCoverOnlyPreview = ref(null);
const keepCoverOnlyLoading = ref(false);
const keepCoverOnlyPreviewFailed = ref(false);
const keepCoverOnlyBusy = ref(false);
/**
 * The stacks the open dialog is describing, frozen when it opened.
 *
 * The confirm must act on exactly what the preview reported. Reading the live
 * selection again at confirm time would let a background refetch, or a stray
 * click behind the scrim, move the target out from under the figures the user
 * agreed to.
 */
const keepCoverOnlyTargetStackIds = ref([]);
// Guards a preview that lands after its dialog was closed or reopened.
let keepCoverOnlyRunToken = 0;

async function openKeepCoverOnly() {
  if (isReadOnly.value || keepCoverOnlyBusy.value) return;
  const stackIds = keepCoverOnlyStacks.value
    .map((stack) => Number(stack.id))
    .filter((id) => Number.isFinite(id));
  if (!stackIds.length) return;
  keepCoverOnlyTargetStackIds.value = stackIds;
  keepCoverOnlyOpen.value = true;
  await loadKeepCoverOnlyPreview();
}

async function loadKeepCoverOnlyPreview() {
  const stackIds = keepCoverOnlyTargetStackIds.value;
  keepCoverOnlyPreview.value = null;
  keepCoverOnlyPreviewFailed.value = false;
  keepCoverOnlyLoading.value = true;
  const token = ++keepCoverOnlyRunToken;
  try {
    const report = await previewKeepCoverOnly({ stackIds });
    if (token !== keepCoverOnlyRunToken) return;
    keepCoverOnlyPreview.value = report;
  } catch (err) {
    if (token !== keepCoverOnlyRunToken) return;
    // A failed preview is its own state in the dialog, never a screen of
    // zeroes: "nobody could ask" and "there is nothing to collapse" must not
    // look the same.
    console.error(
      `Keep cover only: the preview for stacks [${stackIds.join(", ")}] could not be read`,
      err,
    );
    keepCoverOnlyPreviewFailed.value = true;
  } finally {
    if (token === keepCoverOnlyRunToken) keepCoverOnlyLoading.value = false;
  }
}

function closeKeepCoverOnly() {
  // Bumping the token orphans any preview still in flight, so it cannot write
  // figures into a dialog the user has already dismissed.
  keepCoverOnlyRunToken += 1;
  keepCoverOnlyOpen.value = false;
  keepCoverOnlyPreview.value = null;
  keepCoverOnlyLoading.value = false;
  keepCoverOnlyPreviewFailed.value = false;
  keepCoverOnlyTargetStackIds.value = [];
}

async function runKeepCoverOnly() {
  const stackIds = keepCoverOnlyTargetStackIds.value;
  if (!stackIds.length || keepCoverOnlyBusy.value) return;
  keepCoverOnlyBusy.value = true;
  try {
    const result = await keepCoverOnly({ stackIds });
    const movedIds = Array.isArray(result?.picture_ids_moved)
      ? result.picture_ids_moved
      : [];
    // Same treatment as the grid's own delete: the tiles stay ghosted in place
    // while undo is one click away, and the receipt's clock decides when the
    // grid closes the gap. `markGhosted` declines in a read-only session, where
    // there is no undo window at all.
    if (movedIds.length && !operationStore.markGhosted(movedIds)) {
      removeImagesById(movedIds, { leftLibrary: true });
    }
    selectedImageIds.value = [];
    lastSelectedImageId.value = null;
    // What the run deliberately left alone rides the SAME pill as what it did,
    // as a second sentence, rather than a notice competing with it.
    operationStore.noteNextReceipt(
      KEEP_COVER_ONLY_OP_TYPE,
      keepCoverOnlySkipNote(result),
    );
    // Raises "Kept the cover of N stacks · M pictures to the Scrapheap · Undo".
    operationStore.refresh();
    emit("refresh-sidebar");
    // NO grid refetch here, deliberately. The surviving covers are no longer
    // stacks and their badges have to go, but `debouncedFetchAllGridImages()`
    // would rebuild the grid without the scrapheaped copies and take the
    // ghosted tiles off the screen, and with them the one-click undo they
    // advertise. The badge is reconciled instead by the server's own
    // `fields: ["stack_count"]` announcement over the covers, which reaches
    // THIS tab as well as any other and routes to `refreshStackFacets`
    // (useGridRealtimeSync's stack-facet branch). One mechanism, so the undo
    // and a second tab converge through exactly the same path.
    keepCoverOnlyOpen.value = false;
    keepCoverOnlyPreview.value = null;
    keepCoverOnlyTargetStackIds.value = [];
  } catch (err) {
    console.error(
      `Keep cover only failed for stacks [${stackIds.join(", ")}]`,
      err,
    );
    noticeStore.error(`Couldn't collapse those stacks. ${errorDetail(err)}`, {
      key: "keep-cover-only",
    });
  } finally {
    keepCoverOnlyBusy.value = false;
  }
}

// ── Rotate in place ─────────────────────────────────────────────────────────
// Applied on click, with no dialog and no confirmation: the step is instant,
// lossless and reversible, so the safety net is the receipt's Undo rather than
// a question asked before every quarter-turn.
//
// Gestures are SERIALISED rather than refused while one is in flight, for the
// same reason as in the lightbox: two rotates the same way are a legitimate
// 180°, and each request reads a picture's current orientation and writes the
// next one, so two in flight over the same picture lose a turn between them.
let rotateQueue = Promise.resolve();

/**
 * Re-read these cards' thumbnail URLs from the server.
 *
 * The card's `?v=` token is the server's, and it moves when the bitmap does -
 * but only if the client actually asks for it again. This is the AWAITED way to
 * ask, for a named set of cards, which is what a rotate needs: it has to settle
 * before the receipt narrates the turn.
 *
 * `fetchThumbnailsBatch` now also applies the server's URL over its own
 * `?v=<imported_at>` pre-fill, so `refreshGridImage`'s trailing batch would
 * eventually repair these tiles too - but it fires that batch un-awaited, and
 * "eventually" is not something a caller can sequence against.
 *
 * Taking the server's URL verbatim - never stamping a buster here - is what
 * keeps the token a server contract rather than a mirror of one. Its shape
 * (`?v=<W>x<H>` plus an `o<orientation>` suffix once a picture has been turned)
 * is deliberately not parsed here for the same reason.
 *
 * @param {Array<number|string>} pictureIds
 * @returns {Promise<void>}
 */
async function refreshThumbnailUrls(pictureIds) {
  const ids = [
    ...new Set(
      (Array.isArray(pictureIds) ? pictureIds : [])
        .map((id) => getPictureId(id))
        .filter((id) => id !== null),
    ),
  ];
  if (!ids.length) return;
  let thumbData;
  try {
    thumbData = await getThumbnails(ids);
  } catch (e) {
    console.error(
      `refreshThumbnailUrls: could not re-read the thumbnails of pictures ` +
        `[${ids.join(", ")}]; their tiles keep the bitmap they last painted`,
      e,
    );
    return;
  }
  const next = allGridImages.value.slice();
  let changed = false;
  for (let i = 0; i < next.length; i++) {
    const img = next[i];
    if (!img || img.id == null) continue;
    const record = thumbData?.[getPictureId(img.id)];
    const url = record?.thumbnail;
    if (!url) continue;
    const absolute = appendShareToken(
      url.startsWith("http") ? url : `${props.backendUrl}${url}`,
    );
    if (absolute === img.thumbnail) continue;
    // The server's answer is taken VERBATIM, null included. A rotate NULLs the
    // stored dimensions to re-queue the bitmap, and those are the dimensions of
    // the bitmap that is now sideways: keeping them (the old `|| img.…`
    // fallback) held the tile in its pre-rotate shape until the regeneration
    // sweep landed, and then it jumped. Absent, `displayedAspectRatio` falls
    // through to the raw dimensions and turns them by the orientation, which is
    // the shape the regenerated bitmap will have.
    const width = Number(record.thumbnail_width);
    const height = Number(record.thumbnail_height);
    next[i] = {
      ...img,
      thumbnail: absolute,
      thumbnail_width: width > 0 ? width : null,
      thumbnail_height: height > 0 ? height : null,
    };
    changed = true;
  }
  if (changed) allGridImages.value = next;
}

// Pictures whose rotate is in flight, and which way they are turning. Drives the
// tile's in-flight overlay; the icon names the DIRECTION rather than showing a
// generic spinner, because the gesture is unconfirmed and instant-looking and
// the one thing a user needs echoed back is which way they just asked for.
const rotatingDirectionById = ref(new Map());

function markRotating(pictureIds, direction) {
  for (const id of Array.isArray(pictureIds) ? pictureIds : []) {
    const key = getPictureId(id);
    if (key !== null) rotatingDirectionById.value.set(key, direction);
  }
}

function clearRotating(pictureIds) {
  for (const id of Array.isArray(pictureIds) ? pictureIds : []) {
    const key = getPictureId(id);
    if (key !== null) rotatingDirectionById.value.delete(key);
  }
}

/** The in-flight rotate icon for this card, or `null` when it is not turning. */
function rotatingIconFor(img) {
  const direction = rotatingDirectionById.value.get(getPictureId(img?.id));
  if (direction === ROTATE_CW) return "mdi-file-rotate-right";
  if (direction === ROTATE_CCW) return "mdi-file-rotate-left";
  return null;
}

// How long a tile will wait for its new bitmap before landing anyway. The commit
// is deliberately blocked on the decode (see `applyRotatedCards`), so a request
// that never answers would otherwise leave the card mid-gesture for good.
// ponytail: a flat ceiling, not a per-picture budget - one number is enough
// until a batch of very large thumbnails proves otherwise.
const ROTATE_BITMAP_WAIT_MS = 5000;

/**
 * Fetch and decode a bitmap off-screen, so the next paint that uses it is free.
 *
 * Never rejects and never blocks for long: a URL that 404s or hangs resolves
 * anyway, because the caller is holding a visible commit on this promise.
 *
 * @param {string} url
 * @returns {Promise<void>}
 */
function preloadBitmap(url) {
  if (!url) return Promise.resolve();
  return new Promise((resolve) => {
    let settled = false;
    const done = () => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(done, ROTATE_BITMAP_WAIT_MS);
    const probe = new Image();
    probe.onload = () => {
      // decode() as well as load(), so the commit is not followed by a decode
      // on the main thread - that is visible as a hitch on a large thumbnail.
      const decoded =
        typeof probe.decode === "function"
          ? probe.decode().catch(() => {})
          : Promise.resolve();
      decoded.then(done, done);
    };
    probe.onerror = done;
    probe.src = url;
  });
}

/**
 * Land a rotate on its cards as ONE visual change.
 *
 * A turned picture changes two things about its tile - the shape of the box the
 * justified layout packs, and the bitmap inside it - and they arrive from
 * different places: the orientation from `/pictures/{id}/metadata`, the URL and
 * its cache token from `POST /pictures/thumbnails` (the metadata endpoint
 * carries no thumbnail URL at all). Applying each as it arrives is what made a
 * rotate happen twice on screen: the cell flipped to portrait first, stretching
 * the old landscape bitmap into it, and only then did the new bitmap arrive and
 * the picture turn.
 *
 * So both reads happen first, the new bitmap is fetched AND decoded off-screen,
 * and only then is one write made to `allGridImages` - after which the shape and
 * the pixels change in the same frame. The visible cost is that the tile does
 * nothing for a moment, which is what the in-flight overlay is for.
 *
 * FIELDS ONLY: nothing is inserted, removed or reordered. A turned photo does
 * not move in the grid, which is why this can be safe inside an open lightbox
 * where a refetch would not be.
 *
 * @param {Array<number|string>} pictureIds - pictures the server actually turned.
 * @returns {Promise<void>} settles once the cards show the new picture.
 */
async function applyRotatedCards(pictureIds) {
  const ids = [
    ...new Set(
      (Array.isArray(pictureIds) ? pictureIds : [])
        .map((id) => getPictureId(id))
        .filter((id) => id !== null),
    ),
  ];
  if (!ids.length) return;
  lightboxRef.value?.forgetFilmstripThumbs?.(ids);

  let thumbData;
  let records;
  try {
    [thumbData, records] = await Promise.all([
      getThumbnails(ids),
      Promise.all(ids.map((id) => fetchImageInfo(id, { force: true }))),
    ]);
  } catch (e) {
    console.error(
      `applyRotatedCards: could not re-read pictures [${ids.join(", ")}]; ` +
        "their tiles keep the picture they last painted",
      e,
    );
    return;
  }

  // The patch each card will take, built before anything is written so the
  // write itself is one assignment.
  const patchById = new Map();
  ids.forEach((id, index) => {
    const record = thumbData?.[id];
    const info = records[index];
    const patch = {};
    if (info && !Array.isArray(info)) Object.assign(patch, info);
    if (record?.thumbnail) {
      patch.thumbnail = appendShareToken(
        record.thumbnail.startsWith("http")
          ? record.thumbnail
          : `${props.backendUrl}${record.thumbnail}`,
      );
    }
    if (record) {
      // Taken verbatim, null included: a rotate NULLs the stored dimensions to
      // re-queue the bitmap, and `displayedAspectRatio` then falls through to
      // the raw dimensions turned by the orientation - which is the shape the
      // regenerated bitmap will have, so the tile does not move again later.
      const width = Number(record.thumbnail_width);
      const height = Number(record.thumbnail_height);
      patch.thumbnail_width = width > 0 ? width : null;
      patch.thumbnail_height = height > 0 ? height : null;
      // The boxes live in a coordinate space the turn just redefined.
      patch.faces = Array.isArray(record.faces) ? record.faces : [];
      patch.detections = Array.isArray(record.detections)
        ? record.detections
        : [];
    }
    patchById.set(id, patch);
  });

  await Promise.all(
    [...patchById.values()].map((patch) => preloadBitmap(patch.thumbnail)),
  );

  const next = allGridImages.value.slice();
  let changed = false;
  for (let i = 0; i < next.length; i++) {
    const img = next[i];
    if (!img || img.id == null) continue;
    const patch = patchById.get(getPictureId(img.id));
    if (!patch) continue;
    next[i] = { ...img, ...patch, idx: img.idx ?? i };
    // The range is re-read on the next visit, so a later background sweep's
    // regenerated bitmap is picked up rather than masked by this write.
    invalidateThumbnailIndex(i);
    changed = true;
  }
  if (changed) allGridImages.value = next;
}

/**
 * One 90° step over a set of pictures, plus the refresh it owes.
 *
 * Mixed selections are the normal case and are handled by DOING the work that
 * can be done: the server splits its answer into rotated / unsupported /
 * skipped, and everything it left alone rides the receipt as a second sentence
 * rather than a notice of its own.
 *
 * @param {Array<number|string>} pictureIds - captured at gesture time.
 * @param {string} direction - `"cw"` or `"ccw"`.
 * @returns {Promise<void>}
 */
async function runRotate(pictureIds, direction) {
  markRotating(pictureIds, direction);
  const outcome = {
    rotated_picture_ids: [],
    unsupported_picture_ids: [],
    skipped_picture_ids: [],
  };
  // The cards land one request at a time, behind the requests themselves: a
  // card is a metadata read, and thousands at once would exhaust the sockets.
  let landing = Promise.resolve();
  let failure = null;
  // One selection remains one undo batch across request chunks.
  const batchId = newOperationBatchId();
  for (const chunk of requestChunks(pictureIds, ROTATE_MAX_IDS)) {
    try {
      const result = await rotatePictures(chunk, direction, batchId);
      for (const key of Object.keys(outcome)) {
        if (Array.isArray(result?.[key])) outcome[key].push(...result[key]);
      }
      const rotated = result?.rotated_picture_ids;
      landing = landing
        .then(() => applyRotatedCards(rotated))
        .finally(() => clearRotating(chunk));
    } catch (e) {
      console.error(
        `Rotate ${direction} failed for pictures [${chunk.join(", ")}]`,
        e,
      );
      failure = e;
      break;
    }
  }
  const turned = outcome.rotated_picture_ids.length;
  if (!failure || turned) {
    // The note is armed immediately before the refresh that narrates the
    // action, so the two arrive together.
    operationStore.noteNextReceipt(
      ROTATE_OP_TYPE,
      rotateSkipNote(outcome),
      batchId,
    );
    operationStore.refresh();
  }
  if (failure) {
    const what = turned
      ? `Rotated only ${turned.toLocaleString()} of ` +
        `${pictureIds.length.toLocaleString()} pictures.`
      : "Couldn't rotate those pictures.";
    noticeStore.error(`${what} ${errorDetail(failure)}`, {
      key: "rotate-pictures",
    });
  }
  try {
    await landing;
  } finally {
    clearRotating(pictureIds);
  }
}

/**
 * Take one rotate gesture over the selection, behind anything already running.
 *
 * @param {string} direction - `"cw"` or `"ccw"`.
 * @returns {Promise<void>} settles when THIS step has landed.
 */
function rotateSelectedPictures(direction) {
  // Snapshotted now, not when the turn comes up: the selection is the one the
  // user was looking at when they asked.
  const pictureIds = (
    Array.isArray(selectedImageIds.value) ? selectedImageIds.value : []
  ).slice();
  if (!pictureIds.length) return rotateQueue;
  rotateQueue = rotateQueue.then(() => runRotate(pictureIds, direction));
  return rotateQueue;
}

async function handleSetProjectForSelected(payload) {
  if (partialStackGroupingReason.value) {
    noticeStore.warning(partialStackGroupingReason.value, {
      key: "partial-stack-grouping",
    });
    return;
  }
  const explicitPictureIds = Array.isArray(payload?.pictureIds)
    ? payload.pictureIds
    : [];
  const basePictureIds = explicitPictureIds.length
    ? explicitPictureIds
    : selectedImageIds.value;
  const expandStacks = payload?.expandStacks !== false;
  const pictureIds = await resolveProjectSelectionPictureIds(
    basePictureIds,
    expandStacks,
  );
  if (!pictureIds.length) {
    return;
  }

  const nextProjectIdRaw = payload?.projectId ?? null;
  const nextProjectId =
    nextProjectIdRaw === null || nextProjectIdRaw === undefined
      ? null
      : Number(nextProjectIdRaw);
  if (nextProjectId !== null && !Number.isFinite(nextProjectId)) {
    noticeStore.error("That project is no longer available.", {
      key: "project-invalid",
    });
    return;
  }

  const action = String(payload?.action || "set").toLowerCase();

  try {
    if (action === "removed") {
      if (nextProjectId === null) {
        return;
      }
      await setPicturesProject(pictureIds, nextProjectId, {
        mode: "remove",
      });
    } else if (action === "added") {
      await setPicturesProject(pictureIds, nextProjectId, {
        mode: "add",
      });
    } else {
      await setPicturesProject(pictureIds, nextProjectId);
    }

    // Project membership only scopes the grid query in the project view:
    // useGridFetch appends `project_id` exclusively when projectViewMode is
    // "project" (_appendSelectionParams). In the global view (All Pictures and
    // every other non-project-scoped view) an assignment changes neither which
    // pictures match the query nor their sort position, and the card itself
    // renders no project data, so a refetch would only flicker the grid and
    // throw away scroll position and selection. Refetch only where membership
    // can actually move a picture into or out of the view. The sibling set path
    // (handleLightboxAddedToSet) and the sidebar drag-drop path
    // (App.handleImagesMoved) already scope their grid work the same way.
    if (isProjectScopedView.value) {
      if (lightboxOpen.value) {
        // A project change while the lightbox is open would replace
        // allGridImages, breaking the filmstrip. Defer the refetch until the
        // lightbox closes.
        pendingLightboxGridRefresh.value = true;
      } else {
        // Only arm the scroll-preserving flag when a fetch actually follows;
        // otherwise it leaks into the next unrelated fetch.
        preserveScrollOnNextFetch.value = true;
        await fetchAllGridImages({ force: true });
        updateVisibleThumbnails();
      }
    }
    emit("refresh-sidebar");
  } catch (err) {
    const message = errorDetail(err) || err?.message || String(err);
    noticeStore.error(`Couldn't update the project. ${message}`, {
      key: "project-update",
    });
  }
}

async function resolveProjectSelectionPictureIds(
  pictureIdsInput,
  expandStacks = true,
) {
  const selectedIds = (Array.isArray(pictureIdsInput) ? pictureIdsInput : [])
    .map((id) => Number(id))
    .filter((id) => Number.isFinite(id) && id > 0);
  if (!selectedIds.length) {
    return [];
  }

  const resolved = new Set(selectedIds);
  const fetchedById = new Map(
    (Array.isArray(lastFetchedGridImages.value)
      ? lastFetchedGridImages.value
      : []
    )
      .filter((img) => img && img.id != null)
      .map((img) => [String(img.id), img]),
  );

  const stacksToExpand = new Map();
  if (!expandStacks) {
    return Array.from(resolved).sort((a, b) => a - b);
  }

  for (const pictureId of selectedIds) {
    const fetchedImg = fetchedById.get(String(pictureId));
    if (!fetchedImg) {
      continue;
    }
    const stackId = getPictureStackId(fetchedImg);
    const stackCount = getStackBadgeCount(fetchedImg);
    if (!stackId || !Number.isFinite(stackCount) || stackCount <= 1) {
      continue;
    }
    if (!stacksToExpand.has(stackId)) {
      stacksToExpand.set(stackId, stackCount);
    }
  }

  for (const [stackId, stackCount] of stacksToExpand.entries()) {
    await ensureStackMembersLoaded(stackId, stackCount);
    const loaded = expandedStackMembers.value.get(stackId);
    const loadedImages = Array.isArray(loaded?.images) ? loaded.images : [];
    const fallbackImages = getLocalStackMembers(stackId);
    const source = loadedImages.length ? loadedImages : fallbackImages;
    for (const img of source) {
      const id = Number(img?.id);
      if (Number.isFinite(id) && id > 0) {
        resolved.add(id);
      }
    }
  }

  return Array.from(resolved).sort((a, b) => a - b);
}

// ============================================================
// SELECTION BAR + SCRAPHEAP
// ============================================================
const isScrapheapView = computed(() => {
  const scrapheapId = String(
    SCRAPHEAP_PICTURES_ID || "SCRAPHEAP",
  ).toUpperCase();
  const selected = String(selectionStore.selectedCharacter || "").toUpperCase();
  return selected === scrapheapId;
});

// ── Inbox ───────────────────────────────────────────────────────────────────
// The grid narrowed to what was added within the chosen period and has no
// person and no set (`/inbox`). Filing a picture takes it out, as in the
// Unassigned view; an unfiled one ages out of the period on its own.
const inboxStore = useInboxStore();
const isInboxView = computed(() =>
  Boolean(selectionStore.selectedFolderFilter?.inbox),
);

// ── Scrapheap auto-empty policy ─────────────────────────────────────────────
// Two separate things, deliberately not conflated:
//   * the retention WINDOW - a server setting, shared via the store, shown in
//     the scrapheap header so the policy is visible where the actions are;
//   * each picture's purge DATE - `purge_at`, stamped by the server, which
//     already accounts for the grace period applied when the window is
//     shortened. The grid only formats the distance to it and never re-derives
//     a purge date from the window.
// An exempt picture carries `auto_purge_exempt: true`, a null `purge_at`, and
// an `auto_purge_exempt_reason` naming WHY - "protected" (a reference-folder
// original) or "locked" (frozen by a locked set). The two get different badges
// because only the second is something the user can change (unlock the set).
// The descriptor itself is built by `buildPurgeBadge` in utils/retention.js so
// the three states are unit-testable without a grid.
const scrapheapRetentionLabel = computed(() =>
  isScrapheapView.value && scrapheapRetentionStore.loaded
    ? scrapheapRetentionStore.label
    : "",
);

// Captured on entry to the scrapheap view so every tile counts down from one
// instant and no two labels can disagree within a render.
const purgeNowMs = ref(Date.now());

watch(
  isScrapheapView,
  (isScrapheap) => {
    if (!isScrapheap) return;
    purgeNowMs.value = Date.now();
    scrapheapRetentionStore.fetchRetention();
  },
  { immediate: true },
);

/**
 * Auto-purge badge state for the pictures in the current render window, keyed
 * by picture id. Built once per window rather than per cell so a large virtual
 * grid does not re-derive it for every tile on every render.
 * @returns {Map<number|string, {kind: string, icon: string, label: string, title: string}>}
 */
const scrapheapPurgeBadges = computed(() => {
  const badges = new Map();
  if (!isScrapheapView.value) return badges;
  // Nothing is on a clock when auto-empty is off, so neither a countdown nor a
  // "won't auto-delete" badge means anything - the header already states the
  // policy. Also suppressed until the policy is known, so the badges can't
  // appear and then vanish once the fetch lands.
  if (!scrapheapRetentionStore.loaded || scrapheapRetentionStore.isNever) {
    return badges;
  }
  const now = purgeNowMs.value;
  const dateFormat =
    typeof userPrefsStore.dateFormat === "string"
      ? userPrefsStore.dateFormat
      : "locale";
  const formatDate = (iso) => formatUserDate(iso, dateFormat);
  for (const img of gridImagesToRender.value || []) {
    if (!img || img.id == null) continue;
    const badge = buildPurgeBadge(img, { now, formatDate });
    if (badge) badges.set(img.id, badge);
  }
  return badges;
});

/**
 * Badge descriptor for one tile, or `undefined` outside the scrapheap view.
 * @param {Object} img - grid picture.
 */
function getScrapheapPurgeBadge(img) {
  return img && img.id != null
    ? scrapheapPurgeBadges.value.get(img.id)
    : undefined;
}

const selectedMediaSupport = computed(() => {
  const ids = Array.isArray(selectedImageIds.value)
    ? selectedImageIds.value
    : [];
  if (!ids.length) {
    return { hasImages: false, hasVideos: false };
  }

  const imageById = gridCardById.value;

  let hasImages = false;
  let hasVideos = false;
  for (const id of ids) {
    const img = imageById.get(String(id));
    if (!img) {
      hasImages = true;
      continue;
    }
    if (isVideo(img)) {
      hasVideos = true;
    } else {
      hasImages = true;
    }
  }

  return { hasImages, hasVideos };
});

// The selection's picture records, in selection order, for the gates that need
// to look at the files rather than only count them.
function selectedPictureRecords() {
  return cardsByIds(selectedImageIds.value);
}

// The same records, cached, for the selection bar's Favourite label.
const selectedPictures = computed(() => selectedPictureRecords());

// Why the context menu's rotate items are greyed, or null while at least one
// selected picture can be rotated in place.
const selectionRotateBlockReason = computed(() =>
  buildRotateBlockReason(selectedPictureRecords()),
);

// Why Compare is greyed in both menus, or null for exactly two pictures.
const selectionCompareBlockReason = computed(() =>
  compareBlockReason(selectedPictureRecords()),
);

/** The grid's *Compare*, as the lightbox reads it: `{beforeId, afterId}`. */
const lightboxCompareRequest = ref(null);

/**
 * "Compare", from either grid menu: the lightbox on the second picture with
 * the first laid over it, cut at the slider.
 */
function compareSelection() {
  const pictures = selectedPictureRecords();
  if (compareBlockReason(pictures)) return;
  const [before, after] = pictures;
  lightboxCompareRequest.value = { beforeId: before.id, afterId: after.id };
  openLightbox({ id: after.id }, { docked: true });
}

// "Start a cluster from these…": the person whose view this is, by name.
const seedPerson = computed(() => {
  const id = seedPersonId(selectionStore.selectedCharacter);
  if (id == null) return null;
  const row = useEntityListsStore().characters.find((c) => Number(c.id) === id);
  return { id, name: row?.name || "This person" };
});
const seedClusterReason = computed(() =>
  seedClusterBlockReason({
    personId: seedPerson.value?.id ?? null,
    readOnly: isReadOnly.value,
    count: selectedImageIds.value.length,
  }),
);

/** Open the person's face clusters, seeded from the selected pictures. */
function startClusterFromSelection() {
  if (seedClusterReason.value) return;
  const active = document.activeElement;
  const grid = gridContainer.value;
  emit("face-clusters", {
    ...seedPerson.value,
    seeds: [...selectedImageIds.value],
    // Overlays drop focus to <body> unless told where to go back to. From the
    // context menu focus is already on <body>: back to the grid's tab stop.
    returnFocusTo: grid?.contains(active)
      ? active
      : (grid?.querySelector('[tabindex="0"]') ?? null),
  });
}

const scrapheapEmptying = ref(false);
const showSelectionBar = computed(() => {
  return selectedImageIds.value.length > 0 || selectedFaceIds.value.length > 0;
});

// ── The grid action pill's search half ──────────────────────────────────────
const searchResultsActive = computed(
  () =>
    Boolean(searchStore.searchQuery && searchStore.searchQuery.length > 0) ||
    reverseImageSearchPictureIds.value.length > 0 ||
    Boolean(faceLikenessSearchFaceId.value) ||
    Boolean(faceSearchCharacter.value) ||
    Boolean(setSuggestSet.value),
);

/**
 * The status sentence, split into the numeral and the rest so the pill can give
 * the count its own weight without regex-splitting a string that may contain
 * the user's query.
 *
 * The scope is folded into the sentence rather than standing beside it as a
 * separate "Searched X only" note, and the QUERY is named: nothing else on
 * screen says what was searched once the toolbar popover closes, which made
 * recall the only way back to it.
 */
const searchStatus = computed(() => {
  const total = allGridImages.value.length;

  // Just "N matches" for a suggestion search. The person or set is named
  // twice over already, on the Assign button and by the sidebar row the search
  // was armed from, and this label sat in front of the two sliders and a
  // bulk-write button in a pill that has to fit them all without wrapping.
  const suggested = faceSearchCharacter.value
    ? faceSearchMatches.value
    : setSuggestSet.value
      ? setSuggestMatches.value
      : null;
  if (suggested) {
    const n = suggested.length;
    return { count: n, label: n === 1 ? "match" : "matches" };
  }
  const query = (searchStore.searchQuery || "").trim();
  const forQuery = query ? ` for "${query}"` : "";
  // A failed fetch left nothing to count, so "No matches" or "0 similar faces"
  // would describe results nobody has seen. The empty-state card gives the
  // reason and the retry; the pill only says the search did not run.
  if (total === 0 && imagesError.value) {
    return { count: null, label: `Couldn't search${forQuery}` };
  }
  if (faceLikenessSearchFaceId.value) {
    return { count: total, label: "similar faces" };
  }
  if (reverseImageSearchPictureIds.value.length > 1) {
    return {
      count: total,
      label: `matches for ${reverseImageSearchPictureIds.value.length} pictures`,
    };
  }
  if (reverseImageSearchPictureIds.value.length) {
    return { count: total, label: "matches for this picture" };
  }

  const scope = selectionStore.isAllPicturesActive
    ? ""
    : ` in ${props.activeCategoryLabel}`;
  const noun = searchStore.textMatchesOnly ? "matches in text" : "matches";
  if (total === 0) {
    return { count: null, label: `No ${noun}${forQuery}${scope}` };
  }
  return { count: total, label: `${noun}${forQuery}${scope}` };
});

/**
 * How many of the current text search's results matched text in the picture.
 * Zero outside a text search, which is what keeps the pill's switch away.
 */
const textMatchCount = computed(() => {
  const query = (searchStore.searchQuery || "").trim();
  const cached = textSearchResults.value;
  if (!query || cached?.query !== query) return 0;
  return cached.rows.filter((row) => row?.text_match === true).length;
});

/** The result pill's All / In text switch: re-cut the rows already fetched. */
function handleTextMatchesOnly(value) {
  searchStore.textMatchesOnly = value === true;
  fetchAllGridImages({ textMatchRecut: true }).then(() =>
    updateVisibleThumbnails(),
  );
}

/**
 * Focus rescue. GridActionPill raises this when the half holding focus is about
 * to unmount and there is no sibling half to take it: without somewhere to go,
 * focus falls to <body> and a keyboard user drops out of the tab order (WCAG
 * 2.4.3). The scroll wrapper is the grid's own focus home.
 */
function restoreGridFocus() {
  const el = scrollWrapper.value;
  if (!el) return;
  if (!el.hasAttribute("tabindex")) el.setAttribute("tabindex", "-1");
  el.focus({ preventScroll: true });
}
// Grouping (project/set/character) membership is stack-atomic: it can only be
// changed for a WHOLE stack at once - a collapsed stack tile (which represents
// the whole stack) or every member of an expanded stack selected. Changing a
// strict subset of a stack's members is refused; the user must unstack first.
const PARTIAL_STACK_GROUPING_MESSAGE =
  "Unstack first to change the project, set or character of individual stack pictures.";

const partialStackGroupingReason = computed(() => {
  const ids = (selectedImageIds.value || [])
    .map((id) => Number(id))
    .filter((id) => Number.isFinite(id) && id > 0);
  if (!ids.length) return null;
  const idSet = new Set(ids);
  const byId = gridCardById.value;

  // Which stacks does the selection touch? (Members share stack_id even when
  // expanded - only the collapsed leader tile carries a >1 stack_count, so we
  // must group by stack_id, not by per-tile count.)
  const stackIds = new Set();
  for (const id of ids) {
    const img = byId.get(String(id));
    if (!img) continue;
    const stackId = getPictureStackId(img);
    if (stackId) stackIds.add(stackId);
  }

  for (const stackId of stackIds) {
    // A collapsed stack tile represents the whole stack → allowed.
    if (!expandedStackIds.value.has(stackId)) continue;
    // An expanded stack is whole-stack only when every rendered member is
    // selected.
    const memberIds = (gridCardsByStackId.value.get(stackId) || []).map(
      (img) => Number(img.id),
    );
    const allSelected =
      memberIds.length > 0 && memberIds.every((mid) => idSet.has(mid));
    if (!allSelected) return PARTIAL_STACK_GROUPING_MESSAGE;
  }
  return null;
});

// Lock reason for the current selection: non-null when at least one selected
// picture is frozen by a locked set. The label-data mutations in the context
// menu (tag, auto-tag, description, delete) would 423 for the whole batch, so we
// disable them and surface this as the tooltip. Naming the count + set(s) tells
// the user exactly why and how to unlock. A single locked picture is enough.
const selectionLockReason = computed(() => {
  const ids = (selectedImageIds.value || [])
    .map((id) => Number(id))
    .filter((id) => Number.isFinite(id) && id > 0);
  if (!ids.length) return null;
  const lockedIds = ids.filter((id) => lockedSetsStore.isLocked(id));
  if (!lockedIds.length) return null;
  const names = new Set();
  for (const id of lockedIds) {
    for (const name of lockedSetsStore.lockedSetNames(id)) names.add(name);
  }
  const joined = [...names].join(", ");
  const noun = lockedIds.length === 1 ? "picture is" : "pictures are";
  return (
    `Locked - ${lockedIds.length} selected ${noun} in the locked set ` +
    `'${joined}'. Unlock the set to edit: right-click it in the sidebar and ` +
    `choose Unlock.`
  );
});

// ── Keep cover only ─────────────────────────────────────────────────────────
// The action's unit is the STACK: a selection names stacks, each collapses to
// its own cover, and loose pictures in a mixed selection are ignored. That is
// only honest because the menu label counts stacks, which is what these two
// computeds feed. See docs/design/keep-cover-only.md.

// Both computations are pure and live in `utils/keepCoverOnly.js`, where they
// are unit-tested without a mounted grid; the whole-stack locked refusal in
// particular is a rule that has to hold, not a rule that has to render.
// The grid's cards grouped by stack id, in grid order. Like gridCardById it
// rebuilds only when the grid does, so the selection computeds below can find a
// stack's members without walking every card on each click (#3336).
const gridCardsByStackId = computed(() =>
  groupCardsByStackId(allGridImages.value),
);

// The helper only reads the selected cards and their stacks' members, so it is
// handed just those rather than the whole grid. Each stack's members go in
// first, so they keep their grid order.
const keepCoverOnlyStacks = computed(() => {
  const selected = selectedPictures.value;
  const images = new Set();
  const seenStacks = new Set();
  for (const img of selected) {
    const stackId = getPictureStackId(img);
    if (!stackId || seenStacks.has(stackId)) continue;
    seenStacks.add(stackId);
    for (const member of gridCardsByStackId.value.get(stackId) || []) {
      images.add(member);
    }
  }
  for (const img of selected) images.add(img);
  return selectedKeepCoverOnlyStacks({
    selectedIds: selectedImageIds.value,
    images: [...images],
  });
});

const keepCoverOnlyStackCount = computed(
  () => keepCoverOnlyStacks.value.length,
);

const keepCoverOnlyLockReason = computed(() =>
  buildKeepCoverOnlyLockReason({
    stacks: keepCoverOnlyStacks.value,
    isLocked: (id) => lockedSetsStore.isLocked(id),
    lockedSetNames: (id) => lockedSetsStore.lockedSetNames(id),
  }),
);

// ── Edit stack ▸ ─────────────────────────────────────────────────────────────
// What the selection is as far as stacks go, for the Edit stack submenu in the
// picture menu and the selection pill (see EditStackMenu's `target`).
const stackEdit = computed(() => {
  const stackIds = selectedMultipleStackIds.value;
  if (!stackIds.length) return null;
  const stackId = selectedStackId.value;
  if (!stackId) return { kind: "stacks", stacks: stackIds.length };
  const ids = selectedImageIds.value;
  const first = gridCardById.value.get(String(ids[0]));
  if (!expandedStackIds.value.has(stackId)) {
    return { kind: "collapsed", count: getStackBadgeCount(first) };
  }
  const place = getOpenStackPlace(first);
  if (ids.length === 1 && place) {
    return { kind: "member", count: place.count, position: place.position };
  }
  return {
    kind: "members",
    count: place?.count ?? getStackBadgeCount(first),
    selected: ids.length,
  };
});

function moveSelectedStackMember(where) {
  if (isReadOnly.value || selectedImageIds.value.length !== 1) return;
  moveStackMember(selectedImageIds.value[0], where);
}

function openSelectedStack() {
  const id = selectedImageIds.value[0];
  const img = rawRows(allGridImages.value).find(
    (item) => item?.id != null && String(item.id) === String(id),
  );
  if (img && !isStackExpandedForImage(img)) void toggleStackExpand(img);
}

// The lightbox picture's own place in its stack, which the lightbox works out
// from its filmstrip (it may differ from what the grid has open).
const lightboxCtxStackEdit = computed(() => {
  const place = lightboxCtxImage.value?.stackPlace;
  if (!place || place.count < 2) return null;
  return { kind: "member", count: place.count, position: place.position };
});

function moveLightboxStackMember(where) {
  if (isReadOnly.value) return;
  void lightboxRef.value?.moveStackMember?.(
    lightboxCtxImage.value?.id,
    where,
  );
}

const selectedExpandedCount = computed(() => {
  const selectedSet = new Set(selectedPictureIds());
  const isFullVisibleSelection =
    gridPictureIdCount.value > 0 &&
    selectedSet.size === gridPictureIdCount.value &&
    [...selectedSet].every((id) => gridCardById.value.has(String(id)));

  const isTopCategorySelection = [
    String(ALL_PICTURES_ID),
    String(UNASSIGNED_PICTURES_ID),
  ].includes(String(selectionStore.selectedCharacter ?? ""));

  const isSetCategorySelection =
    selectionStore.selectedSet !== null &&
    selectionStore.selectedSet !== undefined &&
    String(selectionStore.selectedSet) !== "";

  const supportsAuthoritativeCategoryCount =
    isTopCategorySelection || isSetCategorySelection;

  const hasNoAdditionalFilters =
    !(searchStore.searchQuery || "").trim() &&
    filterStore.mediaTypeFilter === "all" &&
    (filterStore.comfyuiModelFilter || []).length === 0 &&
    (filterStore.comfyuiLoraFilter || []).length === 0 &&
    filterStore.minScoreFilter == null &&
    filterStore.maxScoreFilter == null &&
    !filterStore.unscoredOnlyFilter &&
    !filterStore.favouriteOnlyFilter &&
    (filterStore.colourFilter || []).length === 0 &&
    !filterStore.dateFromFilter &&
    !filterStore.dateToFilter &&
    filterStore.smartScoreBucketFilter == null &&
    filterStore.resolutionBucketFilter == null;

  // Keep the info count aligned with sidebar summary for full category selections.
  if (
    isFullVisibleSelection &&
    supportsAuthoritativeCategoryCount &&
    hasNoAdditionalFilters &&
    totalCurrentCategoryCount.value > 0
  ) {
    return totalCurrentCategoryCount.value;
  }

  const seenStacks = new Set();
  let total = 0;
  for (const id of selectedSet) {
    const img = gridCardById.value.get(String(id));
    if (!img) continue;
    const stackId = getPictureStackId(img);
    const stackCount = Number(img.stack_count ?? img.stackCount ?? 0);
    if (stackId != null && stackCount > 1) {
      if (seenStacks.has(stackId)) continue;
      seenStacks.add(stackId);
      total += stackCount;
      continue;
    }
    total += 1;
  }
  return total;
});

// What the Scrapheap button will take, counted the way deleteSelected resolves
// the selection: a collapsed stack whole, any other tile alone. In the
// Scrapheap the purge takes the selection as it is.
const selectedDeleteCount = computed(() => {
  const ids = selectedImageIds.value;
  if (isScrapheapView.value) return ids.length;
  const seenStacks = new Set();
  let total = 0;
  for (const id of ids) {
    const img = gridCardById.value.get(String(id));
    if (!deleteTakesWholeStack(img)) {
      total += 1;
      continue;
    }
    const stackId = getPictureStackId(img);
    if (seenStacks.has(stackId)) continue;
    seenStacks.add(stackId);
    total += Math.max(1, getStackBadgeCount(img));
  }
  return total;
});

// What Export will write for the selection, both ways (countExportPictures):
// the pill names it before the Export panel opens. By id or by the view's query,
// as `exportPictureParams` sends them.
const selectedExportCount = computed(() =>
  countExportPictures(
    selectedPictures.value,
    searchStore.textMatchesOnly || !selectionExportsView(),
  ),
);
// How many distinct picture ids the grid holds, cached with the grid.
const gridPictureIdCount = computed(() => {
  let count = 0;
  for (const id of gridCardById.value.keys()) {
    const n = Number(id);
    if (Number.isFinite(n) && n > 0) count += 1;
  }
  return count;
});
const showScrapheapBar = computed(() => {
  return isScrapheapView.value;
});
const SCRAPHEAP_BAR_HEIGHT_PX = 30;
// The filter strip sits under the toolbar while any filter is on, and what
// hangs off --selbar-height moves down by its height.
const isAllPicturesFilterView = computed(
  () => String(selectionStore.selectedCharacter) === String(ALL_PICTURES_ID),
);
const activeFilterChips = computed(() =>
  filterChips(filterStore, { allPicturesView: isAllPicturesFilterView.value }),
);
const filterStripVisible = computed(() => activeFilterChips.value.length > 0);
// Esc's last rung: what the strip's Clear all does, chip by chip.
function clearFilters() {
  for (const chip of activeFilterChips.value) chip.remove();
}
const wrapperStyle = computed(() => ({
  position: "relative",
  height: "100%",
  "--filter-strip-h": filterStripVisible.value
    ? "var(--toolbar-height)"
    : "0px",
  // The grid body starts below an import's arriving tiles (#2512).
  "--arriving-h": `${arrivingHeight.value}px`,
}));
const gridBodyTop = computed(() =>
  showScrapheapBar.value
    ? `var(--selbar-height, 48px) + var(--filter-strip-h, 0px) + ${SCRAPHEAP_BAR_HEIGHT_PX}px`
    : "var(--selbar-height, 48px) + var(--filter-strip-h, 0px)",
);
const scrollWrapperStyle = computed(() => ({
  position: "absolute",
  top: `calc(${gridBodyTop.value} + ${arrivingHeight.value}px)`,
  left: "0",
  right: "0",
  bottom: "0",
}));
const arrivingWrapperStyle = computed(() => ({
  position: "absolute",
  top: `calc(${gridBodyTop.value})`,
  left: "0",
  right: "0",
}));
const scrapheapEmptyDisabled = computed(() => {
  return (
    scrapheapEmptying.value ||
    imagesLoading.value ||
    filteredGridCount.value === 0
  );
});
const scrapheapRestoring = ref(false);
const scrapheapRestoreDisabled = computed(() => {
  return (
    scrapheapRestoring.value ||
    imagesLoading.value ||
    filteredGridCount.value === 0
  );
});

// After a permanent purge the backend reports which snapshots still hold the
// deleted pictures' metadata (the archives are not scrubbed). Surface that so
// the user can delete those snapshots if the deletion was for privacy.
const snapshotsWithDeleted = ref([]);
const snapshotsWithDeletedOpen = ref(false);

// ── Delete-forever confirm (Scrapheap DAM 1.1) ────────────────────────────────
// The tokenized destructive confirm that replaces the native window.confirm on
// the two scrapheap purge paths. Its counts and the exact on-disk paths of the
// protected reference-folder ORIGINALS come from an AUTHORITATIVE server preview
// (POST /pictures/scrapheap/delete-preview) - NOT from the virtualized grid /
// grid_lite payload, which could omit protected originals outside the loaded
// window and undercount. When protected originals are present the dialog runs a
// three-way, type-to-confirm flow (delete all incl. protected / delete
// unprotected only / cancel). Data-safety critical: if the preview can't be
// loaded we fail SAFE and never open the destructive confirm.
const deleteForeverOpen = ref(false);
const deleteForeverBusy = ref(false); // DELETE request in flight
const deleteForeverLoading = ref(false); // preview request in flight
const deleteForeverTotalCount = ref(0);
const deleteForeverProtectedCount = ref(0);
const deleteForeverUnprotectedCount = ref(0);
const deleteForeverProtectedPaths = ref([]);
// Pictures a locked set freezes. Destroyed by NEITHER delete-forever action, so
// the dialog states it up front. Defensive: a server that has not shipped
// `locked_count` yet yields 0, i.e. the pre-existing copy, unchanged.
const deleteForeverLockedCount = ref(0);
const deleteForeverMode = ref("selection"); // "selection" | "all"
const deleteForeverIds = ref([]);
// True when the pending purge was scoped to an explicit id list by the lightbox
// context menu, so runScrapheapSelectionPurge must not mutate the grid selection.
const deleteForeverScoped = ref(false);
// Single-use confirmation minted by the delete preview for exactly this
// selection. The server refuses the purge without it, so it is cleared on every
// new preview and after every attempt - a stale one must never be replayed.
const deleteForeverConfirmToken = ref("");

function openDeleteForeverForSelection(ids, scoped = false) {
  deleteForeverMode.value = "selection";
  deleteForeverScoped.value = scoped;
  deleteForeverIds.value = ids.slice();
  loadDeletePreview(ids.slice());
}

function openDeleteForeverForAll() {
  deleteForeverMode.value = "all";
  deleteForeverScoped.value = false;
  deleteForeverIds.value = [];
  loadDeletePreview(null);
}

/**
 * Fetch the authoritative deletion preview (counts + the FULL protected-original
 * path list) and open the confirm. `ids` = selected ids, or null for empty-all.
 * Fails SAFE: on any error the destructive confirm is NOT opened.
 */
async function loadDeletePreview(ids) {
  if (deleteForeverLoading.value) return;
  deleteForeverLoading.value = true;
  deleteForeverConfirmToken.value = "";
  try {
    const d =
      (await previewScrapheapDelete(ids ?? null)) ?? {};
    deleteForeverConfirmToken.value = String(d.confirm_token ?? "");
    deleteForeverTotalCount.value = Number(d.total_count) || 0;
    deleteForeverProtectedCount.value = Number(d.protected_count) || 0;
    deleteForeverUnprotectedCount.value = Number(d.unprotected_count) || 0;
    deleteForeverProtectedPaths.value = Array.isArray(d.protected)
      ? d.protected.map((p) => p?.file_path).filter(Boolean)
      : [];
    deleteForeverLockedCount.value = Number(d.locked_count) || 0;
    if (deleteForeverTotalCount.value === 0) {
      // Nothing to delete (e.g. the scrapheap was emptied concurrently).
      return;
    }
    if (
      deleteForeverLockedCount.value > 0 &&
      deleteForeverProtectedCount.value === 0 &&
      deleteForeverUnprotectedCount.value === 0
    ) {
      // Nothing in either destroyable bucket: every targeted picture is frozen
      // by a lock, so both actions would be no-ops. Read straight off the
      // server's disjoint classification rather than inferring it from
      // `total_count`, so the UI can't disagree with the sweep about what
      // survives. Explain instead of opening a destructive confirm.
      showLockedDeleteNotice(
        buildLockedDeleteMessage({
          lockedCount: deleteForeverLockedCount.value,
          deletedCount: 0,
        }),
      );
      return;
    }
    deleteForeverOpen.value = true;
  } catch (err) {
    console.error("Failed to load scrapheap delete preview", err);
    // Fail SAFE: the destructive confirm is never opened on an unverified
    // basis, and the user is told why rather than seeing nothing happen.
    noticeStore.error(
      "Couldn't check which files would be destroyed, so nothing was deleted.",
      { key: "scrapheap-delete-preview" },
    );
  } finally {
    deleteForeverLoading.value = false;
  }
}

function cancelDeleteForever() {
  deleteForeverConfirmToken.value = "";
  deleteForeverOpen.value = false;
}

// payload: { includeProtected: boolean } from DeleteForeverDialog.
async function confirmDeleteForever(payload) {
  const includeProtected = Boolean(payload?.includeProtected);
  if (deleteForeverMode.value === "all") {
    await runEmptyScrapheap(includeProtected);
  } else {
    await runScrapheapSelectionPurge(deleteForeverIds.value, includeProtected);
  }
}

async function runScrapheapSelectionPurge(idsToRemove, includeProtected) {
  if (!idsToRemove || !idsToRemove.length) {
    deleteForeverOpen.value = false;
    return;
  }
  deleteForeverBusy.value = true;
  try {
    const resp = await purgeScrapheap({
      pictureIds: idsToRemove,
      includeProtected,
      confirmToken: deleteForeverConfirmToken.value,
    });
    // Nothing to undo once its pictures may be gone, and red would wait for it.
    operationStore.dismissReceipt();
    // Locked pictures survive a purge too, and this endpoint reports them under
    // the same `skipped_locked` name as the bulk soft-delete. Same rule as
    // there: never drop a tile the server kept.
    const skippedLocked = new Set(
      (Array.isArray(resp?.data?.skipped_locked)
        ? resp.data.skipped_locked
        : []
      ).map(String),
    );
    if (includeProtected) {
      removeImagesById(
        idsToRemove.filter((id) => !skippedLocked.has(String(id))),
      );
    } else {
      // The protected originals in the selection are intentionally kept - refetch
      // so the grid reflects exactly what the server removed.
      preserveScrollOnNextFetch.value = true;
      debouncedFetchAllGridImages();
    }
    // Grid path only: keep the frozen pictures selected so the user can retry
    // after unlocking. The lightbox-scoped path leaves the grid selection alone.
    if (!deleteForeverScoped.value) {
      selectedImageIds.value = selectedImageIds.value.filter((id) =>
        skippedLocked.has(String(id)),
      );
      const stillSelected = new Set(selectedImageIds.value.map(String));
      if (!stillSelected.has(String(lastSelectedImageId.value))) {
        lastSelectedImageId.value = null;
      }
    }
    if (deleteForeverScoped.value) {
      // The lightbox's one picture. Kept when it is a protected original the
      // confirm chose to spare, or a locked one.
      const kept = !includeProtected && deleteForeverProtectedCount.value > 0;
      leaveDeletedLightboxPictures(
        kept ? [] : idsToRemove.filter((id) => !skippedLocked.has(String(id))),
      );
    }
    updateVisibleThumbnails();
    emit("refresh-sidebar");
    showSnapshotsWithDeleted(resp);
    showLockedDeleteNotice(
      buildLockedDeleteMessage({
        lockedCount: skippedLocked.size,
        // Counted from the server's own report, not from what we asked for.
        deletedCount: idsToRemove.length - skippedLocked.size,
      }),
    );
  } catch (err) {
    console.error("Scrapheap purge failed", err);
    // A failed purge can still have destroyed rows, so the counts are re-read.
    emit("refresh-sidebar");
    noticeStore.error(`Couldn't delete those pictures. ${errorDetail(err)}`, {
      key: "scrapheap-purge",
    });
  } finally {
    // The server spends the confirmation on the first attempt, so a retry must
    // go back through the preview rather than replaying a dead token.
    deleteForeverConfirmToken.value = "";
    deleteForeverBusy.value = false;
    deleteForeverOpen.value = false;
  }
}

function showSnapshotsWithDeleted(response) {
  if (userPrefsStore.hidePurgeSnapshotWarning) return;
  const snaps = response?.data?.snapshots_with_deleted;
  if (Array.isArray(snaps) && snaps.length) {
    snapshotsWithDeleted.value = snaps;
    snapshotsWithDeletedOpen.value = true;
  }
}

// Only re-entrancy blocks this. It must NOT be gated on `scrapheapEmptyDisabled`:
// that computed exists for the placeholder button's `:disabled` state, and its
// `imagesLoading || filteredGridCount === 0` terms describe the loaded grid, not
// the heap. The sidebar context menu navigates here and asks for the confirm in
// the same gesture, so it always arrives while the view-switch fetch is still in
// flight and the grid has just been reset - the request was silently dropped and
// the menu item looked like it only navigated. What is actually in the heap is
// decided one step later by the AUTHORITATIVE server preview, which counts the
// whole heap (the grid can undercount) and declines to open the dialog when
// there is nothing to delete.
function confirmEmptyScrapheap() {
  if (scrapheapEmptying.value) return;
  // Route through the tokenized Delete-forever confirm (names any reference-folder
  // originals being destroyed); the purge runs on @confirm.
  openDeleteForeverForAll();
}

async function runEmptyScrapheap(includeProtected) {
  // Re-entrancy only. The user has typed the confirm and we hold a single-use
  // server token for exactly this purge; the grid's load state must not veto it,
  // or a refetch that lands while the dialog is open would swallow a confirmed
  // deletion. The server re-validates the token and the scope.
  if (scrapheapEmptying.value) return;
  scrapheapEmptying.value = true;
  deleteForeverBusy.value = true;
  try {
    const resp = await purgeScrapheap({
      includeProtected,
      confirmToken: deleteForeverConfirmToken.value,
    });
    operationStore.dismissReceipt();
    // Refetch without clearing: what the purge kept (locked pictures,
    // protected originals) stays on screen, and the scroll position holds.
    selectedImageIds.value = [];
    selectedFaceIds.value = [];
    lastSelectedImageId.value = null;
    emit("refresh-sidebar");
    preserveScrollOnNextFetch.value = true;
    fetchAllGridImages().then(() => {
      updateVisibleThumbnails();
    });
    // The fetch read the flag on entry; left set, the next view change would
    // keep this scroll position too.
    preserveScrollOnNextFetch.value = false;
    showSnapshotsWithDeleted(resp);
  } catch (e) {
    console.error("Failed to empty the scrapheap", e);
    // A failed purge can still have destroyed rows, so the counts are re-read.
    emit("refresh-sidebar");
    noticeStore.error(`Couldn't empty the scrapheap. ${errorDetail(e)}`, {
      key: "scrapheap-empty",
    });
  } finally {
    // Spent server-side on the first attempt; a retry re-runs the preview.
    deleteForeverConfirmToken.value = "";
    scrapheapEmptying.value = false;
    deleteForeverBusy.value = false;
    deleteForeverOpen.value = false;
  }
}

async function confirmRestoreScrapheap() {
  if (scrapheapRestoreDisabled.value) return;
  const confirmed = confirm(
    "Restore all scrapheap pictures? This will make them visible again.",
  );
  if (!confirmed) return;
  scrapheapRestoring.value = true;
  try {
    await restoreScrapheap(undefined);
  } catch (e) {
    console.error("Failed to restore the scrapheap", e);
    noticeStore.error(`Couldn't restore the scrapheap. ${errorDetail(e)}`, {
      key: "scrapheap-restore-all",
    });
    return;
  } finally {
    scrapheapRestoring.value = false;
  }
  // The pictures are restored from here on: a fault in the grid's own update
  // must not report the restore as failed.
  try {
    allGridImages.value = [];
    selectedImageIds.value = [];
    selectedFaceIds.value = [];
    lastSelectedImageId.value = null;
    updateVisibleThumbnails();
    emit("refresh-sidebar");
    fetchAllGridImages().then(() => {
      updateVisibleThumbnails();
    });
  } catch (e) {
    console.error("The grid did not update after restoring the scrapheap", e);
    noticeStore.warning(RESTORED_BUT_GRID_STALE, {
      key: "scrapheap-restore-all",
    });
  }
}

// A reference tile's folder button and Show in folder in both context menus.
// The reasons match the rail's Show in folder: 403 is a page opened from
// another machine, 404 a file gone since it was imported.
async function showPictureInFolder(picId) {
  try {
    await openPictureLocation(picId);
  } catch (err) {
    const status = err?.response?.status;
    console.warn(`Failed to open the location of picture ${picId}`, err);
    noticeStore.warning(
      status === 403
        ? "A file manager opens on the machine running PixlStash, so this only works when you are sitting at it."
        : status === 404
          ? "That file is not where PixlStash last saw it."
          : "Couldn't open that folder - the machine running PixlStash has no desktop file manager.",
      { key: "open-location" },
    );
  }
}

// Open with ▸ (both context menus). The edit comes back on its own: the
// server imports a save and the realtime path stacks it on the original.
async function openPictureInApp({ pictureId, appId, appName, other } = {}) {
  try {
    const body = await openPictureWith(pictureId, { appId, other });
    const name = body?.app_name || appName;
    noticeStore.success(
      name
        ? `Opened in ${name}. Save over the file and the edit comes back stacked on the original.`
        : "Choose an app. Save over the file there and the edit comes back stacked on the original.",
      { key: "open-with" },
    );
  } catch (err) {
    console.warn(`Failed to open picture ${pictureId} in another app`, err);
    noticeStore.warning(`Couldn't open it there. ${errorDetail(err)}`, {
      key: "open-with",
    });
  }
}

// ============================================================
// IMPORT
// ============================================================
const imageImporterRef = ref(null);
// Handle images-uploaded event from ImageImporter
async function handleImagesUploaded(payload) {
  pauseGridAutoUpdates.value = false;
  pendingGridRefreshAfterImport.value = false;
  emit("import-ended");
  const results = Array.isArray(payload?.results) ? payload.results : [];
  const pictureIds = Array.from(
    new Set(
      results
        .map((entry) => entry?.picture_id)
        .filter((id) => id !== null && id !== undefined),
    ),
  );
  if (pictureIds.length) {
    try {
      const selectedSetId = selectionStore.selectedSet;
      const selectedCharacterId = selectionStore.selectedCharacter;
      const selectedCharacterKey = String(selectedCharacterId ?? "");
      const skipCharacter = [
        String(ALL_PICTURES_ID),
        String(UNASSIGNED_PICTURES_ID),
        String(SCRAPHEAP_PICTURES_ID),
      ].includes(selectedCharacterKey);
      if (selectedSetId != null && selectedSetId !== "") {
        await bulkAddPicturesToSet(selectedSetId, pictureIds);
      } else if (!skipCharacter && selectedCharacterId != null) {
        await addCharacterFaces(selectedCharacterId, pictureIds);
      }
    } catch (e) {
      console.error("Failed to associate imported pictures:", e);
    }
  }
  resetThumbnailState();
  allGridImages.value = [];
  selectedImageIds.value = [];
  lastSelectedImageId.value = null;
  fetchAllGridImages({ force: true }).then(() => {
    updateVisibleThumbnails();
  });
  emit("refresh-sidebar");
}

// ── Arriving tiles (#2512) ──
const importArrivals = useImportArrivalsStore();
const arrivingWrapper = ref(null);
const arrivingHeight = ref(0);
let arrivingResizeObserver = null;
onMounted(() => {
  if (typeof ResizeObserver === "undefined" || !arrivingWrapper.value) return;
  arrivingResizeObserver = new ResizeObserver(() => {
    arrivingHeight.value = arrivingWrapper.value?.offsetHeight ?? 0;
  });
  arrivingResizeObserver.observe(arrivingWrapper.value);
});
onUnmounted(() => {
  arrivingResizeObserver?.disconnect();
  arrivingResizeObserver = null;
});
// A receipt leaves on Done, its countdown, the next import, or the next
// navigation (ArrivingTiles, useImportArrivalsStore). The path, not the
// whole URL: opening the lightbox from a duplicate tile is not navigating.
const arrivalsRoute = useRoute();
watch(
  () => arrivalsRoute.path,
  () => importArrivals.dismissFinished(),
);

/**
 * Acknowledge an external file drop on the frame it lands, before the drop's
 * folders are walked: the band says it is reading, and the dropped files
 * already refused by name are held for the run as "not supported" tiles. Read
 * synchronously, because the drop's payload is gone after the first await.
 */
async function handleArrivingGridDrop(event) {
  const dataTransfer = event?.dataTransfer;
  const external =
    dataTransfer &&
    isFileDrag(dataTransfer) &&
    !isInternalImageDrag(dataTransfer);
  if (external) {
    importArrivals.beginReading(
      Array.from(dataTransfer.files || []).filter(
        (file) =>
          /\.[^./\\]+$/.test(file.name) &&
          !isSupportedImportFile(file) &&
          !isModelFile(file),
      ),
    );
  }
  try {
    await handleGridDrop(event);
  } finally {
    if (external) importArrivals.endReading();
  }
}

function handleImportStarted() {
  pauseGridAutoUpdates.value = true;
  pendingGridRefreshAfterImport.value = false;
  emit("import-started");
}

function runDeferredGridRefreshAfterImport() {
  if (!pendingGridRefreshAfterImport.value) {
    return;
  }
  pendingGridRefreshAfterImport.value = false;
  preserveScrollOnNextFetch.value = true;
  debouncedFetchAllGridImages({ force: true, preserveScroll: true });
  fetchAllPicturesCount();
}

// Re-read the view and keep the scroll position. Unlike a live update's
// reload, this is not skipped for a scrolled grid: the caller has nothing else
// that tells it what changed.
function refetchInPlace() {
  pendingGridRefreshAfterImport.value = true;
  if (pauseGridAutoUpdates.value) return;
  runDeferredGridRefreshAfterImport();
}

function handleImportCancelled() {
  pauseGridAutoUpdates.value = false;
  emit("import-ended");
  runDeferredGridRefreshAfterImport();
}

function handleImportErrored() {
  pauseGridAutoUpdates.value = false;
  emit("import-ended");
  runDeferredGridRefreshAfterImport();
}

// Lazy dispatch object resolved after useGridFetch + useStackOrdering are called.
// useGridFetch is called before useStackOrdering (so it can return
// debouncedFetchAllGridImages for use by useStackOrdering), but it needs
// stack callbacks that only exist after useStackOrdering returns.  These
// _stackOps wrappers are filled in immediately after useStackOrdering.
const _stackOps = {
  collapseStackImages: null,
  mapGridImages: null,
  syncExpandAllStacksFromFetchedImages: null,
  reloadStackMembers: null,
  refreshExpandedStacksAfterFetch: null,
};
const lastGridVersionRefreshAt = ref(Date.now());
const WS_TAG_FULL_REFRESH_MIN_INTERVAL_MS = 6000;
const lastWsTagFullRefreshAt = ref(0);
let wsTagFullRefreshTimer = null;

function scheduleWsTagFullRefresh() {
  const now = Date.now();
  const elapsed = now - lastWsTagFullRefreshAt.value;
  if (elapsed >= WS_TAG_FULL_REFRESH_MIN_INTERVAL_MS) {
    lastWsTagFullRefreshAt.value = now;
    preserveScrollOnNextFetch.value = true;
    debouncedFetchAllGridImages({ force: true });
    return;
  }
  if (wsTagFullRefreshTimer) {
    return;
  }
  const waitMs = WS_TAG_FULL_REFRESH_MIN_INTERVAL_MS - elapsed + 25;
  wsTagFullRefreshTimer = setTimeout(
    () => {
      wsTagFullRefreshTimer = null;
      lastWsTagFullRefreshAt.value = Date.now();
      preserveScrollOnNextFetch.value = true;
      debouncedFetchAllGridImages({ force: true });
    },
    Math.max(25, waitMs),
  );
}

// A bump inside the 1200ms window is held for its end, not dropped: a caller
// that bumps after its own change (whose echo the realtime layer suppresses)
// has no other way to get its read.
let gridVersionTrailingTimer = null;
// A realtime reload sets wsUpdateKey before it bumps gridVersion, and a reload
// that finds the grid scrolled sets skipNextWsRefresh. A bump with no new key
// is a caller's own refresh: when the window coalesces it with a skipped
// realtime bump, the skip must not swallow it.
let wsKeyAtLastBump = gridStore.wsUpdateKey;
let explicitRefreshPending = false;
watch(
  () => gridStore.gridVersion,
  () => {
    if (gridStore.wsUpdateKey === wsKeyAtLastBump) {
      explicitRefreshPending = true;
    }
    wsKeyAtLastBump = gridStore.wsUpdateKey;
    refreshForGridVersion();
  },
);
onUnmounted(() => {
  clearTimeout(gridVersionTrailingTimer);
  gridVersionTrailingTimer = null;
});

function refreshForGridVersion() {
  if (pauseGridAutoUpdates.value) {
    pendingGridRefreshAfterImport.value = true;
    return;
  }
  const now = Date.now();
  const sinceLast = now - lastGridVersionRefreshAt.value;
  if (sinceLast < 1200) {
    gridVersionTrailingTimer ??= setTimeout(() => {
      gridVersionTrailingTimer = null;
      refreshForGridVersion();
    }, 1200 - sinceLast);
    return;
  }
  clearTimeout(gridVersionTrailingTimer);
  gridVersionTrailingTimer = null;
  lastGridVersionRefreshAt.value = now;
  const explicit = explicitRefreshPending;
  explicitRefreshPending = false;
  if (skipNextWsRefresh.value) {
    skipNextWsRefresh.value = false;
    if (!explicit) return;
  }
  if (lightboxOpen.value) {
    // Lightbox is open - quietly refresh in the background without clearing
    // allGridImages, so the lightbox doesn't lose focus or state mid-edit.
    debouncedFetchAllGridImages();
    fetchAllPicturesCount();
    return;
  }
  gridReady.value = false;
  emptyStateDelayPassed.value = false;
  if (preserveScrollOnNextFetch.value && scrollWrapper.value) {
    pendingScrollTop.value = {
      top: scrollWrapper.value.scrollTop,
      key: buildGridFetchKey(),
    };
  } else {
    pendingScrollTop.value = null;
  }
  resetThumbnailState();
  if (!preserveScrollOnNextFetch.value) {
    allGridImages.value = [];
    selectedImageIds.value = [];
    lastSelectedImageId.value = null;
  }
  // Force the refetch to bypass the 1200ms de-dup cache: if the grid was
  // just cleared we must not skip the fetch, otherwise the grid stays blank.
  debouncedFetchAllGridImages({ force: true });
  if (preserveScrollOnNextFetch.value) {
    preserveScrollOnNextFetch.value = false;
  }
  fetchAllPicturesCount();
}

// ============================================================
// SELECTION STATE + TOUCH SELECTION MODE
// (moved to useMultiSelect composable)
// ============================================================
const {
  selectedImageIds,
  lastSelectedImageId,
  cursorIdx,
  isImageSelected,
  touchSelectMode,
  suppressTouchClickId,
  lastPointerWasTouch,
  handleTouchStart,
  handleTouchMove,
  handleTouchEnd,
  exitTouchSelectMode,
  selectedFaceIds,
  isFaceSelected,
  toggleFaceSelection,
  clearFaceSelection,
  onFaceBboxDragStart,
  clearSelection,
} = useMultiSelect();

/** The selection as numeric picture ids, anything that is not one dropped. */
function selectedPictureIds() {
  return selectedImageIds.value
    .map(Number)
    .filter((id) => Number.isFinite(id) && id > 0);
}

// The Run popups are mounted in App.vue, outside the grid: they read the view
// context a run's output is filed into from here, and the grid reads the runs
// they start for its lightbox.
const runDialogStore = useRunDialogStore();
watch(
  runViewContext,
  (context) => {
    runDialogStore.context = context;
  },
  { immediate: true },
);
onUnmounted(() => {
  // The selection is the store's now (the rail reads it), so it would outlive
  // the grid: a view that comes back starts with nothing selected, as it did
  // when the selection died with the grid.
  clearSelection();
  // No grid, no selection to run on - and no view either, so the context goes
  // too. Left behind it is the LAST grid's: a run started afterwards from the
  // Workflows view would file its output into whichever set happened to be
  // open before.
  runDialogStore.close();
  runDialogStore.context = {};
});

// The last run's pictures, marked New (#1868).
const newBatch = useNewBatchStore();

// The locked-delete cards (`showLockedDeleteNotice`) are scoped to the context
// they describe: the sentence is about THIS selection in THIS view, and its
// timeout alone does not know when that selection changes.
// The signature is everything the message asserts - which pictures are selected,
// where they are being viewed, and which sets are locked. Change any of them and
// the card is describing the past, so it goes. Unlocking the set is the
// important one: it is the fix the card asks for, and leaving the warning up
// afterwards would make the fix look like it failed.
//
// Declared here rather than beside `showLockedDeleteNotice` because
// `useScopedNotice` evaluates the signature immediately to seed its watcher, so
// `selectedImageIds` has to exist first.
const lockedDeleteNotice = useScopedNotice(
  ["delete-skipped-locked", "delete-skipped-locked-help"],
  () =>
    [
      // Joined in place, not sorted: the getter re-runs on every selection
      // change, and sorting a 10k-picture selection per click to catch a pure
      // reorder is not worth it. A reorder is a user action anyway, so treating
      // it as a context change is the right answer, not a false positive.
      selectedImageIds.value.join(","),
      String(selectionStore.selectedCharacter ?? ""),
      String(selectionStore.selectedSet ?? ""),
      String(projectStore.selectedProjectId ?? ""),
      // Locked sets are few, so a per-set membership fingerprint is cheap and
      // catches an unlock, a re-lock and a membership edit alike.
      lockedSetsStore.sets
        .map((s) => `${s?.id}:${(s?.picture_ids || []).length}`)
        .sort()
        .join(","),
    ].join("|"),
);

// ============================================================
// VIEWPORT + RENDER
// ============================================================
// VIEWPORT + RENDER
// ============================================================
const allGridImagesLength = computed(() => allGridImages.value?.length ?? 0);

// Aspect ratio for every grid item (present for ALL images from the base grid
// listing, not just fetched thumbnails). Missing/zero dimensions (unimported
// pictures, unprobed videos) fall back to square so justified packing never
// divides by zero.
const gridAspectRatios = computed(() =>
  rawRows(allGridImages.value).map(displayedAspectRatio),
);

const {
  initialRender,
  divisibleViewWindow,
  renderBuffer,
  visibleStart,
  visibleEnd,
  rowHeight,
  renderStart,
  renderEnd,
  topSpacerHeight,
  bottomSpacerHeight,
  updateRowHeightFromGrid,
  recalculateVisibleRange,
  releaseSquareAnchor,
  onGridScroll,
  scrollCursorIntoView,
  isJustifiedMode,
  justifiedLayout,
} = useVirtualScroll(scrollWrapper, gridContainer, props, allGridImagesLength, {
  onVisibleRangeChange: () => updateVisibleThumbnails(),
  afterRowHeightUpdate: () => refreshAllThumbnailInfoDisplays(),
  getAspectRatios: () => gridAspectRatios.value,
});

// ---- Justified-mode card geometry ----
// Each card carries an exact inline width/height from the packed layout so the
// flex-wrap lines break exactly where useJustifiedLayout computed the rows -
// the invariant the spacer/fetch arithmetic depends on.
const justifiedInfoRowExtra = computed(() =>
  gridStore.compactMode ? 0 : THUMBNAIL_INFO_ROW_HEIGHT,
);

// A collapsed stack's deck edges (StackEdgeTicks) peek OUTSIDE the cover, up and
// to the right in `--space-1` steps, so they need room around the tile. Only the
// square grid has it: 4px of `.thumbnail-card` padding plus the 4px grid gap.
// Justified packs the cover to its exact box behind a 2px seam, and compact
// removes both the padding and the gap. In either, the peek lands on the
// NEIGHBOURING photo instead of on the canvas. The permanent stack count badge
// rides the same guard as the ticks, so those modes still declare the stack.
const stackDeckEdgesFit = computed(
  () => !isJustifiedMode.value && !gridStore.compactMode,
);

/**
 * The open-stack mat's attributes for the tile at `localIdx`, or null.
 *
 * Its neighbours are the tiles beside it on the same row. Across a row break
 * there is none, so the mat closes at a row end as it does at the end of the
 * run: rounded in the square grid, and the whole seam in the justified grid.
 *
 * @param {Object} img
 * @param {number} localIdx
 * @returns {{class: Object, style: Object}|null}
 */
function getStackMat(img, localIdx) {
  const tiles = gridImagesToRender.value;
  const row = gridRowOf(gridImageLayoutIndex(img, localIdx));
  const beside = (step) => {
    const other = tiles[localIdx + step];
    // Before the justified layout is packed no row is known, so every tile
    // closes its own mat rather than joining a neighbour that may not be on
    // its row.
    if (!other || row === null) return null;
    return gridRowOf(gridImageLayoutIndex(other, localIdx + step)) === row
      ? other
      : null;
  };
  return getStackRunMark(img, beside(-1), beside(1));
}

/** The grid row of a layout index, or null when the layout is not packed. */
function gridRowOf(index) {
  if (!isJustifiedMode.value) {
    return Math.floor(index / Math.max(1, gridStore.columns || 1));
  }
  const starts = justifiedLayout.value?.rowStarts;
  return starts?.length ? rowOfIndex(starts, index) : null;
}

// How far the seam above an open stack's member reaches past it on each side,
// in px: the `left` and `right` of `.stack-run-seam` in ImageGrid.css.
const STACK_SEAM_OUTSET = 1;

/** The first layout index of justified row `row`, and the one after its last. */
function gridRowRange(row) {
  const layout = justifiedLayout.value;
  const starts = layout?.rowStarts;
  if (!starts?.length || row < 0 || row >= starts.length) return null;
  return [starts[row], starts[row + 1] ?? layout.itemScaledWidths.length];
}

/** A justified tile's span along its row, in px from the row's start. */
function gridTileSpan(index, rowStart) {
  const widths = justifiedLayout.value.itemScaledWidths;
  let x = 0;
  for (let j = rowStart; j < index; j += 1) x += widths[j] + JUSTIFIED_ROW_GAP;
  return [x, x + widths[index]];
}

// The rendered tiles by layout index, so an open stack's edge can look at the
// row above it.
const renderedTileByLayoutIndex = computed(() => {
  const tiles = new Map();
  gridImagesToRender.value.forEach((img, localIdx) =>
    tiles.set(gridImageLayoutIndex(img, localIdx), img),
  );
  return tiles;
});

/**
 * The seam above a justified-grid member, as a background image: filled
 * where it faces no member of another open stack. A member's mat takes only
 * the lower half of that seam, so beside another stack each gets 1px; facing
 * anything else the stack fills it all. Each tile of another stack counts 1px
 * wider at each end, as far as that stack's mat reaches into the seam beside
 * it, so this one never paints into its half at a corner.
 */
function stackSeamAbove(index, row, stackId) {
  const own = gridRowRange(row);
  const [x0, x1] = gridTileSpan(index, own[0]);
  const span = [x0 - STACK_SEAM_OUTSET, x1 + STACK_SEAM_OUTSET];
  const others = [];
  const range = gridRowRange(row - 1);
  for (let j = range?.[0] ?? 0; j < (range?.[1] ?? 0); j += 1) {
    const other = renderedTileByLayoutIndex.value.get(j);
    if (!other || !isStackExpandedForImage(other)) continue;
    if (getPictureStackId(other) === stackId) continue;
    const [a, b] = gridTileSpan(j, range[0]);
    others.push([a - STACK_SEAM_OUTSET, b + STACK_SEAM_OUTSET]);
  }
  return stackEdgeStripe(span, spanGaps(span, others));
}

/**
 * The open-stack decoration of every rendered tile, by local index: the mat's
 * attributes and, in the justified grid, the seam above the member
 * (stackSeamAbove). The square grid's gutter is all mat, so it needs none.
 */
const stackDecorByLocalIdx = computed(() =>
  gridImagesToRender.value.map((img, localIdx) => {
    const mat = getStackMat(img, localIdx);
    if (!mat) return null;
    if (!isJustifiedMode.value) return { mat, seam: null };
    const index = gridImageLayoutIndex(img, localIdx);
    const row = gridRowOf(index);
    const backgroundImage =
      row === null
        ? stackEdgeStripe([0, 1], [[0, 1]])
        : stackSeamAbove(index, row, getPictureStackId(img));
    return { mat, seam: { ...mat.style, backgroundImage } };
  }),
);

/**
 * The stack tab a tile wears, or null: on every member of an open stack its
 * place ("2 / 5"), and on a closed stack its count.
 */
function stackTabOf(img) {
  const place = getOpenStackPlace(img);
  if (place) return { count: place.count, position: place.position + 1 };
  return shouldShowStackBadge(img)
    ? { count: getStackBadgeCount(img), position: null }
    : null;
}

function gridImageLayoutIndex(img, localIdx) {
  return Number.isFinite(img?.idx) ? img.idx : renderStart.value + localIdx;
}

function _justifiedItemGeometry(img, localIdx) {
  if (!isJustifiedMode.value) return null;
  const layout = justifiedLayout.value;
  if (!layout || !layout.rowHeights.length) return null;
  const globalIdx = gridImageLayoutIndex(img, localIdx);
  if (globalIdx < 0 || globalIdx >= layout.itemScaledWidths.length) return null;
  const row = rowOfIndex(layout.rowStarts, globalIdx);
  return {
    width: layout.itemScaledWidths[globalIdx],
    cardHeight: layout.rowHeights[row],
    fullRow: !layout.lastRowPartial || row < layout.rowHeights.length - 1,
  };
}

function getJustifiedCardStyle(img, localIdx) {
  const geo = _justifiedItemGeometry(img, localIdx);
  if (!geo) return null;
  // A full row's packed widths sum to the FLOORED container width, so a
  // fractional column would leave its right edge short by up to 1px. Growing
  // each card by its own width hands that remainder out in proportion to the
  // aspect ratio; flex-grow never moves a line break, which is decided by the
  // basis alone. The partial last row stays at its natural widths.
  return {
    width: `${geo.width}px`,
    height: `${geo.cardHeight}px`,
    flex: geo.fullRow ? `${geo.width} 0 ${geo.width}px` : "0 0 auto",
  };
}

function getJustifiedThumbStyle(img, localIdx) {
  const geo = _justifiedItemGeometry(img, localIdx);
  if (!geo) return null;
  // The thumbnail box is the card minus the (non-scaling) info row.
  return { height: `${geo.cardHeight - justifiedInfoRowExtra.value}px` };
}

// Container style for the two layout modes. Square keeps the original CSS
// grid; justified switches to flex-wrap (via the class) with the packing gap
// bound inline so JS arithmetic and CSS can never drift. The same gap runs
// round the edges: it is the gutter a selected tile's outline is drawn in, so
// the outermost tiles need it as much as their neighbours do.
// useVirtualScroll subtracts it from the measured width.
const gridContainerStyle = computed(() => {
  const base = { position: "relative", ...badgeCssVars.value };
  if (isJustifiedMode.value) {
    return {
      ...base,
      columnGap: `${JUSTIFIED_ROW_GAP}px`,
      rowGap: `${JUSTIFIED_ROW_GAP}px`,
      padding: `${JUSTIFIED_ROW_GAP}px !important`,
    };
  }
  return {
    ...base,
    gridTemplateColumns: `repeat(${gridStore.columns}, minmax(0, 1fr))`,
  };
});

// ============================================================
// OVERLAY STATE
// ============================================================
const lightboxOpen = ref(false);
// The lightbox is a deliberately-dark surface, so the notice host switches to
// its `--on-dark` variant while it is up (notice-surface.md §2.5). The host
// lives in App.vue (it must also render where there is no grid), so the state
// has to travel up; `isLightboxOpen()` on the imperative API is a getter, not a
// reactive signal, and cannot drive a binding.
watch(lightboxOpen, (isOpen) => emit("update:lightbox-open", isOpen));
// The lightbox goes with the grid, and the watch above cannot say so: the
// Recipe tab's links leave for Workflows or Models with it still up. Unsaid,
// App keeps it "open" and the rail hides its picture panels for good.
onUnmounted(() => {
  if (lightboxOpen.value) emit("update:lightbox-open", false);
});
const lightboxImageId = ref(null);

// ---- Lightbox route tracking ----
const _lightboxRoute = useRoute();
const _lightboxRouter = useRouter();
// Prevents the route watcher from re-triggering when we push the route ourselves.
let _lightboxRoutePushPending = false;

function _pushLightboxRoute(id) {
  _lightboxRoutePushPending = true;
  const query = { ..._lightboxRoute.query, overlay: String(id) };
  _lightboxRouter.replace({ query }).finally(() => {
    _lightboxRoutePushPending = false;
  });
}

// Moving the open lightbox is two writes, not one: the id the lightbox renders
// from AND the `?overlay=` query the lightbox is addressable by (§7). It is
// moved by opening one, a plugin run creating a picture, a ComfyUI run stacking
// one, and every step the lightbox takes by itself (`followLightboxStep`). A
// move that only wrote the id left the URL pointing at the previous picture, so a reload
// or a shared link went back to it.
function moveLightboxTo(id) {
  _pushStepRoute.cancel();
  lightboxImageId.value = id;
  _pushLightboxRoute(id);
}

// A held arrow key or a spun wheel takes many steps a second, and Firefox and
// Safari refuse an address written that often: the router then loads the page
// again. So the address waits for the picture the reader stops on. Opening,
// closing and leaving the grid drop a write still waiting.
const LIGHTBOX_STEP_ROUTE_MS = 250;
const _pushStepRoute = debounce(_pushLightboxRoute, LIGHTBOX_STEP_ROUTE_MS);
onUnmounted(_pushStepRoute.cancel);

function followLightboxStep(id) {
  lightboxImageId.value = id;
  _pushStepRoute(id);
}

// A run belongs to the app (the backend follows it, the Tasks tab shows it on
// every view). The grid keeps the lightbox's part: the progress of the runs
// started from here, and moving on to the new picture when one lands.
const { progress: comfyuiProgress, follow: followComfyuiRun } =
  useGridComfyuiRuns({
    lightboxOpen,
    allGridImages,
    lastFetchedGridImages,
    getPictureStackId,
    selectNewestStackMember,
    showRunResult: (id, sourceId, stackId) =>
      lightboxRef.value?.showRunResult?.(id, sourceId, stackId),
    refreshSidebar: () => emit("refresh-sidebar"),
  });
const comfyuiProgressPercent = computed(() => {
  const p = comfyuiProgress.value;
  return Math.min(100, Math.max(0, Math.round(Number(p?.percent) || 0)));
});
watch(
  () => runDialogStore.startedRun,
  (run) => {
    if (run) followComfyuiRun(run);
  },
);

// Closing the lightbox drops `?overlay=` and stays put - except when the
// picture was opened from a destination that replaces this grid (the workflow
// library's tiles), which sends the route to come back to as `?from=`. Without
// it the close left the reader on All Pictures instead of the shelf they came
// from. `lightboxCloseTarget` owns that decision, so it can be read and tested as
// one thing; `ImageGridLightboxCloseReturn.test.js` mounts this component and
// pins that the close actually asks it.
//
// `returnToOrigin` is what separates the reader closing the lightbox from this
// component closing it to reveal its own work - see `closeLightbox`.
// Does `?from=` name somewhere this app can actually go? The catch-all
// redirects every unmatched path to the home view, so an unresolvable one would
// close the lightbox onto All Pictures - the exact landing this change exists to
// prevent - instead of falling back to the plain close. A named match is the
// test: the only unnamed routes in the table are the two redirects.
function _isLightboxReturnDestination(path) {
  try {
    return Boolean(_lightboxRouter.resolve(path).name);
  } catch (err) {
    // A malformed path (a bad percent-escape) throws in the resolver rather
    // than returning nothing. Say so: it means a link somewhere is building
    // `?from=` wrongly, and the close quietly staying put would hide it.
    console.warn("[overlay] ignoring an unusable ?from=", path, err);
    return false;
  }
}

function _removeLightboxRoute(returnToOrigin) {
  _pushStepRoute.cancel();
  _lightboxRoutePushPending = true;
  _lightboxRouter
    .replace(
      lightboxCloseTarget(
        _lightboxRoute.query,
        returnToOrigin,
        _isLightboxReturnDestination,
      ),
    )
    .finally(() => {
      _lightboxRoutePushPending = false;
    });
}

watch(
  () => _lightboxRoute.query.overlay,
  (id) => {
    if (_lightboxRoutePushPending) return;
    if (id) {
      if (!lightboxOpen.value || String(lightboxImageId.value) !== String(id)) {
        openLightbox({ id });
      }
    } else {
      if (lightboxOpen.value) {
        // The route has already moved - this is catching up with it, not the
        // reader closing the lightbox - so it must not act on a `?from=` of its
        // own accord.
        //
        // It does still go back to the picture the reader walked to (#3321):
        // re-clicking the view already showing closes the lightbox this way.
        // The lookup waits for the end of this flush. When the navigation
        // really changed the view, the view-change watcher has reset the grid
        // by then, so the reveal finds nothing - including Back/forward, where
        // the store writes land in the same flush as this watcher.
        const lastShown = lightboxRef.value?.currentPicture?.() ?? null;
        closeLightbox(false);
        void nextTick(() => selectAndRevealPicture(lastShown));
      }
    }
  },
);

// The Lightbox on its own display (#3331): see useDetachedLightbox.
const detachedLightbox = useDetachedLightbox({
  route: _lightboxRoute,
  router: _lightboxRouter,
  lightboxOpen,
  lightboxRef,
  selectedImageIds,
  sidebarStore,
  noticeStore,
  openLightbox,
  closeLightbox,
  selectAndRevealPicture,
  runGridAction: runDisplay2GridAction,
});

/** A search display 2's Lightbox asked for: its results belong in this grid. */
function runDisplay2GridAction(action, id) {
  if (id == null) return;
  const before = buildGridFetchKey();
  if (action === "reverse-image-search") {
    faceLikenessSearchFaceId.value = null;
    reverseImageSearchPictureIds.value = [id];
  } else if (action === "find-similar-faces") {
    reverseImageSearchPictureIds.value = [];
    faceLikenessSearchFaceId.value = id;
  } else {
    console.warn("[lightbox-window] unknown grid action", action);
    return;
  }
  searchStore.clearTextSearch();
  reloadIfSearchUnchanged(before);
}
const lightboxInitialExpandedStackIds = ref([]);
// Set to true when a tag edit in the lightbox was deferred (applyTagFilter on). Triggers a filtered grid refetch once the lightbox closes.
const pendingTagFilterRefresh = ref(false);
// Set to true when a grid-mutating operation (set removal, stack change,
// smart-score re-rank) was deferred to avoid the filmstrip losing its current
// picture while the lightbox is open. Triggers a full refetch on close.
const pendingLightboxGridRefresh = ref(false);
// Pictures whose smart score changed while the lightbox was open. Reconciled by
// repositioning each card on close; see handleLightboxChange. Above this many the
// per-id fetches cost more than one re-sort, so we fall back to a full reload -
// mirroring MAX_TARGETED_UPDATE in useGridRealtimeSync.
const pendingLightboxSmartScoreIds = new Set();
const MAX_DEFERRED_SMART_SCORE_REPOSITIONS = 25;
// When fetchAllGridImages completes while the lightbox is open, the resulting
// image list is stored here instead of being written to allGridImages directly.
// Applied to allGridImages when the lightbox closes.
const pendingGridImages = ref(null);

// ============================================================
// GRID FETCH TELEMETRY
// ============================================================
const GRID_FETCH_TELEMETRY_MAX_ENTRIES = 400;
const gridFetchTelemetryByLoadId = new Map();

function getGridFetchTelemetryStore() {
  if (typeof window === "undefined") return null;
  if (!Array.isArray(window.__PIXLSTASH_GRID_FETCH_TELEMETRY__)) {
    window.__PIXLSTASH_GRID_FETCH_TELEMETRY__ = [];
  }
  return window.__PIXLSTASH_GRID_FETCH_TELEMETRY__;
}

function trimGridFetchTelemetryStore(store) {
  while (store.length > GRID_FETCH_TELEMETRY_MAX_ENTRIES) {
    store.shift();
  }
}

function getGridFetchContextSummary(fetchKey) {
  if (!fetchKey || typeof fetchKey !== "string") {
    return {};
  }
  try {
    const parsed = JSON.parse(fetchKey);
    return {
      selectedSort: parsed?.selectedSort ?? null,
      selectedCharacter: parsed?.selectedCharacter ?? null,
      selectedSet: parsed?.selectedSet ?? null,
      searchQuery: parsed?.searchQuery ?? "",
      mediaTypeFilter: parsed?.mediaTypeFilter ?? "all",
    };
  } catch {
    return {};
  }
}

function onGridFetchStart(payload) {
  sortMotion.release();
  const loadId = Number(payload?.loadId) || 0;
  const startedAtMs = getNowMs();
  const context = getGridFetchContextSummary(payload?.fetchKey);
  const record = {
    loadId,
    startedAtMs,
    endedAtMs: null,
    elapsedMs: null,
    visibleMetadataMs: null,
    firstBatchCount: null,
    total: null,
    fetchMode: null,
    force: payload?.force === true,
    success: null,
    resultCount: null,
    visibleStart: payload?.visibleStart ?? null,
    visibleEnd: payload?.visibleEnd ?? null,
    ...context,
  };
  gridFetchTelemetryByLoadId.set(loadId, record);
  const store = getGridFetchTelemetryStore();
  if (store) {
    store.push(record);
    trimGridFetchTelemetryStore(store);
  }
}

function onGridVisibleMetadataReady(payload) {
  const loadId = Number(payload?.loadId) || 0;
  const record = gridFetchTelemetryByLoadId.get(loadId);
  if (!record) return;
  record.visibleMetadataMs = Math.max(0, getNowMs() - record.startedAtMs);
  record.firstBatchCount = Number(payload?.firstBatchCount) || 0;
  if (Number.isFinite(Number(payload?.total))) {
    record.total = Number(payload.total);
  }
}

function onGridFetchDone(payload) {
  // Every load that finished on screen settles what the grid now shows: the
  // selection and the New pictures pill keep only what still applies. A load
  // parked under the open lightbox changed nothing on screen yet.
  if (payload?.success === true && !lightboxOpen.value) {
    dropSelectionNotShown();
    wsStore.dropPendingExternalImportIds(
      lastFetchedGridImages.value.map((img) => img?.id),
    );
  }
  const loadId = Number(payload?.loadId) || 0;
  const record = gridFetchTelemetryByLoadId.get(loadId);
  if (record) {
    Object.assign(record, payload || {}, {
      endedAtMs: getNowMs(),
      fetchMode: payload?.fetchMode ?? null,
      success: payload?.success === true,
      elapsedMs: Number(payload?.elapsedMs) || 0,
      resultCount: Number(payload?.resultCount) || 0,
    });
    gridFetchTelemetryByLoadId.delete(loadId);
  }
  console.debug("[GridFetchTelemetry]", {
    loadId,
    fetchMode: payload?.fetchMode ?? null,
    success: payload?.success === true,
    elapsedMs: Number(payload?.elapsedMs) || 0,
    resultCount: Number(payload?.resultCount) || 0,
    countMs: payload?.countMs ?? null,
    placeholderMs: payload?.placeholderMs ?? null,
    firstBatchMs: payload?.firstBatchMs ?? null,
    tailBatchMs: payload?.tailBatchMs ?? null,
    backgroundTotalMs: payload?.backgroundTotalMs ?? 0,
    backgroundNetworkTotalMs: payload?.backgroundNetworkTotalMs ?? 0,
    backgroundUiTotalMs: payload?.backgroundUiTotalMs ?? 0,
    backgroundSlowestBatchMs: payload?.backgroundSlowestBatchMs ?? 0,
    backgroundSlowestNetworkBatchMs:
      payload?.backgroundSlowestNetworkBatchMs ?? 0,
    backgroundSlowestUiBatchMs: payload?.backgroundSlowestUiBatchMs ?? 0,
    backgroundBatchCount: payload?.backgroundBatchCount ?? 0,
    postProcessMs: payload?.postProcessMs ?? null,
  });
}

if (
  typeof window !== "undefined" &&
  typeof window.__PIXLSTASH_DUMP_GRID_FETCH_TELEMETRY__ !== "function"
) {
  window.__PIXLSTASH_DUMP_GRID_FETCH_TELEMETRY__ = (limit = 40) => {
    const parsedLimit = Math.max(1, Number(limit) || 40);
    const rows = (window.__PIXLSTASH_GRID_FETCH_TELEMETRY__ || [])
      .slice(-parsedLimit)
      .map((row) => ({
        loadId: row.loadId,
        mode: row.fetchMode,
        success: row.success,
        elapsedMs: row.elapsedMs,
        countMs: row.countMs,
        placeholderMs: row.placeholderMs,
        firstBatchMs: row.firstBatchMs,
        tailBatchMs: row.tailBatchMs,
        backgroundTotalMs: row.backgroundTotalMs,
        backgroundNetworkTotalMs: row.backgroundNetworkTotalMs,
        backgroundUiTotalMs: row.backgroundUiTotalMs,
        backgroundSlowestBatchMs: row.backgroundSlowestBatchMs,
        backgroundSlowestNetworkBatchMs: row.backgroundSlowestNetworkBatchMs,
        backgroundSlowestUiBatchMs: row.backgroundSlowestUiBatchMs,
        backgroundBatchCount: row.backgroundBatchCount,
        postProcessMs: row.postProcessMs,
        visibleMetadataMs: row.visibleMetadataMs,
        firstBatchCount: row.firstBatchCount,
        total: row.total,
        resultCount: row.resultCount,
        selectedSort: row.selectedSort,
        searchQuery: row.searchQuery,
      }));
    console.table(rows);
    return rows;
  };
}

// ============================================================
// DRAG & DROP STATE + SOURCE HELPERS
// (moved to useGridDragDrop composable)
// ============================================================
const {
  dragOverlayVisible,
  dragOverlayMessage,
  isDragSourceImage,
  dragSourceImageIds,
  stackReorderDrag,
  stackReorderHoverId,
  stackReorderHoverSide,
  setStackReorderHoverId,
  setStackReorderHoverSide,
  isStackReorderTarget,
  isStackReorderTargetSide,
  prepareThumbnailNativeDrag,
  handleThumbnailPointerRelease,
  handleGridDragEnter,
  handleGridDragOver,
  handleGridDragLeave,
  clearGridDragOverlay,
  handleGridDrop,
  handleThumbnailNativeDragStart,
  handleDragEnd,
  handleContainerDragStart,
} = useGridDragDrop(
  {
    selectedImageIds,
    touchSelectMode,
    imageImporterRef,
    thumbnailRefs,
    dragPreviewRefs,
    prefetchFullImage,
    reviewOverlayOpen,
    isImageGhosted,
  },
  props,
);

// ============================================================
// GRID FETCH STATE + FETCH FUNCTIONS
// (moved to useGridFetch composable)
// useGridFetch is called before useStackOrdering so it can return
// debouncedFetchAllGridImages for useStackOrdering to use.
// Stack callbacks are lazy-dispatched via _stackOps (wired below).
// ============================================================
const {
  imagesLoading,
  imagesError,
  totalAllPicturesCount,
  totalAllPicturesCountLoaded,
  totalCurrentCategoryCount,
  gridReady,
  lastFetchKey,
  lastFetchError,
  lastFetchSuccess,
  loadFoldsStacks,
  smartScoreLoadingVisible,
  buildGridFetchKey,
  buildPictureIdsQueryParams,
  buildFilterCountBaseQuery,
  fetchAllGridImages,
  fetchAllPicturesCount,
  debouncedFetchAllGridImages,
  gridLoadEpoch,
} = useGridFetch(
  {
    allGridImages,
    lastFetchedGridImages,
    scrollWrapper,
    preserveScrollOnNextFetch,
    pendingScrollTop,
    lightboxOpen,
    pendingGridImages,
    pendingLightboxGridRefresh,
    visibleStart,
    visibleEnd,
    divisibleViewWindow,
    initialRender,
    rowHeight,
    sharedPictureIds,
    guestConsentState,
    guestSessionId,
    highlightNextFetch,
    hasLoadedOnce,
    previousImageIds,
    normalizedSelectedCharacterIds,
    normalizedSelectedSetIds,
    hasSetSelection,
    isSetOverlapView,
    isMultiCharacterView,
    primarySelectedSetId,
    smartScoreProgress,
    exportProgress,
    reverseImageSearchPictureIds,
    faceLikenessSearchFaceId,
    faceSearchCharacter,
    faceSearchThreshold,
    faceSearchMinRefs,
    faceSearchRanked,
    setSuggestSet,
    setSuggestThreshold,
    setSuggestMinTags,
    setSuggestRanked,
    textSearchResults,
  },
  props,
  {
    collapseStackImages: (images) => _stackOps.collapseStackImages(images),
    mapGridImages: (images) => _stackOps.mapGridImages(images),
    syncExpandAllStacksFromFetchedImages: () =>
      _stackOps.syncExpandAllStacksFromFetchedImages(),
    reloadStackMembers: (rows) => _stackOps.reloadStackMembers(rows),
    refreshExpandedStacksAfterFetch: () =>
      _stackOps.refreshExpandedStacksAfterFetch(),
    resetThumbnailState,
    triggerNewImageHighlight,
    updateVisibleThumbnails,
    fetchThumbnailsBatch,
    startSmartScoreProgress,
    completeSmartScoreProgress,
    onGridFetchStart,
    onGridVisibleMetadataReady,
    onGridFetchDone,
    gridItemTopOffset,
  },
);
// The sort/search wait cannot be aborted and is over in seconds, so it sits in
// the title bar beside the tasks pill rather than over the grid's corner.
usePublishTransientProgress(() => ({
  visible: smartScoreLoadingVisible.value,
  status: smartScoreProgress.status,
  message: smartScoreProgressMessage.value,
  percent: smartScoreProgressPercent.value,
}));

// The view with no filters: the filter menu counts against it, and the strip
// shows its size as the "of N".
const filterCountBaseQuery = computed(() => buildFilterCountBaseQuery());

// ── Membership undo/redo must reconcile a view scoped by it ───────────
// The history endpoint changes the membership and the operation store updates
// its history/receipt, but the resulting pictures_changed event carries this
// tab's own origin and is deliberately suppressed by the realtime grid sync.
// That leaves a person, project or set view showing pictures whose membership
// was just undone or redone, and missing the ones it put back, until an
// unrelated full refresh. A stack change is the same in every view: the grid
// folds each stack to its cover, so an undone stack keeps its members hidden
// and a redone one leaves them loose. Subscribe to the completed shared
// history action, as DuplicateQueue does for its domain state, and re-read
// only when the undone membership can affect the active grid.
const MEMBERSHIP_HISTORY_ACTIONS = new Set([
  "undo",
  "undoTo",
  "undoBatchById",
  "redo",
]);

const isCharacterScopedView = computed(() => {
  if (normalizedSelectedCharacterIds.value.length > 0) return true;
  const selected = selectionStore.selectedCharacter;
  if (selected == null) return false;
  const key = String(selected).toUpperCase();
  return ![
    String(ALL_PICTURES_ID).toUpperCase(),
    String(UNASSIGNED_PICTURES_ID).toUpperCase(),
    String(SCRAPHEAP_PICTURES_ID).toUpperCase(),
  ].includes(key);
});

// Operation type -> whether the active grid is scoped by what it changes.
// Adding pictures to a set that belongs to a project also puts them in that
// project, so a set change can move pictures in a project view too. Stack
// changes, including the duplicate-review verdicts that stack or unstack
// pictures, fold or unfold cards in any view.
const setOrProjectScopedView = () =>
  hasSetSelection.value || isProjectScopedView.value;
const anyView = () => true;
const MEMBERSHIP_OP_SCOPES = {
  "stacks.create": anyView,
  "stacks.dissolve": anyView,
  "dedup.stack": anyView,
  "dedup.split_stack": anyView,
  "dedup.reopen": anyView,
  "characters.assign": () => isCharacterScopedView.value,
  "characters.unassign": () => isCharacterScopedView.value,
  "pictures.project": () => isProjectScopedView.value,
  "picture_sets.members.add": setOrProjectScopedView,
  "picture_sets.members.remove": setOrProjectScopedView,
  "picture_sets.members.replace": setOrProjectScopedView,
};

/** Operations a history action is about to touch, before its stack moves. */
function membershipHistoryTargets(name, args) {
  if (name === "undo") {
    const id = args?.[0]?.operationId;
    const target =
      id == null
        ? operationStore.nextUndo
        : operationStore.operations?.find((op) => op?.id === id);
    return target ? [target] : [];
  }
  if (name === "undoTo") {
    const past = operationStore.past ?? [];
    const index = past.findIndex((op) => op?.id === args?.[0]);
    return index < 0 ? [] : past.slice(0, index + 1);
  }
  if (name === "undoBatchById") {
    return (operationStore.operations ?? []).filter(
      (op) => op?.batch_id === args?.[0],
    );
  }
  if (name === "redo") {
    return operationStore.nextRedo ? [operationStore.nextRedo] : [];
  }
  return [];
}

operationStore.$onAction(({ name, args, after }) => {
  if (!MEMBERSHIP_HISTORY_ACTIONS.has(name)) return;
  const scopes = membershipHistoryTargets(name, args)
    .map((op) => MEMBERSHIP_OP_SCOPES[String(op?.op_type || "")])
    .filter(Boolean);
  if (!scopes.length) return;

  after(async (result) => {
    // History actions return null on failure; `undoTo` returns the number of
    // operations actually reverted, including a partial successful walk. A
    // failed undo or redo must leave the current grid untouched.
    const succeeded = name === "undoTo" ? Number(result) > 0 : result != null;
    if (!succeeded || !scopes.some((inScope) => inScope())) return;
    if (lightboxOpen.value) {
      pendingLightboxGridRefresh.value = true;
      return;
    }
    preserveScrollOnNextFetch.value = true;
    await fetchAllGridImages({ force: true });
  });
});

// The same suppressed echo leaves an undone or redone rating, heart or other
// in-place change on the cards: nothing local applied it, so the cards keep the
// value from before the undo. The store names the pictures the history action
// changed in place; re-read those cards, as a change from another tab would be.
// Above the realtime layer's per-card cap one refetch is cheaper, and under the
// open lightbox the refresh waits for close, like the other grid changes.
const MAX_HISTORY_CARD_REFRESHES = 50;

// A card re-read changes a card's value but not its place. When the undone or
// redone rating or heart decides the grid's order or which pictures it holds,
// the picture has to move, leave or come back, so the grid is read again.
function historyChangeMovesCards(change) {
  const fields = new Set(Object.values(change?.ratingFields ?? {}).flat());
  if (
    fields.has("score") &&
    (isScoreSortActive() ||
      isSmartScoreSortActive() ||
      isCharacterLikenessSortActive() ||
      filterStore.minScoreFilter != null ||
      filterStore.maxScoreFilter != null ||
      filterStore.unscoredOnlyFilter ||
      filterStore.smartScoreBucketFilter != null)
  ) {
    return true;
  }
  return fields.has("favourite") && filterStore.favouriteOnlyFilter;
}

watch(
  () => operationStore.lastHistoryChange,
  (change) => {
    const ids = change?.ids ?? [];
    if (!ids.length) return;
    if (lightboxOpen.value) {
      pendingLightboxGridRefresh.value = true;
      return;
    }
    if (
      ids.length > MAX_HISTORY_CARD_REFRESHES ||
      historyChangeMovesCards(change)
    ) {
      preserveScrollOnNextFetch.value = true;
      void fetchAllGridImages({ force: true });
      return;
    }
    for (const id of ids) {
      void refreshGridImage(id, {
        force: true,
        serverRating: change.ratingFields?.[String(id)] ?? [],
      });
    }
  },
);

// ============================================================
// STACK ORDERING + EXPAND / COLLAPSE + REORDER DRAG
// (moved to useStackOrdering composable)
// ============================================================
const {
  expandedStackIds,
  expandedStackMembers,
  expandedStackLoading,
  selectedStackId,
  selectedMultipleStackIds,
  mapGridImages,
  getStackRunMark,
  getStackMatHue,
  getStackCardColor,
  isStackExpandedForImage,
  rebuildGridImagesFromLastFetch,
  reloadStackMembers,
  rereadHeldStacks,
  refreshExpandedStacksAfterFetch,
  loadExpandedStacksInView,
  expandAllStacks,
  collapseAllStacks,
  toggleStackExpand,
  prefetchStackMembers,
  emitStackStats,
  syncExpandAllStacksFromFetchedImages,
  stackAddHoverId,
  handleStackReorderDragOver,
  handleStackReorderDragLeave,
  handleStackReorderDrop,
  getOpenStackPlace,
  moveStackMember,
  createStackFromSelection,
  dissolveSelectedStacks,
  removeSelectedFromStack,
  createStacksFromSelectedGroups,
  collapseStackImages,
  getLocalStackMembers,
  ensureStackMembersLoaded,
} = useStackOrdering(
  {
    allGridImages,
    lastFetchedGridImages,
    loadedRanges,
    visibleStart,
    visibleEnd,
    renderBuffer,
    divisibleViewWindow,
    stackReorderDrag,
    stackReorderHoverId,
    stackReorderHoverSide,
    setStackReorderHoverId,
    setStackReorderHoverSide,
    selectedImageIds,
    preserveScrollOnNextFetch,
    loadFoldsStacks,
    imagesLoading,
    dragSourceImageIds,
  },
  props,
  emit,
  {
    // useGridScoring is created below this call (it needs the stack helpers
    // this one returns), so the reference is deferred rather than passed by
    // value. Same shape either way from the callee's side.
    invalidateVisibleThumbnailRanges: () => invalidateVisibleThumbnailRanges(),
    updateVisibleThumbnails,
    debouncedFetchAllGridImages,
    fetchThumbnailsForRangeNow,
    maybeRefreshThumbnailsForRange,
    markVisibleFetchSuppressedForExpand,
    clearSelection,
    getPendingRanges: () => pendingRanges,
    setPendingRanges: (v) => {
      pendingRanges = v;
    },
    keepViewAnchored,
  },
);

// Set tabs on the cards, and dropping a set onto a card (#3320).
const {
  cardSetTabs,
  refreshSetIds,
  openSetFromTab,
  setDropFor,
  handleSetDragOver,
  handleSetDragLeave,
  handleSetDrop,
} = useGridSetTabs({
  allGridImages,
  lastFetchedGridImages,
  pendingGridImages,
  selectedImageIds,
  viewedSetIds: normalizedSelectedSetIds,
  isReadOnly,
  openSet: (set) => emit("open-set", { id: set.id, name: set.name }),
});

// Resolve circular dependency: wire _stackOps with the real functions now
// that useStackOrdering has returned them.
_stackOps.collapseStackImages = collapseStackImages;
_stackOps.mapGridImages = mapGridImages;
_stackOps.syncExpandAllStacksFromFetchedImages =
  syncExpandAllStacksFromFetchedImages;
_stackOps.reloadStackMembers = reloadStackMembers;
_stackOps.refreshExpandedStacksAfterFetch = refreshExpandedStacksAfterFetch;

const selectedGroupName = ref("");

async function updateSelectedGroupName() {
  let name = "";
  if (
    selectionStore.selectedCharacter &&
    selectionStore.selectedCharacter !== `${ALL_PICTURES_ID}` &&
    selectionStore.selectedCharacter !== `${UNASSIGNED_PICTURES_ID}` &&
    selectionStore.selectedCharacter !== `${SCRAPHEAP_PICTURES_ID}`
  ) {
    try {
      const char = await getCharacter(selectionStore.selectedCharacter);
      name = char.name || "";
    } catch (e) {
      console.error("Character fetch failed:", e);
    }
  } else if (hasSetSelection.value) {
    if (isSetOverlapView.value) {
      selectedGroupName.value = `Set Overlap (${normalizedSelectedSetIds.value.length})`;
      return;
    }
    try {
      const set = await getPictureSet(primarySelectedSetId.value);
      name = set.set.name || "";
    } catch (e) {
      console.error("Set fetch failed:", e);
    }
  }
  selectedGroupName.value = name;
}

watch(
  [
    () => selectionStore.selectedCharacter,
    () => selectionStore.selectedSet,
    () => selectionStore.selectedSetIds,
  ],
  () => {
    updateSelectedGroupName();
  },
  { immediate: true },
);

const {
  setScore,
  setFavourite,
  toggleFavourite,
  setGuestScore,
  handleGuestConsentAccepted,
  handleGuestConsentRejected,
  initGuestSession,
  isScoreSortActive,
  isCharacterLikenessSortActive,
  isSmartScoreSortActive,
  getGridSmartScoreValue,
  invalidateVisibleThumbnailRanges,
  insertGridImagesById,
  noteImagesRemoved,
  refreshSmartScoreForImage,
  applyScore,
  applyScoresForSelection,
} = useGridScoring({
  backendUrl: props.backendUrl,
  allGridImages,
  lastFetchedGridImages,
  loadedRanges,
  visibleStart,
  visibleEnd,
  renderBuffer,
  imagesLoading,
  lightboxOpen,
  pendingLightboxGridRefresh,
  preserveScrollOnNextFetch,
  skipNextWsRefresh,
  gridContainer,
  guestSessionId,
  guestConsentState,
  guestScoreMap,
  guestConsentBannerVisible,
  pendingGuestScoreIntent,
  emit,
  debouncedFetchAllGridImages,
  fetchImageInfo,
  rebuildGridImagesFromLastFetch,
  rereadHeldStacks,
  triggerNewImageHighlight,
  updateVisibleThumbnails,
  removeImagesById,
  searchResultsActive,
  gridLoadEpoch,
  buildPictureIdsQueryParams,
});

// The lightbox flips its own copy at once; a refused change puts it back there
// as well as on the tiles, even after the reader has moved to another picture.
async function applyLightboxFavourite(img, on) {
  if (!(await setFavourite([img.id], on))) {
    lightboxRef.value?.restoreRating(img.id, "favourite", on, !on);
  }
}

async function applyLightboxScore(img, score, previous) {
  if (!(await applyScore(img, score))) {
    lightboxRef.value?.restoreRating(img.id, "score", score, previous);
  }
}

// ============================================================
// KEYBOARD NAVIGATION
// (moved to useGridKeyboardNav composable)
// ============================================================
const gridKeyboard = useGridKeyboardNav(
  {
    scrollWrapper,
    allGridImages,
    rowHeight,
    visibleStart,
    lightboxOpen,
    reviewOverlayOpen,
    showSelectionBar,
    searchResultsActive,
    filtersActive: filterStripVisible,
    selectedImageIds,
    lastSelectedImageId,
    cursorIdx,
    isMultiCharacterView,
    isSetOverlapView,
    hoveredImageIdx,
    toolbarSelectionMenuOpen,
    isJustifiedMode,
    justifiedLayout,
    isGhosted: isGridIndexGhosted,
    isScrapheap: () => isScrapheapView.value,
  },
  props,
  emit,
  {
    clearFaceSelection,
    clearSearchQuery,
    clearFilters,
    scrollCursorIntoView,
    focusCursor: focusGridCursor,
    openLightbox,
    deleteSelected,
    selectionBarRef,
    applyScoresForSelection,
    setScore,
    toggleFavourite,
    moveStackMember,
    getOpenStackPlace,
  },
);
const { onGlobalKeyPress, handleKeyDown, escapeClearsFilters } = gridKeyboard;

// ============================================================
// OVERLAY FUNCTIONS
// ============================================================
async function fetchImageInfo(imageId, options = {}) {
  try {
    return await getPictureMetadata(imageId, {
      smartScore: !!options.smartScore,
      cacheBuster: options.force ? Date.now() : undefined,
    });
  } catch (e) {
    console.error("Tag fetch failed:", e);
    return [];
  }
}

function invalidateThumbnailIndex(index) {
  loadedRanges.value = loadedRanges.value.filter(
    ([rangeStart, rangeEnd]) => index < rangeStart || index >= rangeEnd,
  );
}

// The newest read started for each card. Reads of one card can finish out of
// order (two undos in a row each re-read it), so only the latest one may write.
let cardRefreshSeq = 0;
const latestCardRefresh = new Map();

/**
 * Re-read one card from the server and merge it into the grid.
 *
 * @param {number|string} imageId - the picture to re-read.
 * @param {Object} [options]
 * @param {boolean} [options.force] - bypass the picture-info cache.
 * @param {boolean} [options.smartScore] - ask for the smart score too.
 * @param {string[]} [options.serverRating] - when given, the only rating
 *   fields (`score`, `favourite`) to take from the server: the ones an undo or
 *   redo set. The card keeps its own value for the others, because a star or
 *   heart given just before the read may not be saved yet.
 */
async function refreshGridImage(imageId, options = {}) {
  if (!imageId) return;
  const dId = getPictureId(imageId);
  const findCard = () =>
    rawRows(allGridImages.value).findIndex(
      (img) => getPictureId(img?.id) === dId,
    );
  const startIdx = findCard();
  if (startIdx === -1) return;
  const seq = ++cardRefreshSeq;
  latestCardRefresh.set(dId, seq);
  // The card as the read found it, to tell a local edit made during the read
  // (a star or a heart) from a value the read is meant to replace.
  const before = { ...allGridImages.value[startIdx] };
  const latestInfo = await fetchImageInfo(imageId, {
    smartScore: options?.smartScore === true || isSmartScoreSortActive(),
    force: options?.force === true,
  });
  if (latestCardRefresh.get(dId) !== seq) return;
  latestCardRefresh.delete(dId);
  // Find the card again: a refetch that landed during the read rebuilt the
  // grid, so the old index may hold another picture, or this one may be gone.
  const idx = findCard();
  if (idx === -1) return;
  if (latestInfo && !Array.isArray(latestInfo)) {
    const current = allGridImages.value[idx] || {};
    const merged = { ...current, ...latestInfo };
    // A field changed on the card during the read is newer than the read.
    for (const key of Object.keys(latestInfo)) {
      if (key in current && current[key] !== before[key]) {
        merged[key] = current[key];
      }
    }
    if (Array.isArray(options.serverRating)) {
      for (const key of ["score", "favourite"]) {
        if (key in current && !options.serverRating.includes(key)) {
          merged[key] = current[key];
        }
      }
    }
    const nextImages = rawRows(allGridImages.value);
    nextImages[idx] = {
      ...merged,
      idx: current.idx ?? idx,
    };
    allGridImages.value = nextImages;
    // The fetched row too, as a rating or heart given here does: expanding or
    // collapsing stacks rebuilds the cards from it, and would put the value
    // from before an undo back on the card.
    const rows = rawRows(lastFetchedGridImages.value);
    const rowIdx = rows.findIndex((img) => getPictureId(img?.id) === dId);
    if (rowIdx !== -1) {
      const row = rows[rowIdx];
      const nextRow = { ...row };
      for (const key of ["score", "favourite"]) {
        if (key in latestInfo) nextRow[key] = merged[key];
      }
      if (nextRow.score !== row.score || nextRow.favourite !== row.favourite) {
        const nextRows = rows.slice();
        nextRows[rowIdx] = nextRow;
        lastFetchedGridImages.value = nextRows;
      }
    }
  }
  if (sortStore.selectedSort === LIKENESS_GROUPS_SORT_KEY) {
    const stackIndex = getStackIndexFromItem(allGridImages.value[idx]);
    if (typeof stackIndex === "number") {
      reorderStackByScore(stackIndex);
    }
  }
  invalidateThumbnailIndex(idx);
  fetchThumbnailsBatch(idx, idx + 1);
}

// ── Stack badges after a lifecycle change ───────────────────────────────────
// How many ids one stack-facet read carries. The URL is a repeated `id=` list,
// so a 2000-stack "Keep cover only" would otherwise build one unsendable query.
const STACK_FACET_CHUNK = 200;

/**
 * Re-read the LIVE member count of every stack these pictures belong to and put
 * it back on the mounted cards.
 *
 * This exists because `stack_count` is derived and listing-only: the server
 * computes it per stack over live members (`_enrich_stack_counts`) and
 * `GET /pictures/{id}/metadata` does not carry it at all, so `refreshGridImage`
 * cannot repair a stack badge. That is why a "Keep cover only" left its cover
 * rendering "5" with four of its members already in the Scrapheap.
 *
 * The read is per STACK, not per picture: a `fields=grid` listing represents
 * each stack by the lowest-positioned member inside the id filter and reports
 * that stack's count, so one row repairs every mounted member of it. That is
 * what lets one call serve both directions: the covers after a collapse, and,
 * from the restored copies' own ids, the same covers again after an undo.
 *
 * FIELDS ONLY: nothing is inserted, removed or reordered. That is the property
 * that makes it safe inside a live ghost window, where
 * `debouncedFetchAllGridImages()` is not: a refetch rebuilds the grid without
 * the scrapheaped copies and takes the ghosted tiles off the screen, and with
 * them the one-click undo they advertise.
 *
 * @param {Array<number|string>} pictureIds - any members of the stacks to fix.
 * @returns {Promise<void>}
 */
async function refreshStackFacets(pictureIds) {
  const wanted = [
    ...new Set(
      (Array.isArray(pictureIds) ? pictureIds : [])
        .map((id) => getPictureId(id))
        .filter((id) => id !== null),
    ),
  ];
  if (!wanted.length) return;

  const countByStackId = new Map();
  for (let i = 0; i < wanted.length; i += STACK_FACET_CHUNK) {
    const chunk = wanted.slice(i, i + STACK_FACET_CHUNK);
    let rows;
    try {
      rows = await listPicturesByIds(chunk, {
        fields: "grid",
      });
    } catch (e) {
      console.error(
        `refreshStackFacets: could not re-read the stacks of pictures [${chunk.join(", ")}]; ` +
          "their stack badges keep the count they were last told",
        e,
      );
      continue;
    }
    for (const row of Array.isArray(rows) ? rows : []) {
      const stackId = getPictureStackId(row);
      if (!stackId) continue;
      const count = Number(row?.stack_count ?? row?.stackCount);
      if (!Number.isFinite(count) || count <= 0) continue;
      countByStackId.set(stackId, count);
    }
  }
  if (!countByStackId.size) return;

  let changed = false;
  const source = Array.isArray(lastFetchedGridImages.value)
    ? lastFetchedGridImages.value
    : [];
  const next = source.map((img) => {
    const stackId = getPictureStackId(img);
    if (!stackId || !countByStackId.has(stackId)) return img;
    const count = countByStackId.get(stackId);
    if (getStackBadgeCount(img) === count) return img;
    changed = true;
    // Both spellings. The fetched row carries `stack_count`; `collapseStackImages`
    // writes the card's `stackCount`, which would otherwise win over the fresh
    // value on the next rebuild.
    return { ...img, stack_count: count, stackCount: count };
  });
  // No rebuild when nothing moved: the rebuild reassigns `allGridImages`, which
  // several watchers read as "the grid changed under you".
  if (!changed) return;
  lastFetchedGridImages.value = next;
  rebuildGridImagesFromLastFetch();
}

function getStackIndexFromItem(item) {
  if (!item) return null;
  if (typeof item.stackIndex === "number") return item.stackIndex;
  if (typeof item.stack_index === "number") return item.stack_index;
  return null;
}

function reorderStackByScore(stackIndex) {
  const items = allGridImages.value.slice();
  const stackItems = items.filter(
    (item) => getStackIndexFromItem(item) === stackIndex,
  );
  if (stackItems.length <= 1) return;
  stackItems.sort((a, b) => {
    const scoreA = a?.score ?? 0;
    const scoreB = b?.score ?? 0;
    if (scoreA !== scoreB) return scoreB - scoreA;
    const smartA = a?.smartScore ?? 0;
    const smartB = b?.smartScore ?? 0;
    if (smartA !== smartB) return smartB - smartA;
    return (a?.id ?? 0) - (b?.id ?? 0);
  });
  const result = [];
  let inserted = false;
  for (const item of items) {
    const idx = getStackIndexFromItem(item);
    if (idx === stackIndex) {
      if (inserted) continue;
      result.push(...stackItems);
      inserted = true;
      continue;
    }
    result.push(item);
  }
  for (let i = 0; i < result.length; i += 1) {
    result[i].idx = i;
  }
  allGridImages.value = result;
  invalidateVisibleThumbnailRanges();
}

function handleLightboxChange(payload) {
  if (!payload) return;
  const imageId = payload.imageId ?? payload.id ?? payload;
  const fields = payload.fields || {};
  if (fields.stack) {
    if (lightboxOpen.value) {
      // A stack change while overlaying would replace allGridImages, breaking
      // the filmstrip. Defer the full refetch until the lightbox closes.
      pendingLightboxGridRefresh.value = true;
      return;
    }
    preserveScrollOnNextFetch.value = true;
    // Forced like the grid's own stack writes (#3417).
    void fetchAllGridImages({ force: true });
    return;
  }
  if (!imageId) return;
  // The picture's own bytes changed (an in-place rotate from the lightbox).
  // Nothing is inserted, removed or reordered - the card is the same card - but
  // both its shape and its bitmap move, from two different reads, and they have
  // to land together or the tile turns twice on screen. `applyRotatedCards`
  // owns that; see its docstring.
  if (fields.pixels) {
    void applyRotatedCards([imageId]);
    return;
  }
  // A tag edit can take a picture into or out of a tag-filtered view. The
  // lightbox shows its live tags, so the filtered refetch waits for it to close
  // rather than emptying the grid behind it.
  if (fields.tags && userPrefsStore.applyTagFilter && lightboxOpen.value) {
    pendingTagFilterRefresh.value = true;
  }
  if ((fields.tags || fields.smartScore) && isSmartScoreSortActive()) {
    if (lightboxOpen.value) {
      // Smart-score re-ranking would reorder allGridImages mid-viewing, so the
      // re-rank is deferred to lightbox close. Record WHICH picture changed rather
      // than raising the blanket pendingLightboxGridRefresh: closeLightbox can then
      // reposition just these cards (refreshSmartScoreForImage fetches the true
      // score and moves the card to the server's slot) instead of re-sorting the
      // whole library. The full reload produced the same final order at the cost
      // of a complete re-score of every candidate, and it ran *in addition* to the
      // opportunistic move the realtime-sync path performs for the same edit.
      pendingLightboxSmartScoreIds.add(imageId);
      refreshGridImage(imageId);
      return;
    }
    preserveScrollOnNextFetch.value = true;
    debouncedFetchAllGridImages({ force: true, showProgress: true });
    return;
  }
  refreshGridImage(imageId);
}

async function openLightbox(img, { docked = false } = {}) {
  if (!img || !img.id) return;
  // `docked`: Edit… and Compare… hand this Lightbox a request, so they open here.
  if (!docked && detachedLightbox.openOnDisplay2(img.id)) return;
  markStart("pixlstash:interaction-open-picture");
  lightboxInitialExpandedStackIds.value = Array.from(
    expandedStackIds.value || [],
  );
  lightboxOpen.value = true;
  moveLightboxTo(img.id);
  markEnd("pixlstash:interaction-open-picture");
}

// `returnToOrigin` false for every close this component makes on its own
// behalf: a reverse-image search, a delete, a restore and "use as input" all
// close the lightbox precisely so their result is visible in the grid behind
// it, and honouring `?from=` would send that result to a screen with no grid.
// The default is the reader's own close (the X, Escape, the `close` emit, which
// carries no payload), which is the one that goes back where it came from.
function closeLightbox(returnToOrigin = true) {
  // Read before the lightbox goes: the picture it ended on, not the one it
  // was opened on.
  const lastShown = lightboxRef.value?.currentPicture?.() ?? null;
  // Before anything below counts on the grid's rows or their places.
  collapseEndedGhosts();
  lightboxOpen.value = false;
  lightboxImageId.value = null;
  lightboxInitialExpandedStackIds.value = [];
  _removeLightboxRoute(returnToOrigin);
  // A deferred smart-score re-rank is reconciled by moving just the affected
  // cards. Only when no broader refresh is already queued - a full reload
  // re-sorts everything anyway, so repositioning first would be wasted work (and
  // the reload's own resetThumbnailState would discard it).
  const deferredSmartScoreIds = Array.from(pendingLightboxSmartScoreIds);
  pendingLightboxSmartScoreIds.clear();
  const hasBroaderRefresh =
    pendingGridImages.value !== null ||
    pendingTagFilterRefresh.value ||
    pendingLightboxGridRefresh.value;
  if (deferredSmartScoreIds.length && !hasBroaderRefresh) {
    if (deferredSmartScoreIds.length > MAX_DEFERRED_SMART_SCORE_REPOSITIONS) {
      pendingLightboxGridRefresh.value = true;
    } else {
      for (const id of deferredSmartScoreIds) {
        void refreshSmartScoreForImage(id);
      }
    }
  }
  if (pendingGridImages.value !== null) {
    // A background fetch completed while the lightbox was open. Apply its
    // result now that we're safe to update the grid. Kept on the same picture,
    // not the same pixel: a stack or a removal made from the lightbox moves
    // every later picture, and the fetch could not anchor while it was open.
    const parked = pendingGridImages.value;
    void keepViewAnchored(() => {
      allGridImages.value = parked;
    });
    pendingGridImages.value = null;
    pendingTagFilterRefresh.value = false;
    pendingLightboxGridRefresh.value = false;
    // loadedRanges was repopulated for the OLD images while the lightbox was
    // open (after resetThumbnailState() cleared it during the fetch). Now
    // that new images occupy the same indices we must invalidate those ranges
    // so updateVisibleThumbnails() fetches thumbnails for the new images.
    invalidateVisibleThumbnailRanges();
    // The pending images are collapsed (no member rows). Rebuild expanded
    // stacks so any stacks that gained/changed members are correctly
    // re-inserted instead of staying on infinite placeholder.
    void refreshExpandedStacksAfterFetch();
  } else if (pendingTagFilterRefresh.value || pendingLightboxGridRefresh.value) {
    pendingTagFilterRefresh.value = false;
    pendingLightboxGridRefresh.value = false;
    lastFetchSuccess.value = { key: "", at: 0 };
    lastFetchError.value = { key: "", at: 0 };
    // Preserve scroll, exactly as the non-deferred siblings of this refresh do
    // (see the fields.stack / smart-score branches in handlePictureChanged).
    // Those set the flag right before fetching, but when the lightbox is open they
    // only raise pendingLightboxGridRefresh and return - so the flag never got set
    // and the deferred fetch ran as a non-preserving one. That resets
    // visibleStart/visibleEnd to the top of the list (useGridFetch) while
    // scrollTop stays where the user left it, so the grid renders the first
    // screenful of cards far above the viewport and looks blank until any scroll
    // recomputes the window.
    preserveScrollOnNextFetch.value = true;
    debouncedFetchAllGridImages();
  }
  // The lightbox's element, and the control in it that had focus, go with
  // it, and the browser drops focus to <body>. It comes back to the grid: the
  // revealed tile once it is in the render window, or else the cursor's tile.
  const revealed = returnToOrigin && selectAndRevealPicture(lastShown);
  if (!revealed) void focusGridIfDropped(cursorIdx.value);
}

/**
 * Back on the grid with the picture the lightbox ended on selected and in
 * view (#2163): the reader walked to it, so it is where they are. A member of
 * a stack folded here is shown by its stack's card, and its tile takes the
 * focus the closed lightbox dropped. True when a card was found.
 */
function selectAndRevealPicture(picture) {
  if (picture?.id == null) return false;
  const list = rawRows(allGridImages.value);
  let idx = list.findIndex((img) => String(img?.id) === String(picture.id));
  const stackId = getPictureStackId(picture);
  if (idx < 0 && stackId) {
    idx = list.findIndex((img) => getPictureStackId(img) === stackId);
  }
  const card = list[idx];
  if (!card?.id || isImageGhosted(card)) return false;
  selectedImageIds.value = [card.id];
  lastSelectedImageId.value = card.id;
  cursorIdx.value = idx;
  void nextTick(() => {
    scrollCursorIntoView(idx, { center: true });
    // Move the render window and its thumbnail fetch now, rather than after
    // the scroll handler's debounce shows a screenful of blank tiles.
    recalculateVisibleRange();
    // After the window moves, so the tile is rendered by the time it is asked.
    void focusGridIfDropped(idx);
  });
  return true;
}

/**
 * Focus the tile at `index`, or the grid's tab stop when that tile is not
 * rendered, but only when focus has nowhere else to be: on <body>, or on
 * another tile of this grid. A sidebar entry the reader clicked to close the
 * lightbox, or a dialog the close opened, keeps it.
 */
async function focusGridIfDropped(index) {
  await nextTick();
  const grid = gridContainer.value;
  const active = document.activeElement;
  const dropped =
    !active ||
    active === document.body ||
    (grid?.contains(active) && active.classList.contains("image-card"));
  if (!dropped) return;
  const tile =
    (index != null && imageCardAt(index)) ||
    grid?.querySelector('.image-card[tabindex="0"]');
  tile?.focus({ preventScroll: true });
}

// ============================================================
// GRID FETCH FUNCTIONS
// ============================================================
function maybeRefreshThumbnailsForRange(start, end) {
  const renderStartValue = renderStart.value;
  const renderEndValue = renderEnd.value;
  if (end <= renderStartValue || start >= renderEndValue) return;
  updateVisibleThumbnails();
}

function fetchThumbnailsForRangeNow(start, end, reason = "manual-now") {
  if (!Number.isFinite(start) || !Number.isFinite(end)) return;
  const safeStart = Math.max(0, Math.floor(start));
  const safeEnd = Math.max(safeStart, Math.floor(end));
  if (safeEnd <= safeStart) return;

  void fetchThumbnailsBatch(safeStart, safeEnd, { reason, force: true });
}

function _resetGridState({ keepSelection = false } = {}) {
  sortMotion.cancel();
  gridReady.value = false;
  emptyStateDelayPassed.value = false;
  resetThumbnailState();
  allGridImages.value = [];
  lastFetchedGridImages.value = [];
  expandedStackIds.value = new Set();
  expandedStackMembers.value = new Map();
  expandedStackLoading.value = new Set();
  if (!keepSelection) {
    selectedImageIds.value = [];
    lastSelectedImageId.value = null;
  }
  // The keyboard cursor is a grid index, and the grid is about to be rebuilt.
  // Arrow keys start again from the first selected picture.
  cursorIdx.value = null;
  initialRender.value = true;
}

// The view watcher's sources that only reorder the same pictures: the sort,
// its direction, the person a "Similarity to" sort compares against and the
// Random sort's seed.
const SORT_ONLY_WATCH_INDICES = [10, 11, 12, 15];
// Its sources that say which place the grid is on: the person, the sets, the
// folder, the project and the people of a multi-person view.
const VIEW_WATCH_INDICES = [0, 1, 2, 3, 4, 5, 6, 7, 8, 14];
// Its sources for which search is on: the text, then the searches that stand
// in for the view (#4271).
const SEARCH_WATCH_INDICES = [9, 16, 17, 18, 19];

const sortMotion = useSortMotion(scrollWrapper, gridContainer);
const { sortPending, sortHeldId, sortSettled } = sortMotion;
// The pulse points at what the sort kept selected, so a new choice ends it.
// While the order still loads, the new choice is the one that is kept.
watch(selectedImageIds, () => {
  if (sortSettled.value) sortMotion.cancel();
  if (sortPending.value) sortHeldId.value = clickedSelectionId();
});

/** The selected picture last clicked, else the first selected one, or null. */
function clickedSelectionId() {
  const selected = selectedImageIds.value.map(String);
  const clicked = String(lastSelectedImageId.value);
  return selected.includes(clicked) ? clicked : (selected[0] ?? null);
}

/**
 * Keep only the selected pictures the grid shows, so an action on the
 * selection never reaches a picture the user cannot see: members of a stack a
 * reset closed (#3823), or pictures a filter no longer matches after a re-read.
 * Returns the selection that is left.
 */
function dropSelectionNotShown() {
  const shown = gridCardById.value;
  const kept = selectedImageIds.value.filter((id) => shown.has(String(id)));
  if (kept.length !== selectedImageIds.value.length) {
    selectedImageIds.value = kept;
  }
  if (
    lastSelectedImageId.value != null &&
    !shown.has(String(lastSelectedImageId.value))
  ) {
    lastSelectedImageId.value = null;
  }
  return kept;
}

/**
 * After a new sort (#3823): drop the selection the rebuilt grid does not show.
 * Then put the keyboard cursor on the picture to follow, and answer with its
 * grid index: the one last clicked, else the first selected one in the new
 * order, else -1.
 */
function keepShownSelectionAfterSort() {
  const kept = dropSelectionNotShown();
  const keptIds = new Set(kept.map(String));
  const anchor = String(lastSelectedImageId.value);
  const idx = allGridImages.value.findIndex((img) =>
    keptIds.has(anchor)
      ? String(img?.id) === anchor
      : keptIds.has(String(img?.id)),
  );
  cursorIdx.value = idx < 0 ? null : idx;
  return idx;
}

/** Bring the selection into view once a new order has loaded from empty. */
function followSelectionAfterSort({ reveal = true } = {}) {
  const idx = keepShownSelectionAfterSort();
  if (!reveal || idx < 0) return;
  void nextTick(() => {
    scrollCursorIntoView(idx, { center: true });
    recalculateVisibleRange();
  });
}

/**
 * Put the new order on screen round the picture the reader is on: at the
 * height it had, or in the middle when it was out of sight. `apply` replaces
 * the list. See `useSortMotion` for what is drawn on the way.
 */
async function swapInNewSort(apply) {
  const wrapper = scrollWrapper.value;
  if (!wrapper) {
    // The grid closed while the order was loading.
    apply();
    return;
  }
  const before = sortMotion.cardsOnScreen();
  const oldCards = gridCardById.value;
  apply();
  const idx = keepShownSelectionAfterSort();
  const id = idx < 0 ? null : String(allGridImages.value[idx].id);
  const seen = sortMotion.isSeen(before.get(id)) ? before.get(id).at : null;
  const place = () => {
    if (seen) {
      releaseSquareAnchor();
      wrapper.scrollTop = gridItemTopOffset(idx) - seen.y;
    } else if (idx >= 0) {
      scrollCursorIntoView(idx, { center: true });
    } else {
      wrapper.scrollTop = 0;
    }
    recalculateVisibleRange();
  };
  // Twice: the first is for the cards to render, and can be cut short by the
  // height of the old list, the second is in the new one.
  place();
  // Now, not after the scroll debounce, so the cards that arrive have pictures.
  fetchThumbnailsForRangeNow(
    visibleStart.value,
    visibleEnd.value,
    "sort-visible",
  );
  await nextTick();
  place();
  await nextTick();
  if (seen) {
    // The rows start a few px below their offset. Measured, not assumed.
    const now = sortMotion.cardsOnScreen().get(id);
    if (now) wrapper.scrollTop += now.at.y - seen.y;
  }
  const newCards = gridCardById.value;
  await sortMotion.play(before, {
    heldId: seen ? id : null,
    selected: new Set(selectedImageIds.value.map(String)),
    oldIndex: (cardId) => oldCards.get(cardId)?.idx,
    newIndex: (cardId) => newCards.get(cardId)?.idx,
  });
}

/** The folder facet by value, "" when the view is not a folder. */
function folderFacetKey() {
  const f = selectionStore.selectedFolderFilter;
  return f
    ? [
        f.referenceFolderId ?? "",
        f.pathPrefix ?? "",
        f.inbox ? `inbox:${inboxStore.period}` : "",
      ].join("|")
    : "";
}

/** The place the grid is on, by value: what `VIEW_WATCH_INDICES` watches. */
function currentViewKey() {
  return JSON.stringify([
    selectionStore.selectedCharacter,
    selectionStore.selectedSet,
    (selectionStore.selectedSetIds || []).join(","),
    folderFacetKey(),
    selectionStore.characterMultiMode,
    selectionStore.setMultiMode,
    selectionStore.setDifferenceBaseId,
    projectStore.projectViewMode,
    projectStore.selectedProjectId,
    (selectionStore.selectedCharacterIds || []).join(","),
  ]);
}

/** A new sort with a selection on screen: the old grid stays until it loads. */
function resortRoundSelection() {
  // As a reset does: a new order starts with its stacks closed.
  expandedStackIds.value = new Set();
  expandedStackMembers.value = new Map();
  expandedStackLoading.value = new Set();
  let swapped = false;
  const fetched = fetchAllGridImages({
    force: true,
    showProgress: true,
    swapImages: (apply) => {
      swapped = true;
      swapInNewSort(apply).catch((e) => {
        // The new order is in the grid; only its motion or place is wrong.
        console.error("Could not move the grid to the new sort order:", e);
        sortMotion.cancel();
      });
    },
  });
  // After the call: any load that starts releases a hold (`onGridFetchStart`).
  sortMotion.hold(clickedSelectionId());
  return fetched.then((result) => ({ result, swapped }));
}

watch(
  [
    () => selectionStore.selectedCharacter,
    () => selectionStore.selectedSet,
    // By value (#3321). Every sidebar navigation writes a fresh array, so by
    // reference a re-click on the view already showing - All Pictures, the
    // same set - looked like a view change and reset and refetched the whole
    // grid, dropping the reader at the top. Order is kept: overlap and
    // difference views tell [1,2] from [2,1].
    () => (selectionStore.selectedSetIds || []).join(","),
    // The folder facet, by value. A sidebar folder click also writes a fresh
    // `selectedSetIds`, which is what used to set this off; a route that only
    // changes the facet (the Inbox, or its period) writes nothing else.
    folderFacetKey,
    () => selectionStore.characterMultiMode,
    () => selectionStore.setMultiMode,
    () => selectionStore.setDifferenceBaseId,
    () => projectStore.projectViewMode,
    () => projectStore.selectedProjectId,
    () => searchStore.searchQuery,
    () => sortStore.selectedSort,
    () => sortStore.selectedDescending,
    () => sortStore.selectedSimilarityCharacter,
    () => sortStore.stackThreshold,
    // The people of a multi-person view, by value. The fetch reads them, and
    // only the fresh `selectedSetIds` above used to make their change refetch.
    () => (selectionStore.selectedCharacterIds || []).join(","),
    // A new Random order (#3822): picking Random again changes only the seed.
    () => sortStore.randomSeed,
    // The searches that stand in for the view (#4271). Starting or ending one
    // loads the grid here, at once. It used to wait for a gridVersion bump,
    // which an import holds back, so the old matches stayed on screen.
    () => (searchStore.imageSearchPictureIds || []).join(","),
    () => searchStore.faceSearchFaceId,
    () => searchStore.suggestPerson?.id ?? null,
    () => searchStore.suggestSet?.id ?? null,
  ],
  (next, prev) => {
    // Only the search changed, and a load for exactly this state has already
    // started: a suggestion search's arm, a clear that reloads by itself, or
    // the drop below or in the filter watcher, which set this off again.
    if (
      changedOnlyAt(next, prev, SEARCH_WATCH_INDICES) &&
      lastFetchKey.value === buildGridFetchKey()
    ) {
      return;
    }
    // Dropping the armed searches has to happen HERE, before the refetch below,
    // and not in a watcher of its own: `fetchAllGridImages` picks its fetchMode
    // synchronously, so a later watcher would clear the search only after this
    // fetch had already re-run it. See `dropSearchesForViewChange`.
    //
    // Only on an actual change of place. This watcher also fires for sort,
    // search text and search state changes, none of which are a reason to throw
    // a search away.
    if (VIEW_WATCH_INDICES.some((i) => next[i] !== prev?.[i])) {
      dropSearchesForViewChange();
    }
    // A new sort mostly shows the same pictures in a new order, so the
    // selection stays, and the pictures it no longer shows drop out of it once
    // the grid is rebuilt (a "Similarity to" sort can show fewer). Anything
    // else here starts again with nothing selected.
    const sortOnly = changedOnlyAt(next, prev, SORT_ONLY_WATCH_INDICES);
    const roundSelection =
      sortOnly &&
      !lightboxOpen.value &&
      selectedImageIds.value.some((id) => gridCardById.value.has(String(id)));
    if (!roundSelection) {
      if (scrollWrapper.value) scrollWrapper.value.scrollTop = 0;
      _resetGridState({ keepSelection: sortOnly });
    }
    updateSelectedGroupName();
    // The counts read only the person, the sets and the project (indices 0-2,
    // 7 and 8); a set-overlap view's count is written by the grid fetch below.
    if ([0, 1, 2, 7, 8].some((i) => next[i] !== prev?.[i])) {
      fetchAllPicturesCount();
    }
    debouncedFetchAllGridImages.cancel();
    const fetchKey = buildGridFetchKey();
    const fetched = roundSelection
      ? resortRoundSelection()
      : fetchAllGridImages({ force: true, showProgress: true }).then(
          (result) => ({ result, swapped: false }),
        );
    if (sortOnly) {
      fetched.then(({ result, swapped }) => {
        // A newer view change owns the grid now, and it prunes or clears the
        // selection itself. Under the lightbox the rows wait until it closes,
        // and closing it selects the picture it ended on.
        if (fetchKey !== buildGridFetchKey()) return;
        // The swap has placed the selection already (`swapInNewSort`).
        if (swapped) return;
        sortMotion.release();
        if (lightboxOpen.value) return;
        // A failed load still prunes, to what it left on screen.
        if (result?.success || result?.error) {
          followSelectionAfterSort({ reveal: result.success === true });
        }
      });
    }
  },
);

watch(
  [
    () => filterStore.mediaTypeFilter,
    () => filterStore.comfyuiModelFilter,
    () => filterStore.comfyuiLoraFilter,
    () => filterStore.minScoreFilter,
    () => filterStore.maxScoreFilter,
    () => filterStore.unscoredOnlyFilter,
    () => filterStore.favouriteOnlyFilter,
    () => filterStore.smartScoreBucketFilter,
    () => filterStore.resolutionBucketFilter,
    () => filterStore.tagFilter,
    () => filterStore.tagRejectedFilter,
    () => filterStore.tagConfidenceAboveFilter,
    () => filterStore.tagConfidenceBelowFilter,
    // The picked colours at the shared amount: the amount alone, with no
    // swatch picked, narrows nothing and must not refetch (#2151).
    () => new URLSearchParams(colourFilterParams(filterStore)).toString(),
    () => filterStore.dateFromFilter,
    () => filterStore.dateToFilter,
    () => filterStore.faceBboxFilter,
    () => filterStore.impossibleSources,
    () => filterStore.stackStateFilter,
    () => filterStore.sharedOnlyFilter,
    () => filterStore.importedFromFilter,
    () => filterStore.noCharacterFilter,
    () => filterStore.noSetFilter,
    // *Show all N pictures* (F7). Without it the chip's × emptied the strip
    // and left the grid on one workflow's pictures until something unrelated
    // moved: arrival only ever worked by accident, because `router.push("/")`
    // remounts this component (it is `v-else` in `App.vue`) and a remount
    // fetches anyway. Removal has no such accident behind it.
    () => filterStore.workflowFilter,
    () => filterStore.faceClusterFilter,
  ],
  () => {
    // The filters do not apply to a search that stands in for the view (#4271),
    // so a filter change under one, Clear all included, changed nothing on
    // screen. It ends the search instead, before the load below reads it, and
    // the grid shows the filtered place. A text search is narrowed by the
    // filters, and stays.
    resetFaceAndImageSearches();
    _resetGridState();
    visibleStart.value = 0;
    visibleEnd.value = 0;
    fetchAllGridImages({ force: true, showProgress: true }).then(() => {
      updateVisibleThumbnails();
    });
  },
);

watch(
  () => gridStore.showStacks,
  async (expandAllStacksEnabled) => {
    if (!expandAllStacksEnabled) {
      await collapseAllStacks();
      return;
    }
    syncExpandAllStacksFromFetchedImages();
    rebuildGridImagesFromLastFetch();
    await refreshExpandedStacksAfterFetch();
  },
);

watch(
  () => gridStore.columns,
  async () => {
    updateRowHeightFromGrid();
    recalculateVisibleRange();
    await nextTick();
    triggerFaceOverlayRedraw();
    requestAnimationFrame(() => {
      triggerFaceOverlayRedraw();
    });
  },
);

watch(
  () => gridStore.compactMode,
  () => {
    updateRowHeightFromGrid();
    updateVisibleThumbnails();
  },
);

// Switching square <-> justified changes the whole row model (uniform grid vs
// packed rows), so the geometry must be recomputed at once - otherwise the mode
// only takes effect after an unrelated relayout (a resize, or the full refresh
// the maintainer hit). Mirror the columns watch: re-measure row height, re-pack,
// recompute the visible range, and refetch the now-visible thumbnails.
watch(
  () => gridStore.thumbnailMode,
  async () => {
    updateRowHeightFromGrid();
    recalculateVisibleRange();
    updateVisibleThumbnails();
    await nextTick();
    triggerFaceOverlayRedraw();
    requestAnimationFrame(() => {
      triggerFaceOverlayRedraw();
    });
  },
);

// ============================================================
// THUMBNAIL TRACKING STATE
// ============================================================
// Pending timer for scroll-triggered fetches
let thumbFetchTimeout = null;
const thumbnailRequestEpoch = ref(0);
const suppressVisibleThumbFetch = ref({
  until: 0,
  start: 0,
  end: 0,
});

function shouldSuppressVisibleWindowFetch(start, end) {
  const now = Date.now();
  const token = suppressVisibleThumbFetch.value;
  if (!token || now > Number(token.until || 0)) return false;
  if (!isRangeOverlap(start, end, token.start, token.end)) return false;

  const visible = allGridImages.value.slice(start, end);
  const missingOutsideSuppressed = visible.some((img, idx) => {
    if (!img || img.thumbnail) return false;
    const globalIndex = start + idx;
    return globalIndex < token.start || globalIndex >= token.end;
  });
  return !missingOutsideSuppressed;
}

function markVisibleFetchSuppressedForExpand(start, end) {
  suppressVisibleThumbFetch.value = {
    until: Date.now() + 350,
    start,
    end,
  };
}

function resetThumbnailState() {
  loadedRanges.value = [];
  pendingRanges = [];
  suppressVisibleThumbFetch.value = {
    until: 0,
    start: 0,
    end: 0,
  };
  if (thumbFetchTimeout) {
    clearTimeout(thumbFetchTimeout);
    thumbFetchTimeout = null;
  }
  thumbnailRequestEpoch.value += 1;
  for (const key of Object.keys(thumbnailLoadedMap)) {
    delete thumbnailLoadedMap[key];
  }
  for (const key of Object.keys(thumbnailAssignedAtMap)) {
    delete thumbnailAssignedAtMap[key];
  }
  for (const timer of thumbnailRetryTimers.values()) {
    clearTimeout(timer);
  }
  thumbnailRetryTimers.clear();
  for (const key of Object.keys(thumbnailRetryCounts)) {
    delete thumbnailRetryCounts[key];
  }
}

// The length as well as the list: while a view streams in, each batch's rows
// go into the same fetched list in place, and only its length says so.
watch(
  [
    () => expandedStackIds.value,
    () => lastFetchedGridImages.value,
    () => lastFetchedGridImages.value.length,
  ],
  () => {
    emitStackStats();
  },
  { immediate: true },
);

watch(
  [() => gridStore.showFaceBboxes, () => allGridImages.value.length],
  ([faceEnabled, length], [prevFace, prevLength]) => {
    if (!faceEnabled) return;
    if (length <= 0) return;
    if (faceEnabled === prevFace && length === prevLength) {
      return;
    }
    invalidateVisibleThumbnailRanges();
  },
);

watch(
  [() => gridStore.showDetections, () => allGridImages.value.length],
  ([detEnabled, length], [prevDet, prevLength]) => {
    if (!detEnabled) return;
    if (length <= 0) return;
    if (detEnabled === prevDet && length === prevLength) {
      return;
    }
    // Re-fetch visible thumbnails so detection boxes (carried in the batch
    // thumbnail response) populate when the overlay is switched on.
    invalidateVisibleThumbnailRanges();
  },
);

// ============================================================
// MEDIA FILTERING + EMPTY STATE
// ============================================================
function filterImagesByMediaType(images) {
  let filtered = images;
  if (filterStore.mediaTypeFilter === "images") {
    filtered = filtered.filter((img) => {
      if (!img) return false;
      const candidates = [img.name, img.id, img.format]
        .filter(Boolean)
        .map((v) => (typeof v === "string" ? v : ""));
      return candidates.some((val) => isSupportedImageFile(val));
    });
  } else if (filterStore.mediaTypeFilter === "videos") {
    filtered = filtered.filter((img) => {
      if (!img) return false;
      const candidates = [img.name, img.id, img.format]
        .filter(Boolean)
        .map((v) => (typeof v === "string" ? v : ""));
      return candidates.some((val) => isSupportedVideoFile(val));
    });
  }
  return filtered;
}

const filteredGridCount = computed(() => {
  if (!allGridImages.value) return 0;
  return filterImagesByMediaType(allGridImages.value).length;
});

const EMPTY_STATE_DELAY_MS = 350;
const emptyStateDelayPassed = ref(false);
let emptyStateDelayTimer = null;

// The grid holds nothing and has held nothing for the delay. Whether that is a
// fact about the view is a separate question: until the latest fetch has
// succeeded the card says "Loading…" (`gridFetchPending`) or "Couldn't load
// pictures" (`imagesError`), never "no pictures match", which is a claim about
// results nobody has seen.
const showEmptyState = computed(() => {
  if (sidebarStore.folderScanning) return false;
  return filteredGridCount.value === 0 && emptyStateDelayPassed.value;
});

const gridFetchPending = computed(
  () => !gridReady.value || imagesLoading.value,
);
const emptyStateLoading = computed(
  () => gridFetchPending.value || !!imagesError.value,
);

// Publish the total number of pictures matching the active filter/sort for the
// "N of M" in the filter strip and the Filter menu header. allGridImages holds
// the full fetched set, so its length is the match total once a read has
// answered. While the grid is empty and the card says "Loading…" or "Couldn't
// load pictures", the count is null (unknown), not 0.
watch(
  () =>
    allGridImages.value.length === 0 && emptyStateLoading.value
      ? null
      : allGridImages.value.length,
  (count) => {
    emit("update:match-count", count);
  },
  { immediate: true },
);

function retryGridFetch() {
  fetchAllGridImages({ force: true }).then(() => updateVisibleThumbnails());
}

const showFolderScanningState = computed(() => {
  return (
    sidebarStore.folderScanning &&
    gridReady.value &&
    filteredGridCount.value === 0
  );
});

const canShowAllPicturesButton = computed(() => {
  return totalAllPicturesCount.value > 0;
});

// The library holds nothing at all, as opposed to "the filter matched nothing"
// or "the scrap heap is empty". Those are different questions with different
// answers and keep the card they had; this one is the first screen of an
// install, and it gets the three routes out.
//
// Two guards beyond the count, because the count alone is not the claim:
//
//   * `totalAllPicturesCountLoaded` - the count starts at 0 and its fetch
//     swallows failures, so an unanswered request looks exactly like an empty
//     library. Saying "This library is empty" over a backend that did not reply
//     is worse than saying nothing, and this screen says it with three buttons.
//   * `!isReadOnly` - a share recipient is not the owner of anything here.
//     Every route out leads somewhere they cannot go (two open the owner's
//     sidebar dialogs; the importer refuses a read-only token outright), and
//     the count they get is the one the summary route refused them, not a fact
//     about the library. They keep the plain card.
const showLibraryEmptyState = computed(
  () =>
    showEmptyState.value &&
    !gridFetchPending.value &&
    totalAllPicturesCountLoaded.value &&
    totalAllPicturesCount.value === 0 &&
    !isReadOnly.value &&
    !isScrapheapView.value &&
    !isSetOverlapView.value,
);

watch(showLibraryEmptyState, (shown) => {
  if (shown) emit("library-empty");
});

// The first count answers whether this is a first run. App.vue holds the
// telemetry question until it knows, so a fresh install meets the library
// before it meets the privacy dialog.
watch(totalAllPicturesCountLoaded, (loaded) => {
  // `pictures` is the count itself: `empty` waits on the empty state's
  // appearance delay, so it can still read false for an empty library here.
  if (loaded)
    emit("library-loaded", {
      empty: showLibraryEmptyState.value,
      pictures: totalAllPicturesCount.value,
    });
});

/**
 * Files chosen through the empty library's "Copy in pictures…".
 *
 * The same filter and the same notice the two drop paths use
 * (`useGridDragDrop`, `useWindowFileImport`) - an OS picker's `accept` is
 * advisory, so a button that skipped this would be the one import route that
 * accepts anything and says nothing. The project comes from App.vue, which
 * defaults it to the one being looked at.
 */
function importChosenFiles(chosen) {
  // `Array.from` rather than a bare `.filter`: the one caller emits a real
  // Array today, but the natural thing to hand a function named this is the
  // `FileList` off an `<input>`, which has no `.filter` and would throw here
  // rather than anywhere near the mistake. It also gives `offered` a length to
  // compare against below, so nothing reads the argument twice.
  const offered = Array.from(chosen ?? []);
  const files = offered.filter((file) => isSupportedImportFile(file));
  if (!files.length) {
    noticeStore.warning(UNSUPPORTED_FILES_NOTICE, {
      key: "import-unsupported-files",
    });
    return;
  }
  if (files.length !== offered.length) {
    noticeStore.warning(
      "Some of those files are not a supported image, video or archive, and were skipped.",
      { key: "import-unsupported-files" },
    );
  }
  emit("local-import", { files });
}

// The Inbox is empty for its period with no filter or search on: the one
// empty grid whose way out is a wider period rather than clearing a filter.
// The per-period counts ignore both, so with either on they would offer a
// period the narrowed grid cannot fill.
const inboxEmptyUnfiltered = computed(
  () =>
    isInboxView.value &&
    !filterChips(filterStore).length &&
    !searchStore.isSearchActive,
);
const inboxEmpty = computed(() =>
  inboxEmptyUnfiltered.value
    ? inboxEmptyState(inboxStore.period, inboxStore.counts)
    : null,
);
const inboxWiderPeriod = computed(() => inboxEmpty.value?.wider ?? null);
watch(
  () =>
    showEmptyState.value &&
    !emptyStateLoading.value &&
    inboxEmptyUnfiltered.value,
  (empty) => {
    if (empty) void inboxStore.refreshAllCounts();
  },
);

const emptyStateTitle = computed(() => {
  if (gridFetchPending.value) return "Loading…";
  if (imagesError.value) return "Couldn't load pictures";
  if (isSetOverlapView.value) {
    return "No overlap";
  }
  if (isScrapheapView.value) {
    return "No pictures in the scrap heap";
  }
  if (inboxEmpty.value) return inboxEmpty.value.title;
  // The `totalAllPicturesCount === 0` arm is what `LibraryEmptyState` now
  // answers; this branch is only reached for a view that has its own empty
  // question (scrap heap, set overlap) or a filter that matched nothing.
  return "No pictures match the current filters";
});

const emptyStateSubtitle = computed(() => {
  if (gridFetchPending.value) return "";
  if (imagesError.value) return imagesError.value;
  if (isSetOverlapView.value) {
    return "The picture sets have no overlap.";
  }
  if (isScrapheapView.value) {
    return "Are all your pictures that good?";
  }
  if (inboxEmpty.value) return inboxEmpty.value.subtitle;
  return "Try clearing filters, adjusting your search, or switching sets.";
});

const emptyStateImage = computed(() => {
  return isScrapheapView.value ? "/EmptyTrash.png" : "/Empty.png";
});

const isDarkThemeActive = computed(() => {
  const mode = String(userPrefsStore.themeMode || "dark").toLowerCase();
  if (mode === "dark") return true;
  if (mode === "light") return false;
  if (mode === "system") {
    return (
      typeof window !== "undefined" &&
      typeof window.matchMedia === "function" &&
      window.matchMedia("(prefers-color-scheme: dark)").matches
    );
  }
  return false;
});

const emptyStateImageStyle = computed(() => {
  if (!isDarkThemeActive.value) return {};
  return {
    filter: "invert(1) brightness(1.08) contrast(0.92)",
  };
});

// Armed while loading too, so a slow fetch shows "Loading…" rather than a
// blank grid. A load finishing does not re-arm a card already showing: it only
// swaps "Loading…" for the answer instead of blinking out and back. Watching
// the flag itself re-arms after the reset sites clear it mid-fetch.
watch([imagesLoading, filteredGridCount, emptyStateDelayPassed], ([, count]) => {
  if (count > 0 || sidebarStore.folderScanning) {
    if (emptyStateDelayTimer) {
      clearTimeout(emptyStateDelayTimer);
      emptyStateDelayTimer = null;
    }
    emptyStateDelayPassed.value = false;
    return;
  }
  if (emptyStateDelayPassed.value || emptyStateDelayTimer) return;
  emptyStateDelayTimer = setTimeout(() => {
    emptyStateDelayTimer = null;
    if (filteredGridCount.value === 0 && !sidebarStore.folderScanning) {
      emptyStateDelayPassed.value = true;
    }
  }, EMPTY_STATE_DELAY_MS);
});

// When scanning ends the grid will reload; reset the delay so the
// empty state only shows after images have had a chance to arrive.
watch(
  () => sidebarStore.folderScanning,
  (scanning) => {
    if (!scanning) {
      if (emptyStateDelayTimer) {
        clearTimeout(emptyStateDelayTimer);
        emptyStateDelayTimer = null;
      }
      emptyStateDelayPassed.value = false;
    }
  },
);

const gridImagesToRender = computed(() => {
  if (!allGridImages.value) {
    console.warn("allGridImages is undefined");
    return [];
  }

  const filtered = filterImagesByMediaType(allGridImages.value);
  return filtered.slice(renderStart.value, renderEnd.value);
});

// One key per drawn card that stays with its picture, so a card whose place in
// the list shifts is kept and not built again. A picture can be drawn twice:
// its next cards add their count.
const cardKeys = computed(() => {
  const drawn = new Map();
  return gridImagesToRender.value.map((img) => {
    if (!img.id) return `placeholder-${img.idx}`;
    const count = (drawn.get(img.id) ?? 0) + 1;
    drawn.set(img.id, count);
    return count === 1 ? `img-${img.id}` : `img-${img.id}-${count}`;
  });
});

const firstFocusableRenderedIndex = computed(
  () =>
    gridImagesToRender.value.find(
      (image) => image?.id && !isImageGhosted(image),
    )?.idx ?? -1,
);

/** The drawn card of the picture at `index` in the list, if there is one. */
function imageCardAt(index) {
  const place = gridImagesToRender.value.findIndex(
    (img) => img.idx === Number(index),
  );
  // The children, not a selector: that would walk every element in the cards.
  return [...(gridContainer.value?.children ?? [])].filter((element) =>
    element.classList.contains("image-card"),
  )[place];
}

function imageCardTabIndex(image) {
  return pictureGridTabIndex(image, {
    cursorIndex: cursorIdx.value,
    fallbackIndex: firstFocusableRenderedIndex.value,
    ghosted: isImageGhosted(image),
  });
}

function imageCardAriaLabel(image) {
  return pictureGridLabel(image, { video: isVideo(image) });
}

async function focusGridCursor(index) {
  await nextTick();
  imageCardAt(index)?.focus({ preventScroll: true });
}

function handleImageCardFocus(image) {
  if (!image?.id || isImageGhosted(image)) return;
  cursorIdx.value = image.idx;
  focusedImageId.value = image.id;
}

/** The place in the list of a drawn picture, or null. */
function drawnIdxOf(id) {
  if (id === null) return null;
  return gridImagesToRender.value.find((img) => img.id === id)?.idx ?? null;
}

// A card keeps the focus when pictures before it come or go, so the cursor
// goes with it.
const focusedImageId = ref(null);
watch(
  () => drawnIdxOf(focusedImageId.value),
  (now, before) => {
    if (now === null || before === null || cursorIdx.value !== before) return;
    if (document.activeElement?.classList.contains("image-card")) {
      cursorIdx.value = now;
    }
  },
);

// Batch fetch metadata (including thumbnail) for visible range
// ============================================================
// THUMBNAIL BATCH FETCH
// ============================================================
// The card fields a thumbnail batch is the authority for; everything else on a
// card belongs to whoever last wrote it.
const THUMBNAIL_BATCH_FIELDS = [
  "thumbnail",
  "thumbnail_width",
  "thumbnail_height",
  "square_crop_x",
  "square_crop_y",
  "square_crop_side",
  "faces",
  "detections",
  "penalised_tags",
];

/**
 * Ask for the thumbnails of the slots from `start` up to `end`, or only for
 * `meta.slots` between them.
 */
async function fetchThumbnailsBatch(start, end, meta = {}) {
  if (start === undefined || start === null) {
    start = renderStart.value;
  }
  if (end === undefined || end === null) {
    end = renderEnd.value;
  }

  const requestEpoch = thumbnailRequestEpoch.value;

  if (rangeCovers(pendingRanges, start, end)) {
    return;
  }
  if (!meta?.force && rangeCovers(loadedRanges.value, start, end)) {
    return;
  }
  const ranges = meta.slots?.map((slot) => [slot, slot + 1]) ?? [[start, end]];
  pendingRanges.push(...ranges);
  thumbnailRequestsOut += 1;
  // Fetch batch metadata for visible range
  try {
    let images = [];
    let ids = [];
    // Use allGridImages directly regardless of whether we're in a picture-set
    // view. The picture-set endpoint returns a flat leader-only list and
    // doesn't know about expanded stack members; slicing it with absolute
    // indices would overwrite expanded members with wrong images and leave
    // placeholder thumbnails permanently broken.
    images =
      meta.slots?.map((slot) => allGridImages.value[slot]) ??
      allGridImages.value.slice(start, end);
    // Prepare grid image objects
    const gridImages = images.map((img, idx) => ({
      ...img,
      score: img.score ?? 0,
      idx: meta.slots?.[idx] ?? start + idx, // Ensure idx is global index
      thumbnail: img?.thumbnail ?? null,
      faces: Array.isArray(img?.faces) ? img.faces : [],
      detections: Array.isArray(img?.detections) ? img.detections : [],
      penalised_tags: Array.isArray(img?.penalised_tags)
        ? img.penalised_tags
        : [],
      thumbnail_width: img?.thumbnail_width,
      thumbnail_height: img?.thumbnail_height,
      square_crop_x: img?.square_crop_x,
      square_crop_y: img?.square_crop_y,
      square_crop_side: img?.square_crop_side,
    }));
    // Synchronously pre-fill thumbnail URLs from imported_at so <img> elements
    // render immediately without waiting for the POST round trip. This is a
    // placeholder with a placeholder's lifetime: the POST below replaces it
    // with the server's own URL the moment that answers, because only the
    // server's `?v=` token moves when a bitmap is regenerated. The POST also
    // enriches face overlays and penalised-tag hints.
    for (let i = 0; i < gridImages.length; i++) {
      const gridImg = gridImages[i];
      if (!gridImg.thumbnail && gridImg.id && gridImg.imported_at) {
        const v = Math.floor(new Date(gridImg.imported_at).getTime() / 1000);
        const rawUrl = `/pictures/thumbnails/${gridImg.id}.webp?v=${v}`;
        gridImg.thumbnail = appendShareToken(
          rawUrl.startsWith("http") ? rawUrl : `${props.backendUrl}${rawUrl}`,
        );
        allGridImages.value[gridImg.idx] = {
          ...allGridImages.value[gridImg.idx],
          thumbnail: gridImg.thumbnail,
        };
      }
    }
    ids = Array.from(
      new Set(
        gridImages
          .filter((img) => img.id !== null && img.id !== undefined)
          .map((img) => String(img.id)),
      ),
    );
    let overlayNeedsRedraw = false;
    if (ids.length) {
      const thumbData = await getThumbnails(ids);
      if (requestEpoch !== thumbnailRequestEpoch.value) {
        return;
      }
      const requestedIds = new Set(ids);
      for (const gridImg of gridImages) {
        if (!requestedIds.has(String(gridImg.id))) {
          continue;
        }
        const thumbObj = thumbData[String(gridImg.id)];
        // The server owns the thumbnail URL. Its `?v=` token is the only thing
        // that moves when a bitmap is regenerated - the upgrade NULL-reset in
        // thumbnail_generation_task, a reference-folder source swap, an in-place
        // rotate - so the answer always replaces whatever the card is carrying,
        // including the `?v=<imported_at>` placeholder pre-filled just above.
        // That placeholder is a stand-in until this arrives, never a
        // replacement for it: gating on "didn't already have one" meant every
        // card with an imported_at kept a token derived from its import date,
        // which never changes again, and no regenerated thumbnail ever
        // repainted. A card the server reports no URL for keeps what it has,
        // so a still-processing picture is not blanked; a card that never had
        // one stays null and goes down the retry path below.
        const thumbnailUrl =
          thumbObj && thumbObj.thumbnail ? thumbObj.thumbnail : null;
        if (thumbnailUrl) {
          const previousThumbnail = gridImg.thumbnail || null;
          gridImg.thumbnail = appendShareToken(
            thumbnailUrl.startsWith("http")
              ? thumbnailUrl
              : `${props.backendUrl}${thumbnailUrl}`,
          );
          if (gridImg.id != null) {
            if (gridImg.thumbnail !== previousThumbnail) {
              thumbnailAssignedAtMap[gridImg.id] = performance.now();
            }
            thumbnailLoadedMap[gridImg.id] =
              (thumbnailLoadedMap[gridImg.id] || 0) + 1;
          }
        }
        // Faces, thumbnail dimensions and penalised_tags come from the same
        // authoritative record, whether or not it carried a URL.
        if (thumbObj) {
          const thumbWidth = Number(thumbObj.thumbnail_width);
          const thumbHeight = Number(thumbObj.thumbnail_height);
          if (!Number.isNaN(thumbWidth) && thumbWidth > 0) {
            gridImg.thumbnail_width = thumbWidth;
          }
          if (!Number.isNaN(thumbHeight) && thumbHeight > 0) {
            gridImg.thumbnail_height = thumbHeight;
          }
          // Face-weighted square-crop rectangle (bitmap pixel space). Nullable
          // while a picture is still (re)processing - leave undefined so the
          // square render path falls back to object-fit:cover centring until
          // the finder populates them, then upgrades reactively on the next
          // thumbnails fetch.
          // Guard null/undefined explicitly first: Number(null) is 0, which
          // would masquerade as a valid crop origin instead of falling back.
          const cropX =
            thumbObj.square_crop_x == null
              ? NaN
              : Number(thumbObj.square_crop_x);
          const cropY =
            thumbObj.square_crop_y == null
              ? NaN
              : Number(thumbObj.square_crop_y);
          const cropSide =
            thumbObj.square_crop_side == null
              ? NaN
              : Number(thumbObj.square_crop_side);
          gridImg.square_crop_x = Number.isFinite(cropX) ? cropX : undefined;
          gridImg.square_crop_y = Number.isFinite(cropY) ? cropY : undefined;
          gridImg.square_crop_side =
            Number.isFinite(cropSide) && cropSide > 0 ? cropSide : undefined;
        }
        gridImg.faces =
          thumbObj && Array.isArray(thumbObj.faces) ? thumbObj.faces : [];
        if (gridStore.showFaceBboxes && gridImg.faces.length) {
          overlayNeedsRedraw = true;
        }
        gridImg.detections =
          thumbObj && Array.isArray(thumbObj.detections)
            ? thumbObj.detections
            : [];
        if (gridStore.showDetections && gridImg.detections.length) {
          overlayNeedsRedraw = true;
        }
        gridImg.penalised_tags =
          thumbObj && Array.isArray(thumbObj.penalised_tags)
            ? thumbObj.penalised_tags
            : [];
      }
    }
    // Insert/update images at their correct indices
    if (requestEpoch !== thumbnailRequestEpoch.value) {
      return;
    }
    // id → current slot, for results whose slot moved while the batch was in
    // flight. Built once per batch (not per image) so the write-back stays linear,
    // and only when a picture is no longer in its slot: it walks the whole grid,
    // and a large library asks for thumbnails often, one picture at a time on a
    // retry (#3662).
    // First occurrence wins: an expanded stack can repeat a picture id, and the
    // leader row is the one a positional write would have targeted.
    let movedIndexById = null;
    const movedIndexOf = (id) => {
      if (!movedIndexById) {
        movedIndexById = new Map();
        for (let i = 0; i < allGridImages.value.length; i += 1) {
          const existingId = allGridImages.value[i]?.id;
          if (existingId == null) continue;
          const key = String(existingId);
          if (!movedIndexById.has(key)) movedIndexById.set(key, i);
        }
      }
      return movedIndexById.get(String(id));
    };
    for (let i = 0; i < gridImages.length; i++) {
      const img = gridImages[i];
      // Skip null-id slots: the snapshot was taken before the grid was fully
      // populated and a concurrent BG batch may have since written real data
      // into this slot. Writing a stale null-id object would wipe that data.
      if (img.id == null) {
        continue;
      }
      // Resolve the picture's CURRENT slot rather than trusting its old one.
      // gridImages was sliced out of allGridImages before the await above, and a
      // smart-score reposition (repositionImageBySmartScore → _spliceAndReinsert)
      // re-orders allGridImages *without* bumping thumbnailRequestEpoch, so the
      // epoch guard cannot catch it. Adding a penalised tag does exactly that: the
      // card moves, and a positional write-back would drop this refreshed
      // penalised_tags payload onto whichever picture now occupies the slot -
      // leaving the just-tagged card with stale data (no problem indicator) and
      // corrupting an unrelated card. The original index is still preferred when it
      // holds the right picture, so the common no-movement case is unchanged.
      let targetIndex = img.idx;
      if (String(allGridImages.value[targetIndex]?.id) !== String(img.id)) {
        const moved = movedIndexOf(img.id);
        if (moved === undefined) {
          // Picture left the grid entirely (filtered out, or collapsed into a
          // stack) - nothing to update.
          continue;
        }
        targetIndex = moved;
      }
      img.idx = targetIndex;
      // Merge what the batch owns into the card as it is NOW, rather than put
      // back the copy taken before the await: anything that changed while the
      // request was out (a star click, a tag, a stack count) lives on the
      // current card, and writing the stale copy over it reverted the rating
      // just made with the backend already holding the new one.
      const currentCard = allGridImages.value[targetIndex];
      const merged = { ...currentCard, idx: targetIndex };
      for (const field of THUMBNAIL_BATCH_FIELDS) merged[field] = img[field];
      // A batch that carried no URL keeps what the card has now.
      merged.thumbnail = img.thumbnail ?? currentCard?.thumbnail ?? null;
      merged.score = currentCard?.score ?? 0;
      allGridImages.value[targetIndex] = merged;
      if (img.thumbnail) {
        clearThumbnailRetry(img.id);
      } else {
        scheduleThumbnailRetry(img.id, targetIndex, requestEpoch);
      }
    }
    // Placeholders in the snapshot are filled by a later stream batch, which
    // then asks for this range again; marking it loaded now would refuse that.
    if (everySlotHasPicture(gridImages)) loadedRanges.value.push(...ranges);
    if (overlayNeedsRedraw) {
      triggerFaceOverlayRedraw();
    }
  } catch (err) {
    console.error("[BATCH ERROR]", err);
  } finally {
    pendingRanges = pendingRanges.filter(
      ([rangeStart, rangeEnd]) =>
        !ranges.some(([from, to]) => rangeStart === from && rangeEnd === to),
    );
    thumbnailRequestsOut -= 1;
    refreshCaptionedCards();
  }
}

// ============================================================
// SCROLL + VIEWPORT UPDATE
// ============================================================
/**
 * The part of the render window still to ask for, as `[start, end)`, or null.
 *
 * It runs from the first to the last slot no loaded range covers. A scroll
 * step moves the window a row or two, so the window as a whole is never inside
 * one loaded range and would otherwise be asked for again in full.
 */
function unloadedRenderWindow() {
  let start = Math.max(0, renderStart.value);
  let end = Math.min(allGridImages.value.length, renderEnd.value);
  // Read once, not through the reactive proxy at every slot: the scan runs on
  // each scroll step, over one range per batch loaded so far.
  const ranges = toRaw(loadedRanges.value);
  const loadedAt = (slot) =>
    ranges.some(([from, to]) => slot >= from && slot < to);
  while (start < end && loadedAt(start)) start++;
  while (end > start && loadedAt(end - 1)) end--;
  if (start >= end || rangeCovers(pendingRanges, start, end)) return null;
  return [start, end];
}

function updateVisibleThumbnails() {
  // Fetch exactly the render window. In square mode renderStart/renderEnd are
  // identical to visibleStart/End ± renderBuffer; in justified mode they are
  // additionally snapped outward to row boundaries, so fetching them keeps the
  // fetch window equal to what is actually painted (anti-blank-tile).
  const start = Math.max(0, renderStart.value);
  const end = Math.min(allGridImages.value.length, renderEnd.value);
  if (shouldSuppressVisibleWindowFetch(start, end)) {
    return;
  }

  // Lazily load members for expanded stacks that have scrolled into view.
  void loadExpandedStacksInView();

  if (!unloadedRenderWindow()) return;
  scheduleSharedPictureFetch();

  // A pending fetch is kept, not restarted: a scroll calls this at every step
  // for as long as it lasts, so a restarted one would not fire until it
  // stopped. The window is read when the timer fires, so the fetch asks for
  // wherever the grid is by then.
  if (thumbFetchTimeout) return;
  const requestEpoch = thumbnailRequestEpoch.value;
  thumbFetchTimeout = setTimeout(async () => {
    thumbFetchTimeout = null;
    if (requestEpoch !== thumbnailRequestEpoch.value) {
      return;
    }
    const range = unloadedRenderWindow();
    if (!range) return;
    await fetchThumbnailsBatch(range[0], range[1], {
      reason: "visible-window",
    });
  }, 80);
}

// ============================================================
// CLICK HANDLERS
// ============================================================
function handleImageCardClick(img, idx, event) {
  if (!img.id) return;
  // A ghosted tile is a placeholder for an undo decision, not content. It is
  // already in the Scrapheap, so selecting it would arm the selection bar
  // against a picture no bulk action can act on. Silent: the ghost's own
  // marking already says "not available", and a notice per click is noise.
  if (isImageGhosted(img)) return;
  // Suppress the synthesized click that fires right after a long-press touchend
  if (suppressTouchClickId.value === img.id) {
    suppressTouchClickId.value = null;
    return;
  }
  cursorIdx.value = idx;
  focusGridCursor(idx);
  const isCtrl = event.ctrlKey || event.metaKey;
  const isShift = event.shiftKey;
  let newSelection;
  const allGrid = allGridImages.value;
  // Only a shift-click reads the anchor; a plain click skips the grid walk.
  const anchorIndex =
    isShift && lastSelectedImageId.value != null
      ? allGrid.findIndex(
          (item) =>
            getPictureId(item?.id) === getPictureId(lastSelectedImageId.value),
        )
      : -1;
  if (isCtrl) {
    // Toggle selection
    newSelection = [...selectedImageIds.value];
    if (newSelection.includes(img.id)) {
      newSelection = newSelection.filter((id) => id !== img.id);
    } else {
      newSelection.push(img.id);
    }
    lastSelectedImageId.value = img.id;
  } else if (isShift && anchorIndex >= 0) {
    // Range select: select only the contiguous range between anchor and clicked item
    const start = Math.min(anchorIndex, idx);
    const end = Math.max(anchorIndex, idx);
    newSelection = allGrid
      .slice(start, end + 1)
      .map((i) => i.id)
      .filter(Boolean)
      // Ghosts inside the span are skipped silently: they read visually as
      // excluded cells already, so a selection count that included them would
      // be the surprising half.
      .filter((id) => !isImageGhosted(id));
    // Do NOT merge with previous selection; replace it
  } else if (isShift && anchorIndex < 0) {
    newSelection = [img.id];
    lastSelectedImageId.value = img.id;
  } else {
    // Single click (no ctrl/shift): select only this image
    lastSelectedImageId.value = img.id;
    // Already the only selected picture (the second click of a double-click):
    // a new array would re-run everything that reads the selection.
    const current = selectedImageIds.value;
    if (current.length === 1 && current[0] === img.id) return;
    newSelection = [img.id];
  }
  selectedImageIds.value = newSelection;
}

function handleThumbnailClick(img, idx, event) {
  if (!img.id) return;
  // Never open the lightbox on a ghost. The overlay is the full editing surface
  // and it FREEZES the sequence it opens on for its whole lifetime (§9.1), so
  // opening it on a picture that is seconds from leaving the grid offers a pile
  // of actions against a doomed object and pins a stale filmstrip while it does.
  if (isImageGhosted(img)) {
    event.stopPropagation();
    return;
  }
  // In touch-select mode, the toggle was already handled in handleTouchEnd.
  // Just suppress any synthesized click that slipped through.
  if (touchSelectMode.value) {
    event.stopPropagation();
    return;
  }
  const isCtrl = event.ctrlKey || event.metaKey;
  const isShift = event.shiftKey;
  if (isCtrl || isShift) {
    return handleImageCardClick(img, idx, event);
  }
  // Touch two-tap: first tap selects the image; second tap on the same
  // already-selected image opens the lightbox.
  if (lastPointerWasTouch.value) {
    lastPointerWasTouch.value = false;
    const alreadySoleSelection =
      selectedImageIds.value.length === 1 &&
      selectedImageIds.value[0] === img.id;
    if (alreadySoleSelection) {
      openLightbox(img);
    } else {
      selectedImageIds.value = [img.id];
      lastSelectedImageId.value = img.id;
      cursorIdx.value = idx;
    }
    event.stopPropagation();
    return;
  }
  // Desktop, double-click mode (the default): a click selects, and
  // handleThumbnailDblClick opens.
  if (userPrefsStore.gridOpenGesture !== "single") {
    handleImageCardClick(img, idx, event);
    event.stopPropagation();
    return;
  }
  // Desktop, single-click mode: open lightbox directly
  openLightbox(img);
  event.stopPropagation();
}

function handleThumbnailDblClick(img, event) {
  // In single-click mode the first click already opened the lightbox, and so
  // has a touch two-tap where the browser synthesises a dblclick after it.
  if (userPrefsStore.gridOpenGesture === "single" || lightboxOpen.value) return;
  if (!img?.id || isImageGhosted(img) || touchSelectMode.value) return;
  if (event.ctrlKey || event.metaKey || event.shiftKey) return;
  openLightbox(img);
}

// Clear selection when clicking grid background
function handleGridBackgroundClick(e) {
  if (!e.target.closest(".image-card")) {
    if (touchSelectMode.value) {
      exitTouchSelectMode();
    } else {
      selectedImageIds.value = [];
      lastSelectedImageId.value = null;
      cursorIdx.value = null;
    }
  }
}

// ── Context menu ─────────────────────────────────────────────────────────────

function handleImageContextMenu(img, event) {
  if (!img?.id) return;
  // No menu on a ghost - before the select-on-right-click side effect below,
  // which would otherwise put it in the selection. Every entry acts on the
  // selection, so the menu would be entirely disabled; and the one entry that
  // would make sense, Restore, is a second Undo affordance competing with the
  // receipt already counting down a few seconds away.
  if (isImageGhosted(img)) return;
  if (!selectedImageIds.value.includes(img.id)) {
    selectedImageIds.value = [img.id];
    lastSelectedImageId.value = img.id;
  }
  contextMenuImage.value = img;
  contextMenuClickedFace.value = null;
  contextMenuX.value = event.clientX;
  contextMenuY.value = event.clientY;
  contextMenuVisible.value = true;
}

function handleFaceBboxContextMenu(img, overlay, event) {
  if (!img?.id) return;
  if (!selectedImageIds.value.includes(img.id)) {
    selectedImageIds.value = [img.id];
    lastSelectedImageId.value = img.id;
  }
  contextMenuImage.value = img;
  contextMenuClickedFace.value = overlay.face;
  contextMenuX.value = event.clientX;
  contextMenuY.value = event.clientY;
  contextMenuVisible.value = true;
}

// ── Lightbox context menu ─────────────────────────────────────────
// The lightbox emits `request-context-menu` (media-area right-click or the
// Shift+F10 / ContextMenu key) with the currently-displayed image object and a
// screen position. Every action below is scoped to THIS one picture - the grid
// selection is never read or persistently mutated.

function handleLightboxContextMenuRequest(payload) {
  const img = payload?.image;
  if (!img?.id) return;
  lightboxCtxImage.value = img;
  lightboxCtxX.value = payload.clientX ?? 0;
  lightboxCtxY.value = payload.clientY ?? 0;
  lightboxCtxVisible.value = true;
}

async function handleLightboxSave() {
  await lightboxRef.value?.saveMedia?.(lightboxCtxImage.value);
}

async function handleLightboxSaveAs() {
  await lightboxRef.value?.saveMediaAs?.(lightboxCtxImage.value);
}

async function handleLightboxCopy() {
  await lightboxRef.value?.copyMedia?.(lightboxCtxImage.value);
}

function handleLightboxExtractFrame() {
  lightboxRef.value?.extractFrame?.(lightboxCtxImage.value);
}

function handleLightboxShare() {
  const img = lightboxCtxImage.value;
  if (!img?.id || !img?.format) return;
  // ShareDialog reads `contextMenuImage`; point it at the lightbox picture. The
  // grid menu is closed, so this does not affect any grid interaction.
  contextMenuImage.value = img;
  sharePicDialogOpen.value = true;
}

function handleLightboxReverseImageSearch() {
  const id = lightboxCtxImage.value?.id;
  if (id == null) return;
  if (detachedLightbox.store.isLightboxWindow) {
    detachedLightbox.store.sendGridAction("reverse-image-search", id);
    return;
  }
  const before = buildGridFetchKey();
  faceLikenessSearchFaceId.value = null;
  reverseImageSearchPictureIds.value = [id];
  // Reveal the results behind the lightbox and clear any text search.
  closeLightbox(false);
  searchStore.clearTextSearch();
  reloadIfSearchUnchanged(before);
}

function handleLightboxFindSimilarFaces(faceId) {
  if (!faceId) return;
  if (detachedLightbox.store.isLightboxWindow) {
    detachedLightbox.store.sendGridAction("find-similar-faces", faceId);
    return;
  }
  const before = buildGridFetchKey();
  reverseImageSearchPictureIds.value = [];
  faceLikenessSearchFaceId.value = faceId;
  // Same contract as the overlay's reverse-image-search sibling: the results
  // land in the grid BEHIND the lightbox, and while the lightbox is open every
  // grid mutation is deferred (§9.1), so without closing it the action looks
  // like it did nothing at all.
  closeLightbox(false);
  searchStore.clearTextSearch();
  reloadIfSearchUnchanged(before);
}

function openLightboxSegmentDialog(img) {
  const id = img?.id;
  if (id == null || isReadOnly.value) return;
  segmentTargetIds.value = [id];
  segmentPrompt.value = "";
  segmentDialogOpen.value = true;
}

// Explicit gestures can advance immediately. Keep writes in order for Undo,
// and never queue auto-repeats or a second delete of the last visible picture.
const pendingLightboxDeletes = new Set();
let lightboxDeleteTail = Promise.resolve();
let sidebarOwedForLightboxDeletes = false;

async function handleLightboxDelete(img = lightboxCtxImage.value, options) {
  const requested = options?.ids ?? (img?.id == null ? [] : [img.id]);
  if (!requested.length) return;
  if (isScrapheapView.value) {
    // Delete forever only advances after confirmation.
    if (
      !options?.repeat &&
      !deleteForeverOpen.value &&
      !deleteForeverLoading.value
    ) {
      await deleteSelected(requested);
    }
    return;
  }
  if (options?.repeat && pendingLightboxDeletes.size) return;
  const ids = requested.filter((id) => !pendingLightboxDeletes.has(String(id)));
  if (!ids.length) return;
  for (const id of ids) pendingLightboxDeletes.add(String(id));

  const previous = lightboxDeleteTail;
  let release;
  const done = new Promise((resolve) => {
    release = resolve;
  });
  lightboxDeleteTail = previous.then(() => done);
  let clearPreview;
  const gesture = {
    previous,
    cancelled: false,
    preview(resolved) {
      clearPreview = lightboxRef.value?.previewDelete?.(resolved);
    },
  };
  const unregister = onSessionReset(() => {
    gesture.cancelled = true;
  });
  try {
    const removed = await deleteSelected(
      ids,
      null,
      // The comparison's trays name every picture that goes: a folded stack must not take the kept ones too.
      options?.exact ? { has: () => true } : lightboxRef.value?.expandedStackIds?.(),
      gesture,
    );
    if (!gesture.cancelled && removed.length) {
      sidebarOwedForLightboxDeletes = true;
      leaveDeletedLightboxPictures(removed);
    }
  } finally {
    clearPreview?.();
    unregister();
    for (const id of ids) pendingLightboxDeletes.delete(String(id));
    if (sidebarOwedForLightboxDeletes && !pendingLightboxDeletes.size) {
      sidebarOwedForLightboxDeletes = false;
      emit("refresh-sidebar");
    }
    release();
  }
}

/** Step past pictures that just left, or close when none is left to show. */
function leaveDeletedLightboxPictures(ids) {
  if (!lightboxOpen.value || !ids.length) return;
  if (!lightboxRef.value?.removePictures?.(ids)) closeLightbox(false);
}

async function handleLightboxScrapheapRestore() {
  const id = lightboxCtxImage.value?.id;
  if (id == null) return;
  try {
    await restoreScrapheap([id]);
  } catch (err) {
    console.error("Failed to restore picture from the scrapheap", err);
    noticeStore.error(`Couldn't restore that picture. ${errorDetail(err)}`, {
      key: "scrapheap-restore-lightbox",
    });
    // The picture is still in the scrapheap: keep its tile and the lightbox.
    return;
  }
  removeImagesById([id]);
  closeLightbox(false);
  emit("refresh-sidebar");
  fetchAllGridImages().then(() => {
    loadedRanges.value = [];
    updateVisibleThumbnails();
  });
}

function handleContextMenuOpenTagPanel() {
  selectionBarRef.value?.openTagInput();
}

function handleContextMenuOpenPluginPanel() {
  selectionBarRef.value?.openPluginPanel();
}

function openSegmentDialog() {
  if (!selectedImageIds.value.length || isReadOnly.value) return;
  segmentTargetIds.value = null;
  segmentPrompt.value = "";
  segmentDialogOpen.value = true;
}

async function confirmSegment() {
  const source = Array.isArray(segmentTargetIds.value)
    ? segmentTargetIds.value
    : selectedImageIds.value;
  const ids = source
    .map((id) => Number(getPictureId(id)))
    .filter((id) => Number.isFinite(id) && id > 0);
  segmentDialogOpen.value = false;
  segmentTargetIds.value = null;
  if (!ids.length || !props.backendUrl) return;
  // Detection runs as a background GPU task. The grid card refreshes in place
  // on the resulting CHANGED_PICTURES event (detections is a card-content
  // field), and the lightbox reconciles too if open.
  const prompt = segmentPrompt.value.trim();
  let queued = 0;
  try {
    for (const chunk of requestChunks(ids, DETECT_MAX_IDS)) {
      await detectPictures(chunk, prompt);
      queued += chunk.length;
    }
  } catch (err) {
    console.error(
      `Object detection request failed after ${queued} of ${ids.length} pictures:`,
      err,
    );
    const what = queued
      ? `Object detection started for only ${queued.toLocaleString()} of ` +
        `${ids.length.toLocaleString()} pictures.`
      : "Couldn't start object detection.";
    noticeStore.error(`${what} ${errorDetail(err)}`, { key: "detect-objects" });
  }
  if (!queued) return;
  lightboxRef.value?.showSegmentation(ids.slice(0, queued));
  // Nudge the tasks poller so the activity light / Tasks-tab pulse appear
  // within one poll RTT instead of up to the 5 s idle interval later.
  tasksStore.nudge();
}

// Synchronous, so every run is heard: the lightbox's `detectionUpdate` prop
// only carries the last of two signals that arrive in one flush.
watch(
  () => wsStore.wsDetectionUpdate,
  (update) =>
    lightboxRef.value?.segmentationFinished?.(update?.pictureIds ?? []),
  { flush: "sync" },
);

const { detectFacesAgain } = useFaceRedetect();

function detectFacesOnSelection() {
  if (isReadOnly.value || !props.backendUrl) return;
  const ids = selectedImageIds.value
    .map((id) => Number(getPictureId(id)))
    .filter((id) => Number.isFinite(id) && id > 0);
  // The cards re-read their face boxes on the run's `faces` event.
  void detectFacesAgain(ids);
}

function sharePicture() {
  if (!contextMenuImage.value?.id || !contextMenuImage.value?.format) return;
  sharePicDialogOpen.value = true;
}

function onSharePicCreated() {
  const imgId = contextMenuImage.value?.id;
  if (imgId) {
    sharedPictureIds.value = new Set([...sharedPictureIds.value, imgId]);
  }
}

// ── Shared-picture IDs batch fetch ────────────────────────────────────────

let _sharedIdsFetchTimeout = null;

function scheduleSharedPictureFetch() {
  if (isReadOnly.value) return;
  if (_sharedIdsFetchTimeout) clearTimeout(_sharedIdsFetchTimeout);
  _sharedIdsFetchTimeout = setTimeout(async () => {
    const start = Math.max(0, visibleStart.value - renderBuffer.value);
    const end = Math.min(
      allGridImages.value.length,
      visibleEnd.value + renderBuffer.value,
    );
    const visibleSlice = allGridImages.value.slice(start, end);
    const ids = visibleSlice.map((img) => img.id).filter(Boolean);
    if (!ids.length) return;
    try {
      const body = await getSharedPictureIds(ids);
      const shared = new Set(body?.shared_ids ?? []);
      // Update: remove any id from the queried batch that is no longer shared,
      // and add any that are now shared. This keeps the set accurate when
      // tokens are later revoked.
      const nextShared = new Set(sharedPictureIds.value);
      for (const id of ids) {
        if (shared.has(id)) {
          nextShared.add(id);
        } else {
          nextShared.delete(id);
        }
      }
      sharedPictureIds.value = nextShared;
    } catch (e) {
      // Non-critical: the shared badge just stays as it was. Log it so a
      // persistently failing batch is visible rather than invisible.
      console.debug("Failed to refresh the shared-picture badges", e);
    }
  }, 300);
}

function openRevokeSharesDialog() {
  const img = contextMenuImage.value;
  if (!img?.id) return;
  revokeSharesPending.value = { pictureId: img.id };
  revokeSharesDialogOpen.value = true;
}

async function confirmRevokePictureShares() {
  const pending = revokeSharesPending.value;
  revokeSharesDialogOpen.value = false;
  revokeSharesPending.value = null;
  if (!pending?.pictureId) return;
  try {
    await revokeTokensByResource("picture", pending.pictureId);
    const next = new Set(sharedPictureIds.value);
    next.delete(pending.pictureId);
    sharedPictureIds.value = next;
  } catch (e) {
    console.error("[ImageGrid] Failed to revoke picture shares", e);
  }
}

// ============================================================
// TAGS + METADATA
// ============================================================

// updateColumns removed; columns is now controlled by prop

function updateDescriptionForImage(imageId, description) {
  const gridImg = allGridImages.value.find((img) => img && img.id === imageId);
  if (gridImg) {
    gridImg.description = description;
  }
  refreshGridImage(imageId);
}

// ============================================================
// LIFECYCLE
// ============================================================

watch(
  () => gridStore.thumbnailSize,
  () => {
    // Recalculate visibleStart and visibleEnd after rowHeight update
    nextTick(() => {
      updateRowHeightFromGrid();
      if (isJustifiedMode.value) {
        // Justified rows don't follow the uniform cols/rowHeight arithmetic
        // below - let the virtualizer derive the range from the packed model.
        recalculateVisibleRange();
        return;
      }
      const el = scrollWrapper.value;
      if (!el) return;
      let cardHeight = rowHeight.value;
      const scrollTop = el.scrollTop;
      const cols = gridStore.columns;
      // First visible row (may be partially visible)
      const firstVisibleRow = scrollTop / cardHeight;
      // Last visible row (may be partially visible)
      const lastVisibleRow = (scrollTop + el.clientHeight - 1) / cardHeight;
      const newVisibleStart = Math.floor(firstVisibleRow) * cols;
      const newVisibleEnd = Math.ceil(lastVisibleRow) * cols;
      visibleStart.value = newVisibleStart;
      visibleEnd.value = newVisibleEnd;
      updateVisibleThumbnails();
    });
  },
);

// Expose the grid DOM node to parent
defineExpose({
  gridEl: scrollWrapper,
  onGlobalKeyPress,
  updateVisibleThumbnails,
  expandAllStacks,
  collapseAllStacks,
  exportCurrentViewToZip,
  exportCurrentViewToFolder,
  getExportCount,
  removeImagesById,
  insertGridImagesById,
  refreshGridImage,
  // The stack badge's own reconcile. Separate from refreshGridImage because
  // `stack_count` is derived per stack and is absent from a card's /metadata
  // read, so the per-card refresh cannot repair it.
  refreshStackFacets,
  // The set tabs' reconcile, for the same reason: `set_ids` is a listing value.
  refreshSetIds,
  // Same shape, different value: a card's thumbnail URL comes from the batch
  // thumbnail endpoint and is absent from /metadata, so refreshGridImage alone
  // cannot repair a tile whose FILE changed (an in-place rotate, or an undo of
  // one arriving over the socket).
  refreshThumbnailUrls,
  // A bytes change (an in-place rotate, or an undo/redo of one over the socket)
  // moves the tile's shape and its bitmap from two different reads. This lands
  // them as one visual change; nothing that reacts to `pixels` should be doing
  // the two refreshes by hand.
  applyRotatedCards,
  refreshSmartScoreForImage,
  refetchInPlace,
  isImagesLoading: () => imagesLoading.value,
  isSearchResultsActive: () => searchResultsActive.value,
  isLightboxOpen: () => lightboxOpen.value,
  // The realtime sync reads `removed` and `restored` the other way round here.
  isScrapheapView: () => isScrapheapView.value,
  // The title bar's Detach Lightbox and Attach (#3331).
  detachLightbox: () => detachedLightbox.detach(),
  attachLightboxToMain: () => detachedLightbox.attachToMain(),
  markLightboxDeferredRefresh,
  // A picture removed elsewhere leaves the open lightbox the way one deleted
  // there does: the realtime sync hands the removed ids here.
  leaveDeletedLightboxPictures,
  hasPendingGridImages,
  clearFaceSelection,
  // Lets the sidebar's Scrapheap context menu reach the same consent-gated
  // empty-scrapheap flow the empty-state placeholder uses. The caller navigates
  // to the scrapheap view first, so the post-confirm grid refetch is correct.
  // It arrives mid-fetch by construction, which is why the confirm gates on a
  // purge already running rather than on the grid's load state.
  confirmEmptyScrapheap,
  // Lets the sidebar's person context menu arm the character-scoped face search
  // ("Suggest more pictures of <person>", #636). Same Tier-3 route as
  // confirmEmptyScrapheap above: sidebar → App.vue → this grid.
  suggestPicturesForCharacter: faceSuggest.arm,
  // The set twin, from the sidebar's set context menu (#1489).
  suggestPicturesForSet: setSuggest.arm,
  // The grid's rail (#2161), through App.vue: the selected pictures' own cards,
  // and the very paths a tile and the lightbox use to rate, favourite and tag
  // one, so the rail and the tile cannot disagree.
  cardsByIds,
  scoreOf: (img) =>
    isReadOnly.value
      ? (guestScoreMap.value.get(img.id) ?? img.score ?? 0)
      : img.score || 0,
  setScore,
  toggleFavourite,
  updateDescriptionForImage,
  handleLightboxChange,
});

// The cards by id, for `cardsByIds`. Rating and favouriting replace a card
// object rather than mutate it, so the rail looks its pictures up afresh.
const gridCardById = computed(() => indexCardsById(allGridImages.value));

/** The loaded cards for these ids, in the order given; unloaded ones skipped. */
function cardsByIds(ids) {
  return (ids ?? [])
    .map((id) => gridCardById.value.get(String(id)))
    .filter(Boolean);
}

// Queue a deferred in-place grid reconcile to run when the lightbox closes.
// Used by the realtime-sync decision table: while the lightbox is open we never
// raise a pill or reshuffle the grid under the frozen filmstrip; instead we
// flag the refetch so closeLightbox() applies the filter-removal / re-sort
// directly (see closeLightbox's pendingLightboxGridRefresh branch).
function markLightboxDeferredRefresh() {
  if (!lightboxOpen.value) return;
  pendingLightboxGridRefresh.value = true;
}

/**
 * True when a background fetch has parked a whole grid list for lightbox close.
 *
 * `closeLightbox` takes that branch first and assigns the parked list WHOLESALE,
 * clearing the deferral flags with it - so any in-place write made to the live
 * `allGridImages` while the lightbox was open is discarded, with nothing queued
 * to repair it. A caller that would otherwise write in place (the rotate
 * applier) asks this first and marks a deferred refresh instead.
 *
 * @returns {boolean}
 */
function hasPendingGridImages() {
  return pendingGridImages.value !== null;
}

// ============================================================
// SCRAPHEAP GHOST TILES
// ============================================================
// A move to the Scrapheap does not take its thumbnails away. The tiles stay
// exactly where they are, ghosted, for as long as the undo is one click away
// (the receipt's destructive dwell, hover-freeze and hidden-tab pause included);
// only when that window closes does the grid close the gap. Undo inside the
// window un-ghosts them in place, with no refetch and no flash.
//
// The state machine and its clock live in `useOperationStore` - deliberately,
// because the clock IS the receipt's. Everything here is the grid's half:
// which tiles carry the flag, and the imperative collapse when the store hands
// the ids back.
//
// The virtualisation rule is untouched: ghosting FLAGS items, it never
// restructures `allGridImages` or `lastFetchedGridImages`. The only array
// mutation is the collapse, which goes through `removeImagesById` exactly as a
// plain delete always did.

const ghostedIdSet = computed(() => {
  // Not in the Scrapheap view. There these pictures are not on their way out,
  // they have arrived - a ghosted tile would mean the opposite of what it means
  // in the grid, and the view already renders the real auto-purge countdown.
  if (isScrapheapView.value) return null;
  const ids = operationStore.ghostPictureIds;
  if (!ids || !ids.length) return null;
  return new Set(ids.map((id) => String(getPictureId(id))));
});

function isImageGhosted(img) {
  const set = ghostedIdSet.value;
  if (!set) return false;
  const pictureId = getPictureId(img?.id ?? img);
  return pictureId !== null && set.has(String(pictureId));
}

/** Index-based form, for the keyboard cursor's skip scan. */
function isGridIndexGhosted(index) {
  const set = ghostedIdSet.value;
  if (!set) return false;
  const img = allGridImages.value?.[index];
  const pictureId = getPictureId(img?.id);
  return pictureId !== null && set.has(String(pictureId));
}

// A ghost is never in the selection and never under the cursor: every bulk
// action reads the selection, and arming one against pictures that are already
// in the Scrapheap is the trap this whole state exists to avoid.
watch(ghostedIdSet, (set) => {
  if (!set || !set.size) return;
  const isGhostId = (id) => set.has(String(getPictureId(id)));
  if (selectedImageIds.value.some(isGhostId)) {
    selectedImageIds.value = selectedImageIds.value.filter(
      (id) => !isGhostId(id),
    );
  }
  if (
    lastSelectedImageId.value != null &&
    isGhostId(lastSelectedImageId.value)
  ) {
    lastSelectedImageId.value = null;
  }
  if (cursorIdx.value !== null && isGridIndexGhosted(cursorIdx.value)) {
    cursorIdx.value = null;
  }
});

// Any full refetch rebuilds the grid without the scrapheaped pictures, so there
// is nothing left to grey out. Forget the set SILENTLY - no collapse, and the
// receipt is untouched, because undo is still on offer, it just has no tiles to
// put back in this view any more.
watch(allGridImages, () => {
  if (operationStore.ghostState !== GHOST_PENDING) return;
  const present = new Set(
    rawRows(allGridImages.value).map((img) => String(getPictureId(img?.id))),
  );
  const anyGone = operationStore.ghostPictureIds.some(
    (id) => !present.has(String(getPictureId(id))),
  );
  if (anyGone) operationStore.dropGhosts();
});

// The store hands back the ids whose window has closed. Behind an open
// lightbox nobody sees the gap close, and each delete there ends the one
// before it: rebuilding a large grid per delete held up the next one (#4156).
// They are dropped together once the deletes pause, or as the lightbox closes.
// In the Scrapheap view those pictures have arrived rather than left (see
// `ghostedIdSet`), so the window closes without taking their tiles away. A redo
// of a move ghosts its pictures from wherever the user stands, this view
// included.
const LIGHTBOX_COLLAPSE_DELAY_MS = 1000;
let ghostCollapseTimer = null;

function collapseEndedGhosts() {
  clearTimeout(ghostCollapseTimer);
  ghostCollapseTimer = null;
  const doomed = operationStore.takeCollapsingGhosts();
  if (doomed.length && !isScrapheapView.value) void collapseGhostedImages(doomed);
}

watch(
  () => operationStore.collapsingPictureIds,
  (ids) => {
    if (!ids || !ids.length) return;
    if (!lightboxOpen.value) {
      collapseEndedGhosts();
      return;
    }
    clearTimeout(ghostCollapseTimer);
    ghostCollapseTimer = setTimeout(
      collapseEndedGhosts,
      LIGHTBOX_COLLAPSE_DELAY_MS,
    );
  },
);
onUnmounted(() => clearTimeout(ghostCollapseTimer));

/** Pixel top of a grid item, in whichever layout mode is active. */
function gridItemTopOffset(index) {
  if (index == null || index < 0) return null;
  if (isJustifiedMode.value) {
    const layout = justifiedLayout.value;
    if (!layout || !layout.rowOffsets?.length) return null;
    const row = rowOfIndex(layout.rowStarts, index);
    if (row < 0) return null;
    const top = layout.rowOffsets[row];
    return typeof top === "number" ? top : null;
  }
  const cols = Math.max(1, gridStore.columns || 1);
  return Math.floor(index / cols) * rowHeight.value;
}

/**
 * Run a change to the grid list and keep the view on the same picture.
 *
 * Folding a new stack removes tiles, often above the view, and every later
 * picture moves up. See `utils/scrollAnchor.js` for which picture is kept.
 *
 * @param {() => void} change - updates `allGridImages` synchronously.
 */
async function keepViewAnchored(change) {
  const wrapper = scrollWrapper.value;
  const anchor = wrapper
    ? captureScrollAnchor(
        allGridImages.value,
        gridItemTopOffset,
        wrapper.scrollTop,
      )
    : null;
  change();
  if (!anchor) return;
  await nextTick();
  const target = resolveScrollAnchor(
    anchor,
    allGridImages.value,
    gridItemTopOffset,
  );
  if (target !== null && Math.abs(target - wrapper.scrollTop) > 1) {
    wrapper.scrollTop = target;
    updateVisibleThumbnails();
  }
}

/**
 * Drop the ghosted tiles and close the gap, without yanking the viewport.
 *
 * The collapse is on a timer, which is the one thing the grid's own rules never
 * do (the pills exist so nothing reshuffles under the user unprompted). What
 * makes it acceptable is that content the user is actually looking at does not
 * move: anchor on the topmost item still on screen, remove, then put that item
 * back under the same pixel. Ghosts below the fold move nothing; ghosts on
 * screen close their gap in plain sight, which is the expected consequence of
 * the sentence the receipt just read out; ghosts scrolled off the top would
 * otherwise drag the whole view up under someone who has moved on.
 */
async function collapseGhostedImages(ids) {
  const wrapper = scrollWrapper.value;
  const scrollTop = wrapper ? wrapper.scrollTop : 0;
  let anchorId = null;
  let anchorOffset = 0;
  if (wrapper && scrollTop > 0) {
    const doomed = new Set(
      ids.map((id) => String(getPictureId(id))).filter((id) => id !== "null"),
    );
    const list = rawRows(allGridImages.value);
    for (let i = 0; i < list.length; i += 1) {
      const pictureId = getPictureId(list[i]?.id);
      if (pictureId === null || doomed.has(String(pictureId))) continue;
      const top = gridItemTopOffset(i);
      if (top === null) break;
      if (top >= scrollTop) {
        anchorId = pictureId;
        anchorOffset = top - scrollTop;
        break;
      }
    }
  }

  // Ghosts are pictures that went to the Scrapheap or another library.
  removeImagesById(ids, { leftLibrary: true });

  if (anchorId === null || !wrapper) return;
  await nextTick();
  const newIndex = rawRows(allGridImages.value).findIndex(
    (img) => getPictureId(img?.id) === anchorId,
  );
  if (newIndex < 0) return;
  const newTop = gridItemTopOffset(newIndex);
  if (newTop === null) return;
  const target = Math.max(0, newTop - anchorOffset);
  // Sub-pixel churn is not worth a scroll write (and would fight momentum).
  if (Math.abs(target - wrapper.scrollTop) > 1) {
    wrapper.scrollTop = target;
  }
}

/**
 * The fetched rows without the removed pictures.
 *
 * A folded load lists a stack by one row, its cover. When the cover left the
 * library and the grid holds the stack's other members, the next of them
 * takes its row, as the server makes it the cover. Dropping the row alone took
 * every other member of an open stack off screen until a reload. Only for
 * pictures that left the library: the held members are the whole stack, not
 * this view's part of it, so after a picture only leaves the view (a person or
 * a set taken off it) the next member may not belong here. For the same
 * reason only a row that led its held list hands it on. A filtered view, such
 * as a person's, lists a stack by its first member in the view, and when that
 * is not the cover, the next held member may not be in the view either.
 *
 * @param {Array<Object>} rows - the fetched rows.
 * @param {(img: Object) => boolean} isRemoved
 * @param {Map<string, {ids: Array<string>, images: Array<Object>}>} members -
 *   the held member lists, without the removed pictures.
 * @param {Map<string, {ids: Array<string>, images: Array<Object>}>} heldBefore -
 *   the same lists before the removal.
 * @returns {Array<Object>}
 */
function withoutRemovedRows(rows, isRemoved, members, heldBefore) {
  const listed = new Set(
    rows.filter((img) => !isRemoved(img)).map(getPictureStackId),
  );
  return rows.flatMap((img) => {
    if (!isRemoved(img)) return [img];
    const stackId = getPictureStackId(img);
    if (!stackId || listed.has(stackId)) return [];
    const before = heldBefore.get(stackId);
    const leader = before?.ids?.[0] ?? before?.images?.[0]?.id;
    if (leader == null || String(leader) !== String(img.id)) return [];
    const entry = members.get(stackId);
    const images = entry?.images ?? [];
    const firstId = entry?.ids?.[0];
    const cover =
      firstId == null
        ? images[0]
        : images.find((member) => String(member?.id) === String(firstId));
    if (!cover) return [];
    listed.add(stackId);
    const count = entry.ids.length || images.length;
    return [{ ...cover, stack_count: count, stackCount: count }];
  });
}

/**
 * Remove images by ID (for event-driven removal).
 *
 * @param {Array<string|number|Object>} imageIds
 * @param {{leftLibrary?: boolean}} [options] - `leftLibrary` when the pictures
 *   went to the Scrapheap or another library, so a removed cover hands its
 *   row to the stack's next held member (`withoutRemovedRows`).
 */
function removeImagesById(imageIds, { leftLibrary = false } = {}) {
  if (!Array.isArray(imageIds) || !imageIds.length) {
    return;
  }
  const dIds = new Set(
    imageIds.map((id) => getPictureId(id)).filter((id) => id !== null),
  );
  noteImagesRemoved(dIds);
  const removeId = (img) => dIds.has(getPictureId(img?.id));
  allGridImages.value = rawRows(allGridImages.value).filter(
    (img) => !removeId(img),
  );
  const heldBefore = expandedStackMembers.value;
  const nextMembers = new Map();
  for (const [stackId, entry] of heldBefore.entries()) {
    const ids = Array.isArray(entry?.ids) ? entry.ids : [];
    const images = Array.isArray(entry?.images) ? entry.images : [];
    const nextIds = ids.filter((id) => !dIds.has(getPictureId(id)));
    const nextImages = images.filter((img) => !removeId(img));
    if (nextIds.length || nextImages.length) {
      nextMembers.set(stackId, { ids: nextIds, images: nextImages });
    }
  }
  expandedStackMembers.value = nextMembers;
  if (Array.isArray(lastFetchedGridImages.value)) {
    const rows = rawRows(lastFetchedGridImages.value);
    lastFetchedGridImages.value = leftLibrary
      ? withoutRemovedRows(rows, removeId, nextMembers, heldBefore)
      : rows.filter((img) => !removeId(img));
  }
  selectedImageIds.value = selectedImageIds.value.filter(
    (id) => !dIds.has(getPictureId(id)),
  );
  resetThumbnailState();
  rebuildGridImagesFromLastFetch();
  void refreshExpandedStacksAfterFetch();
}

/**
 * How many pictures an export of *images* writes: `covers` without whole
 * stacks, which is every picture when the export *named* them by id and a
 * stack once when it sends the view's query; `all` counts every picture in a
 * stack, by its badge or by the members drawn, whichever is more. The server
 * folds only live stacks, so in the Scrapheap every binned picture counts on
 * its own.
 */
function countExportPictures(images, named) {
  const stacks = new Map();
  let singles = 0;
  for (const img of images) {
    if (!img?.id) continue;
    const stackId = getPictureStackId(img);
    if (stackId == null || isScrapheapView.value) {
      singles += 1;
      continue;
    }
    const entry = stacks.get(stackId) ?? { drawn: 0, badge: 0 };
    entry.drawn += 1;
    entry.badge = Math.max(entry.badge, getStackBadgeCount(img));
    stacks.set(stackId, entry);
  }
  let all = singles;
  let pictures = singles;
  for (const { drawn, badge } of stacks.values()) {
    all += Math.max(drawn, badge);
    pictures += drawn;
  }
  return { covers: named ? pictures : singles + stacks.size, all };
}

function getExportCount() {
  return {
    selectedCount: selectedExportCount.value,
    totalCount: countExportPictures(
      allGridImages.value,
      searchStore.textMatchesOnly,
    ),
  };
}

// ============================================================
// EXPORT
// ============================================================
/**
 * Whether the selection holds every picture the grid has drawn.
 *
 * Export lives on the selection pill (#2160), so a whole view is Ctrl+A, then
 * Export. Ctrl+A selects the cells the grid holds, which are stack leaders and
 * whatever has streamed in so far; the view itself is more than that. Cells
 * still waiting for their picture, and ghosts, never block the answer - but a
 * grid with no picture drawn yet (empty, or every cell still loading) is no
 * evidence the selection is the view, so the selection goes by id then.
 */
function selectionCoversView() {
  const selected = new Set(
    selectedImageIds.value.map((id) => String(getPictureId(id))),
  );
  const ghosts = ghostedIdSet.value;
  let sawPicture = false;
  for (const img of allGridImages.value) {
    const id = getPictureId(img?.id);
    if (id == null) continue;
    sawPicture = true;
    if (!selected.has(String(id)) && !ghosts?.has(String(id))) return false;
  }
  return sawPicture;
}

/**
 * Whether exporting the selection sends the view's query instead of its ids.
 *
 * The query takes a stack's cover alone, so a selection holding more than one
 * picture of a stack, picked from an expanded one, goes by id. Not while cells
 * still wait for their picture: only the query reaches those.
 */
function selectionExportsView() {
  if (!selectionCoversView()) return false;
  if (allGridImages.value.some((img) => getPictureId(img?.id) == null)) {
    return true;
  }
  const picked = selectedPictures.value;
  return countExportPictures(picked, false).covers === picked.length;
}

/**
 * The pictures an export sends: the selected ids, or the view's own query when
 * nothing is selected or the selection stands for the whole view
 * (`selectionExportsView`) - which is what the toolbar's whole-grid export
 * sent, collapsed stack members and the unloaded tail included. A search
 * narrowed to "In text" sends the ids of the pictures the grid holds, ghosts
 * left out: the server's search has no such filter, so the query would export
 * every result. Returned as `{ query, ids }`, with `ids` null when the query
 * names the pictures.
 *
 * Null, after a notice, when that narrowed list is empty: an export naming no
 * picture and no query is read by the server as the whole library.
 */
function exportPictureParams() {
  let ids = selectedImageIds.value;
  if (!ids?.length || selectionExportsView()) {
    if (!searchStore.textMatchesOnly) {
      return { query: buildPictureIdsQueryParams(), ids: null };
    }
    const ghosts = ghostedIdSet.value;
    ids = allGridImages.value
      .map((img) => getPictureId(img?.id))
      .filter((id) => id !== null && !ghosts?.has(id));
    if (!ids.length) {
      noticeStore.warning("Nothing to export: no pictures in view.", {
        key: "export-empty",
      });
      return null;
    }
  }
  return { query: "", ids: ids.map(getPictureId) };
}

async function exportCurrentViewToZip(options = {}) {
  const exportType = options.exportType || "full";
  const captionMode = options.captionMode || "description";
  const tagFormat = options.tagFormat || "spaces";
  const includeCharacterName = options.includeCharacterName !== false;
  const useOriginalFileNames = options.useOriginalFileNames === true;
  const resolution = options.resolution || "original";
  const bboxMode = options.bboxMode || "none";
  const keepGenerationData = options.keepGenerationData === true;
  const selection = exportPictureParams();
  if (selection === null) return;
  const extraParams = new URLSearchParams();
  if (exportType) {
    extraParams.append("export_type", exportType);
  }
  if (captionMode) {
    extraParams.append("caption_mode", captionMode);
  }
  if (captionMode === "tags" && tagFormat === "underscores") {
    extraParams.append("tag_format", "underscores");
  }
  if (includeCharacterName) {
    extraParams.append("include_character_name", "true");
  }
  if (useOriginalFileNames) {
    extraParams.append("use_original_file_names", "true");
  }
  if (options.includeStackMembers === true) {
    extraParams.append("include_stack_members", "true");
  }
  if (resolution) {
    extraParams.append("resolution", resolution);
  }
  if (bboxMode && bboxMode !== "none") {
    extraParams.append("bbox_mode", bboxMode);
  }
  // Stripped unless the Share panel and Export row says keep (#2417).
  if (keepGenerationData) {
    extraParams.append("keep_generation_data", "true");
  }
  const extraParamString = extraParams.toString();
  const exportQuery = [selection.query, extraParamString]
    .filter(Boolean)
    .join("&");

  try {
    exportProgress.visible = true;
    exportProgress.status = "starting";
    exportProgress.processed = 0;
    exportProgress.total = 0;
    exportProgress.message = "Preparing export...";
    exportProgress.cancelRequested = false;

    const startBody = await startExport(exportQuery, selection.ids);
    const taskId = startBody?.task_id;
    if (!taskId) {
      throw new Error("Missing task_id from export response.");
    }

    // No deadline: the server ends every export as completed, failed or
    // cancelled, and
    // answers 404 once it has lost the task. A large export can run well past
    // ten minutes. A status request with no answer is sent again, since the
    // export runs on without the connection, and Abort or closing the grid
    // ends the loop while the server stays out of reach.
    let downloadUrl = null;
    for (;;) {
      if (exportProgress.cancelRequested) {
        await endCancelledExport(taskId);
        return;
      }
      let statusBody;
      try {
        statusBody = await getExportStatus(taskId);
      } catch (err) {
        if (!noServerAnswer(err) || gridUnmounted) throw err;
        console.warn("[EXPORT] No answer to the status poll; retrying.", err);
        exportProgress.message = "Reconnecting to the server…";
        await sleep(1000);
        continue;
      }
      const status = statusBody?.status;
      exportProgress.status = status || "in_progress";
      exportProgress.processed = statusBody?.processed || 0;
      exportProgress.total = statusBody?.total || 0;
      exportProgress.message =
        status === "completed"
          ? "Finalizing download..."
          : "Exporting images...";
      if (status === "completed") {
        downloadUrl = statusBody?.download_url;
        break;
      }
      if (status === "failed") {
        throw new Error("Export failed on server.");
      }
      // A cancel sent from elsewhere by the same starter. Ending it here
      // also drops the task on the server.
      if (status === "cancelled") {
        await endCancelledExport(taskId);
        return;
      }
      await sleep(1000);
    }

    if (exportProgress.cancelRequested) {
      await endCancelledExport(taskId);
      return;
    }

    const { blob, filename } = await downloadExport(downloadUrl);

    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    setTimeout(() => {
      URL.revokeObjectURL(link.href);
      document.body.removeChild(link);
      exportProgress.visible = false;
      exportProgress.status = "idle";
      exportProgress.message = "";
    }, 2000);
  } catch (e) {
    exportProgress.status = "failed";
    exportProgress.message = "Export failed";
    console.error("ZIP export failed", e);
    noticeStore.error(`Export failed. ${errorDetail(e)}`, { key: "export-zip",
    });
    setTimeout(() => {
      exportProgress.visible = false;
      exportProgress.status = "idle";
      exportProgress.message = "";
    }, 4000);
  }
}

function abortExport() {
  if (!exportProgress.visible) return;
  exportProgress.cancelRequested = true;
}

/**
 * End an export the person aborted, on the server as well as here. Without
 * the cancel, the server built the whole ZIP, or wrote every picture into the
 * folder and opened it, after the card had already said "cancelled".
 *
 * A folder export (one with a `destination`) says "stopped" only once the
 * server has taken the cancel: otherwise it keeps writing into the person's
 * folder. The server answers "completed" when every picture was already
 * written, and then the export is reported as finished. A ZIP that was not
 * stopped is only a file nobody downloads, which the server removes later,
 * and a share token is never allowed to cancel, so that case stays quiet.
 */
async function endCancelledExport(taskId, { destination = null } = {}) {
  exportProgress.status = "cancelled";
  exportProgress.message = "Export cancelled.";
  exportProgress.visible = false;
  let answer;
  try {
    answer = await cancelExport(taskId);
  } catch (err) {
    console.warn("[EXPORT] The server did not take the cancel for", taskId, err);
    if (destination) {
      noticeStore.warning(
        "Could not stop the export on the server. It may keep writing pictures into the folder.",
        { key: "export-folder" },
      );
    }
    return;
  }
  if (!destination) return;
  if (answer?.status === "completed") {
    noticeStore.info(
      `The export finished before it could be stopped. The pictures are in ${destination}.`,
      { key: "export-folder" },
    );
    return;
  }
  noticeStore.info(
    "Export stopped. The pictures written so far stay in the folder.",
    { key: "export-folder" },
  );
}

// Local-owner counterpart to exportCurrentViewToZip (#291): writes straight
// into a folder on this machine instead of packaging a ZIP to download, then
// the server opens that folder in the host file manager once done.
async function exportCurrentViewToFolder(options = {}) {
  const destination = options.destination;
  if (!destination) return;
  const exportType = options.exportType || "full";
  const captionMode = options.captionMode || "description";
  const tagFormat = options.tagFormat || "spaces";
  const includeCharacterName = options.includeCharacterName !== false;
  const useOriginalFileNames = options.useOriginalFileNames === true;
  const resolution = options.resolution || "original";
  const bboxMode = options.bboxMode || "none";
  const keepGenerationData = options.keepGenerationData === true;
  const selection = exportPictureParams();
  if (selection === null) return;
  const extraParams = new URLSearchParams();
  extraParams.append("destination", destination);
  if (exportType) {
    extraParams.append("export_type", exportType);
  }
  if (captionMode) {
    extraParams.append("caption_mode", captionMode);
  }
  if (captionMode === "tags" && tagFormat === "underscores") {
    extraParams.append("tag_format", "underscores");
  }
  if (includeCharacterName) {
    extraParams.append("include_character_name", "true");
  }
  if (useOriginalFileNames) {
    extraParams.append("use_original_file_names", "true");
  }
  if (options.includeStackMembers === true) {
    extraParams.append("include_stack_members", "true");
  }
  if (resolution) {
    extraParams.append("resolution", resolution);
  }
  if (bboxMode && bboxMode !== "none") {
    extraParams.append("bbox_mode", bboxMode);
  }
  // Stripped unless the Share panel and Export row says keep (#2417).
  if (keepGenerationData) {
    extraParams.append("keep_generation_data", "true");
  }
  const extraParamString = extraParams.toString();
  const exportQuery = [selection.query, extraParamString]
    .filter(Boolean)
    .join("&");

  try {
    exportProgress.visible = true;
    exportProgress.status = "starting";
    exportProgress.processed = 0;
    exportProgress.total = 0;
    exportProgress.message = "Preparing export...";
    exportProgress.cancelRequested = false;

    const startBody = await startFolderExport(exportQuery, selection.ids);
    const taskId = startBody?.task_id;
    if (!taskId) {
      throw new Error("Missing task_id from export response.");
    }

    // No deadline, as in exportCurrentViewToZip.
    let completedBody = null;
    for (;;) {
      if (exportProgress.cancelRequested) {
        await endCancelledExport(taskId, { destination });
        return;
      }
      let statusBody;
      try {
        statusBody = await getExportStatus(taskId);
      } catch (err) {
        if (!noServerAnswer(err) || gridUnmounted) throw err;
        console.warn("[EXPORT] No answer to the status poll; retrying.", err);
        exportProgress.message = "Reconnecting to the server…";
        await sleep(1000);
        continue;
      }
      const status = statusBody?.status;
      exportProgress.status = status || "in_progress";
      exportProgress.processed = statusBody?.processed || 0;
      exportProgress.total = statusBody?.total || 0;
      exportProgress.message =
        status === "completed" ? "Opening folder..." : "Exporting images...";
      if (status === "completed") {
        completedBody = statusBody;
        break;
      }
      if (status === "failed") {
        throw new Error("Export failed on server.");
      }
      // As in exportCurrentViewToZip.
      if (status === "cancelled") {
        await endCancelledExport(taskId, { destination });
        return;
      }
      await sleep(1000);
    }

    // An Abort that came while the last poll was answering "completed" is too
    // late: every picture is written and the folder is open, so say so.
    const count = exportProgress.processed;
    // The folder the picker returned, not one read back off the status route:
    // that route is any_token (a share token polls its own ZIP export through
    // it), so it no longer reports the absolute host path it wrote to. The
    // server resolves that path before writing, so it can differ from this one
    // (a symlink, a trailing slash, a `..`) - this is the spelling the person
    // actually chose, which is the one they recognise anyway.
    const resolvedDestination = destination;
    if (completedBody.opened === false) {
      noticeStore.warning(
        `Exported ${count} picture${count === 1 ? "" : "s"} to ${resolvedDestination}, ` +
          `but couldn't open it - no desktop file manager found on the machine running PixlStash.`,
        { key: "export-folder" },
      );
    } else {
      noticeStore.success(
        `Exported ${count} picture${count === 1 ? "" : "s"} to ${resolvedDestination}.`,
        { key: "export-folder" },
      );
    }
    setTimeout(() => {
      exportProgress.visible = false;
      exportProgress.status = "idle";
      exportProgress.message = "";
    }, 2000);
  } catch (e) {
    exportProgress.status = "failed";
    exportProgress.message = "Export failed";
    console.error("Folder export failed", e);
    const status = e?.response?.status;
    const message =
      status === 403
        ? "Exporting to a folder only works from the machine running PixlStash itself."
        : status === 404
          ? "That folder isn't available on the machine running PixlStash. Pick a different destination."
          : `Export failed. ${errorDetail(e)}`;
    noticeStore.error(message, { key: "export-folder" });
    setTimeout(() => {
      exportProgress.visible = false;
      exportProgress.status = "idle";
      exportProgress.message = "";
    }, 4000);
  }
}

// ============================================================
// SEARCH
// ============================================================
/** Drop every non-text search mode. Called before arming a new one. */
function resetFaceAndImageSearches() {
  searchStore.clearPictureSearches();
  clearCharacterFaceSearch();
  clearSetSuggestSearch();
}

// The store outlives the grid. App unmounts it for Workflows, Insights and the
// other screens, and a search still armed there came back on return, over a
// workflow's "Show N pictures". The grid's own state used to end with it.
onUnmounted(() => searchStore.clearPictureSearches());

/**
 * Load the grid when a picture search starts with the state it already had,
 * such as a retry after a failed load. The view watcher sees no change then.
 *
 * @param {string} before - `buildGridFetchKey()` from before the start.
 */
function reloadIfSearchUnchanged(before) {
  if (before !== buildGridFetchKey()) return;
  fetchAllGridImages({ force: true, showProgress: true });
}

/**
 * The result pill's Clear search. Writes state only: the view watcher reloads
 * the grid for it, at once, also while an import holds back other reloads.
 */
function clearSearchQuery() {
  resetFaceAndImageSearches();
  searchStore.clearTextSearch();
}

function handleReverseImageSearch() {
  const ids = selectedImageIds.value?.length
    ? selectedImageIds.value.slice()
    : [];
  if (!ids.length) {
    // Fallback: just the right-clicked image
    const imgId = contextMenuImage.value?.id;
    if (!imgId) return;
    ids.push(imgId);
  }
  const before = buildGridFetchKey();
  faceLikenessSearchFaceId.value = null;
  clearCharacterFaceSearch();
  clearSetSuggestSearch();
  reverseImageSearchPictureIds.value = ids;
  // Clear any active text search so the two modes don't overlap.
  searchStore.clearTextSearch();
  reloadIfSearchUnchanged(before);
}

function handleFindSimilarFaces(faceId) {
  if (!faceId) return;
  const before = buildGridFetchKey();
  reverseImageSearchPictureIds.value = [];
  clearCharacterFaceSearch();
  clearSetSuggestSearch();
  faceLikenessSearchFaceId.value = faceId;
  searchStore.clearTextSearch();
  reloadIfSearchUnchanged(before);
}

/**
 * One "Suggest more pictures" search: the person one (#636) or the set one
 * (#1489). They differ only in these arguments.
 *
 * `ranked` caches the whole ranked list and its picture rows against the
 * subject, so re-cutting it on either knob is free. `armedView` is the view the
 * search was armed from: a view change drops the search, and this is what keeps
 * the arming click itself from counting as one.
 *
 * @param {Object} options
 * @param {import("vue").Ref} options.subject - the search store's `{id, name}`
 *   ref for this search; null when it is off.
 * @param {string} options.key - the subject's id field in `ranked`.
 * @param {?number} options.threshold - the strength cut it starts at.
 * @param {number} options.minFloor - the second knob's lowest value.
 * @param {Function} options.cut - the cut it shares with the grid rebuild.
 * @param {Function} options.countOf - what the second knob counts up to.
 * @param {string} options.phase - `gridFetchPhase` of a failed first fetch.
 * @param {string} options.noticeKey - that failure's notice key.
 * @param {string} options.unnamed - the subject's name when it has none.
 */
function suggestSearch({
  subject,
  key,
  threshold: startThreshold,
  minFloor,
  cut,
  countOf,
  phase,
  noticeKey,
  unnamed,
}) {
  const ranked = ref(null);
  const threshold = ref(startThreshold);
  const min = ref(minFloor);
  const armedView = ref(null);
  const busy = ref(false);

  /** The cached matches when they are this subject's, else null. */
  const cached = () =>
    ranked.value && subject.value && ranked.value[key] === subject.value.id
      ? ranked.value.matches
      : null;

  // Every match surviving both knobs. Computed from the cached ranked list
  // rather than from `allGridImages`, so the count in the bar tracks the
  // sliders immediately while the grid rebuild debounces behind it.
  const matches = computed(() =>
    cached() ? cut(cached(), threshold.value ?? 0, min.value) : [],
  );

  // What the second knob counts up to. 0 when the ranked list is not in yet,
  // and the panel then drops that slider rather than show a control whose only
  // position is its minimum.
  const count = computed(() => (cached() ? countOf(cached()) : 0));

  // Selection wins over the threshold: a button that ignored an explicit
  // selection of twelve to write forty-one would be the error, not the shortcut.
  const assignIds = computed(() =>
    selectedImageIds.value.length > 0
      ? selectedImageIds.value.slice()
      : matches.value.map((m) => m.picture_id),
  );

  // Neither knob costs a network call (the ranked list and its rows are
  // cached), but the rebuild re-renders the virtual grid, and doing that on
  // every pointer sample would stutter. 200ms is under the ~250ms at which a
  // response stops reading as immediate.
  const recut = debounce(() => {
    if (!subject.value) return;
    fetchAllGridImages({ force: false }).then(() => updateVisibleThumbnails());
  }, 200);

  /** Forget the search, its cached ranked list and both knobs. */
  function clear() {
    subject.value = null;
    ranked.value = null;
    threshold.value = startThreshold;
    min.value = minFloor;
    armedView.value = null;
  }
  // Ended from outside the grid, through the search store: forget the rest too.
  watch(subject, (next) => {
    if (!next) clear();
  });

  /** Move the strength cut, 0-1. The ref is set now so the count tracks the drag. */
  function setThreshold(value) {
    const next = Number(value);
    if (!Number.isFinite(next)) return;
    threshold.value = next;
    recut();
  }

  /**
   * Move the second knob, clamped against `count`: that only arrives with the
   * ranked list, so a stale higher value would otherwise empty the results.
   */
  function setMin(value) {
    const next = Math.round(Number(value));
    if (!Number.isFinite(next)) return;
    const ceiling = Math.max(minFloor, count.value || minFloor);
    min.value = Math.min(ceiling, Math.max(minFloor, next));
    recut();
  }

  /**
   * Arm the search from the sidebar's context menu.
   *
   * @param {{id: number|string, name: string}} target
   */
  function arm(target) {
    const id = target?.id;
    if (id == null) return;
    const name = target.name ?? unnamed;
    resetFaceAndImageSearches();
    subject.value = { id, name };
    // Snapshot the view this was armed from. Opening the sidebar's context menu
    // can itself select that subject, so "the view changed" has to mean
    // "changed from where the search started", not "a selection watcher
    // fired". Otherwise the view-change clear cancels the search the click
    // just asked for.
    armedView.value = currentViewKey();
    searchStore.clearTextSearch();
    // This load, not the view watcher's, is the one that sees a failed first
    // load. It starts now, so the watcher finds a load for this very state
    // already under way and skips its own.
    void (async () => {
      const outcome = await fetchAllGridImages({ force: true });
      if (
        subject.value?.id === id &&
        outcome?.error?.gridFetchPhase === phase
      ) {
        const failure = outcome.error;
        clear();
        await fetchAllGridImages({ force: true });
        noticeStore.error(
          `Couldn't load suggestions for ${name}. ${errorDetail(failure)}`,
          { key: noticeKey },
        );
        return;
      }
      updateVisibleThumbnails();
    })();
  }

  /** Drop the search when the view is no longer the one it was armed from. */
  function dropOnViewChange() {
    if (!subject.value || armedView.value === currentViewKey()) return;
    clear();
  }

  return {
    subject,
    ranked,
    threshold,
    min,
    busy,
    matches,
    count,
    assignIds,
    clear,
    setThreshold,
    setMin,
    arm,
    dropOnViewChange,
  };
}

// Selection wins over the threshold, for both searches (`assignIds`).
const faceSearchAssignFromSelection = computed(
  () => selectedImageIds.value.length > 0,
);

// What the result bar shows and drives: whichever suggestion search is armed.
const suggestBar = computed(() => {
  const forSet = Boolean(setSuggestSet.value);
  const search = forSet ? setSuggest : faceSuggest;
  return {
    kind: forSet ? "set" : "person",
    threshold: search.subject.value ? search.threshold.value : null,
    thresholdMin: forSet ? SET_SUGGEST_FETCH_FLOOR : FACE_SEARCH_FETCH_FLOOR,
    thresholdMax: forSet ? SET_SUGGEST_MAX_THRESHOLD : FACE_SEARCH_MAX_THRESHOLD,
    minRefs: search.min.value,
    referenceCount: search.count.value,
    assignCount: search.assignIds.value.length,
    setMin: search.setMin,
    setThreshold: search.setThreshold,
    assign: forSet ? handleAddSetSuggestions : handleAssignFaceSearchResults,
  };
});

/**
 * Assign the suggested (or selected) pictures to the searched person.
 *
 * Sends the exact picture/face pairs the search returned. A suggestion is an
 * explicit reviewed winner; rescoring it during assignment can attach a
 * different face if detections or references changed in between.
 */
async function handleAssignFaceSearchResults() {
  const character = faceSearchCharacter.value;
  const ids = faceSearchAssignIds.value;
  if (!character || !ids.length || faceSearchAssignBusy.value) return;
  const wanted = new Set(ids.map(String));
  const byPicture = new Map();
  for (const match of faceSearchMatches.value) {
    if (!wanted.has(String(match?.picture_id))) continue;
    if (match?.picture_id == null || match?.face_id == null) continue;
    byPicture.set(String(match.picture_id), {
      picture_id: match.picture_id,
      face_id: match.face_id,
    });
  }
  const assignments = [...byPicture.values()];
  if (assignments.length !== wanted.size) {
    noticeStore.warning(
      "Some selected suggestions no longer have a reviewed face match. Refresh suggestions before assigning.",
      { key: "character-face-search-stale-selection" },
    );
    return;
  }
  faceSearchAssignBusy.value = true;
  try {
    await addCharacterFaceAssignments(character.id, assignments);
    selectedImageIds.value = [];
    clearFaceSelection();
    lastSelectedImageId.value = null;
    // Re-run the search against the server rather than pruning the cached list
    // locally. Two reasons, both correctness: the assignment is stack-atomic, so
    // it can have assigned MORE pictures than were named here (a suggestion's
    // stack siblings would otherwise stay on screen as un-assigned), and the
    // fetch key has not changed, so a non-forced call would be dropped by the
    // de-dup window and leave the grid showing what was just assigned.
    faceSearchRanked.value = null;
    await fetchAllGridImages({ force: true });
    // Once the refreshed cut has no suggestions left, the temporary search
    // has served its purpose. Drop it and reload the still-selected view that
    // was underneath it instead of leaving the user in an empty suggestion
    // grid. If any matches remain, keep the mode open for another assignment.
    if (faceSearchMatches.value.length === 0) {
      clearCharacterFaceSearch();
      await fetchAllGridImages({ force: true });
    }
    updateVisibleThumbnails();
    // Raises the "Assigned N pictures…· Undo" receipt for this client.
    operationStore.refresh();
    emit("refresh-sidebar");
  } catch (e) {
    const status = Number(e?.response?.status);
    if (status >= 500 || status === 422) {
      faceSearchRanked.value = null;
      await fetchAllGridImages({ force: true });
    }
    if (status >= 500) {
      noticeStore.error(
        `The assignment outcome is uncertain. Suggestions were reloaded from the server before you retry.`,
        { key: "character-face-search-assign-uncertain" },
      );
      return;
    }
    noticeStore.error(
      `Couldn't assign those pictures to ${character.name}. ${errorDetail(e)}`,
      { scope: "character-face-search-assign" },
    );
  } finally {
    faceSearchAssignBusy.value = false;
  }
}

/**
 * Add the suggested (or selected) pictures to the set in ONE bulk call, so the
 * write is one operation-log entry and one Undo rather than one per picture.
 */
async function handleAddSetSuggestions() {
  const pictureSet = setSuggestSet.value;
  const ids = setSuggestAddIds.value;
  if (!pictureSet || !ids.length || setSuggestAddBusy.value) return;
  setSuggestAddBusy.value = true;
  try {
    await bulkAddPicturesToSet(pictureSet.id, ids);
    selectedImageIds.value = [];
    clearFaceSelection();
    lastSelectedImageId.value = null;
    // Re-run the search rather than pruning locally: the add expands stacks,
    // so it can have added MORE pictures than were named, and those siblings
    // must drop out of the suggestions too.
    setSuggestRanked.value = null;
    await fetchAllGridImages({ force: true });
    if (setSuggestMatches.value.length === 0) {
      clearSetSuggestSearch();
      await fetchAllGridImages({ force: true });
    }
    updateVisibleThumbnails();
    operationStore.refresh();
    emit("refresh-sidebar");
  } catch (e) {
    noticeStore.error(
      `Couldn't add those pictures to ${pictureSet.name}. ${errorDetail(e)}`,
      { key: "set-suggest-add" },
    );
  } finally {
    setSuggestAddBusy.value = false;
  }
}

// Clear reverse image search / face search when the user starts a text search or navigates.
watch(
  () => searchStore.searchQuery,
  (newVal) => {
    // The cached response is for the old query; the "In text" re-cut only
    // ever reuses the current query's, which the fetch writes after this.
    textSearchResults.value = null;
    if (newVal && newVal.trim()) {
      resetFaceAndImageSearches();
    }
  },
);
/**
 * Drop every non-text search mode because the user navigated somewhere else.
 *
 * **Called from the view-change watcher BEFORE it refetches, never from a
 * watcher of its own.** `fetchAllGridImages` reads the search-mode refs
 * synchronously (there is no `await` before it picks its `fetchMode`), and Vue
 * runs pre-flush watchers in creation order, so a separate clearing watcher
 * declared after the fetching one always loses: the fetch captures the search
 * that is still armed and repopulates the grid with it, then the clear runs and
 * unmounts the pill. The result is a grid that keeps showing the old search
 * with no bar to explain or dismiss it, and a view that never changes.
 */
function dropSearchesForViewChange() {
  if (reverseImageSearchPictureIds.value?.length) {
    reverseImageSearchPictureIds.value = [];
  }
  if (faceLikenessSearchFaceId.value !== null) {
    faceLikenessSearchFaceId.value = null;
  }
  // The character search goes too. It is library-wide, so a view change cannot
  // invalidate its *results*, but leaving it up meant navigating somewhere else
  // and still being shown a grid of suggestions for a person, with a bulk
  // Assign button armed, which reads as the new view's contents. Navigation is
  // the ordinary way out of a mode; making it the exit here as well costs one
  // re-arm and removes a standing bulk write from every view the user visits.
  //
  // Compared against the armed-from view rather than fired on any change:
  // opening the sidebar's person menu can itself select that person, and that
  // selection lands around the same click that arms the search.
  setSuggest.dropOnViewChange();
  faceSuggest.dropOnViewChange();
}

function handleEmptyStateReset() {
  gridReady.value = false;
  emptyStateDelayPassed.value = false;
  resetFaceAndImageSearches();
  emit("reset-to-all");
}
</script>
<style scoped src="./ImageGrid.css"></style>
<style src="./ImageGrid.global.css"></style>
