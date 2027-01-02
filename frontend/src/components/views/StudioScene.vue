<template>
  <div class="studio-lightbox" data-testid="studio-scene">
    <div class="studio-lightbox__main">
      <div class="studio-toolbar">
        <!-- One level at a time, as Esc goes: a selection back to the scene,
             the scene back to where it was opened from. -->
        <AppButton
          variant="ghost"
          icon-left="chevron-left"
          key-hint="esc"
          data-testid="scene-back"
          @click="goBack"
          >{{ selection || selectedTakes.length ? "Scene" : backLabel }}</AppButton
        >
        <template v-if="scenes.length > 1">
          <AppButton
            variant="ghost"
            icon-only
            icon-left="chevron-left"
            tooltip="Previous scene"
            :disabled="index <= 0"
            @click="step(-1)"
          />
          <span class="studio-sub">{{ index + 1 }} of {{ scenes.length }}</span>
          <AppButton
            variant="ghost"
            icon-only
            icon-left="chevron-right"
            tooltip="Next scene"
            :disabled="index >= scenes.length - 1"
            @click="step(1)"
          />
        </template>
        <input
          v-if="draft"
          ref="nameEl"
          v-model="draft.name"
          class="scene-name"
          maxlength="200"
          aria-label="Scene name"
          data-testid="scene-name"
          @change="save(['name'])"
        />
        <span class="studio-spacer"></span>
        <!-- Outlines and name tabs off, to see the stage as the shot will be;
             the selected box keeps its own, since it is being worked on. -->
        <AppButton
          v-if="draft"
          variant="ghost"
          icon-only
          :icon-left="showOutlines ? 'vector-square' : 'vector-square-remove'"
          :tooltip="'Hide box outlines and names'"
          :aria-pressed="showOutlines ? 'false' : 'true'"
          data-testid="scene-outlines"
          @click="showOutlines = !showOutlines"
        />
      </div>

      <!-- The camera band: how close, from which of the location's pictures,
           and how far the camera may move from it. Pictures only; each name
           is its tooltip and its radio's name. -->
      <div
        v-if="draft && (showShot || viewOptions.length)"
        class="scene-camera"
        data-testid="scene-camera"
      >
        <Segmented
          v-if="showShot"
          v-model="draft.camera.shot"
          variant="media"
          :options="SHOTS"
          aria-label="Shot"
          data-testid="scene-shot"
          @update:model-value="save(['camera'])"
        >
          <template #media="{ option }">
            <svg class="scene-camera__glyph" viewBox="0 0 56 40" aria-hidden="true">
              <rect x="4" y="4" width="48" height="32" rx="2" fill="none" stroke="currentColor" stroke-opacity=".55" />
              <svg x="4" y="4" width="48" height="32" viewBox="4 4 48 32" fill="currentColor">
                <g v-if="option.id === 'wide'">
                  <line x1="10" y1="31.5" x2="46" y2="31.5" stroke="currentColor" stroke-opacity=".4" />
                  <circle cx="28" cy="15" r="2.4" />
                  <rect x="25.6" y="18" width="4.8" height="8" rx="2" />
                  <rect x="26" y="25" width="1.6" height="6.5" />
                  <rect x="28.4" y="25" width="1.6" height="6.5" />
                </g>
                <g v-else-if="option.id === 'medium'">
                  <circle cx="28" cy="14.5" r="4.6" />
                  <path d="M16 38c0-10 5-15 12-15s12 5 12 15z" />
                </g>
                <g v-else>
                  <circle cx="28" cy="17" r="8" />
                  <path d="M9 42c1-9 9-14 19-14s18 5 19 14z" />
                </g>
              </svg>
            </svg>
          </template>
        </Segmented>
        <template v-if="viewOptions.length">
          <span v-if="showShot" class="scene-camera__div" aria-hidden="true"></span>
          <Segmented
            :model-value="cameraView"
            variant="media"
            :options="viewOptions"
            aria-label="Seen from"
            data-testid="scene-view"
            @update:model-value="setView"
          >
            <template #media="{ option }">
              <img class="scene-camera__view" :src="option.src" alt="" draggable="false" />
            </template>
            <template v-if="moreViews.length" #after>
              <v-menu v-model="moreViewsOpen" location="bottom start" :offset="4">
                <template #activator="{ props: menuProps }">
                  <!-- Not one of the track's radios: its keys stay its own. -->
                  <button
                    type="button"
                    class="scene-camera__more"
                    :aria-label="`${moreViews.length} more pictures to shoot from`"
                    v-bind="menuProps"
                    data-testid="scene-view-more"
                    @keydown.stop
                  >
                    +{{ moreViews.length }}
                  </button>
                </template>
                <div
                  class="ctx-menu studio-ctx-menu"
                  role="menu"
                  tabindex="-1"
                  aria-label="Seen from"
                  data-testid="scene-view-menu"
                  @keydown="onMenuKeydown"
                >
                  <button
                    v-for="view in moreViews"
                    :key="view.id"
                    type="button"
                    role="menuitemradio"
                    class="ctx-item"
                    :aria-checked="view.id === cameraView ? 'true' : 'false'"
                    @click="setView(view.id)"
                  >
                    <img class="scene-camera__view" :src="view.src" alt="" draggable="false" />
                    <span class="ctx-label-text">{{ view.label }}</span>
                  </button>
                </div>
              </v-menu>
            </template>
          </Segmented>
          <!-- The hold is how far from the picture: no picture, nothing to hold. -->
          <span v-if="showHold" class="scene-camera__div" aria-hidden="true"></span>
          <Segmented
            v-if="showHold"
            v-model="draft.camera.hold"
            variant="media"
            :options="HOLDS"
            aria-label="Camera may move"
            data-testid="scene-hold"
            @update:model-value="save(['camera'])"
          >
            <template #media="{ option }">
              <svg class="scene-camera__glyph" viewBox="0 0 56 40" fill="currentColor" aria-hidden="true">
                <template v-if="option.id === 'loose'">
                  <circle cx="28" cy="20" r="2.2" />
                  <circle cx="28" cy="20" r="13" fill="none" stroke="currentColor" stroke-dasharray="2 2" />
                  <rect x="25" y="32" width="6" height="4.5" rx="1" />
                  <rect x="11" y="12" width="6" height="4.5" rx="1" fill-opacity=".45" />
                  <rect x="37" y="6" width="6" height="4.5" rx="1" fill-opacity=".45" />
                  <rect x="40" y="24" width="6" height="4.5" rx="1" fill-opacity=".45" />
                </template>
                <template v-else>
                  <circle cx="28" cy="9" r="2.2" />
                  <polygon points="28,30 21,11 35,11" fill-opacity=".28" />
                  <template v-if="option.id === 'near'">
                    <path d="M15 29q13 8 26 0" fill="none" stroke="currentColor" stroke-dasharray="2 2" />
                    <rect x="12" y="27" width="6" height="4.5" rx="1" fill-opacity=".45" />
                    <rect x="38" y="27" width="6" height="4.5" rx="1" fill-opacity=".45" />
                  </template>
                  <rect x="25" y="30" width="6" height="4.5" rx="1" />
                </template>
              </svg>
            </template>
          </Segmented>
        </template>
      </div>

      <p v-if="loadError" class="studio-error" role="alert">{{ loadError }}</p>

      <div v-if="draft" class="scene-body">
        <!-- The stage: the location's view the camera takes, with a box per
             person and prop. A box is dragged to where it stands and sized by
             how close it is; its words are placed by it ("on the left, in the
             foreground"). The stage takes the picture's own shape, so a box
             is a share of the frame the shot is drawn in. Takes selected in
             the sidebar leave it as it is; their pill floats over its foot. -->
        <div class="scene-stage-wrap">
          <div v-if="selectedTakes.length" class="selbar-float">
            <StudioSelectionBar
              :count="selectedTakes.length"
              noun="take"
              plural="takes"
              :verbs="takeVerbs"
              testid="scene-takes-bar"
              @verb="takeVerb"
              @clear="selectedTakes = []"
              @select-all="selectedTakes = scene.takes.map((t) => t.picture_id)"
            />
          </div>
          <!-- Always there, so the warning is announced when it appears. -->
          <span class="visually-hidden" role="status" data-testid="scene-small-status">{{
            selectedSmall ? SMALL_WARNING : ""
          }}</span>
          <div
            ref="stageEl"
            class="scene-stage"
            :class="{ 'scene-stage--empty': !stageUrl, 'scene-stage--bare': !showOutlines }"
            :style="stageUrl && stageShape ? { aspectRatio: stageShape } : null"
            data-testid="scene-stage"
            @pointerdown.self="selectLocation"
            @dragover="onStageDragOver"
            @dragleave="onStageDragLeave"
            @drop="onStageDrop"
          >
            <img
              v-if="stageUrl"
              :src="stageUrl"
              alt=""
              class="scene-stage__bg"
              draggable="false"
              @load="onStageLoad"
            />
            <span v-else class="scene-stage__hint">
              Pick a location in the inspector, then drag the cast and props onto its view.
            </span>
            <!-- Every picture on one layer and every outline above it: each is
                 see-through, so where two boxes overlap both show, and both
                 outlines stay whole. Selecting a box never changes this. -->
            <img
              v-for="mark in marks.filter((m) => m.picture)"
              :key="`pic-${mark.key}`"
              class="scene-pic"
              :src="pictureThumbnailUrl(mark.picture)"
              :style="markStyle(mark)"
              alt=""
              draggable="false"
              :data-testid="`scene-pic-${mark.key}`"
            />
            <!-- An outfit says what they wear, not who they are: their face
                 sits in the box's corner. -->
            <img
              v-for="mark in marks.filter((m) => m.face)"
              :key="`face-${mark.key}`"
              class="scene-face"
              :src="pictureThumbnailUrl(mark.face)"
              :style="faceStyle(mark)"
              alt=""
              draggable="false"
              :data-testid="`scene-face-${mark.key}`"
            />
            <div
              v-for="mark in marks"
              :key="mark.key"
              class="scene-mark"
              :class="[
                `scene-mark--${mark.type}`,
                { 'scene-mark--on': isSelected(mark), 'scene-mark--target': dropTarget === mark.key },
              ]"
              :style="[markStyle(mark), kindStyle(mark.type === 'person' ? 'cast' : 'prop')]"
              :data-mark="mark.key"
              :data-testid="`scene-mark-${mark.key}`"
              tabindex="0"
              role="group"
              aria-roledescription="box"
              :aria-label="`${mark.label}. Drag or use the arrow keys to place; drag the corner or Alt and the arrow keys to size; drag it onto the shelf to take it out.`"
              @pointerdown.stop="startDrag($event, mark, 'move')"
              @keydown="onMarkKey($event, mark)"
            >
              <!-- The label is a picker: recast, swap or take out. -->
              <button
                type="button"
                class="scene-mark__tag"
                :class="{
                  'scene-mark__tag--below': mark.box[1] < 0.06,
                  'scene-mark__tag--open': picker?.key === mark.key,
                }"
                aria-haspopup="menu"
                :aria-expanded="picker?.key === mark.key ? 'true' : 'false'"
                :aria-label="`${mark.label}: recast or take out`"
                :data-testid="`scene-label-${mark.key}`"
                @pointerdown.stop
                @mousedown.stop
                @click.stop="openPicker(mark, $event)"
              >
                <v-icon size="12">{{ mark.type === "person" ? STUDIO_KINDS.cast.icon : STUDIO_KINDS.prop.icon }}</v-icon
                >{{ dropTarget === mark.key && shelfDrag ? `${mark.label} → ${shelfName(shelfDrag)}` : mark.label
                }}<span class="scene-mark__chev"><v-icon size="12">mdi-chevron-down</v-icon></span>
              </button>
              <span v-if="mark.words" class="scene-mark__words">{{ mark.words }}</span>
              <!-- Too short for the engine to follow: said while it is
                   placed or sized, on the selected box only. -->
              <span
                v-if="mark.small && isSelected(mark)"
                class="scene-small"
                :class="smallClass(mark.box)"
                aria-hidden="true"
                :data-testid="`scene-small-${mark.key}`"
                ><v-icon size="12">mdi-alert-outline</v-icon>{{ SMALL_WARNING }}</span
              >
              <span
                v-if="isSelected(mark)"
                class="scene-mark__handle"
                aria-hidden="true"
                @pointerdown.stop="startDrag($event, mark, 'size')"
              ></span>
            </div>
            <button
              v-if="location"
              type="button"
              class="scene-envchip"
              :class="{ 'scene-envchip--on': selection?.type === 'location' }"
              @click="selectLocation"
            >
              <span class="studio-tile" :style="kindStyle('location')"
                ><v-icon size="10">{{ STUDIO_KINDS.location.icon }}</v-icon></span
              >{{ location.name }}{{ settingWords ? ` · ${settingWords}` : "" }}
            </button>
            <!-- Where a thumbnail dragged from the shelf would land, at the
                 size it would take, in the words the shot will place it with. -->
            <div
              v-if="dropPreview"
              class="scene-drop"
              :style="markStyle(dropPreview)"
              aria-hidden="true"
              data-testid="scene-drop"
            >
              <span class="scene-drop__cap">{{ dropPreview.caption }}</span>
              <span
                v-if="dropPreview.small"
                class="scene-small"
                :class="smallClass(dropPreview.box)"
                data-testid="scene-small-drop"
                ><v-icon size="12">mdi-alert-outline</v-icon>{{ SMALL_WARNING }}</span
              >
            </div>
          </div>
        </div>

        <!-- Who and what can be put in the scene: drag onto the stage. -->
        <StudioShelf
          ref="shelfRef"
          v-model:find="shelfFind"
          :cast="shelfCast"
          :props="shelfProps"
          :in-scene="castInScene"
          :prop-counts="propCounts"
          :landing="landing"
          @add="shelfAdd"
          @recast="shelfRecast"
          @new="shelfNew"
          @drag="shelfDrag = $event"
        />
      </div>
    </div>

    <aside v-if="draft" class="studio-inspector" aria-label="Inspector" :style="inspectorStyle">
      <div class="studio-inspector__head">
        <span class="studio-tile" :style="inspectorStyle"
          ><v-icon size="12">{{ inspectorIcon }}</v-icon></span
        >
        <span class="scene-inspector-title">{{ inspectorTitle }}</span>
        <span class="studio-spacer"></span>
        <FavouriteHeart
          v-if="!selectedPerson && !selectedProp"
          :on="!!scene.favourite"
          :label="scene.name"
          :tabindex="0"
          @toggle="toggleFavourite"
        />
        <AppButton
          v-else
          variant="ghost"
          size="sm"
          icon-only
          icon-left="close"
          tooltip="Back to the scene (Esc)"
          data-testid="scene-inspector-close"
          @click="selection = null"
        />
      </div>
      <div class="studio-inspector__body">
        <!-- A person -->
        <template v-if="selectedPerson">
          <details class="studio-group" open>
            <summary>Wearing</summary>
            <div class="studio-group__body">
              <AppSelect
                :model-value="optionValue(selectedPerson.outfit_set_id)"
                label="Outfit"
                hide-label
                :options="wardrobeOptions(selectedPerson.character_id)"
                data-testid="scene-wearing"
                @update:model-value="
                  selectedPerson.outfit_set_id = fromOption($event);
                  save(['cast']);
                "
              />
              <AppButton variant="ghost" size="sm" icon-left="hanger" @click="drawOutfit(selectedPerson.character_id)"
                >New outfit…</AppButton
              >
            </div>
          </details>
          <details class="studio-group" open>
            <summary>Doing</summary>
            <div class="studio-group__body">
              <AppTextarea
                v-model="selectedPerson.doing"
                :rows="2"
                placeholder="hails the taxi, laughing"
                @update:model-value="saveSoon(['cast'])"
              />
            </div>
          </details>
          <details class="studio-group" open>
            <summary>Pose</summary>
            <div class="studio-group__body">
              <AppTextarea
                v-model="selectedPerson.pose"
                :rows="2"
                placeholder="on her toes, right arm stretched high, turned ¾ to the left"
                @update:model-value="saveSoon(['cast'])"
              />
              <p class="studio-hint">
                How the body is placed, in words. Turned ¾ also picks the outfit's ¾ angle.
              </p>
            </div>
          </details>
          <details class="studio-group" open>
            <summary>Likeness by</summary>
            <div class="studio-group__body">
              <Segmented
                v-model="selectedPerson.brings"
                full
                :options="BRINGS"
                aria-label="How this person's likeness reaches the engine"
                @update:model-value="save(['cast'])"
              />
              <p class="studio-hint">{{ bringsHint }}</p>
            </div>
          </details>
        </template>

        <!-- A prop -->
        <template v-else-if="selectedProp">
          <details class="studio-group" open>
            <summary>State</summary>
            <div class="studio-group__body">
              <AppTextarea
                v-model="selectedProp.state"
                :rows="2"
                placeholder="open, tilted back, rain running off the edge"
                @update:model-value="saveSoon(['props'])"
              />
              <p class="studio-hint">What the prop is doing, in words, like a person's pose.</p>
            </div>
          </details>
          <details class="studio-group" open>
            <summary>Held by</summary>
            <div class="studio-group__body">
              <AppSelect
                :model-value="optionValue(selectedProp.held_by)"
                label="Held by"
                hide-label
                :options="heldByOptions"
                data-testid="scene-held-by"
                @update:model-value="
                  selectedProp.held_by = fromOption($event);
                  save(['props']);
                "
              />
            </div>
          </details>
        </template>

        <!-- The location: what it is doing -->
        <template v-else>
          <details class="studio-group" open>
            <summary>Location</summary>
            <div class="studio-group__body">
              <AppSelect
                :model-value="optionValue(draft.location_set_id)"
                label="Location"
                hide-label
                :options="locationOptions"
                data-testid="scene-location"
                @update:model-value="
                  draft.location_set_id = fromOption($event);
                  save(['location_set_id']);
                "
              />
            </div>
          </details>
          <details class="studio-group" open>
            <summary>What it is doing</summary>
            <div class="studio-group__body">
              <AppInput
                v-model="draft.setting.weather"
                label="Weather"
                placeholder="heavy rain"
                @update:model-value="saveSoon(['setting'])"
                @blur="save(['setting'])"
              />
              <AppInput
                v-model="draft.setting.time"
                label="Time"
                placeholder="night"
                @update:model-value="saveSoon(['setting'])"
                @blur="save(['setting'])"
              />
              <AppInput
                v-model="draft.setting.happening"
                label="Happening"
                placeholder="a taxi pulling up, steam from a grate"
                @update:model-value="saveSoon(['setting'])"
                @blur="save(['setting'])"
              />
              <AppInput
                v-model="draft.setting.light"
                label="Light on the cast"
                placeholder="pink neon from the left"
                @update:model-value="saveSoon(['setting'])"
                @blur="save(['setting'])"
              />
            </div>
          </details>

        <!-- Shooting is the whole scene's act: a selected box's inspector has
             none of it (Ctrl+Enter still shoots from anywhere in the scene). -->
        <details class="studio-group" open>
          <summary>Shoot</summary>
          <div class="studio-group__body">
            <AppSelect
              :model-value="stillWorkflow ?? ''"
              label="Stills with"
              :options="stillOptions"
              placeholder="Pick a workflow"
              data-testid="scene-still-workflow"
              @update:model-value="stillWorkflow = $event || null"
            />
            <div class="scene-size">
              <AppSelect
                :model-value="draft.camera.aspect ?? ''"
                label="Frame"
                :options="aspectOptions"
                data-testid="scene-aspect"
                @update:model-value="
                  draft.camera.aspect = $event || null;
                  save(['camera']);
                "
              />
              <AppSelect
                :model-value="optionValue(draft.camera.megapixels)"
                label="Size"
                :options="sizeOptions"
                data-testid="scene-megapixels"
                @update:model-value="
                  draft.camera.megapixels = fromOption($event);
                  save(['camera']);
                "
              />
            </div>
            <p v-if="framePixels" class="studio-hint" data-testid="scene-frame-pixels">
              About {{ framePixels.width }} × {{ framePixels.height }} pixels
            </p>
            <Segmented v-if="!figuresRoute" v-model="count" full :options="COUNTS" aria-label="How many takes" />
            <template v-if="figuresRoute && figures && !figures.installed">
              <p class="studio-hint" data-testid="scene-figures-install-hint">
                {{
                  figures.installing
                    ? "Installing the 3D figure packages. This takes a few minutes."
                    : `This workflow builds a 3D figure of each person first. It needs about ${figures.size_mb} MB of extra packages, installed once.`
                }}
              </p>
              <AppButton
                v-if="!figures.installing"
                variant="secondary"
                icon-left="download"
                block
                data-testid="scene-figures-install"
                @click="installFigurePackages"
                >Install the 3D figure packages</AppButton
              >
              <p v-if="figures.error" class="studio-hint scene-error" role="alert">{{ figures.error }}</p>
            </template>
            <AppButton
              variant="primary"
              icon-left="camera-iris"
              key-hint="ctrl+enter"
              block
              :disabled="
                !stillWorkflow ||
                shooting ||
                (figuresRoute && (!figures?.installed || figures?.running || figureJob?.state === 'running'))
              "
              :loading="shooting || (figuresRoute && figureJob?.state === 'running')"
              data-testid="scene-shoot"
              @click="shoot('still')"
              >{{ figuresRoute ? "Shoot 1" : `Shoot ${count}` }}</AppButton
            >
            <p v-if="figureJob?.state === 'running'" class="studio-hint" data-testid="scene-figures-step">
              {{ figureJob.step }}…
            </p>
            <p
              v-else-if="figuresRoute && figures?.running"
              class="studio-hint"
              data-testid="scene-figures-busy"
            >
              A 3D figure shoot is running. Shoot again when it ends.
            </p>
            <p v-for="note in figureJob?.notes || []" :key="note" class="studio-hint" data-testid="scene-figures-note">
              {{ note }}
            </p>
            <template v-if="SCENE_CLIPS">
            <AppSelect
              :model-value="clipWorkflow ?? ''"
              label="Clips with"
              :options="clipOptions"
              placeholder="Pick a video workflow"
              data-testid="scene-clip-workflow"
              @update:model-value="clipWorkflow = $event || null"
            />
            <!-- The clip workflow's speed LoRA switch (`prompt.lightning`):
                 on by default whatever the workflow saved. -->
            <label v-if="clipLightning" class="scene-check">
              <input
                v-model="lightning"
                type="checkbox"
                class="scene-check__box"
                data-testid="scene-lightning"
              />
              <v-icon size="14" aria-hidden="true">mdi-lightning-bolt</v-icon>
              Lightning: a few steps with the speed LoRA
            </label>
            <AppButton
              variant="secondary"
              icon-left="movie-open-outline"
              block
              :disabled="!clipWorkflow || shooting"
              data-testid="scene-clip"
              @click="shoot('clip')"
              >Make a clip of the scene</AppButton
            >
            </template>
            <p v-if="shootError" class="studio-hint scene-error" role="alert">{{ shootError }}</p>
          </div>
        </details>
        <details class="studio-group">
          <summary>The whole prompt</summary>
          <div class="studio-group__body">
            <p class="studio-hint scene-prompt" data-testid="scene-prompt">{{ shot?.prompt || "…" }}</p>
            <p v-if="shot" class="studio-hint">
              {{ shot.references.length }}
              {{ shot.references.length === 1 ? "picture goes" : "pictures go" }} with it.
            </p>
          </div>
        </details>
        <AppButton variant="ghost" size="sm" icon-left="delete-outline" @click="removeScene"
          >Delete the scene</AppButton
        >
        </template>
      </div>
      <div v-if="selectedPerson || selectedProp" class="scene-foot">
        <AppButton
          variant="secondary"
          block
          :icon-left="selectedPerson ? 'account-remove-outline' : 'close'"
          key-hint="del"
          data-testid="scene-remove"
          @click="removeSelected"
          >Remove from the scene</AppButton
        >
      </div>
    </aside>
    <StudioFinishDialog
      :open="!!finishing"
      :scene-id="sceneId"
      :picture-ids="finishing ?? []"
      @close="finishing = null"
      @finished="onFinished"
    />
    <Teleport to="body">
      <div
        v-if="takeMenu"
        ref="takeMenuEl"
        class="ctx-menu studio-ctx-menu"
        role="menu"
        tabindex="-1"
        :style="{ left: `${takeMenu.x}px`, top: `${takeMenu.y}px` }"
        data-testid="scene-takes-menu"
        @contextmenu.prevent
        @mousedown.stop
        @keydown="onTakeMenuKey"
      >
        <button
          v-for="verb in takeVerbs.filter((v) => !v.danger)"
          :key="verb.key"
          type="button"
          role="menuitem"
          class="ctx-item"
          :data-verb="verb.key"
          :disabled="!!verb.reason"
          @click="runTakeMenu(verb.key)"
        >
          <v-icon class="ctx-icon" aria-hidden="true">mdi-{{ verb.icon }}</v-icon>
          <span class="ctx-label-text">{{ verb.reason || verb.label }}</span>
        </button>
        <div class="ctx-sep" role="separator"></div>
        <button
          type="button"
          role="menuitem"
          class="ctx-item ctx-item--danger"
          data-verb="delete"
          @click="runTakeMenu('delete')"
        >
          <v-icon class="ctx-icon" aria-hidden="true">mdi-delete-outline</v-icon>
          <span class="ctx-label-text">Delete</span>
          <span class="ctx-shortcut" aria-hidden="true">Del</span>
        </button>
      </div>
      <!-- A box's label opens this, as a face box's label opens the person
           picker in the image grid: find, the cast with a check on whoever
           stands there, people already in the scene offered as a swap. -->
      <div
        v-if="picker"
        ref="pickerEl"
        class="ctx-menu studio-ctx-menu scene-picker"
        role="menu"
        tabindex="-1"
        :aria-label="picker.type === 'person' ? 'Recast this person' : 'Change this prop'"
        :style="{ left: `${picker.x}px`, top: `${picker.y}px` }"
        data-testid="scene-picker"
        @contextmenu.prevent
        @mousedown.stop
        @keydown="onPickerKey"
      >
        <label class="scene-picker__find">
          <v-icon size="14" aria-hidden="true">mdi-magnify</v-icon>
          <input
            v-model="picker.find"
            type="text"
            :placeholder="picker.type === 'person' ? 'Find a person' : 'Find a prop'"
            :aria-label="picker.type === 'person' ? 'Find a person' : 'Find a prop'"
            data-testid="scene-picker-find"
            @keydown.enter.prevent="!isImeKey($event) && pickerRows[0] && pick(pickerRows[0])"
          />
        </label>
        <button
          v-for="row in pickerRows"
          :key="row.key"
          type="button"
          role="menuitemradio"
          class="ctx-item"
          :aria-checked="row.current ? 'true' : 'false'"
          :data-pick="row.key"
          @click="pick(row)"
        >
          <v-icon class="ctx-icon" aria-hidden="true">mdi-{{ row.icon }}</v-icon>
          <span class="ctx-label-text">{{ row.name }}</span>
          <span v-if="row.swap" class="ctx-meta">swap places</span>
        </button>
        <div class="ctx-sep" role="separator"></div>
        <button type="button" role="menuitem" class="ctx-item" data-pick="new" @click="pickerNew">
          <v-icon class="ctx-icon" aria-hidden="true">{{
            picker.type === "person" ? "mdi-account-plus-outline" : "mdi-draw"
          }}</v-icon>
          <span class="ctx-label-text">{{ picker.type === "person" ? "New cast member…" : "Draw a new prop…" }}</span>
        </button>
        <button type="button" role="menuitem" class="ctx-item" data-pick="remove" @click="pickerRemove">
          <v-icon class="ctx-icon" aria-hidden="true">{{
            picker.type === "person" ? "mdi-account-remove-outline" : "mdi-close"
          }}</v-icon>
          <span class="ctx-label-text">Remove from the scene</span>
        </button>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
/**
 * A scene's lightbox (#2819): blocking on the picture. The location's view is
 * the stage, each person and prop a box on it; the inspector shows only the
 * selection, in groups that fold, so it still works with four or more people.
 * Its takes, stills and clips, are listed in the sidebar under the scene
 * (`store.sceneTakes`) and selected there as a picture grid's pictures are
 * (`store.selectedTakes`): the pill and the menu act on them all, a double
 * click opens the Lightbox, and selecting a person or prop puts them away.
 * Shoot writes the shot
 * (`POST /studio/scenes/{id}/shot`), runs the chosen workflow with it and
 * hands the runs to the scene, which files their pictures as takes.
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import { VIcon, VMenu } from "vuetify/components";
import AppButton from "../widgets/AppButton.vue";
import AppInput from "../widgets/AppInput.vue";
import AppSelect from "../widgets/AppSelect.vue";
import AppTextarea from "../widgets/AppTextarea.vue";
import FavouriteHeart from "../widgets/FavouriteHeart.vue";
import Segmented from "../widgets/Segmented.vue";
import { deletePictures, pictureThumbnailUrl } from "../../api/pictures";
import StudioSelectionBar from "../panels/StudioSelectionBar.vue";
import StudioFinishDialog from "../io/StudioFinishDialog.vue";
import StudioShelf from "../panels/StudioShelf.vue";
import { onMenuKeydown } from "../../utils/menuKeyboard";
import {
  deleteScene,
  followSceneRuns,
  getFigureShoot,
  getFiguresStatus,
  getScene,
  installFigures,
  patchScene,
  removeTake,
  setStudioFavourite,
  startFigureShoot,
  writeShot,
} from "../../api/studio";
import {
  listWorkflowCards,
  preflightWorkflowRun,
  runWorkflowCard,
} from "../../api/workflows";
import { useConfirm } from "../../composables/useConfirm";
import {
  SCENE_CLIPS,
  isFiguresWorkflow,
  isSceneClipCandidate,
  isSceneStillWorkflow,
  isSceneWorkflow,
  sceneWorkflowRank,
} from "../../utils/studioWorkflows";
import { useNoticeStore } from "../../stores/useNoticeStore";
import { useStudioStore } from "../../stores/useStudioStore";
import { errorMessage, noServerAnswer } from "../../utils/apiError";
import { runKey } from "../../utils/gpuMemory";
import {
  LOCATION_VIEWS,
  STUDIO_KINDS,
  fromOption,
  kindStyle,
  optionValue,
} from "../../utils/studioKinds";
import { isImeKey } from "../../utils/keyboard";

const props = defineProps({
  sceneId: { type: Number, required: true },
  scenes: { type: Array, default: () => [] },
  backLabel: { type: String, default: "Back" },
  /** Open with the name ready to rename (a sidebar row's Rename…). */
  rename: { type: Boolean, default: false },
});
const emit = defineEmits(["close", "go", "changed", "item-sheets", "new-person", "renaming"]);

const store = useStudioStore();
const noticeStore = useNoticeStore();

// The name is a field already: Rename… focuses it with the name selected.
const nameEl = ref(null);
watch(
  () => props.rename && !!nameEl.value,
  (ready) => {
    if (!ready) return;
    nameEl.value.focus();
    nameEl.value.select();
    emit("renaming");
  },
  { immediate: true },
);
const { confirm } = useConfirm();

const SHOTS = [
  { id: "wide", label: "Wide", tip: "The whole figure, with the place round it." },
  { id: "medium", label: "Medium", tip: "From the waist up." },
  { id: "close", label: "Close", tip: "Head and shoulders." },
];
// How far the camera may move from the picture it is seen from
// (`camera.hold`); the prompt says each in its own words (services/studio.py).
const HOLDS = [
  { id: "exact", label: "Exact", tip: "It stays exactly where the picture was taken." },
  { id: "near", label: "Near", tip: "It may step and turn a little from where the picture was taken." },
  { id: "loose", label: "Loose", tip: "It may stand anywhere in the place." },
];
const BRINGS = [
  { id: "text", label: "Words" },
  { id: "lora", label: "LoRA" },
  { id: "refs", label: "Picture" },
];
const COUNTS = [1, 2, 4].map((n) => ({ id: n, label: String(n) }));
const POLL_MS = 3000;

const scene = ref(null);
const draft = ref(null);
const loadError = ref("");
const selection = ref(null);
const shot = ref(null);
const shooting = ref(false);
const shootError = ref("");
const count = ref(2);
const stageEl = ref(null);
let alive = true;
let pollTimer = null;
let saveTimer = null;
let pendingFields = new Set();
// Each field's last save sent: a failed save is sent again only if no later one carries its field.
const lastSent = new Map();
// Settles once every save sent so far has answered; the next save waits for it.
let saved = Promise.resolve();
// The drag in progress lets go of the window when the lightbox closes under it.
let stopDrag = null;

const index = computed(() => props.scenes.findIndex((s) => s.id === props.sceneId));
function step(delta) {
  const next = props.scenes[index.value + delta];
  if (next) emit("go", "scene", next.id);
}

function toDraft(body) {
  return {
    name: body.name,
    location_set_id: body.location_set_id,
    camera: { shot: "medium", view: 0, hold: "exact", ...(body.camera || {}) },
    setting: { weather: "", time: "", happening: "", light: "", ...(body.setting || {}) },
    cast: (body.cast || []).map((m) => ({ ...m })),
    props: (body.props || []).map((p) => ({ ...p })),
  };
}

async function load({ keepDraft = false } = {}) {
  try {
    const body = await getScene(props.sceneId);
    if (!alive) return;
    const hadRuns = scene.value?.runs?.length ?? 0;
    scene.value = body;
    if (!keepDraft || !draft.value) draft.value = toDraft(body);
    loadError.value = "";
    for (const run of body.ended || []) {
      if (run.status === "failed") {
        noticeStore.error(`A take of ${body.name} failed. ${run.message || ""}`.trim(), {
          key: `studio-run-${run.key}`,
        });
      } else if (run.status === "lost") {
        noticeStore.warning(
          `A take of ${body.name} was still drawing when PixlStash restarted; its pictures, if any, are in the library but not in the scene.`,
          { key: `studio-run-${run.key}` },
        );
      }
    }
    if ((body.ended || []).length || hadRuns !== body.runs.length) emit("changed");
    schedulePoll();
  } catch (e) {
    if (!alive) return;
    loadError.value = `Couldn't read the scene. ${errorMessage(e, "Please try again.")}`;
    // One failed read must not stop following the shoots still drawing.
    schedulePoll();
    // A first read that failed has no scene to poll from: try it again,
    // unless the server refused it (the scene is gone).
    if (!scene.value && !(e?.response?.status < 500)) {
      pollTimer = setTimeout(() => load(), POLL_MS);
    }
  }
}

function schedulePoll() {
  clearTimeout(pollTimer);
  if (alive && scene.value?.runs?.length) {
    pollTimer = setTimeout(() => load({ keepDraft: true }), POLL_MS);
  }
}

/** Write the fields changed; the answer is the scene, the draft stays.
 * Returns `saved`, so a shot asked for after it reads the scene as saved. */
async function save(fields) {
  for (const f of fields) pendingFields.add(f);
  clearTimeout(saveTimer);
  const sending = [...pendingFields];
  pendingFields = new Set();
  if (!draft.value || !sending.length) return saved;
  const body = {};
  for (const f of sending) {
    if (f === "name") {
      const name = draft.value.name.trim();
      if (!name) {
        draft.value.name = scene.value.name;
        continue;
      }
      body.name = name;
    } else {
      body[f] = draft.value[f];
    }
  }
  if (!Object.keys(body).length) return saved;
  for (const f of Object.keys(body)) lastSent.set(f, body);
  try {
    // One save at a time: two out together can reach the server out of
    // order, and the older one would then be the one stored.
    const sent = saved.then(() => patchScene(props.sceneId, body));
    // Settled to nothing: the barrier must not keep each answer (a whole
    // scene) reachable from the next one. A field whose save got no answer
    // waits for the next save, which sends what the draft holds by then; one
    // the server refused would only be refused again.
    saved = sent.then(
      () => {},
      (e) => {
        if (!noServerAnswer(e)) return;
        for (const f of Object.keys(body)) if (lastSent.get(f) === body) pendingFields.add(f);
      },
    );
    const answer = await sent;
    if (!alive) return;
    scene.value = { ...scene.value, ...answer };
    emit("changed");
    refreshShot();
  } catch (e) {
    noticeStore.error(`Couldn't save the scene. ${errorMessage(e, "Please try again.")}`, {
      key: "studio-scene-save",
    });
  }
  return saved;
}

function saveSoon(fields) {
  for (const f of fields) pendingFields.add(f);
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => save([]), 600);
}

/** Send what is waiting and wait for every save; a change still not saved
 * stops the shot, which would be written without it. */
async function saveForShot() {
  await save([]);
  if (pendingFields.size) throw new Error("The scene's last change isn't saved.");
}

// ── who and what ──────────────────────────────────────────────────────────
const location = computed(() =>
  draft.value?.location_set_id != null
    ? store.byKey.get(`location:${draft.value.location_set_id}`) || null
    : null,
);
// The location's stills, the views a shot can be taken from: a shot never
// starts from one of its videos.
const locationStills = computed(() => {
  const videos = new Set(location.value?.video_ids);
  return (location.value?.picture_ids || []).filter((id) => !videos.has(id));
});
// The view the camera takes: the scene's, when the location has a picture for
// it, else the first. The shot takes the same one.
const cameraView = computed(() => {
  const view = Math.max(0, draft.value?.camera.view ?? 0);
  return view < locationStills.value.length ? view : 0;
});
const stageUrl = computed(() => {
  const id = locationStills.value[cameraView.value];
  return id ? pictureThumbnailUrl(id) : "";
});
// The stage's shape is its picture's, "w / h", once the picture has loaded:
// the shot is drawn at the location's own shape, so a box must be a share of
// that frame and not of a crop of it. Until then (or with no picture) 5:3.
const stageAspect = ref("");
watch(stageUrl, () => {
  stageAspect.value = "";
});
function onStageLoad(event) {
  const { naturalWidth: w, naturalHeight: h } = event.target;
  stageAspect.value = w > 0 && h > 0 ? `${w} / ${h}` : "";
}

// ── The frame: its shape and its size ─────────────────────────────────────
// A chosen shape crops the location's picture from its centre, on the stage
// as in the shot (the run crops picture 1 the same way), so a box stays a
// share of the frame the shot is drawn in.
const ASPECTS = ["1:1", "4:3", "3:2", "16:9", "21:9", "3:4", "2:3", "9:16"];
const MEGAPIXELS = [1, 2, 4, 8, 16];
const ratioOf = (aspect) => {
  const [w, h] = String(aspect).split(/[:/]/).map((v) => Number(v.trim()));
  return w > 0 && h > 0 ? w / h : null;
};
const stageShape = computed(() =>
  draft.value?.camera.aspect ? draft.value.camera.aspect.replace(":", " / ") : stageAspect.value,
);
const locationRatio = computed(() => ratioOf(stageAspect.value));
const aspectOptions = computed(() => [
  {
    label: locationRatio.value
      ? `The location's (${nearestAspect(locationRatio.value)})`
      : "The location's",
    value: "",
  },
  ...ASPECTS.map((a) => ({ label: a, value: a })),
]);
/** The closest named shape to *ratio*, said as "≈ 16:9" when not exact. */
function nearestAspect(ratio) {
  const best = ASPECTS.reduce((a, b) => (Math.abs(ratioOf(b) - ratio) < Math.abs(ratioOf(a) - ratio) ? b : a));
  return Math.abs(ratioOf(best) - ratio) < 0.01 ? best : `≈ ${best}`;
}
const sizeOptions = computed(() => [
  {
    label: ownMegapixels.value ? `The workflow's (${ownMegapixels.value} MP)` : "The workflow's",
    value: "",
  },
  ...MEGAPIXELS.map((mp) => ({ label: `${mp} MP`, value: String(mp) })),
]);
/** About how many pixels the frame is, when its shape and size are known. */
const framePixels = computed(() => {
  const ratio = draft.value?.camera.aspect ? ratioOf(draft.value.camera.aspect) : locationRatio.value;
  const mp = draft.value?.camera.megapixels ?? ownMegapixels.value;
  if (!ratio || !mp) return null;
  const area = mp * 1024 * 1024;
  const width = Math.round(Math.sqrt(area * ratio) / 32) * 32;
  return { width, height: Math.round(area / width / 32) * 32 };
});
// Every still the location has is a view to shoot from. Past six the track
// shows five, the fifth being the chosen one when it is further on, and "+n"
// lists the rest.
const VIEWS_SHOWN = 6;
const allViews = computed(() =>
  locationStills.value.map((pid, i) => ({
    id: i,
    label: LOCATION_VIEWS[i] ?? `Picture ${i + 1}`,
    tip: "Click to shoot from this picture.",
    src: pictureThumbnailUrl(pid),
  })),
);
const viewOptions = computed(() => {
  const views = allViews.value;
  if (views.length <= VIEWS_SHOWN) return views;
  const fifth = Math.max(VIEWS_SHOWN - 2, cameraView.value);
  return [...views.slice(0, VIEWS_SHOWN - 2), views[fifth] ?? views[VIEWS_SHOWN - 2]];
});
const moreViews = computed(() => {
  const shown = new Set(viewOptions.value.map((v) => v.id));
  return allViews.value.filter((v) => !shown.has(v.id));
});
const moreViewsOpen = ref(false);
function setView(view) {
  moreViewsOpen.value = false;
  draft.value.camera.view = view;
  save(["camera"]);
}
const locationOptions = computed(() => [
  { label: "No location", value: "" },
  ...store.overview.locations.map((l) => ({ label: l.name, value: String(l.id) })),
]);
const settingWords = computed(() =>
  draft.value
    ? [draft.value.setting.weather, draft.value.setting.time].filter((w) => w?.trim()).join(" · ")
    : "",
);

const personName = (id) => store.byKey.get(`cast:${id}`)?.name ?? "Someone not in this project";
const propName = (id) => store.byKey.get(`prop:${id}`)?.name ?? "A prop not in this project";

function wardrobeOptions(characterId) {
  return [
    { label: "Their own clothes", value: "" },
    ...store.overview.outfits
      .filter((o) => o.character_id === characterId)
      .map((o) => ({ label: o.name, value: String(o.id) })),
  ];
}

// ── The shelf ─────────────────────────────────────────────────────────────
const castInScene = computed(() => new Set((draft.value?.cast || []).map((m) => m.character_id)));
const propCounts = computed(() => {
  const counts = new Map();
  for (const p of draft.value?.props || []) counts.set(p.set_id, (counts.get(p.set_id) || 0) + 1);
  return counts;
});
const shelfFind = ref("");
// Everyone and every prop in the scope; Find is the only filter.
const shelfCast = computed(() =>
  store.overview.cast.map((c) => ({
    id: c.id,
    name: c.name,
    picture: c.thumbnail_picture_id ?? c.headshot_ids?.[0] ?? null,
  })),
);
const shelfProps = computed(() =>
  store.overview.props.map((p) => ({ id: p.id, name: p.name, picture: p.picture_ids?.[0] ?? null })),
);
const shelfName = (drag) => (drag.kind === "cast" ? personName(drag.id) : propName(drag.id));

/** A person's picture in their box: their outfit sheet's front angle, else
 * a full-figure picture of them, else their headshot. */
function personPicture(member) {
  const outfit = member.outfit_set_id != null ? store.byKey.get(`outfit:${member.outfit_set_id}`) : null;
  const person = store.byKey.get(`cast:${member.character_id}`);
  return outfit?.picture_ids?.[0] ?? person?.body_ids?.[0] ?? person?.thumbnail_picture_id ?? null;
}

/** Their headshot, for the corner of their box; none when the box already
 * shows it. */
function personFace(member, picture) {
  const person = store.byKey.get(`cast:${member.character_id}`);
  const face = person?.headshot_ids?.[0] ?? person?.thumbnail_picture_id ?? null;
  return face === picture ? null : face;
}

function shelfAdd(kind, id) {
  if (kind === "cast") addPerson(id);
  else addProp(id);
}

/** Shift+Enter on a thumbnail: recast the selected box of its kind, or add. */
function shelfRecast(kind, id) {
  const type = kind === "cast" ? "person" : "prop";
  if (selection.value?.type === type) recast(selection.value, id);
  else shelfAdd(kind, id);
}

/** New…: a cast member is made with Media's editor, as the sidebar's band
 * makes one, and joins the scene once saved; a prop is drawn as sheets. */
function shelfNew(kind, then = (person) => addPerson(person.id)) {
  if (kind !== "cast") {
    emit("item-sheets", { kind: "prop" });
    return;
  }
  const project = scene.value?.project_id ?? (typeof store.scope === "number" ? store.scope : null);
  emit("new-person", project, async (person) => {
    await store.refresh();
    if (alive && person?.id != null) then(person);
  });
}

const heldByOptions = computed(() => [
  { label: "Nobody", value: "" },
  ...(draft.value?.cast || []).map((m) => ({
    label: personName(m.character_id),
    value: String(m.character_id),
  })),
]);

/** Put *id* in the scene, in *box* or at the next free spot from the left.
 * Someone already in it is moved there instead: a person stands once. */
function addPerson(id, box = null) {
  if (id == null) return;
  const at = draft.value.cast.findIndex((m) => m.character_id === id);
  if (at >= 0) {
    selection.value = { type: "person", index: at };
    if (box) {
      draft.value.cast[at].box = box;
      save(["cast"]);
    }
    return;
  }
  const n = draft.value.cast.length;
  const x = Math.min(0.78, 0.08 + n * 0.2);
  draft.value.cast.push({
    character_id: id,
    outfit_set_id: fromOption(wardrobeOptions(id)[1]?.value ?? ""),
    doing: "",
    pose: "",
    brings: "refs",
    box: box ?? [x, 0.2, 0.18, 0.7],
  });
  selection.value = { type: "person", index: n };
  save(["cast"]);
}

/** A prop can be placed more than once: each is its own box. */
function addProp(id, box = null) {
  if (id == null) return;
  draft.value.props.push({ set_id: id, state: "", held_by: null, box: box ?? [0.45, 0.6, 0.12, 0.2] });
  selection.value = { type: "prop", index: draft.value.props.length - 1 };
  save(["props"]);
}

/** Put *id* in the place of the box *sel* names: its place, size, pose and
 * what it holds stay. Someone already in the scene swaps places instead. */
function recast(sel, id) {
  if (!sel || id == null) return;
  if (sel.type === "person") {
    const member = draft.value.cast[sel.index];
    if (!member || member.character_id === id) return;
    const other = draft.value.cast.findIndex((m) => m.character_id === id);
    if (other >= 0) {
      const them = draft.value.cast[other];
      [member.box, them.box] = [them.box, member.box];
      selection.value = { type: "person", index: other };
      save(["cast"]);
      return;
    }
    const was = member.character_id;
    member.character_id = id;
    member.outfit_set_id = fromOption(wardrobeOptions(id)[1]?.value ?? "");
    for (const prop of draft.value.props) {
      if (prop.held_by === was) prop.held_by = id;
    }
    selection.value = { type: "person", index: sel.index };
    save(["cast", "props"]);
  } else {
    const entry = draft.value.props[sel.index];
    if (!entry || entry.set_id === id) return;
    entry.set_id = id;
    selection.value = { type: "prop", index: sel.index };
    save(["props"]);
  }
}

/** Take a box out of the scene; the person or prop stays on the shelf. */
function removeEntry(type, index) {
  if (type === "person") {
    const [gone] = draft.value.cast.splice(index, 1);
    if (!gone) return;
    // What they held is put down: a holder outside the cast is refused.
    for (const prop of draft.value.props) {
      if (prop.held_by === gone.character_id) prop.held_by = null;
    }
    save(["cast", "props"]);
  } else if (type === "prop") {
    draft.value.props.splice(index, 1);
    save(["props"]);
  }
  selection.value = null;
}

function removeSelected() {
  if (selection.value) removeEntry(selection.value.type, selection.value.index);
}

const selectedPerson = computed(() =>
  selection.value?.type === "person" ? draft.value?.cast[selection.value.index] || null : null,
);
const selectedProp = computed(() =>
  selection.value?.type === "prop" ? draft.value?.props[selection.value.index] || null : null,
);
// The sidebar lists what this lightbox last read. A take picked there and a
// person or prop picked here put each other away.
watch(scene, (body) => {
  if (body) store.sceneTakes = { sceneId: props.sceneId, takes: body.takes, runs: body.runs };
});
watch(selection, (sel) => {
  if (sel) selectedTakes.value = [];
});
watch(
  () => store.selectedTakes,
  (ids) => {
    if (ids.length) selection.value = null;
  },
);

const bringsHint = computed(
  () =>
    ({
      text: "Only their description: the engine draws someone who fits it.",
      lora: "Their LoRA, added to the run. Two people's LoRAs in one run can blend them.",
      refs: "Their reference picture goes in with the shot, if the workflow takes pictures.",
    })[selectedPerson.value?.brings || "refs"],
);

const inspectorTitle = computed(() => {
  if (selectedPerson.value) return `${personName(selectedPerson.value.character_id)} in ${scene.value?.name}`;
  if (selectedProp.value) return `${propName(selectedProp.value.set_id)} in ${scene.value?.name}`;
  return location.value ? `${location.value.name} · ${scene.value?.name}` : scene.value?.name;
});
const inspectorKind = computed(() =>
  selectedPerson.value ? "cast" : selectedProp.value ? "prop" : location.value ? "location" : "scene",
);
const inspectorStyle = computed(() => kindStyle(inspectorKind.value));
const inspectorIcon = computed(() => STUDIO_KINDS[inspectorKind.value].icon);

function selectLocation() {
  selection.value = null;
}

// ── A box too short to be followed ────────────────────────────────────────
// Below this share of the picture's height the image model stops following a
// standing person's box: it draws them about 0.36 of the picture high
// whatever the box says, and starts to leave the spot. Measured at one spot in
// one scene, so it is one number to tune.
const SMALLEST_FOLLOWED_HEIGHT = 0.4;
const SMALL_WARNING = "They'll likely come out bigger than this box. Frame closer so it can be taller.";
// A lying, seated, kneeling or crouching person's box is low by design and
// needs a rule of its own; until it has one, their words keep them out of the
// warning.
const NOT_STANDING = /\b(lie|lies|lying|laying|reclin\w*|sit|sits|sitting|sat|seated|kneel\w*|knelt|crouch\w*|squat\w*)\b/i;

/** Whether a person's *box* is too short for the engine to keep them that
 * small, said by their pose and doing *words*. */
function tooSmallToFollow(box, words) {
  return box[3] < SMALLEST_FOLLOWED_HEIGHT && !NOT_STANDING.test(words);
}

/** The warning goes on whichever side of the box has more of the stage,
 * under the name tab when the tab is there too, and grows toward the stage's
 * middle: a short box leaves at least 0.3 of the stage on one side, room for
 * the chip, so the stage's edge does not cut it. */
function smallClass([x, y, w, h]) {
  return {
    "scene-small--above": y > 1 - (y + h),
    "scene-small--under-tag": y < 0.06,
    "scene-small--end": x + w / 2 > 0.5,
  };
}

// ── the marks on the stage ────────────────────────────────────────────────
const marks = computed(() => {
  if (!draft.value) return [];
  const people = draft.value.cast.map((m, i) => {
    const box = m.box || [0.1 + i * 0.2, 0.2, 0.18, 0.7];
    return {
      key: `person-${i}`,
      type: "person",
      index: i,
      box,
      label: personName(m.character_id),
      words: m.pose || m.doing,
      small: tooSmallToFollow(box, `${m.pose || ""} ${m.doing || ""}`),
      picture: personPicture(m),
      face: personFace(m, personPicture(m)),
    };
  });
  const things = draft.value.props.map((p, i) => {
    const holder = p.held_by != null ? draft.value.cast.find((m) => m.character_id === p.held_by) : null;
    const own = p.box || [0.45, 0.6, 0.12, 0.2];
    // A held prop goes where its holder goes: at their hands, its own size.
    const at = holder?.box;
    return {
      key: `prop-${i}`,
      type: "prop",
      index: i,
      held: !!at,
      box: at
        ? [
            clamp(at[0] + at[2] * 0.55, 0, Math.max(0, 1 - own[2])),
            clamp(at[1] + at[3] * 0.25, 0, Math.max(0, 1 - own[3])),
            own[2],
            own[3],
          ]
        : own,
      label: holder ? `${propName(p.set_id)} · held by ${personName(holder.character_id)}` : propName(p.set_id),
      words: p.state,
      picture: store.byKey.get(`prop:${p.set_id}`)?.picture_ids?.[0] ?? null,
    };
  });
  return [...people, ...things];
});

const selectedSmall = computed(() => marks.value.some((m) => m.small && isSelected(m)));

const isSelected = (mark) =>
  selection.value?.type === mark.type && selection.value.index === mark.index;

function select(mark) {
  selection.value = { type: mark.type, index: mark.index };
}

function markStyle(mark) {
  const [x, y, w, h] = mark.box;
  return { left: `${x * 100}%`, top: `${y * 100}%`, width: `${w * 100}%`, height: `${h * 100}%` };
}

/** The face inset, in the box's top left corner, inside its outline; a
 * narrow box gets a smaller face rather than one spilling out of it. */
function faceStyle(mark) {
  const [x, y, w] = mark.box;
  return {
    left: `calc(${x * 100}% + var(--space-2))`,
    top: `calc(${y * 100}% + var(--space-2))`,
    width: `min(var(--space-7), calc(${w * 100}% - 2 * var(--space-2)))`,
  };
}

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

/** Arrows move a box (Shift for a bigger step); Alt and the arrows size it. */
function onMarkKey(event, mark) {
  // The label inside is a button of its own.
  if (event.target !== event.currentTarget) return;
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    select(mark);
    return;
  }
  const delta = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[event.key];
  if (!delta) return;
  event.preventDefault();
  select(mark);
  const sizing = event.altKey;
  if (mark.held && !sizing) return;
  const list = mark.type === "person" ? draft.value.cast : draft.value.props;
  const entry = list[mark.index];
  const step = event.shiftKey ? 0.1 : 0.02;
  const [x, y, w, h] = mark.box;
  const [dx, dy] = [delta[0] * step, delta[1] * step];
  entry.box = sizing
    ? [x, y, clamp(w + dx, 0.04, Math.max(0.04, 1 - x)), clamp(h + dy, 0.04, Math.max(0.04, 1 - y))]
    : [clamp(x + dx, 0, Math.max(0, 1 - w)), clamp(y + dy, 0, Math.max(0, 1 - h)), w, h];
  saveSoon([mark.type === "person" ? "cast" : "props"]);
}

function startDrag(event, mark, mode) {
  select(mark);
  // A held prop moves with its holder; only its size is its own.
  if (mark.held && mode === "move") return;
  const rect = stageEl.value?.getBoundingClientRect();
  if (!rect?.width || !rect?.height) return;
  const list = mark.type === "person" ? draft.value.cast : draft.value.props;
  const entry = list[mark.index];
  const start = [...mark.box];
  const x0 = event.clientX;
  const y0 = event.clientY;
  let moved = false;
  const kind = mark.type === "person" ? "cast" : "prop";
  const onMove = (e) => {
    // Over the shelf, the box is on its way out: the shelf opens a slot.
    if (mode === "move") landing.value = overShelf(e) ? kind : "";
    const dx = (e.clientX - x0) / rect.width;
    const dy = (e.clientY - y0) / rect.height;
    if (Math.abs(dx) + Math.abs(dy) > 0.002) moved = true;
    const [x, y, w, h] = start;
    entry.box =
      mode === "move"
        ? [clamp(x + dx, 0, Math.max(0, 1 - w)), clamp(y + dy, 0, Math.max(0, 1 - h)), w, h]
        : [x, y, clamp(w + dx, 0.04, Math.max(0.04, 1 - x)), clamp(h + dy, 0.04, Math.max(0.04, 1 - y))];
  };
  const stop = () => {
    window.removeEventListener("pointermove", onMove);
    window.removeEventListener("pointerup", onUp);
    landing.value = "";
    stopDrag = null;
  };
  const onUp = (e) => {
    stop();
    if (mode === "move" && overShelf(e)) {
      entry.box = start;
      removeEntry(mark.type, mark.index);
    } else if (moved) save([mark.type === "person" ? "cast" : "props"]);
  };
  stopDrag = stop;
  window.addEventListener("pointermove", onMove);
  window.addEventListener("pointerup", onUp);
}

// ── Dragging between the shelf and the stage ──────────────────────────────
const shelfRef = ref(null);
const shelfDrag = ref(null); // { kind, id } on its way from the shelf
const dropPreview = ref(null); // { box, caption, small } where it would land
const dropTarget = ref(""); // the key of the box a drop would recast
const landing = ref(""); // the kind of a box dragged off the stage over the shelf

watch(shelfDrag, (drag) => {
  if (!drag) clearDrop();
});

function clearDrop() {
  dropPreview.value = null;
  dropTarget.value = "";
}

function overShelf(event) {
  const r = shelfRef.value?.$el?.getBoundingClientRect?.();
  return !!r?.width && event.clientX >= r.left && event.clientX <= r.right && event.clientY >= r.top && event.clientY <= r.bottom;
}

/** Where a box stands, in the words the shot places it with
 * (pixlstash/services/studio.py `place_words`). */
function placeWords([x, , w, h]) {
  const centre = x + w / 2;
  const side = centre < 0.36 ? "on the left" : centre > 0.64 ? "on the right" : "in the centre";
  return side + (h > 0.6 ? " in the foreground" : h < 0.3 ? " in the background" : "");
}

/** The box a thumbnail dropped at the pointer opens: its picture's shape,
 * bigger the lower it lands (lower is nearer), centred on the pointer. */
function dropBox(drag, event) {
  const rect = stageEl.value?.getBoundingClientRect();
  const sized = rect?.width > 0 && rect?.height > 0;
  const fx = sized ? clamp((event.clientX - rect.left) / rect.width, 0, 1) : 0.5;
  const fy = sized ? clamp((event.clientY - rect.top) / rect.height, 0, 1) : 0.5;
  const ratio = sized ? rect.width / rect.height : 5 / 3;
  const person = drag.kind === "cast";
  const outfitId = person ? fromOption(wardrobeOptions(drag.id)[1]?.value ?? "") : null;
  const aspect =
    (person
      ? outfitId != null && store.byKey.get(`outfit:${outfitId}`)?.aspect
      : store.byKey.get(`prop:${drag.id}`)?.aspect) || (person ? 0.45 : 1);
  const h = person ? 0.35 + 0.5 * fy : 0.1 + 0.2 * fy;
  const w = Math.min(1, (h * aspect) / ratio);
  return [clamp(fx - w / 2, 0, 1 - w), clamp(fy - h / 2, 0, 1 - h), w, h];
}

/** The box of the dragged thing's own kind under the pointer, if any. */
function boxUnder(event, drag) {
  const key = event.target?.closest?.("[data-mark]")?.dataset.mark;
  const mark = key ? marks.value.find((m) => m.key === key) : null;
  return mark?.type === (drag.kind === "cast" ? "person" : "prop") ? mark : null;
}

function onStageDragOver(event) {
  const drag = shelfDrag.value;
  if (!drag) return;
  event.preventDefault();
  const target = boxUnder(event, drag);
  dropTarget.value = target?.key ?? "";
  if (target) {
    dropPreview.value = null;
    return;
  }
  const box = dropBox(drag, event);
  dropPreview.value = {
    box,
    caption: `${shelfName(drag)} · ${placeWords(box)}`,
    // Someone new has no pose yet: they stand.
    small: drag.kind === "cast" && tooSmallToFollow(box, ""),
  };
}

// Left for good, not onto a box inside: by the pointer, since drag events do
// not reliably carry `relatedTarget`.
function onStageDragLeave(event) {
  const r = stageEl.value?.getBoundingClientRect();
  const inside =
    r?.width > 0 && event.clientX > r.left && event.clientX < r.right && event.clientY > r.top && event.clientY < r.bottom;
  if (!inside) clearDrop();
}

/** A drop on a box of its kind recasts it; anywhere else adds a box there. */
function onStageDrop(event) {
  const drag = shelfDrag.value;
  shelfDrag.value = null;
  clearDrop();
  if (!drag) return;
  event.preventDefault();
  const target = boxUnder(event, drag);
  if (target) recast({ type: target.type, index: target.index }, drag.id);
  else if (drag.kind === "cast") addPerson(drag.id, dropBox(drag, event));
  else addProp(drag.id, dropBox(drag, event));
}

// ── A box's label: the picker ─────────────────────────────────────────────
const picker = ref(null); // { key, type, index, x, y, find }
const pickerEl = ref(null);
let pickerTrigger = null;

async function openPicker(mark, event) {
  if (picker.value?.key === mark.key) {
    closePicker({ refocus: true });
    return;
  }
  select(mark);
  pickerTrigger = event.currentTarget;
  const r = pickerTrigger.getBoundingClientRect();
  picker.value = { key: mark.key, type: mark.type, index: mark.index, x: r.left, y: r.bottom + 4, find: "" };
  // Kept inside the window by its own drawn size, as the takes' menu is.
  await nextTick();
  if (!picker.value) return;
  const w = pickerEl.value?.offsetWidth ?? 0;
  const h = pickerEl.value?.offsetHeight ?? 0;
  picker.value.x = Math.max(8, Math.min(picker.value.x, window.innerWidth - w - 8));
  picker.value.y = Math.max(8, Math.min(picker.value.y, window.innerHeight - h - 8));
  pickerEl.value?.querySelector("input")?.focus();
}

function closePicker({ refocus = false } = {}) {
  if (!picker.value) return;
  picker.value = null;
  if (refocus) pickerTrigger?.focus?.();
  pickerTrigger = null;
}

/** Whoever stands there (checked), the rest of the cast, then the people
 * already in the scene as swaps. A prop lists every prop. */
const pickerRows = computed(() => {
  const p = picker.value;
  if (!p || !draft.value) return [];
  const q = p.find.trim().toLowerCase();
  const hit = (name) => name.toLowerCase().includes(q);
  if (p.type === "prop") {
    const current = draft.value.props[p.index]?.set_id;
    return store.overview.props
      .filter((o) => hit(o.name))
      .sort((a, b) => (b.id === current) - (a.id === current))
      .map((o) => ({ key: `prop-${o.id}`, id: o.id, name: o.name, current: o.id === current, icon: o.id === current ? "check" : "umbrella-outline" }));
  }
  const current = draft.value.cast[p.index]?.character_id;
  const rows = [];
  if (current != null && hit(personName(current))) {
    rows.push({ key: `cast-${current}`, id: current, name: personName(current), current: true, icon: "check" });
  }
  for (const c of store.overview.cast) {
    if (!castInScene.value.has(c.id) && hit(c.name)) rows.push({ key: `cast-${c.id}`, id: c.id, name: c.name, icon: "account-outline" });
  }
  for (const m of draft.value.cast) {
    const name = personName(m.character_id);
    if (m.character_id !== current && hit(name)) {
      rows.push({ key: `swap-${m.character_id}`, id: m.character_id, name, swap: true, icon: "swap-horizontal" });
    }
  }
  return rows;
});

function pick(row) {
  const p = picker.value;
  closePicker({ refocus: true });
  if (p && !row.current) recast({ type: p.type, index: p.index }, row.id);
}

function pickerNew() {
  const p = picker.value;
  closePicker();
  if (!p) return;
  if (p.type !== "person") {
    shelfNew("prop");
    return;
  }
  // Found again by who stands there: the cast may change while the editor is open.
  const was = draft.value.cast[p.index]?.character_id;
  shelfNew("cast", (person) => {
    const index = draft.value?.cast.findIndex((m) => m.character_id === was) ?? -1;
    if (index >= 0) recast({ type: "person", index }, person.id);
    else addPerson(person.id);
  });
}

function pickerRemove() {
  const p = picker.value;
  closePicker();
  if (p) removeEntry(p.type, p.index);
}

// Its keys are its own: Esc closes it alone, Tab leaves it for the label.
function onPickerKey(event) {
  if (event.key === "Escape" || event.key === "Tab") {
    event.preventDefault();
    event.stopPropagation();
    if (isImeKey(event)) return;
    closePicker({ refocus: true });
    return;
  }
  // Home and End stay the search field's.
  if (event.target.tagName === "INPUT" && (event.key === "Home" || event.key === "End")) return;
  onMenuKeydown(event);
}

// ── the prompt and the shoot ──────────────────────────────────────────────
const cards = ref([]);
// "loading", "read" or "failed": until the cards answer, an empty list says
// nothing about which workflows there are.
const cardsState = ref("loading");
// Set from the kept choice once the cards are read: only a card says whether
// a workflow is the 3D-figure route, which Shoot must not run as a workflow.
const stillWorkflow = ref(null);
const clipWorkflow = ref(readChoice("clip"));

function readChoice(kind) {
  try {
    return localStorage.getItem(`pixlstash:studioWorkflow:${kind}`) || null;
  } catch (e) {
    console.warn("Couldn't read the Studio's workflow choice", kind, e);
    return null;
  }
}
function keepChoice(kind, id) {
  try {
    if (id) localStorage.setItem(`pixlstash:studioWorkflow:${kind}`, id);
  } catch (e) {
    console.warn("Couldn't keep the Studio's workflow choice; it resets on reload", kind, e);
  }
}
watch(stillWorkflow, (id) => {
  keepChoice("still", id);
  refreshShot();
});
const showOutlines = ref(readOutlines());
function readOutlines() {
  try {
    return localStorage.getItem("pixlstash:studioOutlines") !== "off";
  } catch (e) {
    console.warn("Couldn't read whether the Studio shows box outlines", e);
    return true;
  }
}
watch(showOutlines, (on) => {
  try {
    localStorage.setItem("pixlstash:studioOutlines", on ? "on" : "off");
  } catch (e) {
    console.warn("Couldn't keep the Studio's box outline choice; it resets on reload", e);
  }
});
// The workflow's own size, as its pre-flight reports its canvas, and whether
// it reads box lines (Krea 2 BBOX), as `shoot` asks it.
const ownMegapixels = ref(null);
const stillReadsBoxes = ref(false);
watch(
  () => stillWorkflow.value,
  async (id) => {
    ownMegapixels.value = null;
    stillReadsBoxes.value = false;
    if (!id) return;
    try {
      const check = await preflightWorkflowRun({ workflow_id: id, count: 1, prompt: "a scene" }, { cached: true });
      if (stillWorkflow.value !== id) return;
      const canvas = (check?.groups || []).map((g) => g.canvas).find(Boolean);
      ownMegapixels.value = canvas?.megapixels ?? null;
      stillReadsBoxes.value = (check?.groups || [])
        .flatMap((g) => g.picture_inputs || [])
        .some((input) => input.mode !== "fixed" && input.box_lines);
    } catch (e) {
      console.warn("Couldn't read the workflow's own frame size", id, e);
    }
  },
  { immediate: true },
);
watch(clipWorkflow, (id) => keepChoice("clip", id));
// Whether the clip workflow switches a speed LoRA in, as its pre-flight says;
// the toggle for it starts on.
const clipLightning = ref(false);
const lightning = ref(true);
watch(
  () => clipWorkflow.value,
  async (id) => {
    clipLightning.value = false;
    if (!id || !SCENE_CLIPS) return;
    try {
      const check = await preflightWorkflowRun({ workflow_id: id, count: 1, prompt: "a scene" }, { cached: true });
      if (clipWorkflow.value !== id) return;
      clipLightning.value = (check?.groups || []).some((g) => g.prompt?.lightning);
    } catch (e) {
      console.warn("Couldn't read whether the clip workflow has a Lightning switch", id, e);
    }
  },
  { immediate: true },
);

// Only the workflows that can shoot a scene (utils/studioWorkflows.js).
const stillCards = computed(() =>
  cards.value
    .filter(isSceneStillWorkflow)
    .sort(
      (a, b) =>
        sceneWorkflowRank(b) - sceneWorkflowRank(a) ||
        (b.reference_inputs || 0) - (a.reference_inputs || 0),
    ),
);
const stillOptions = computed(() =>
  stillCards.value.length
    ? stillCards.value.map((c) => ({
        label: isFiguresWorkflow(c)
          ? `${c.name} · one take, people as 3D figures`
          : isSceneWorkflow(c)
          ? `${c.name} · takes every picture`
          : `${c.name} · ${c.reference_inputs} ${c.reference_inputs === 1 ? "picture" : "pictures"} in`,
        value: c.id,
      }))
    : [
        {
          label: {
            loading: "Loading workflows…",
            failed: "Couldn't list the workflows",
            read: "No workflow here takes reference pictures in",
          }[cardsState.value],
          value: "",
          disabled: true,
        },
      ],
);
// A clip starts from a still: a video workflow that takes a picture, as its
// pre-flight says (a card cannot). Each is asked once.
// true, false, or null where the pre-flight failed: such a workflow stays
// listed, marked as not checked, since it may well take one.
const takesPicture = ref({});
const clipCards = computed(() =>
  cards.value.filter(
    (c) =>
      isSceneClipCandidate(c) && (takesPicture.value[c.id] === true || takesPicture.value[c.id] === null),
  ),
);
const clipOptions = computed(() =>
  clipCards.value.length
    ? clipCards.value.map((c) => ({
        label: takesPicture.value[c.id] === null ? `${c.name} · not checked` : c.name,
        value: c.id,
      }))
    : [{ label: "No video workflow here starts from a picture", value: "", disabled: true }],
);

async function weighClipWorkflows(list) {
  await Promise.all(
    list.filter(isSceneClipCandidate).map(async (card) => {
      try {
        const inputs = await pictureInputs(card.id);
        if (alive) takesPicture.value = { ...takesPicture.value, [card.id]: inputs.length > 0 };
      } catch (e) {
        console.warn("Couldn't ask whether a video workflow takes a picture", card.id, e);
        if (alive) takesPicture.value = { ...takesPicture.value, [card.id]: null };
      }
    }),
  );
}

async function loadCards() {
  try {
    const { cards: list } = await listWorkflowCards();
    if (!alive) return;
    cards.value = list;
    cardsState.value = "read";
    // A choice kept from before that is no longer offered gives way.
    const stills = new Set(stillCards.value.map((c) => c.id));
    const kept = readChoice("still");
    stillWorkflow.value = stills.has(kept) ? kept : stillCards.value[0]?.id ?? null;
    if (!SCENE_CLIPS) return;
    await weighClipWorkflows(list);
    if (!alive) return;
    const clips = clipCards.value;
    if (!clips.some((c) => c.id === clipWorkflow.value)) {
      const i2v = clips.find((c) => /image to video/i.test(c.name));
      clipWorkflow.value = i2v?.id ?? clips[0]?.id ?? null;
    }
  } catch (e) {
    console.warn("Couldn't list the workflows for the Studio", e);
    cardsState.value = "failed";
    shootError.value = `Couldn't list the workflows, so Shoot is off. ${errorMessage(e, "Please open the scene again.")}`;
  }
}

let shotEpoch = 0;
async function refreshShot() {
  const asked = (shotEpoch += 1);
  const workflowId = stillWorkflow.value;
  try {
    const ask = workflowId ? shotAsk("still", await pictureInputs(workflowId)) : { kind: "still" };
    const answer = await writeShot(props.sceneId, ask);
    if (alive && asked === shotEpoch) shot.value = answer;
  } catch (e) {
    console.warn("Couldn't write the scene's prompt", props.sceneId, workflowId, e);
    // The prompt shown before is no longer the one Shoot would send.
    if (alive && asked === shotEpoch) shot.value = null;
  }
}

/** The workflow's picture inputs a run can fill, as its pre-flight names them. */
async function pictureInputs(workflowId) {
  const check = await preflightWorkflowRun(
    { workflow_id: workflowId, count: 1, prompt: "a scene" },
    { cached: true },
  );
  return (check?.groups || [])
    .flatMap((g) => g.picture_inputs || [])
    .filter((input) => input.mode !== "fixed");
}

/** The shot to ask the scene for, to run through a workflow with *inputs*:
 * as many references as they take, named in their tag. */
function shotAsk(kind, inputs) {
  // An input that fans out takes more pictures than its one slot. A still
  // through one such input of a MiniMax workflow (its <Picture N> tags)
  // also gets a rough collage of the boxes, built in the run's graph, which
  // MiniMax follows for placement. Krea 2 and MOSS-Image paste a collage in
  // as content instead (tried on the same scene), so they get none.
  const fans =
    kind === "still" &&
    inputs.length === 1 &&
    (inputs[0].more_pictures || 0) > 0 &&
    inputs[0].picture_tag === "<Picture {n}>";
  // A model trained on box lines (Krea 2 BBOX) is told each box as one.
  const grounded = kind === "still" && inputs.some((input) => input.box_lines);
  return {
    kind,
    max_references: inputs.reduce((n, input) => n + 1 + (input.more_pictures || 0), 0),
    picture_tag: inputs[0]?.picture_tag || "picture {n}",
    ...(fans ? { composition: true } : {}),
    ...(grounded ? { grounded: true } : {}),
  };
}

/** The run's picture inputs for *references*, in order: one each, then the
 * rest fanned out over the inputs that take more (picture N is the N-th).
 * ponytail: numbering holds for one fanning input, which every scene workflow
 * has; several would need the pre-flight to say how their slots interleave. */
function fillInputs(inputs, references) {
  const fills = inputs.slice(0, references.length).map((input, i) => ({
    slot_label: input.slot_label,
    input_name: input.input_name,
    picture_id: references[i],
  }));
  const rest = references.slice(fills.length);
  for (const [i, fill] of fills.entries()) {
    const more = rest.splice(0, inputs[i].more_pictures || 0);
    if (more.length) fill.more_picture_ids = more;
  }
  return fills;
}

async function shoot(kind, fromPictureId = null) {
  const workflowId = kind === "clip" ? clipWorkflow.value : stillWorkflow.value;
  if (!workflowId || shooting.value) return;
  if (kind === "still" && figuresRoute.value) return figureShoot();
  shooting.value = true;
  shootError.value = "";
  try {
    // Whatever is being typed goes in first.
    await saveForShot();
    const inputs = await pictureInputs(workflowId);
    if (fromPictureId != null && !inputs.length) {
      throw new Error("That video workflow takes no picture, so it can't start from a still. Pick an image-to-video workflow.");
    }
    const ask = shotAsk(kind, inputs);
    const written = await writeShot(props.sceneId, {
      ...ask,
      ...(fromPictureId != null ? { from_picture_id: fromPictureId } : {}),
    });
    const fills = fillInputs(inputs, written.references);
    if (ask.composition && fills[0] && written.composition?.length) fills[0].composition = written.composition;
    const camera = draft.value.camera;
    const canvas =
      kind === "still" && (camera.aspect || camera.megapixels)
        ? { aspect: camera.aspect ?? null, megapixels: camera.megapixels ?? null }
        : null;
    const answer = await runWorkflowCard({
      workflow_id: workflowId,
      prompt: written.prompt,
      negative: written.negative,
      inputs: fills,
      ...(canvas ? { canvas } : {}),
      ...(kind === "clip" && clipLightning.value ? { lightning: lightning.value } : {}),
      add_loras: written.loras.map((sha256) => ({ sha256, strength_model: 1, strength_clip: 1 })),
      count: kind === "clip" ? 1 : count.value,
      label: `${kind === "clip" ? "Clip" : "Take"} · ${scene.value.name}`,
    });
    const keys = (answer?.prompts || []).map((p) => runKey(p)).filter(Boolean);
    if (!keys.length) {
      throw new Error(answer?.error || "The workflow can't run as it is. Open it from Workflows to see why.");
    }
    await follow(keys.map((key) => ({ key, kind, from_picture_id: fromPictureId })));
  } catch (e) {
    shootError.value = `Couldn't shoot. ${errorMessage(e, "Please try again.")}`;
  } finally {
    shooting.value = false;
  }
}

// ── the 3D-figure route ───────────────────────────────────────────────────
// The Qwen-Image 2.1 3D Figures Scene workflow is not run as a workflow: the
// server builds each person's 3D figure in the room, renders over their depth,
// swaps the heads and files the one finished picture as a take
// (`POST /studio/scenes/{id}/figure-shoot`). Its packages are installed on
// demand, once.
const figuresRoute = computed(() =>
  isFiguresWorkflow(cards.value.find((c) => c.id === stillWorkflow.value)),
);
// The camera band offers only what the shot will say (services/studio.py).
// The 3D-figure route says neither: it draws over the location picture from
// its own camera. A laid-out still (the location pictured, something unheld
// in a box) does not say the shot size, since the boxes frame it, unless the
// model reads box lines.
const laidOut = computed(
  () =>
    !!draft.value &&
    !!stageUrl.value &&
    [...draft.value.cast, ...draft.value.props].some((e) => e.box && e.held_by == null),
);
const showShot = computed(() => !figuresRoute.value && (!laidOut.value || stillReadsBoxes.value));
const showHold = computed(() => !figuresRoute.value);
const figures = ref(null);
const figureJob = ref(null);
let figureTimer = null;
let installTimer = null;

async function readFigures() {
  try {
    const status = await getFiguresStatus();
    if (!alive) return;
    const untracked = figureJob.value?.state !== "running";
    const ended = untracked && figures.value?.running && !status.running;
    figures.value = status;
    clearTimeout(installTimer);
    // Installing, or a shoot running (another scene's, or this one's from
    // before the panel was opened): ask again until it ends.
    if (status.installing || (status.running && untracked)) {
      installTimer = setTimeout(readFigures, POLL_MS);
    } else if (ended) {
      // That shoot may have filed its take in this scene.
      await load({ keepDraft: true });
      emit("changed");
    }
  } catch (e) {
    console.warn("Couldn't read whether the 3D figure packages are installed", e);
    // Ask again while nothing has been read yet (Shoot is off with no hint),
    // or an install or an untracked shoot may still be going.
    const waiting =
      !figures.value ||
      figures.value.installing ||
      (figures.value.running && figureJob.value?.state !== "running");
    if (waiting) installTimer = setTimeout(readFigures, POLL_MS);
  }
}
watch(figuresRoute, (on) => on && readFigures(), { immediate: true });

async function installFigurePackages() {
  try {
    figures.value = await installFigures();
    readFigures();
  } catch (e) {
    noticeStore.error(`Couldn't install the 3D figure packages. ${errorMessage(e, "Please try again.")}`, {
      key: "studio-figures-install",
    });
  }
}

async function figureShoot() {
  // Ctrl+Enter reaches here past the disabled button.
  if (!figures.value?.installed || figures.value?.running || figureJob.value?.state === "running") return;
  shooting.value = true;
  shootError.value = "";
  try {
    await saveForShot();
    const { job_id: jobId } = await startFigureShoot(props.sceneId);
    figureJob.value = { job_id: jobId, state: "running", step: "Starting", notes: [] };
    figureReadFailures = 0;
    followFigureShoot(jobId);
  } catch (e) {
    shootError.value = `Couldn't shoot. ${errorMessage(e, "Please try again.")}`;
  } finally {
    shooting.value = false;
  }
}

// Reads of a shoot that may fail in a row before the panel stops asking.
const FIGURE_READ_TRIES = 20;
let figureReadFailures = 0;

async function followFigureShoot(jobId) {
  try {
    const job = await getFigureShoot(jobId);
    if (!alive || figureJob.value?.job_id !== jobId) return;
    figureReadFailures = 0;
    figureJob.value = job;
    if (job.state === "running") {
      figureTimer = setTimeout(() => followFigureShoot(jobId), POLL_MS);
      return;
    }
    if (job.state === "failed") shootError.value = `Couldn't shoot. ${job.error || "Please try again."}`;
    readFigures();
    await load({ keepDraft: true });
    emit("changed");
  } catch (e) {
    if (!alive) return;
    // A lost answer may come next time; a 404 means the server restarted.
    if (e?.response?.status === 404) {
      figureJob.value = null;
      shootError.value = "The server restarted during the 3D figure shoot. Please shoot again.";
      readFigures();
      return;
    }
    console.warn("Couldn't read how the 3D figure shoot is going", jobId, e);
    figureReadFailures += 1;
    if (figureReadFailures >= FIGURE_READ_TRIES) {
      figureJob.value = null;
      shootError.value = "Lost track of the 3D figure shoot. Its picture joins the takes if it finishes.";
      // Status polling takes over: it reloads the scene when the shoot ends.
      readFigures();
      return;
    }
    figureTimer = setTimeout(() => followFigureShoot(jobId), POLL_MS);
  }
}

/** Hand started runs to the scene. They are drawing already, so a failed
 * hand-over is tried again until it lands: the server skips keys it knows. */
async function follow(runs) {
  try {
    const followed = await followSceneRuns(props.sceneId, runs);
    if (!alive) return;
    scene.value = { ...scene.value, ...followed };
    emit("changed");
    schedulePoll();
  } catch (e) {
    if (!alive) return;
    // A refusal (the scene is gone) won't change on a retry; a lost answer may.
    const refused = e?.response?.status < 500;
    noticeStore.error(
      `The shoot started, but the scene couldn't take its runs${refused ? "" : " yet; trying again"}. ${errorMessage(e, "")}`.trim(),
      { key: "studio-scene-follow" },
    );
    if (!refused) setTimeout(() => follow(runs), POLL_MS);
  }
}

// ── The takes' selection ──────────────────────────────────────────────────
// The takes selected in the sidebar's list (StudioSceneTakes), kept in the
// store so the list, the pill and the menu read one selection.
const selectedTakes = computed({
  get: () => store.selectedTakes,
  set: (ids) => {
    store.selectedTakes = ids;
  },
});

// A take no longer in the scene cannot stay selected; another scene, none.
watch(
  () => scene.value?.takes,
  (takes) => {
    const now = new Set((takes ?? []).map((t) => t.picture_id));
    if (selectedTakes.value.some((id) => !now.has(id))) {
      selectedTakes.value = selectedTakes.value.filter((id) => now.has(id));
    }
  },
);
watch(() => props.sceneId, () => {
  selectedTakes.value = [];
});

// One still selected can be filmed; the pill and the menu say why not.
const takeVerbs = computed(() => {
  const picked = (scene.value?.takes ?? []).filter((t) => selectedTakes.value.includes(t.picture_id));
  const clipReason =
    picked.length !== 1 || picked[0].kind !== "still"
      ? "Make a clip: select one still"
      : !clipWorkflow.value
        ? "No video workflow here starts from a picture"
        : shooting.value
          ? "Make a clip: a shoot is starting"
          : "";
  return [
    ...(SCENE_CLIPS
      ? [{ key: "clip", icon: "movie-open-play-outline", label: "Make a clip from this still", reason: clipReason }]
      : []),
    {
      key: "finish",
      icon: "auto-fix",
      label: "Finish: match the people's colour to the room…",
      reason: picked.some((t) => t.kind !== "still") ? "Finish: select stills only" : "",
    },
    { key: "drop", icon: "playlist-remove", label: "Take out of the takes: the picture stays in the library" },
    {
      key: "delete",
      icon: "delete-outline",
      label: "Delete: to the Scrapheap, where it can be restored (Del)",
      danger: true,
    },
  ];
});

function takeVerb(key) {
  if (key === "clip") {
    if (SCENE_CLIPS && !takeVerbs.value[0].reason) shoot("clip", selectedTakes.value[0]);
  } else if (key === "finish") {
    if (!takeVerbs.value.find((v) => v.key === "finish").reason) finishing.value = [...selectedTakes.value];
  } else if (key === "drop") dropTakes();
  else if (key === "delete") deleteTakes();
}

// The takes the Finish dialog is open on, or null.
const finishing = ref(null);

function onFinished({ scene: body, pictureIds }) {
  finishing.value = null;
  scene.value = { ...scene.value, ...body };
  selectedTakes.value = pictureIds;
  emit("changed");
}

/** Take the selected takes out of the scene; the pictures stay in the library. */
async function dropTakes() {
  const ids = [...selectedTakes.value];
  const failed = [];
  for (const id of ids) {
    try {
      const answer = await removeTake(props.sceneId, id);
      scene.value = { ...scene.value, ...answer };
    } catch (e) {
      console.warn("Couldn't take a take out of the scene", props.sceneId, id, e);
      failed.push(id);
    }
  }
  selectedTakes.value = failed;
  emit("changed");
  if (failed.length) {
    noticeStore.error(`Couldn't take ${failed.length} of the takes out.`, { key: "studio-take-remove" });
  }
}

/** Delete the selected takes, after asking: to the Scrapheap, where they can be restored. */
let takesDeleteAsked = false;
async function deleteTakes() {
  const ids = [...selectedTakes.value];
  // One ask at a time: a held Delete repeats its keydown while the dialog is up.
  if (!ids.length || takesDeleteAsked) return;
  takesDeleteAsked = true;
  try {
    const ok = await confirm({
      title: ids.length === 1 ? "Delete this take?" : `Delete ${ids.length} takes?`,
      message: "They go to the Scrapheap, where they can be restored.",
      confirmLabel: "Delete",
      danger: true,
    });
    if (!ok) return;
    // Cleared before the request, and put back if the delete fails.
    selectedTakes.value = [];
    try {
      await deletePictures(ids);
      await load();
      emit("changed");
    } catch (e) {
      console.warn("Couldn't delete the takes", props.sceneId, ids, e);
      selectedTakes.value = ids;
      noticeStore.error(`Couldn't delete the takes. ${errorMessage(e, "Please try again.")}`, {
        key: "studio-take-delete",
      });
    }
  } finally {
    takesDeleteAsked = false;
  }
}

// ── Their menu ────────────────────────────────────────────────────────────
const takeMenu = ref(null); // { x, y }
const takeMenuEl = ref(null);
let takeMenuTrigger = null;

// A right-click on a take in the sidebar asks for the menu here, where its
// verbs run.
watch(
  () => store.takeMenuRequest,
  (asked) => {
    if (!asked) return;
    // Another scene's request is not this one's to show: it is dropped here.
    store.takeMenuRequest = null;
    if (asked.sceneId !== props.sceneId) return;
    openTakeMenu(asked.pictureId, asked);
  },
);

/** *at* is the right-click: its `clientX`, `clientY` and the take it hit. */
async function openTakeMenu(pictureId, at) {
  if (!selectedTakes.value.includes(pictureId)) selectedTakes.value = [pictureId];
  takeMenuTrigger = at.currentTarget ?? null;
  const opened = { x: at.clientX, y: at.clientY };
  takeMenu.value = opened;
  // Kept inside the window by its own drawn size, as the card menu is.
  await nextTick();
  // Closed during the wait (Esc, an outside press): it stays closed.
  if (takeMenu.value !== opened) return;
  const w = takeMenuEl.value?.offsetWidth ?? 0;
  const h = takeMenuEl.value?.offsetHeight ?? 0;
  takeMenu.value = {
    x: Math.max(8, Math.min(at.clientX, window.innerWidth - w - 8)),
    y: Math.max(8, Math.min(at.clientY, window.innerHeight - h - 8)),
  };
  takeMenuEl.value?.querySelector(".ctx-item:not([disabled])")?.focus();
}

function closeTakeMenu({ refocus = false } = {}) {
  if (!takeMenu.value) return;
  takeMenu.value = null;
  if (refocus) takeMenuTrigger?.focus?.();
  takeMenuTrigger = null;
}

function runTakeMenu(key) {
  closeTakeMenu({ refocus: true });
  takeVerb(key);
}

// Tab leaves the menu for the take it was opened on, as the card menu's.
function onTakeMenuKey(event) {
  if (event.key === "Tab") {
    event.preventDefault();
    closeTakeMenu({ refocus: true });
    return;
  }
  onMenuKeydown(event);
}

function onOutside() {
  closeTakeMenu({ refocus: true });
  closePicker({ refocus: true });
}

// The sidebar's row menu stars it too, and the Studio reads it again.
watch(
  () => store.byKey.get(`scene:${props.sceneId}`)?.favourite,
  (favourite) => {
    if (scene.value && favourite !== undefined && favourite !== scene.value.favourite) {
      scene.value = { ...scene.value, favourite };
    }
  },
);

async function toggleFavourite() {
  try {
    await setStudioFavourite("scene", props.sceneId, !scene.value.favourite);
    scene.value = { ...scene.value, favourite: !scene.value.favourite };
    emit("changed");
  } catch (e) {
    noticeStore.error(`Couldn't change the favourite. ${errorMessage(e, "Please try again.")}`, {
      key: "studio-favourite",
    });
  }
}

async function removeScene() {
  const ok = await confirm({
    title: "Delete this scene?",
    message: `“${scene.value?.name}” and its cast, props and setting go. Its takes stay in the library.`,
    confirmLabel: "Delete",
    danger: true,
  });
  if (!ok) return;
  try {
    await deleteScene(props.sceneId);
    emit("changed");
    emit("close");
  } catch (e) {
    noticeStore.error(`Couldn't delete the scene. ${errorMessage(e, "Please try again.")}`, {
      key: "studio-scene-delete",
    });
  }
}

function drawOutfit(characterId) {
  emit("item-sheets", { kind: "outfit", character: { id: characterId, name: personName(characterId) } });
}

// Esc is taken in the capture phase, before the app's own Esc handler on
// window: a press that closes the take menu or clears a selection goes no
// further. An Esc that clears nothing falls through to onKey, which closes
// the scene.
function onEscape(event) {
  if (event.key !== "Escape" || event.defaultPrevented) return;
  // The "+n" views menu closes itself (Vuetify's own Esc); focus stays on
  // its button, so it is told by its state, not by where focus is.
  if (moreViewsOpen.value) return;
  if (event.target?.closest?.("input, textarea, [role=dialog], [role=listbox]")) return;
  if (picker.value) {
    event.preventDefault();
    event.stopImmediatePropagation();
    closePicker({ refocus: true });
  } else if (takeMenu.value) {
    event.preventDefault();
    event.stopImmediatePropagation();
    closeTakeMenu({ refocus: true });
  } else if (selectedTakes.value.length) {
    event.preventDefault();
    event.stopImmediatePropagation();
    selectedTakes.value = [];
  } else if (selection.value) {
    event.preventDefault();
    event.stopImmediatePropagation();
    selection.value = null;
  }
}

function onKey(event) {
  if (event.defaultPrevented) return;
  // A dialog open over the scene keeps its keys, Ctrl+Enter included, also
  // when nothing in it has focus: Vuetify draws a scrim for every open dialog.
  if (
    event.target?.closest?.("[role=dialog]") ||
    document.querySelector(".v-overlay--active .v-overlay__scrim")
  ) {
    return;
  }
  if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    shoot("still");
    return;
  }
  if (event.target?.closest?.("input, textarea, [role=listbox]")) return;
  // With the menu open its keys are its own.
  if (takeMenu.value || moreViewsOpen.value) return;
  if ((event.key === "Delete" || event.key === "Backspace") && selectedTakes.value.length) {
    deleteTakes();
    return;
  }
  if (event.key === "Delete" && selection.value) {
    removeSelected();
    return;
  }
  if (event.key === "Escape") goBack();
}

/** One level up, as the toolbar's back button says: takes or a box back to
 * the whole scene, the scene back to where it was opened from. */
function goBack() {
  closePicker();
  if (selectedTakes.value.length) selectedTakes.value = [];
  else if (selection.value) selection.value = null;
  else emit("close");
}

onMounted(async () => {
  window.addEventListener("keydown", onEscape, true);
  window.addEventListener("keydown", onKey);
  document.addEventListener("mousedown", onOutside);
  await load();
  refreshShot();
  loadCards();
});
onBeforeUnmount(() => {
  alive = false;
  clearTimeout(figureTimer);
  clearTimeout(installTimer);
  stopDrag?.();
  clearTimeout(pollTimer);
  // Typing not sent yet, or a change whose save failed.
  clearTimeout(saveTimer);
  save([]);
  window.removeEventListener("keydown", onEscape, true);
  window.removeEventListener("keydown", onKey);
  document.removeEventListener("mousedown", onOutside);
  if (store.sceneTakes?.sceneId === props.sceneId) {
    store.sceneTakes = null;
    store.selectedTakes = [];
  }
});
</script>

<style scoped src="./Studio.css"></style>
<style scoped>
.scene-name {
  min-width: 0;
  flex: 0 1 280px;
  height: var(--control-h-sm);
  padding: 0 var(--space-2);
  border: 1px solid transparent;
  border-radius: var(--radius-sm);
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: var(--text-lg);
  font-weight: var(--weight-semibold);
}

.scene-name:hover,
.scene-name:focus {
  border-color: rgb(var(--v-theme-divider));
}

.scene-name:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
}

/* One 48px row under the toolbar, inside the main column only, so the
   toolbar stays 36px and level with the sidebar's slot. */
.scene-camera {
  flex: none;
  display: flex;
  align-items: center;
  gap: var(--space-4);
  height: var(--space-8);
  padding: 0 var(--space-5);
  overflow: hidden;
  background: rgb(var(--v-theme-toolbar));
  border-bottom: 1px solid rgb(var(--v-theme-divider));
}

.scene-camera__div {
  flex: none;
  width: 1px;
  height: var(--control-h-sm);
  background: rgb(var(--v-theme-divider));
}

.scene-camera__glyph {
  display: block;
  width: 39px;
  height: 100%;
}

.scene-camera__view {
  display: block;
  width: 47px;
  height: 100%;
  object-fit: cover;
  border-radius: calc(var(--radius-sm) - var(--space-1));
}

.ctx-item .scene-camera__view {
  height: var(--control-h-sm);
  flex: none;
}

.scene-camera__more {
  height: var(--control-h-bar);
  min-width: var(--control-h-bar);
  padding: 0 var(--space-3);
  border: none;
  border-radius: var(--radius-sm);
  background: transparent;
  color: rgba(var(--v-theme-on-surface), 0.7);
  font-size: var(--text-sm);
  cursor: pointer;
}

.scene-camera__more:hover {
  background: var(--hover-wash);
  color: rgb(var(--v-theme-on-surface));
}

.scene-body {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: var(--space-4) var(--space-5);
  overflow-y: auto;
}

/* The stage is limited by its width; the shelf under it takes the rest of
   the height, and the stage gives way only when the shelf is down to a row. */
.scene-stage-wrap {
  position: relative;
  flex: 0 1 auto;
  min-height: 240px;
  display: flex;
  align-items: center;
  justify-content: center;
}

.scene-stage {
  position: relative;
  width: 100%;
  max-height: 100%;
  aspect-ratio: 5 / 3;
  border-radius: var(--radius-md);
  overflow: hidden;
  background: rgb(var(--v-theme-surface));
  touch-action: none;
  user-select: none;
}

.scene-stage--empty {
  border: 1px dashed rgba(var(--v-theme-on-surface), 0.35);
  display: flex;
  align-items: center;
  justify-content: center;
}

.scene-stage__bg {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  pointer-events: none;
}

.scene-stage__hint {
  color: rgba(var(--v-theme-on-surface), 0.6);
  font-size: var(--text-sm);
}

/* A stand-in's picture, under every outline. Selecting its box never changes
   it, so an overlap stays readable while it is worked on. */
.scene-pic {
  position: absolute;
  object-fit: contain;
  opacity: var(--opacity-stand-in);
  pointer-events: none;
}

/* A box wears its kind's colour (raspberry for cast, violet for props), on its
   outline and its name tab: the tab says who, the colour what kind. Selected
   is olive, with the resize handle. */
.scene-mark {
  position: absolute;
  border: 2px solid var(--kind-tile);
  border-radius: var(--radius-sm);
  cursor: grab;
}

/* Outlines off: every box but the selected one keeps only its picture. It
   still takes a press, so a box can be picked out from the picture alone. */
.scene-stage--bare .scene-mark:not(.scene-mark--on):not(.scene-mark--target) {
  border-color: transparent;
}

.scene-stage--bare .scene-mark:not(.scene-mark--on):not(.scene-mark--target) .scene-mark__tag {
  display: none;
}

/* A face in a box's corner, under every outline as its picture is. */
.scene-face {
  position: absolute;
  aspect-ratio: 1;
  border-radius: var(--radius-pill);
  object-fit: cover;
  object-position: top;
  box-shadow: var(--elevation-1);
  pointer-events: none;
}

.scene-mark:focus-visible {
  outline: var(--focus-width) solid var(--focus-stroke);
}

.scene-mark--on {
  border-color: var(--active-bar);
}

/* The drop target, a box a shelf thumbnail would recast: hue-free and
   dashed, neither selected (olive) nor an action (amber). */
.scene-mark--target,
.scene-drop {
  border: 2px dashed rgb(var(--v-theme-on-surface));
  background: var(--hover-wash);
}

/* The name tab sits on the box's top edge, and flips under it when the box
   touches the stage's top: a tab is all that tells two people apart, so it
   is never clipped. */
.scene-mark__tag {
  position: absolute;
  left: -2px;
  bottom: 100%;
  display: inline-flex;
  align-items: center;
  gap: var(--space-1);
  padding: var(--space-1) var(--space-2);
  border: 0;
  border-radius: var(--radius-sm) var(--radius-sm) 0 0;
  background: var(--kind-tile);
  color: rgb(var(--v-theme-on-secondary));
  font: inherit;
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  line-height: 1;
  white-space: nowrap;
  cursor: pointer;
}

.scene-mark--prop .scene-mark__tag {
  color: rgb(var(--v-theme-on-quaternary));
}

.scene-mark--target .scene-mark__tag {
  background: rgb(var(--v-theme-on-surface));
  color: rgb(var(--v-theme-surface));
}

.scene-mark__tag--below {
  top: 100%;
  bottom: auto;
  border-radius: 0 0 var(--radius-sm) var(--radius-sm);
}

.scene-mark__tag:hover {
  background-image: var(--hover-shade);
}

.scene-mark__tag:focus-visible,
.scene-mark__tag--open {
  outline: var(--focus-width) solid var(--focus-stroke);
  outline-offset: 1px;
}

/* The chevron says the tab is a picker; a hairline splits it off the name. */
.scene-mark__chev {
  display: inline-flex;
  margin-left: var(--space-1);
  padding-left: var(--space-1);
  border-left: 1px solid currentColor;
}

.scene-mark__tag--open .scene-mark__chev {
  transform: rotate(180deg);
  border-left: 0;
}

.scene-drop {
  position: absolute;
  border-radius: var(--radius-sm);
  pointer-events: none;
}

/* Inside the box, at its foot: a box low on the stage has no room under it. */
.scene-drop__cap {
  position: absolute;
  left: 50%;
  bottom: var(--space-2);
  transform: translateX(-50%);
  padding: var(--space-1) var(--space-3);
  border-radius: var(--radius-pill);
  background: var(--scrim-photo-strong);
  color: rgb(var(--v-theme-on-secondary));
  font-size: var(--text-2xs);
  white-space: nowrap;
}

.scene-envchip {
  display: inline-flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h-sm);
  max-width: 100%;
  padding: 0 var(--space-3) 0 var(--space-1);
  border-radius: var(--radius-pill);
  background: var(--scrim-photo-strong);
  color: rgb(var(--v-theme-on-secondary));
  font-size: var(--text-2xs);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.scene-mark__words {
  position: absolute;
  left: 50%;
  bottom: var(--space-2);
  transform: translateX(-50%);
  max-width: 100%;
  padding: 0 var(--space-2);
  border-radius: var(--radius-sm);
  background: var(--scrim-photo);
  color: rgb(var(--v-theme-on-secondary));
  font-size: var(--text-2xs);
  line-height: var(--leading-snug);
  text-align: center;
  overflow: hidden;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
}

/* A box too short to be followed: a warning fill with its own dark label
   (on-warning, 6.99:1), so it reads over any location picture. Outside the
   box, since a short box has no room inside; the tab is 15px, so space-5
   clears it. */
.scene-small {
  position: absolute;
  top: calc(100% + var(--space-2));
  left: -2px;
  z-index: var(--z-raised);
  display: flex;
  align-items: flex-start;
  gap: var(--space-2);
  width: max-content;
  max-width: 220px;
  padding: var(--space-1) var(--space-3);
  border-radius: var(--radius-sm);
  background: rgb(var(--v-theme-warning));
  color: rgb(var(--v-theme-on-warning));
  font-size: var(--text-2xs);
  font-weight: var(--weight-semibold);
  line-height: var(--leading-snug);
  pointer-events: none;
}

.scene-small :deep(.v-icon) {
  flex: none;
  margin-top: var(--space-1);
}

.scene-small--under-tag {
  top: calc(100% + var(--space-5));
}

.scene-small--above {
  top: auto;
  bottom: calc(100% + var(--space-5));
}

.scene-small--end {
  left: auto;
  right: -2px;
}

.scene-mark__handle {
  position: absolute;
  right: calc(-1 * var(--space-2));
  bottom: calc(-1 * var(--space-2));
  width: var(--space-3);
  height: var(--space-3);
  border-radius: var(--radius-sm);
  background: var(--active-bar);
  cursor: nwse-resize;
}

.scene-envchip {
  position: absolute;
  left: var(--space-3);
  top: var(--space-3);
  border: 1px dashed rgba(var(--v-theme-on-secondary), 0.5);
  cursor: pointer;
  font: inherit;
  font-size: var(--text-2xs);
}

.scene-envchip--on {
  border: 1px solid var(--active-bar);
}

.scene-size {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: var(--space-3);
}

/* A selected box's main action: neutral, raised, neither amber nor danger,
   since nothing is deleted. */
.scene-foot {
  flex: none;
  padding: var(--space-4);
  border-top: 1px solid rgb(var(--v-theme-divider));
}

.scene-foot :deep(.app-btn) {
  box-shadow: var(--elevation-2);
}

.scene-picker {
  width: 240px;
}

/* The search on top of the picker, as the face boxes' person picker has. */
.scene-picker__find {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  height: var(--control-h);
  margin: 0 var(--space-3) var(--space-2);
  padding: 0 var(--space-3);
  border: 1px solid rgba(var(--v-theme-on-surface), 0.14);
  border-radius: var(--radius-sm);
  background: rgb(var(--v-theme-input-background));
}

.scene-picker__find input {
  flex: 1;
  min-width: 0;
  border: 0;
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: var(--text-sm);
  outline: none;
}

.scene-inspector-title {
  overflow: hidden;
  text-overflow: ellipsis;
}

.scene-prompt {
  color: rgb(var(--v-theme-on-surface));
  white-space: pre-wrap;
}

.scene-error {
  color: rgb(var(--v-theme-error));
}

.scene-check {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  font-size: var(--text-sm);
  cursor: pointer;
}

.scene-check__box {
  width: 16px;
  height: 16px;
  margin-right: var(--space-2);
  accent-color: rgb(var(--v-theme-primary));
  cursor: pointer;
}
</style>
