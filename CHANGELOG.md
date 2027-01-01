# [2.1.2] [Security:Moderate]

## Thank you, @DiddyMoe and @IsoChronus

- **Thank you again to [@DiddyMoe](https://github.com/DiddyMoe)**, who sent
  110 of the pull requests in this release, and most of the fixes below.
- **Thank you to [@IsoChronus](https://github.com/IsoChronus)** for 21 pull
  requests, many of them making large libraries faster.

## New features

- **A person has one reference.** PixlStash picks it until you choose a face
  cluster or any set in Edit person. Likeness, character sheets, the Studio
  and training then all use the same pictures.
- **Undesired Tags** in Settings › Tagging: auto-tagging never adds them,
  whichever tagger runs. The WD14 tagger no longer hides "male focus", "solo"
  and "meme" on its own.
- **Training keeps checkpoints from the whole run**, not only the last four.
  A LoRA is often best well before the last step. MOSS-Image and small Krea 2
  runs are shorter.
- **Export to folder** works on a folder that already has files in it. Nothing
  there is replaced, and new pictures are numbered on.
- **Moving a file out of your library** in a file manager now sends the picture
  to the Scrapheap instead of deleting it. Move the file back and it returns
  with its tags, score, people and sets.
- **Restoring a snapshot** keeps pictures whose files moved since, for example
  after a project was renamed.
- Retag keeps the tags you added or confirmed and the ones from caption files.
- The built-in "MiniMax H3 Image Sheet" workflow is retired. The Sheets step
  uses "MiniMax H3 Image T2I" instead.

## Security

- OpenCV is updated to a release with the fix for CVE-2026-8461 in FFmpeg, in
  which a crafted video could write outside memory.
- Reference folders: a link into the library, PixlStash's own folders or a
  system folder is no longer indexed or served, and a share link reads only
  the file it checked. A reference folder that holds PixlStash's settings is
  refused.
- The desktop app could delete your files when the acceleration packs were
  moved to a folder that held a folder with a pack's name. That is now refused.
  The Windows installer no longer deletes files of yours in its install folder.
- A plugin zip that unpacks to more than 256 MiB is refused before anything is
  written. Picture descriptions are no longer written to the debug log.
- Access tokens made through the API follow the app's expiry rules, and the
  check for which libraries a token may reach is stricter.

## Fixes

- **Power cuts and full disks:** moving models, model folders and reference
  folders, importing from a watch folder and restoring from the trash now save
  the copy to disk before the original goes. A library upgrade checks for free
  space first.
- **Very large sets and selections:** opening, searching, sorting, exporting,
  rating, undoing and training on tens of thousands of pictures no longer fail
  with an error.
- **Sideways photos** are now read upright for likeness, looks scores and
  near-duplicates. Segment boxes from upgrades of 1.9 or older are turned the
  right way.
- **Search** finds words in descriptions and prompts, tags with a hyphen or an
  apostrophe, and keeps to every grid filter. A search by picture or face can
  now be ended.
- **Undo and redo** keep the tags, sets and projects a picture got later, and
  update the Scrapheap, smart sets and the Duplicates queue.
- **Import:** a folder goes where you dropped it, and one damaged picture no
  longer keeps a zip out. Large videos no longer need their size in memory.
  Watch folders no longer make two entries for one file.
- **Filters** keep transparency, every frame of an animation and a video's
  sound. TIFF pictures show in the lightbox, and ComfyUI WebP pictures show
  their recipe.
- **Recipes and workflows:** a saved recipe runs on its own model, a LoRA
  strength also sets the CLIP strength, and a new seed reaches custom nodes.
  Copies of a face detailer stay face detailers.
- **Desktop app:** it starts with older Python packages in your user folder,
  and with remote access on while its port is busy. It keeps a working GPU
  pack after a restart, and closing the window quits on a Linux desktop
  without a tray.
- **Background work:** a model that cannot load, or one picture it cannot
  take, no longer holds up the rest. The app no longer freezes for a moment
  when a GPU task ends.
- **Keyboard:** Enter works on hearts, stars and menu buttons, focus stays in
  the lightbox, and video controls no longer take over the lightbox keys.
  Long menus scroll on a short window.
- Many smaller fixes to backups and restores, snapshots, share links, the
  Studio, the Scrapheap, faces, captions and first start.

# [2.1.1] [Security:Moderate]

## Thank you, @DiddyMoe

- **Thank you again to [@DiddyMoe](https://github.com/DiddyMoe)**, who sent
  119 of the pull requests in this release, and most of the fixes below.

## New features

- **Skin detail:** give a person freckles, moles and blemishes that stay in
  place on every picture of them, whatever the head turn. Save them as layers
  and sets. Freckles follow photos of real freckled faces, can cover the neck,
  chest and arms, and a picture made this way stays editable.
- **Detail faces:** redraw several faces on one picture in one go, each with
  its own LoRA and strengths, and type an expression to change it.
- **Workflows › Operations:** each page links to its guide, lets you select
  several workflows, and can **Convert** a workflow that does not fit, such as
  a FaceDetailer workflow for Detail face.
- **Lightbox:** pictures around the open one load ahead. A small map shows
  where you are when zoomed in, and can pin a face across pictures. The
  filmstrip shows and sets ratings.
- **New keys in the lightbox:** A and D step, X deletes, Q and R toggle a tag
  you choose, and G adds to the last set. Ctrl+arrows jump between stacks.
  Hold B to show face and object boxes.
- **Random sort** shuffles your pictures and keeps the order while you scroll.
- **Large deletes** show their size in the undo notice, amber from 100
  pictures and red from 500. Click it to see what went.
- Sorting keeps the selected picture in place. **Reduced motion** in
  Settings › Appearance turns off most movement.
- Caption files are read only when Settings › Libraries › Caption files has
  that type on. A new switch also runs the tagger on pictures with a tags
  file.
- Image plugins can return pictures with transparency.
- The built-in "RealESRGAN Upscale 2x" workflow is retired. Use Upscale…
  instead.

## Security

- pillow-heif 1.9.0 and python-multipart 0.0.31 are now required, for upstream
  fixes. A crafted HEIC picture could crash PixlStash, and a crafted upload
  could tie up the server.
- A connection over a 6to4, Teredo or NAT64 address no longer counts as local.
- A share link no longer follows a symbolic link out of the library, and a
  read-only share link now says when it shares the whole library.
- On Windows, a folder typed with a `\\?\` prefix can no longer get past the
  checks that protect the library folder.
- The desktop app ignores `ELECTRON_RUN_AS_NODE`, `NODE_OPTIONS` and
  `--inspect`, so no other program can run its own code under its name.

## Fixes

- **Desktop app:** the NVIDIA GPU pack loads again on Windows, and on Linux
  every model uses it. A long first start after an update is no longer
  reported as a GPU failure. `pixlstash libraries backup` works on Windows.
- **Faces and models:** a failed face scan no longer marks 100 pictures as
  having no faces, and a busy GPU no longer wipes faces. A model download no
  longer holds up the other models. A failed caption model load no longer
  gives pictures empty captions.
- **Undo:** undoing ratings, hearts, tags, stacks, sets and projects now shows
  at once, and undo no longer fails when a set or person was deleted since.
- **Export:** Abort stops the export, long downloads no longer time out, and
  smaller animated pictures keep every frame.
- **Import and watch folders:** one unreadable file no longer stops an import,
  large PNG workflows are imported, and videos keep their own file type. A
  picture deleted forever stays deleted.
- **Likeness:** copies with small colour changes, and pictures that finished
  during a match, are now matched.
- **Keyboard and accessibility:** Enter works as soon as a dialog opens, focus
  returns where it came from, Escape closes only the submenu, and Windows High
  Contrast shows focus and selections.
- **Studio:** shots wait for the scene's saves, keep capital letters, and pick
  the right side or ¾ picture of an outfit or prop.
- **Restore and upgrades:** a failed library upgrade is undone in full, and a
  restore refuses while PixlStash runs or when it would change a locked set.
- Many smaller fixes to search, the grid, the lightbox, rotation, renaming on
  Windows and macOS, plugins, share links and snapshots.

# [2.1.0] [Security:Moderate]

## Thank you, @DiddyMoe and @Zeks

- **A huge thank you again to [@DiddyMoe](https://github.com/DiddyMoe)**, who
  contributed 445 of the 715 pull requests in this release. Most of the bug fixes
  below are theirs. PixlStash is a much sturdier app for it.
- **Thank you to [@Zeks](https://github.com/Zeks)**, whose fix makes selecting
  and deselecting hundreds of pictures in the grid much faster.

## New features

- **The Studio**, a fourth workspace: set up a scene with a cast, outfits, a
  location and props, place everyone, and shoot it as stills. Outfits,
  locations and props can be drawn as sheets like characters, in a style you
  pick. Four new ComfyUI loader nodes take pictures from your Studio cards.
- **Edit tab:** *Extend* (X) outpaints past the picture's edges, and *Detail
  face* redraws a face sharper with that person's LoRA. New Camera Filter and
  Saturation Match filters.
- **Workflows › Operations** chooses which workflows the sheet, Image to
  Image, Inpaint, Outpaint and Detail face menus list. Your own workflows
  appear there only once you tick them to avoid clutter in the operations.
- **Smart sets** fill themselves from your filters. Search by **colour**,
  filter by **date**.
- Set and stack **tabs** on grid cards. Drag pictures onto a stack to add
  them. A new stack leads with its best picture.
- Faces are now found in **anime and cartoon** pictures.
- The **Lightbox** can move to its own window. Videos the browser can't play
  now play, show their frames and a waveform, and a frame can be kept as a
  picture.
- A **Guide** (F1) shows everything PixlStash can do and walks you through it.
- Training recipes for **Ideogram 4.6** and **MiniMax H3 Image**.
- Settings › Appearance has a **Font size** choice. Settings › Libraries can
  take a library back to v2.0.4.
- **Changed:** NVIDIA GPU acceleration moves to CUDA 13.2. It needs driver 580
  or newer (595 for the Docker GPU image).

## Security

- Share links now see only what they cover, and a new link strips location
  and generation data from files. Watermarked links and tokens no longer get
  unmarked pictures or videos.
- The server refuses request bodies over 128 MiB, even from people who are not
  signed in.
- Links and system directories can no longer lead imports, model moves or
  exports to read, copy or delete files outside their folder.
- urllib3 2.8.0 and uvicorn 0.53.0 are now required, for upstream fixes.

## Fixes

- **Unplugged drives and unreadable files:** pictures are kept instead of
  removed as deleted, and wait for their drive instead of being analysed
  wrongly. They no longer stall background work for the rest of the library.
- **Import, export and restore:** they survive a dropped connection and long
  runs. Damaged backups are refused, and locked sets keep their pictures.
- **Speed:** search, sorting, duplicates, undo, bulk tagging and face
  clusters are much faster on large libraries.
- **Grid and lightbox:** the grid keeps your place and selection, and ratings
  and stacks stay where you put them.
- **Input methods:** typing Japanese, Chinese or Korean no longer triggers
  shortcuts or closes menus.
- **Sideways photos:** crops, boxes, tags and shares are now the right way up.
- **Desktop app:** the server stops when the app does, and first start no
  longer falls back to the CPU.
- Many smaller fixes to training, snapshots, smart scores, the Scrapheap,
  plugins, counts and the API.

# [2.0.4] [Security:Moderate]

## Thank you, @DiddyMoe

- **A huge thank you to [@DiddyMoe](https://github.com/DiddyMoe)**, who
  contributed 35 of the pull requests in this release. Most of the fixes
  below are theirs: share links that now see only what they cover, imports
  dropped on the right target, model downloads that agree on a name whatever
  its case, snapshot restores and live updates fixes, and many more.
  PixlStash is a sturdier app for it.

## Share links and security

- Deleting a project, set, person or picture now revokes its share links;
  before, a link kept working and could open a new item created later.
  Restoring a set or person from a snapshot also ends its links.
- Share links to picture sets and characters made before this version stop
  working once, the first time each library is opened; share them again.
- Share links now see only the pictures they cover: not stacked pictures
  outside the link, the whole Scrapheap, other sets' ids, or the owner's
  ComfyUI address and installed nodes.
- Fixed: the web page route served files beside the built frontend without
  sign-in, and an expiring full-access token kept its session after expiry.
- On Windows, the files PixlStash creates for itself are now readable only by
  your account, as on Linux and macOS.

## Import and export

- Very large zips upload once and no longer freeze the app, and long imports
  no longer time out or add duplicate pictures.
- Export has a Whole stacks switch to export every picture in a stack, not
  just its cover.
- Fixed: files dropped on a set, person, Project Files or the grid now go
  where they were dropped, and model files only to the model shelf.

## Fixes

- Model downloads treat names that differ only in case as one model, and a
  download that arrives the wrong size is discarded.
- Grid fixes: blank cards after a reload, stacking more than 500 duplicate
  groups, a failed bulk delete leaving pictures behind, slow Unassigned and
  Scrapheap views during imports, and keys in dialogs reaching the grid.
- Folders no longer count pictures from sibling folders with a similar name.
- Deleting a person whose reference set is locked is refused instead of
  deleting the set.
- Open tabs now reconnect when the server restarts instead of showing an
  error page, and snapshot restores of very many pictures no longer fail.
- Invalid `offset` and `limit` values in the API are refused instead of
  failing with a server error, and unknown API addresses return 404.

# [2.0.3]

- Fixed: on Windows with a non-Latin system language (Cyrillic, for example),
  a library folder whose name had non-English letters was garbled during
  setup, and PixlStash opened a new empty folder instead of your pictures. If
  2.0.2 already did this to you, choose your real library folder again.
- Fixed: on the same Windows systems, setup did not offer to bring over the
  settings of a PixlStash installed with pip when your Windows user name had
  non-English letters.

# [2.0.2] [Security:Moderate]

## Security

- The desktop app moves to Electron 45 for Chromium security fixes. It now
  needs macOS 13 or newer.
- Updated accelerate for CVE-2026-69112 (a crafted model checkpoint could read
  files outside its folder).

## MiniMax H3 Image

- Workflows for MiniMax H3 Image: text to image, inpaint, and character sheets
  from words or from a reference picture. They sample with LCM, and text to
  image adds a blank picture for the first step, so skin and hair come out
  clean instead of over-sharpened. How it was tested:
  pixlstash.dev/minimax-h3-image.html.
- Run popup: a *Blank picture* switch (off draws more varied people between
  seeds), a *Sampler* switch on the workflows that take a picture (Euler
  keeps a little more skin detail, LCM keeps the person closer), and an
  *Enhance prompt* box to send your words as written.
- *Photo look* adds tested camera, light and skin lines after your prompt, on
  by default for MiniMax H3 Image. Your own words stay first, and the recipe
  shows them apart from what was added.
- ComfyUI-PixlStash 1.9.3, installed from ComfyUI Manager, adds these
  workflows to ComfyUI's template list, with and without PixlStash's nodes.

## Character sheets and training sets

- **Sheets from more models:** Krea 2, Qwen-Image, FLUX.2 Klein and MiniMax
  H3, from words or from a reference picture. *Make a sheet workflow from …*
  adapts most text-to-image workflows. MiniMax H3 Image draws sheets at 4K by
  default, with 5K and 6K to choose from: below 4K its faces turn waxy.
- Sheets ask for plain, unedited photos with the same eye colour in every
  photo, and take a *Background* and a *Proportions* (little person, cartoon)
  setting. They no longer ask for a man or a woman: your description or
  reference picture says who.
- **Cutting:** sheets are cut where the photos meet, even when the model drew
  them touching, with no sliver of the next photo. Each sheet shows its cut as
  soon as it is drawn; drag a box to adjust it, or *Reset to automatic*. A cut
  the cutter is unsure of is marked on the sheet's card.
- *Create a training set…* builds on the set's own screen, so you can leave
  and come back while sheets draw. *Generate character sheets…* on a person's
  menu draws sheets without making a training set.

## Workflows

- Built-in workflows have plainer names and update with each release as a new
  version of the same workflow; a copy you edited keeps your graph. All of
  them are on the Workflows page from the start, and one you remove stays
  removed.
- The Recipe tab folds a long prompt behind *Show full prompt*, and shows each
  parallel node's own settings and the sampler of a SamplerLCM-style node.
- The built-in *Sheet-MiniMax-H3-Reference* is retired: the MiniMax H3 Image
  reference sheet draws the same sheet several times faster. A copy you edited
  stays.

## People

- Face clusters: *Save as set…*, a *Likeness* filter in a person's view, and
  cluster picking in the picture picker.

## Fixes

- Tagging and search embeddings use far less memory on large photos; a big
  batch could get the server killed.
- GPU background work (faces, embeddings, tagging) could stop for good after
  hours of ComfyUI holding the card.
- The GPU Docker image runs face detection and the WD14 tagger on the GPU
  again.
- The stop button on a ComfyUI run stopped every run, not just that one.
- Tagging and captioning on the CPU ignored the models chosen in Settings.
- A run larger than any before (a 6K sheet after 5K ones) could wait for ever
  for GPU memory; it now asks for no more than an earlier run had.
- The character sheet step opens with its workflows and choices in place, and
  long suggestion lists scroll instead of drawing entries on top of each
  other.

# [2.0.1]

## Training sets

- **Generate a character's training pictures.** *Create a training set…* can
  now draw them: describe the character, draw 2-4 character sheets with a
  MOSS-Image workflow (optionally with the character's LoRA), and keep the
  sheets that look right. Their photos become the character's pictures, marked
  *new* in the picker; the sheets go to the Scrapheap, where any can be
  restored. A character with no pictures opens straight on this step.
- Character sheets can start from one of the character's pictures, with a
  Qwen-Image-Edit workflow, so they keep that face. Each sheet says how close
  it comes to the picture, and the closest is kept for you when close enough.
- *Faces and reference cluster…* on a person's menu groups their faces by who
  they look like. The group you pick decides who the person is when ranking
  character sheets and choosing a training set, so a few pictures of someone
  slightly different no longer pull the likeness off.
- Create a training set: a minimum likeness and a minimum score slider, and a
  say in how much different framings and expressions matter. Click a pick to
  see it full size, and leave it out from its corner; the next best takes its
  place.

## Tag reviews

- A review can ask about the pictures the tagger is least sure about: pick
  "Unsure pictures" in the New review dialog, or click a tag's Unsure figure
  on the Tag health board.
- API: `POST /reviews` takes `picture_ids` to review a list you supply, and
  `control_share` mixes in pictures you have already judged, so the receipt
  shows how consistent you were. `GET /tag_predictions/labels` returns your
  tag verdicts across the library in pages. Owner only.

## Tasks and workflows

- A LoRA training run's progress shows as a bar under its row in Tasks. The
  progress card over the picture grid, which never filled, is gone.
- **Clear finished** in Tasks clears every finished run, including those with
  unsaved workflow changes, which are discarded. Before, it skipped them, so it
  could appear to do nothing.
- Create with LoRA… lists only the workflows the LoRA is for, matching a
  checkpoint by its guessed base model instead of listing it as "base model
  not known". The Run popup shows each workflow's base model and type.
- A workflow with a required input left unconnected names that input before
  the run, instead of failing with ComfyUI's node numbers.
- Ships the ComfyUI-PixlStash 1.9.0 nodes. When they have no token, or theirs
  is refused, they now say how to fix it: link ComfyUI in Settings › ComfyUI
  and reload the ComfyUI page, or paste a current token.

## Fixes

- Fixed: a training run named after a device name Windows reserves (`con`,
  `nul`, `aux` and the like) failed to start on Windows.
- Fixed: F2 did nothing on a person or set once you had clicked a picture.
- Fixed: training on from an earlier step showed the abandoned last step until
  the trainer logged again. The abandoned steps' loss curve is kept with the
  rest of what was set aside.
- Deleting every picture no longer offers to set the library up again, and the
  sidebar's "Finish organising…" reminder can be dismissed.
- Moving the model store or the face models into a folder already on the
  model shelf is refused.

# [2.0.0]

Upgrading opens a **What's changed** checklist beside the grid: the gestures
that moved, each ticked off as you try it, with the old way one click away
where there is one. A card at the foot of the sidebar starts a short tour of
training a LoRA. Both come back from Settings, beside the version.

## A new layout

- Media, Workflows and Models are three workspaces, switched from the centre
  of the title bar. The title bar shows in the browser too, with the library
  picker and its drive space, Tasks, and Settings.
- The Media sidebar is one list: All media, Favourites, Review (Inbox,
  Scrapheap, Duplicates, Tags), then a Library / Folders switch. Library is the
  project picker with its People and Sets; Folders shows the folders your
  pictures are filed in. Find in library filters people, sets and folders.
- Sets can sit inside a person or another set, up to three levels deep. People
  and Sets show as trees, and fold away from a caret.
- An Inbox under Review holds what you added lately that has no person and no
  set yet. Import folders moved to Settings › Libraries & imports.
- The grid toolbar is for browsing: sort, Filter, View, search and the right
  panel. Export, Train LoRA, Tag (T) and Add to set (S) are on the selection
  pill. Undo, Redo and History are in the toolbar on every screen.
- The right panel, now the Inspector, shows what you have selected: one
  picture with its faces, tags, description, properties and recipe, or the
  tags several pictures share. With nothing selected it shows the view's
  statistics.
- The left sidebar can be resized in every workspace, and the docked sidebar
  is a narrow strip of icons.
- Settings is twelve panes under five headings, none of which scroll.
- The picture right-click menu is about half as tall, with the tools grouped
  under Analyse, Generate, Adjust and Find & compare.
- A redrawn keyboard focus ring, larger keyboard hints, and sub-menus that
  open upwards near the bottom of the window.

## Pictures

- Pictures open with a double-click; a single click selects. Prefer the old
  way? Settings › Appearance › Mouse.
- A picture opens inside the library window: the title bar, sidebar and panel
  stay, and the filmstrip runs along the bottom. Leave with Esc, a click on
  the dark area or a middle-click. The wheel zooms or steps through pictures,
  your choice.
- The viewer's toolbar only gets you around; its tools moved into the
  inspector's Info and Edit tabs. Press F for full screen, I for the
  inspector. Face boxes show when you point at a face; hold Shift for all.
- Deleting in the viewer moves on to the next picture, and Ctrl+Z brings it
  back.
- Favourite pictures with the heart or H. Filters › Favourites only narrows
  whatever you are looking at.
- Dropped and imported pictures appear at the top of the grid straight away,
  with their progress on each tile. The import progress dialog is gone.
- Importing a file whose picture is in the Scrapheap restores it.
- The search field lists every filter whose name matches (tags, faces,
  checkpoints, LoRAs, workflows) as you type. Tab adds one, Shift+Tab its
  opposite, Enter searches the words. A pasted prompt becomes one filter per
  tag. Esc, or the amber ×, clears every filter.
- In the desktop app, Ctrl+C copies the selected pictures as files, and a
  Ctrl-drag (Option on a Mac) drags them out as files.
- Open a picture in another app from Open with; save there and the edit comes
  back stacked on the original. Show in folder opens its folder.
- Exports strip generation data (workflow, prompt, parameters) from PNG, JPEG
  and WebP by default. Keep the workflow in the Export panel or Settings to
  keep it.
- **Analyse ▸ Detect faces again** finds the faces afresh, for example after
  rotating. Named faces keep their person.
- A filter or Upscale… run from the viewer ends in a before / after
  comparison. The Upscale… dialog shows the target size and offers to download
  RealESRGAN.
- A JSON prompt reads as labelled fields in the Recipe tab.
- The stack chip in the viewer wears its stack's colour and steps through the
  stack. On small tiles the rating shows as "3★".

## Tags

- Tags are organised into groups (People, Hair, Clothing, Pose & action and
  more), with defaults that file thousands of tagger tags. A picture's tags
  have a By group tab, and Filters can require or exclude a whole group. The
  Tags view can import a Danbooru tag database.
- Tags that name a colour show their chip in that colour.
- Tagging is in the side panel: select pictures and press T, type a tag and
  Enter, and it goes on all of them. Shading shows how many have it.
- Copy and paste tags between pictures (Ctrl+C, Ctrl+V), rejected tags
  included. Pasted comma-separated text becomes one tag per item.
- Tag chips come in three sizes.
- The Tags view opens in the main area, with a Reviews panel listing open
  reviews, archived receipts and stickers. A review ends with End review…,
  which asks whether to keep or undo its changes.
- Star ratings only react to a digit pressed on its own, so Ctrl+2 no longer
  sets two stars.
- The anomaly tagger is now a DINOv3 ViT-B/16; its average AUC on held-out
  pictures rises from 0.81 to 0.85. It downloads once (about 355 MB) under the
  DINOv3 License, saved beside the weights.

## Training LoRAs

- **Train a LoRA from a person or a set.** The Train dialog asks what the
  pictures are of, how hard to train and how to fit your GPU, and works out
  the rest from the pictures and the free memory. Advanced shows every value.
  It warns about too few pictures, untagged pictures, near copies and other
  people's faces.
- Right-click a person and choose Create a training set… to have PixlStash
  pick the pictures: the best likeness and quality across close-ups,
  full-body shots and expressions, without near copies or other people.
- Training learns your machine: the first run of a setup measures memory and
  speed, and later runs are fitted to it, with a time estimate.
- Watch a run train in Models › Training runs: loss, previews by checkpoint,
  GPU and RAM, speed and time left. A character run rates each preview's
  likeness and marks the best step.
- Training a person holds a description most captions share ("an elderly
  man") to what the model drew before, so the LoRA does not learn that everyone
  who matches is them.
- Runs can be stopped, retried, trained longer from any kept step, deleted to
  the Trash, and put on the shelf from any checkpoint. A failed run says why in
  one sentence.
- A run records exactly what it was trained on, exportable as a zip.
- When ComfyUI holds the memory a run needs, PixlStash offers to clear
  ComfyUI's memory first, and to quit it only if that is not enough. It never
  quits ComfyUI without asking.
- Captions can be tags, full descriptions or none. MiniMax H3 motion fits a
  32 GB GPU, and a motion recipe needs video clips in the set.
- Runs made outside PixlStash open their own page too.

## Models

- The Models workspace has its own sidebar with Sets, Favourites, type and
  base model rows, Training runs, and a Folders tree of every drive and model
  folder with its free space.
- Move models by dragging them onto a folder, with Cut and Paste, or Move to….
  Folders inside a model folder can be created, renamed, moved and removed,
  and a model folder itself renamed. StabilityMatrix and ComfyUI folders light
  up where a dragged model belongs.
- Model folders keep themselves up to date; the Rescan button is gone.
- Look up a missing base model on Civitai by file hash, and confirm a guessed
  base model with one click.
- Models in a locked folder are hatched and padlocked, and say why they will
  not move.
- Deleting a workflow or models to the Trash can be undone.
- A model arriving from your Downloads folder is announced, with a Show
  button.
- A model can be downloaded when only your ComfyUI's own templates know where
  it lives.

## Workflows and ComfyUI

- Workflows has its own sidebar (All, Favourites, Recently used, ComfyUI
  templates, Type and Base model), and its panel is rearranged into
  collapsible Models, LoRAs, Parameters, GPU memory and Latest pictures
  sections. R runs the selected workflow.
- Keep more than one ComfyUI, such as this PC and a render box, and pick where
  runs go from the sidebar's Run on menu. Settings › ComfyUI lists every
  connection.
- **Convert to Inpainting workflow** makes a workflow that redraws only the
  area you select. Two more inpainting templates ship: Qwen Image 2.1 and MOSS
  Image.
- A ComfyUI run shows its progress as a line under its row in Tasks, and
  ComfyUI has its own row with a broom to clear its memory.
- Adding a workflow file you already have points at the existing one instead
  of making a copy.
- When ComfyUI's PixlStash nodes are too old, PixlStash offers to update them
  and restart ComfyUI.
- The Generate button left the Media toolbar; run from Workflows, from a
  selection or from Create with LoRA….
- Finished runs in Tasks have a Clear all, and go away after two hours; a run
  with unsaved workflow changes stays until you save or dismiss it.

## Other

- AI agents can ask which workflows your pictures were made with
  (`list_picture_workflows`).
- On Apple Silicon, Florence-2 runs on the GPU, and with "Keep models in
  memory" off the search models are released when idle.
- On AMD GPUs (ROCm, experimental), face extraction and the WD14 tagger use
  the GPU when `onnxruntime-migraphx` is installed.
- Settings › ComfyUI and AI-toolkit say what each program is and where to get
  it.
- Settings ends with a "PixlStash needs you!" card that turns a bug, idea or
  security problem into a ready-to-send report.
- If your library's folder is missing, the desktop app says what is missing
  and lets you find it, open another library or start a new one.
  `pixlstash-cli libraries activate` chooses the library to open.
- Many smaller improvements across the app.

## Fixes

- Fixed: cropping a picture down to a face cost it Quality score. Pictures
  with a face are now judged on the face's pixels and rescored in the
  background.
- Fixed: exporting or training a set used a stack's newest picture rather than
  the one on top.
- Fixed: a library folder whose name contains `?`, `#` or `%` would not open.
- Fixed: the Windows server installer accepted Python 3.10 and left a
  PixlStash that would not start. It now requires Python 3.11.
- Fixed: on Apple Silicon with "Keep models in memory" off, unloading idle
  models could crash the app while tagging or captioning.
- Fixed: a workflow loading an fp8 diffusion model called it missing when only
  your shelf had it. Needs the updated ComfyUI-PixlStash node pack.
- Fixed: a VAE, text encoder or diffusion model downloaded from PixlStash now
  lands in your launcher's subfolder for its kind, and MiniMax H3's video VAE
  is recognised.
- Fixed: a ComfyUI on this computer kept calling a PixlStash that had stopped
  after another copy ran.
- Fixed: a ComfyUI run could wait for GPU memory ComfyUI itself held, or wait
  for ever when it used all the free memory last time.
- Fixed: downloading a gated Hugging Face model failed with "401"; it now
  offers to open the model's page.
- Fixed: Start review covered the grid's selection instead of the board's
  scope, and Undo straight after a review decision could do nothing.
- Fixed: dropping several pictures onto a set failed when some were already
  in it, and dropping onto a locked set said only "status code 409".
- Fixed: rotating a picture could leave the grid showing it the old way round.
- Fixed: End in the grid cut off the last row.
- Fixed: running a workflow brought up "View changed externally".
- Fixed: Extract workflow failed when ComfyUI was not running.
- Fixed: Open in ComfyUI opened a dead tab when ComfyUI was not running.
- Fixed: Crop in the viewer's Edit tab ignored a marked selection.
- Fixed: moving a large model to another drive showed an empty progress bar.
- Fixed: selecting or dragging on a large model shelf stalled.
- Fixed: the PixlStash inpainting templates for Flux.2 Klein 9B, MOSS Image
  and Qwen Image Edit 2511 left two crop dropdowns empty.
- Fixed: a text-embedding model that could not load was retried several times
  a second.

# [1.13.2]

- Windows installers, which failed to sign for 1.13.1. No other changes.

# [1.13.1] [Security:High]

- Fixed: project links could run script for whoever clicked them. Only http(s)
  links are accepted now. Please update.
- Fixed: read-only share tokens were written to the server log. Delete any
  share token whose log you have passed on.
- Fixed: the desktop app trusted any local backend answering on its port, and
  allowed web permissions and desktop features too widely.
- Fixed: the window could go black after switching library.
- Fixed: watched folders could stop noticing new files until a restart.
- Updated dependencies for upstream security advisories.

# [1.13.0]

## Editing pictures

- Paint tools and inpainting in the lightbox Edit tab, with three built-in
  inpaint workflows.
- Crop pictures without ComfyUI.
- Compare two pictures on a before/after slider.
- Edit several selected pictures at once.

## Workflows

- Templates tab with every workflow template your ComfyUI serves.
- Download missing models from inside PixlStash.
- Upscale with any workflow, or upscale pictures you already have.
- Favourites for models, workflow sets and workflows.
- Workflow sets fill themselves from their checkpoint's pictures, and can be
  merged.
- Finished runs listed in the Tasks tab, also in the lightbox.
- More ComfyUI workflows open ready to run, LTX-2 included.
- Custom workflow thumbnails, and drag-and-drop of workflow `.json` files.

## GPU

- ComfyUI runs wait for free GPU memory instead of running out of it.
- Per-GPU memory bars in the Tasks tab.
- Choose which GPU PixlStash uses in Settings › Compute.

## Fixes

- Fixed: PixlStash could fall back to the CPU for the whole session when
  started next to a ComfyUI with a model loaded.
- Many other bug fixes.

# [1.12.2] [Security:High]

- Updated Pillow, the library PixlStash reads pictures with, to 13.0.0 for
  upstream security fixes in its JPEG, TIFF and GIF readers: a crafted picture
  could crash PixlStash or corrupt its memory when imported. Please update.
  The Dependabot alert for these arrived just after 1.12.1 was released, hence
  a second release the same day.

# [1.12.1] [Security:Low]

- Fixed: folder import was too quick to read a folder as pictures of one
  person. It now needs a closer face match, four in five sampled pictures to
  agree, and the matching faces to resemble each other rather than one
  average-looking face, so mixed folders of look-alikes are labelled less often.
- Updated the web UI's HTTP library to pick up an upstream security fix.
- Updated the build tools behind the web UI and the desktop installers (Vite,
  electron-builder) for upstream advisories. Neither ships inside the app.
- Added: MOSS-Image is a known base model, so its checkpoints are identified on
  the model shelf and a workflow moved onto one loads its text encoder as
  MOSS-Image.
- Renaming a model, a workflow set or a workflow now opens on its current name
  with the text selected, so typing replaces it and a small fix is one edit
  rather than a retype. Saving a name PixlStash made up without changing it
  keeps it automatic. A recipe's rename field selects its name too.
- Fixed: reordering a stack failed with "Couldn't save the stack order" once
  any of its pictures had been moved to the Scrapheap.
- Fixed: jumpiness of menus when adding text encoders and VAEs in the model shelf

# [1.12.0] [Security:Low]

## Workflows and recipes

- New Workflows view: a grid of cards, one per workflow, grouped from your
  pictures or imported from ComfyUI files. Filter, sort, hide per library,
  export without your prompts, and delete to the system trash.
- Edit a workflow in place: swap models, LoRAs and stages, add your own
  parameters, and save over it with earlier versions kept, or save as new.
- Every picture and video made in ComfyUI, A1111 or Forge gets a Recipe tab:
  prompt, models, LoRAs, seed and settings. Workflows has a Recipes tab listing
  every recipe your pictures used, and you can save, name and export your own.
- One Run popup wherever you start: rerun a picture's recipe, *Make more like
  these…*, run any workflow on a selection, or edit a picture from the
  lightbox's new Edit tab. Video workflows run too.
- A run no longer stops on a missing LoRA, seed node or text node: PixlStash
  works around it and says so first. A missing checkpoint or VAE is named with
  the folder it belongs in.
- Runs show in the Tasks tab until ComfyUI is really done, and a failed run
  says which node failed and why.

## ComfyUI

- Settings finds a local ComfyUI and connects it in one click, adds its models
  folder to the shelf, links its PixlStash nodes with a key of their own, and
  can install the nodes for you.
- *Open in ComfyUI* puts PixlStash loaders and savers into the workflow, so
  models load off your shelf and results come back to PixlStash. Ctrl+S in
  ComfyUI saves a new version of the workflow.

## Model shelf

- The shelf opens on workflow sets: each checkpoint with the VAEs, text
  encoders and LoRAs it has run with. Make, merge, duplicate and hide your
  own sets.
- GGUF models, upscalers and ControlNets are catalogued, base models are
  recognised from more filenames, and precision shows as a chip (`BF16`,
  `Q4_K_M`) instead of cluttering the name.
- Keep one copy of a duplicated model file, watch your Downloads folder for
  new models, and set LoRA trigger words.

## People

- *Create with LoRA…* on a person or set, and pick several people in the Run
  popup. Pictures from a person's LoRA are linked to that person.
- Typing a person's trigger word in the Run popup's prompt picks that person
  and adds their LoRA.

## AI agents

- `pixlstash-mcp` lets an AI agent search and read your library, and with
  `--allow-write` edit and run workflows. **Connect AI agent** under API
  Tokens hands back the finished configuration, and a token can now work in
  every library.

## Library

- Text in pictures is read and searchable.
- *Suggest more pictures* for a set, *Move to library* for a selection, and
  *Edit stack* to reorder a stack without dragging.
- A rebuilt Filters menu, with active filters as removable chips.
- Animated GIFs are read across frames, and a new whole-face close-up option
  improves the tagger's face checks.
- A consistent look across menus, buttons, fields, tooltips and focus rings.

## Apple Silicon Macs

- PixlStash now uses the GPU on Apple Silicon. The built-in tagger is roughly
  twenty times faster.
- Thanks to [@adamwolf](https://github.com/adamwolf) for the thread-safety work
  that keeps PixlStash from crashing on Apple's Metal (#1546).

## Fixes

- A share link could list the names of every stored workflow. Only the owner
  can now.
- Prompts, models and seeds are read from the graph ComfyUI actually ran, so
  pictures built with wildcard or style nodes no longer show the wrong prompt.
- A tag added while a picture waited for auto-tagging is no longer removed.
- Filtering on a checkpoint and a LoRA together now means both.
- Deleting a person no longer leaves their LoRAs for the next person created.
- Smaller fixes to rotate undo, thumbnails after a delete, the sidebar after a
  library switch, and the server log.

# [1.11.5] [Security:Low]

- Fixed: the Windows downloads are back. Certum changed its sign-in page, which
  broke our release signing, so 1.11.4 shipped with no Windows installers and
  1.11.3 without the Windows server installer. The desktop app and the server
  installer are signed and published again.
- Removed the python-jose package, which PixlStash installed but never used, so
  security scanners no longer flag its unpatched advisory. Updated Vue to
  3.5.43 for an advisory in its server-side renderer, which the app does not
  use.

# [1.11.4] [Security:High]
- Desktop app: updated Electron to 42.11.10, which includes upstream Chromium security fixes, among them memory-safety fixes in image handling. Desktop users should update.
- Updated the web UI's HTTP library to pick up upstream security fixes.
- Updated sentence-transformers, used for text search, to pick up an upstream fix that stopped it from running code in a model folder it had been told not to trust.

# [1.11.3]
- Fix issue where GIF and TIF files were dropped from the database during a library sync
- Fix issue where the full-screen viewer stayed on the original picture after a ComfyUI run, instead of showing the new picture it made

# [1.11.2]

- Caption files beside your pictures are read when a library is imported in
  place. The import lists each naming pattern it found (`photo.txt`,
  `photo_tags.txt`, `photo.caption`...) with a sample, and you say which hold
  tags, which hold descriptions and which to leave alone. Pictures with a tags
  file are not tagged from scratch.
- Caption files beside the pictures in your library's own folder can now be
  kept in sync, the way a reference folder's already are: a tags file and a
  description file per picture, read back when edited on disk and written out
  when edited in PixlStash. Settings, the open library's menu, "Caption
  files..." turns it on or off and names the files.
- PixlStash now watches your library folder itself, not only the folders you
  point it at. Rename or move a picture in your file manager and it keeps its
  tags, score, people and sets; drop one in and it is indexed; delete one and
  it leaves the grid. A move into a folder named after a project, person or set
  is offered in the pending-moves review.
- Folder layouts: a picture with no project now goes into a `Global` folder at
  the project level, so every person and set folder sits at the same depth. A
  picture that later gains a project moves out of `Global` on its own.
- The layout dialog now says which of project, person, set and tag actually
  files a picture under the layout you picked, and its preview lists the
  library folder itself, so the pictures nothing files are visible.
- A watch folder can no longer sit inside one of your libraries, inside a
  reference folder, or inside another watched folder. One set to delete after
  import used to accept any of those, copy the pictures into the library you
  had open and delete the originals.
- Moving a reference folder now refuses a destination inside another library or
  inside a watched folder, and says so before anything moves.
- Export to folder now refuses a destination inside any of your libraries, not
  only the one you are looking at. Everything exported into another library's
  folder used to come back as a fresh set of pictures.
- `libraries backup` now finds picture files in the library folder that
  PixlStash has no record of and asks whether to include them. Enter keeps
  them; `--skip-orphans` leaves them out, `--yes` includes them.
- `plugins install --with-deps` now installs each dependency from the exact
  artefact it resolved, instead of looking the package name up again. A
  dependency pinned to a URL, to a VCS commit or to its own `--find-links`
  directory used to be re-fetched by name, so what landed could be a different
  project sharing that name. The listing says where each one came from.
- `plugins install --with-deps` now lists the pip options a plugin's
  `requirements.txt` reaches through an `-r` include. The include was shown,
  but not the `--index-url` behind it that decides where packages come from.
- `plugins install` now warns in the log when a dependency falls back to
  pinning by name and version, so an unsafe pin is visible instead of reading
  like a safe one.
- Changed: first-run setup now finishes installing the GPU runtime before it
  reads your library. The read used to run on the processor whatever hardware
  you had, which on a large library took longer than waiting for the download.
- When PixlStash is set to use the GPU and cannot find one, it refuses to start
  rather than quietly using the processor, and says which file to edit to start
  anyway.
- PixlStash now says so when the WD14 tagger falls back to the CPU. It asked
  onnxruntime what the build supports rather than what the tagger loaded, so a
  GPU that could not be used looked like one that was.
- Turning automatic tagging or captioning off is now a visible choice: a "None"
  row at the top of the tagging and description model lists.
- Clicking a subfolder in the sidebar now puts it in the address bar, so
  reloading or sharing the link comes back to the subfolder.
- Fixed: on macOS and Windows, renaming a project, person or set in a library
  with a folder layout could lose every picture filed under it. The folder was
  renamed on disk but PixlStash kept looking under the old name, and within the
  hour forgot those pictures along with their tags, score, people and sets. The
  picture files themselves were never touched.
- Renaming to a different capitalisation of the same name now renames the
  folder, instead of leaving it under the old spelling.
- Fixed: turning remote access off now puts the server back on this machine
  only. The setting it wrote was left behind, so starting PixlStash from the
  command line later came up reachable from the network you had switched off.
- Fixed: adding a library to a folder of pictures you already had no longer
  changes that folder's permissions. The library database inside it is kept
  private either way.
- Fixed: a library database PixlStash cannot read right now - locked by another
  program, on a full disk, or with its permissions changed - is no longer
  offered "start over with an empty library database". A database that really
  is damaged still gets the offer.
- Fixed: on Windows, a picture named after a reserved device name - `NUL`,
  `CON`, `COM1` and the rest - went missing from an export without a word. It
  now exports under a name Windows can hold.
- Fixed: one file PixlStash could not open - a damaged picture, a video it
  could not make sense of, or something on a drive that had been unplugged -
  could stop face-finding or tagging for the whole library, leaving everything
  imported afterwards untagged.
- Fixed: deleted pictures are no longer tagged. The "awaiting tagging" count
  left them out while the tagger worked through them, so it could read zero
  while your card stayed busy.
- Fixed: background work no longer stalls re-checking files on a drive that has
  gone away.
- Fixed: reading a folder tree on the mapping screen no longer fights the
  background workers for the GPU. The read used to alternate with queued
  tagging, swapping models every batch; it now holds the workers back while it
  runs, and hands them over on its own if it stalls.
- Fixed: the first-run screen's "Reading your pictures" spent minutes on each
  folder, so a library of a few hundred folders took over an hour and the
  wizard gave up and started again. It now asks about several folders at a
  time. The line also said "pictures" over a count of folders.
- Fixed: a small library was sometimes indexed before the first-run import
  offer appeared, so the folder-mapping questions were never asked. An empty
  library over a folder that already holds pictures now offers "Import them".
- Fixed: move a picture out of a laid-out folder in your file manager and it is
  always offered in the pending-moves review. A background sweep could get
  there first and quietly follow the move, leaving the picture with a project
  or person its folder no longer said.
- Fixed: the Moves Review screen's resolve button said only "Apply this move"
  for an ambiguous move, naming nothing about what clicking it removes.
- Fixed: a tagging or description model's parameters could revert. Saving
  worked, but reopening the model's settings showed the values from before your
  edit, and saving again put those back.
- Fixed: adding a picture to a set or a person left that row unticked in the
  menu until you closed and reopened it, so it looked as though nothing had
  happened.
- Fixed: an unfinished "add a folder" left behind by a library you no longer
  have could stop the privacy question from being asked.
- Keyboard: the folder-mapping wizard's folder list is one Tab stop with the
  arrow keys moving inside it, and a library switch that fails puts focus back
  on a control that still exists.

# [1.11.0] [Security:High]

- Settings → Libraries: add, rename and stop using libraries without the
  command line. Adding a folder works out what it is: an existing library, a
  folder of pictures, or an empty one. Nothing in the folder is moved or copied,
  and stopping using a library deletes nothing.
- Two libraries can no longer share a name.
- Library management is offered on the machine running PixlStash and over your
  local network or Tailscale, not from further away.
- The empty-library screen offers three ways to fill it, leading with pointing
  PixlStash at a folder you already have.
- Folder layouts: give a library a layout such as Project / Person or Set and
  new pictures are filed accordingly. Choosing a layout moves nothing that
  already exists. "Move to match" is offered, counted first, and undoable as one
  batch. A picture moves only when its folder stops being true, never when a
  second project or person is added. Folders you made underneath are kept,
  renames move no files, and a folder that does not match the layout is left
  alone.
- Thumbnails no longer sit next to your pictures. They live in a hidden
  `.pixlstash-thumbnails` folder at the library root; existing ones move there
  the first time they are needed.
- The desktop app's first run asks which library to open before anything else.
  The telemetry question moves there too.
- Tagger plugins can now produce tag predictions, not only the built-in tagger.
- Export a selection to a folder on the machine running PixlStash, sidecars
  included, and the folder opens when it is done. The destination must be
  empty, so an export never writes over anything you already have there.
- Writing a tagger or image plugin no longer starts with the git legwork.
  `pixlstash-cli plugins create` asks what you are building and leaves a
  checkout with the folder, the template and the branch ready;
  `pixlstash-cli plugins submit` runs the repository's own checks and opens the pull request.
- Fixed: sorting by likeness to a person took seconds per page on a large
  library, and the likeness pill had been missing from the grid since 1.10.0.
- Fixed: a library last opened by a newer PixlStash is explained in plain words,
  with a link to the latest release.
- Fixed: a library database that will not open offers to start over instead of
  crashing at startup. The old file is renamed, never deleted.
- Fixed: the desktop GPU overlay could shadow the app's own dependencies on
  Windows and silently fall back to CPU.
- Fixed: the Docker image refused to start over folder permissions. Loose
  permissions now warn instead of refusing to start.
- Fixed: regenerating descriptions ran the captioner twice per picture, left
  the task-manager count stuck, blanked the grid, and could leave pictures
  without a description. The VRAM readout on Windows no longer shows 0.
- Fixed: the desktop runtime's device choice was written into
  `server-config.json`, so a boot on the CPU runtime made later launches run
  on CPU.
- Fixed: the "View changed externally" pill kept reappearing for as long as a
  tagging run lasted.
- Fixed: Collapse all could re-expand stacks while a refresh was in flight.
- Fixed: the Libraries CLI dialog did not list the backup command.
- Fixed: the macOS DMG volume size.
- Dependency updates: transformers 5.12.1 (a high-severity path traversal in a
  writer that PixlStash does not call), xmldom, humanfs, fast-uri.

# [1.10.2]

- Fix scrolling of plugin list to avoid the whole pane having a horisonstal scrollbar
- Handle pasting of updates after pasting pictures
- Fix a CORS issue causing Retry-After failures
- Count install types correctly in the telemetry worker for update checks
- Report the frontend correctly to the update checker. Docker and Electron often
  just reported "pip"
- Follow symlinks in the folder picker
- Further fixes for ALT-TAB icons under certain circumstances

# [1.10.1]

- Add missing dependency to docker images
- Fix desktop icon in Electron app
- Fix multiple icons showing up in macOS dock for CLI
- Add pixlstash CLI to Windows PATH

# [1.10.0]

Pip, source, headless and Docker installations need one preparation command
between installing and first startup — see
[Multiple libraries](README.md#multiple-libraries). The desktop app runs it for
you. Startup then moves owner credentials into the installation hub and clears
owner, token and guest rows from the vault and its snapshots, so guests must
reopen their links.

- Multiple image libraries, switched from Settings → Libraries. Each keeps its
  own pictures, tags, scores and snapshots; your account and preferences stay
  with the installation.
- API tokens and share links belong to the library that created them and stop
  working while another library is active, so create a token in each library
  your scripts use. Settings warns before you switch away from live share links.
- A functional pixlstash CLI to perform backups, restore from backup, install
  plugins and add picture libraries. Lets you perform regular backups with cron.
- The desktop app can run that CLI itself: `PixlStash.AppImage cli libraries
  list` works whether or not the app is open. Settings → Backend → Desktop →
  Shell command adds a `pixlstash` command for any terminal — in `~/.local/bin`
  on Linux and macOS, and on Windows in `%LOCALAPPDATA%\PixlStash\bin`, which it
  adds to your user PATH so the command works in both cmd and PowerShell. Open a
  new terminal after switching it on. Settings → Libraries shows the exact
  command for your install.
- Add `pixlstash-cli libraries backup` for an owner-readable local archive of a
  library and its hub, and `libraries restore` to read one back into a new
  folder and make it the library that opens — password and API tokens included.
  Restore needs PixlStash stopped and never overwrites: your current config and
  hub are moved into a dated `pre-restore-` folder, and it prints the launch
  command for both the restored library and the one you had.
- Add `pixlstash-cli plugins install|list|remove` for captioning plugins and
  image filters, from the PixlStash-plugins repository, a zip, a folder or a
  single `.py`. A plugin's `requirements.txt` is only installed with
  `--with-deps`.
- Add `pixlstash-cli plugins available` to list what the plugins repository
  publishes — name, title, summary and, where declared, author and licence, with
  `*` marking one you already have. Add a word to search. Until now the only way
  to learn a plugin's name was to guess one wrong and read the error.
- Add `pixlstash-cli plugins test <plugin>`, so writing a captioning plugin no
  longer costs a server restart per typo. It loads the file the way the server
  does, registers every plugin class it defines, and checks the parameter schema
  is one the settings screen can render; `--image` also runs it over one picture.
  It imports the plugin, so that code runs unsandboxed with your permissions —
  a development aid, **not a security scanner**.
- An image filter plugin now registers the first concrete `ImagePlugin` subclass
  the file itself defines, rather than one it merely imports, and a name
  collision with a built-in is logged against your file instead of the built-in.
- Fixed the documented Windows plugin directory, which was missing a path
  component: it is `%LOCALAPPDATA%\pixlstash\pixlstash\image-plugins\user\`.
- Both command lines now document themselves in full, including the exit codes a
  script needs.
- Removed `pixlstash-server --retag-and-embed`; nothing ever read it.
- PixlStash can now serve an adapter's file to another machine, addressed by its
  content hash, so a ComfyUI running on a different box can use a LoRA this one
  catalogues instead of needing its own copy. Owner-only, and reachable from
  your own network rather than the internet.
- The model shelf can delete models from disk — from the selection pill, the
  row's right-click menu or the `Delete` key. It moves files to your Trash, or
  deletes them permanently with Shift held. Only your own model folders and
  PixlStash's own store are touched; shared caches and drives that are not
  plugged in are refused.

# [1.9.0]

Coming from 1.8.0 or earlier, updating to 1.9 clears every API token, exactly as described under 1.8.1 below: create replacements from Settings, share your links again with their new values, and enter your public URL and ComfyUI URL again. If you already updated to 1.8.1 this has happened and your tokens are left alone.

- Full Undo/Redo for soft-deletion, tagging, editing descriptions, image associations, image movement, etc. Use standard keyboard shortcuts (CTRL-Z, CTRL-Y),
  undo/redo-buttons or the undo history to undo more than one edit.
- A brand new Duplicates view that helps you stack duplicates in your current view.
- New Privacy pane in Settings, holding the update check and a new option to send an anonymous install ID. Both are off unless you turn them on, and upgrading leaves them off. The ID is a random number stored next to your server config, never derived from anything about your computer, and you can replace it whenever you like. It lets us tell whether people keep using PixlStash rather than just downloading it, which plain download counts cannot. When it is on, PixlStash sends that number, your version and your install type once a day, and nothing else. PRIVACY.md shows the exact message.
- Characters and picture sets can belong to more than one project at a time, so a character you use across two shoots no longer has to be duplicated or moved back and forth. Their pictures show up in every project they are shared with, and removing them from one project leaves the others alone. Existing single-project assignments carry over untouched.
- Filter your views on stacked or unstacked images, and collapse a stack down to the copy you want to keep with **Keep cover only**. The rest go to the Scrapheap, so you can change your mind.
- Easily assign pictures to a person by using the new context menu "Suggest More Pictures" which shows you a view of all pictures that look like that person. An easy to use button lets you assign all found (or all selected) items to the person.

# [1.8.5]

- Fixed: opening a picture and then reloading the page, or following a link straight to a picture, could leave the overlay showing a broken-image icon instead of the picture. The overlay now waits until it knows the file's format before loading it, and a stale error no longer hides the picture once it does load.
- Save, Save as… and Copy are now available on pictures and videos from both the image overlay and the grid's right-click menu, with keyboard shortcuts. Save as… keeps the original file extension so the saved file still opens as what it is.
- Update the undici HTTP library (to 6.28.0 and 7.29.0) and fast-uri (to 3.1.5) that our build and test tooling pulls in, picking up upstream security fixes, one of them rated high. This release carries no security tag: both are build and test dependencies only, neither is part of the app you run, so no installed version was ever exposed.

# [1.8.4]

- Fix issue #694 (Database Query Error): Sometimes a query failed due to too many bound variables in a SQL statement.

# [1.8.3] [Security:Moderate]

If you have given a share link to anyone, please update. Once you have, your existing links are safe again and keep working. Reissue a link only if you would rather the person you gave it to had never been able to see the information described below.

- Fixed: a share link could be used to read details about pictures outside what was actually shared, including their file names and the folders they sit in on your computer. Nobody could see the pictures themselves, only information about them, and only while using one specific combination of filters. Affects every release from 1.3.0 onward. We will publish the details once people have had a chance to update.

# [1.8.2]

- Signed Windows installers and nothing else. If you already installed or you're not on Windows, this is not the release for you.
- If a Windows SmartScreen warning has been putting you off trying PixlStash, the warning will still be there for a while, but now
  it will at least tell you the installer was built by "Open Source Developer Gaute Lindkvist" and not just "Unknown publisher".
- Once more people have downloaded and installed PixlStash, the Windows SmartScreen warning should eventually go away.

# [1.8.1] [Security:Critical]

Updating clears every API token as a precaution, so you will need to create replacements from Settings. Any script or integration that signs in with a token stops working until you do, and **existing share links stop working and have to be shared again** with their new values. Your public URL and ComfyUI URL are cleared along with them and need entering again, so replacement share links point where you expect. This is deliberate and applies to every library: a token created before this release cannot be distinguished from one that should not exist, so all of them are reissued rather than some. Password sign-in and the desktop app are unaffected, but **if you have turned password sign-in off on this server, turn it back on before updating** — with no tokens left there would be no other way in.

- Fixed: how API tokens are accepted when signing in. Revoking a token now also ends any session created from it. Please update. We will publish the details once people have had a chance to do so.
- Restoring a snapshot now also clears your API tokens, whichever snapshot you restore. Create replacements from Settings afterwards and share your links again with their new values.

# [1.8.0] [Security:Moderate]

Smart Scores are recomputed for your whole library the first time you open 1.8.0, so the grid may re-order compared to 1.7. Part of that is a fix: the built-in reference points that score a library with few ratings of its own had stopped loading, so if you have rated only a handful of pictures your scores should be better than before. This is expected, not a bug: the scoring weights are rebalanced so the top of the 1-5 range is reachable again and your best pictures can score like it. Your originals and snapshots are untouched, and the recompute runs in the background in small batches without re-running any AI models, so it stays out of your way.

- New justified (Google Photos style) grid layout, plus a single thumbnail-size control that replaces the columns slider.
- Remember the expansion state of sidebar items
- Imports stream to the server and finish in the background, so closing the tab no longer cancels them. Running imports show up in the task manager and can be aborted.
- Fixed: Scrapheap: delete forever now really removes the files on disk, behind a preview and a type-to-confirm dialog.
- Scrapheap auto-empty ships off. PixlStash never removes anything from disk on a timer unless you pick a retention window in Settings, and installs upgrading from 1.7 stay off until you do. If you had already saved a window, your choice is kept.
- Real context menus in the Scrapheap and the image overlay.
- New Agreement chart in the stats panel: a grid of your star ratings against the smart score, so you can see where the two disagree and click straight through to those pictures.
- Fixed: Segment from the image overlay now draws its new boxes as soon as the run finishes, instead of only after you close and reopen the picture.
- Fixed: Find similar faces from the image overlay now shows its results, the way Reverse image search already did.
- Fix snapshot restore hard-deleting files that were added after the snapshot was taken, and stop deletions from destroying pictures in locked sets.
- Smart Score updates in the overlay as you edit tags, and your own edits no longer trigger the refresh pill.
- Fixed: Smart Score only counts defects that are actually in a picture's tag list, so pictures the tagger flagged behind the scenes but never tagged are no longer pushed down the grid. Affected scores are recalculated once in the background when you upgrade.
- Unloading a model frees the VRAM it was holding, and the budget readout reflects it.
- Refreshed Appearance pane and a unified amber palette across the app and the website, with dark mode fixes on the website and install pages.
- Fixed: Status labels and buttons in the review rail, lightbox and notices are readable again on dark backgrounds. The refreshed palette had left several of them too dark to make out.
- Symmetrical sidebars, a stats panel that docks at every width, and full-width pair review in the review overlay.
- Fix watch folders importing the same picture twice when it was picked up while the file was still being copied in.
- Every API route now goes through one deny-by-default authorization gate that enforces object access from a declared policy, and routes that declare nothing are refused instead of served [Security:Moderate]
- Fixed: Locality checks fail closed on IPs they cannot parse, and the test-hooks route is loopback-only [Security:Low]
- Fix Windows updates failing with "Failed to uninstall old application files: 2" (often preceded by a misleading "PixlStash cannot be closed" prompt). The bundled torch ships license files nested so deeply that the previous version's uninstaller pushed them past the Windows 260-character path limit and aborted, killing every update. The installer now detects this and updates over the existing files instead, a failing old uninstaller no longer aborts the update, and new runtimes no longer bundle over-long paths.

# [1.7.2] [Security:Critical]

- Fixed: Restoring a snapshot could silently drop pictures whose image files were still on disk, most often pictures in reference folders, and emptying the scrapheap afterwards could then delete those files for good. Pictures removed from the library while their file was deliberately kept are no longer recorded as permanently deleted, so a restore keeps them. If you have used snapshot restore, update before restoring again; anything lost this way can be recovered from an earlier snapshot once you are on this version.
- Update setuptools and several node build dependencies flagged by npm audit.

# [1.7.1] [Security:Critical]

- Update tar, brace-expansion and js-yaml node packages
- We don't actually use the feature that makes the tar vulnerability critical, but better safe than sorry.

# [1.7.0] [Security:Moderate]

Smart Scores are recomputed for your whole library the first time you open 1.7.0, so the grid may re-order compared to 1.6. This is expected, not a bug: scoring is now calibrated and precision-aware, so it judges image defects more accurately. Your originals and snapshots are untouched, and the recompute runs in the background.

- New tag-fix review queue: a ranked queue for cleaning up your tags where you can review, bulk-confirm, or reject tagger suggestions, and teach the tagger from your decisions. Includes bulk clearing of impossible tags with source and object filters, plus review scope filters.
- Lockable picture sets: lock a set to freeze its pictures' tags, descriptions, and scores as a read-only eval or training set. A lock badge and tooltip show wherever the pictures appear, editing is blocked until you unlock, and locked sets are greyed out and unselectable in tag review while their pictures can still serve as read-only reference images.
- Smarter Smart Score: calibrated, precision-aware scoring that uses per-tag confidence instead of all-or-nothing weights, groups related defects so correlated flaws do not double-count, and adds three new full-image checks for compression blockiness, noise, and watermarks.
- Expanded, recalibrated tagger model shipped with per-tag thresholds and precision weights, so high-confidence tags drive suggestions and scoring more strongly.
- Object detection via a new Florence-2 backend: a Segment action that finds objects and draws bounding-box overlays in the grid and lightbox, with an option to export the boxes as COCO or Ideogram JSON.
- Smoother grid updates: live changes now coalesce into a single "click to refresh" pill instead of a hard refresh, your own edits no longer trigger it, and tag-suggestion notifications are batched.
- Refreshed visual design across the app with consistent type, colour, spacing, and iconography built on a new design-token system.
- Reference folders can be relocated and reorganised by drag and drop, with metadata tools and sidecar sync.
- ComfyUI generation progress now shows in the task manager; image-to-image and filter outputs can optionally stack onto the source, and the image-to-image dialog closes itself when a run starts.
- Watch folders now retry on transient hash failures instead of skipping the file.
- Harden object-scope enforcement on the tag-prediction endpoints: the confirm, reject, delete, and reset handlers now run the deny-by-default scope check, closing a defense-in-depth gap (issue #504).
- Fix bug stopping the manually drawn face boxes from being stored
- Update Axios [Security:Moderate]

# [1.6.12]
- Synced versions to frontend and ensure all builds succeed

# [1.6.11] [Security:Moderate]
- Update torch and pillow due to memory corruption and heap out-of-bounds bugs.

# [1.6.10] [Security:High]
- Update transformer version due to arbitrary code execution in transformers < 5.5.0

# [1.6.9]
- Fix windows electron installer build issue

# [1.6.8]
- Re-enable ComfyUI-filters after a property watch change caused it to get disabled
- Restore filter tag pill and section styling
- Fix filter menu tag suggestions not being clickable

# [1.6.7]
- Fix the Windows installer build (NSIS) and the macOS desktop signing so the desktop apps build and ship

# [1.6.6]
- Fix macOS and Docker build issues on GitHub

# [1.6.5]
- Re-enable macOS build
- Harden the desktop auto-update teardown so a failed or interrupted update can't leave the app in a broken state; write an installer log and surface a link for reporting issues
- Fix issue #478: stop the caption sidecar from writing debug output, cap overly long download filenames, and widen the torchvision range to ~=0.27
- Fix the tag menu re-opening on the next selection after dismissing it with ESC

# [1.6.4] [Security:High]
- Just released v1.6.3 to see a serious security issue in the undici NPM package

# [1.6.3] [Security:Low]
- Stop the PixlStash process before installing
- Let the user choose GPU runtime install location and default to install folder on Windows
- Fix some UI refresh bugs
- Show the tagger threshold offset as a percentage and preview per-label thresholds live as you adjust it
- Harden the scope of tokens to avoid future footguns
- Allow for sidecar synchronisation with reference folder even if it does not exist before
- Allow for sidecar synchronisation of both tags and descriptions

# [1.6.2] [Security:High]
- Desktop app: choose where the GPU runtime (~2.5 GB) installs instead of always using the system drive. On Windows it now defaults to *inside the install folder you picked*; the first-run wizard and Settings → Compute let you change it, and changing it moves an already-installed runtime so the download isn't repeated.
- Update several NPM packages (hasown, mime-types, form-data) for a [Security:High] alert
- Support for batched combine mode for the face likeness gate node

# [1.6.1]
- Fix drag and drop of pictures onto characters in the Electron app
- Help users make a username and password on a fresh install when enabling the server

# [1.6.0] [Security:High]
- New cross-platform desktop app (Windows/macOS/Linux) built on Electron. It runs the PixlStash server for you in a native window — no Python, Node, or browser tab required.
- LM Studio-style downloadable compute backends: on first run the app auto-detects your hardware and fetches a matching AI runtime (NVIDIA CUDA, Apple Silicon Metal, or CPU). Manage and switch backends from Backends → Compute Backends…
- Seamless local sign-in: the desktop window opens straight into your library, while password and share-token auth stay intact for remote access.
- Honour `PIXLSTASH_HOST` / `PIXLSTASH_PORT` env overrides when starting the server.
- Report a distinct `electron` install type in active-install telemetry.
- Bump esbuild from 0.27.2 due to security issue
- Fix problem initialising CUDA on Windows

# [1.5.2] [Security:Moderate]
- Fix some more scoping issues + add ready flag to character-likeness query to let client improve performance

# [1.5.1] [Security:High]
- Fix a scope-enforcement gap where a read-only or resource-scoped token could read pictures and metadata outside the resource it was granted. Update recommended for anyone who has issued share links or API tokens.

# [1.5.0]
- Snapshot and restore
- Breadcrumb navigation
- Drag characters and sets between projects

# [1.5.0rc2] [Security:High]
- Fix unauthorised and unscoped access to web sockets

# [1.5.0rc1]
- Introduce snapshots and restore functionality
- Breadcrump navigation
- Drag characters and sets between projects
- Stacking bug fixes

# [1.4.1]
- Bump axios package in frontend due to a vulnerability [Security:Low]

# [1.4.0]
- Increase ComfyUI timeouts

# [1.4.0rc1]
- Add reverse picture search and face search to both UI and API
- Further improve grid loading speed

# [1.3.1]
- Remove out-of-scope read access from several API endpoints [Security:Moderate]

# [1.3.0]
- No changes since rc3

# [1.3.0rc3]
- Increase reliability of tagging in low VRAM situations
- Delay queuing tasks until the models are loaded
- Fix "new pictures - click to load" pill showing up when automatically refreshing

# [1.3.0rc2]
- Support changing the watermark setting on existing tokens
- Disable watermark checkbox for full access tokens
- Fix eternal retries for JoyCaption for missing bitsandbytes
- Fix loading of thumbnails with maximum number of columns
- Fix issue of newly imported ComfyUI and filter creations not getting tagged
- Fix issue of sometimes not loading the full grid with many columns visible
- Ensure bitsandbytes are installed in Docker images
- Various JoyCaption and grid fixes

# [1.3.0rc1]
- Add keyboard navigation to selection menu
- Add hint in help dialog for S (selection menu shortcut)
- Context menu improvements: sub-menus open to the left near right edge, consistent ordering of Project/Person/Set entries
- Make write-operations visible but disabled in read-only mode
- Make add-to menus readable in read-only mode
- Preserve token in Vue routes
- Pin the JoyCaption SHA
- Fix issue where Filter and ComfyUI menus re-open on selection

# [1.3.0.dev2]
- Add auto-tagging and auto-descriptions to the context menu
- Ensure that a refresh of the Vue route sets the correct sidebar entries

# [1.3.0.dev1]
- Fixed many bugs related to the grid loading optimisation
- Add support for JoyCaption for both descriptions and tagging (with some parameters)
- Make both tagging and description engine selectable
- Add support for regenerating both description and tags with a choice of engine on a case-by-case basis
- Add support for bulk auto-tagging with a choice of engine on a case-by-case basis
- Add support for dragging tags in the tag panel

# [1.3.0.dev0]
- Massive refactoring of both backend and frontend
- Massive speedup of grid loading. Grid appears practically instant now even with 30k images
- js-cookie update [Security:High]
- Improve version checks to give a proper alert for security updates
- Add Vue router so that you get a proper URL to all the different views
- A refresh now refreshes the actual view you're watching

# [1.2.2]
- Update brace-expansion NPM package for frontend [Security:Moderate]

# [1.2.1]
- Fix some clipboard issues for copying tokens
- Guard against the tagging of deleted pictures
- Some import folder bug fixes
- Add project id scoping for GET /characters

# [1.2.0]
- Fix Docker commands and a few more bugfixes

# [1.2.0b2]
- Improve GUI (Sidebar, Toolbars, Selection, context menus) on both Desktop and mobile
- Fix large ZIP-file uploads
- Make it possible for Picture sets to have icons and colors instead of thumbnails (which are a bit useless at small sizes)
- Massively improved the dock sidebar.

# [1.2.0b1]
- Share picture sets, projects, characters and single pictures by easily creating read-tokens
- Copy and paste in chat or emails
- Create share in the context menus
- Filter on shared images to easily remove the share
- Add a user-specific or company-specific watermark to your shared images
- Massively improve the speed of the asynchronous tasks AND massively reduce VRAM usage. Face extraction, tagging, embedding calculation, likeness etc. should now be from 3x to 50x faster. This by doing pipelining instead of trying to do GPU tasks concurrently
- Allow for limiting full logins to a local network (i.e. through VPN) and only allow read tokens over the Internet
- Add demo site on https://demo.pixlstash.dev/

# [1.1.2]
- Fix issue causing very slow tagging of many pictures at the same time
- Limit the optional version checks to once per 24h

# [1.1.1]
- Fix counts for project characters when some pictures are not in the project
- Update Pixlstash tagger to give less false positives

# [1.1.0]
- Fix handling of import and reference folders in Docker mode. Provide copyable restart command to get the folders in.
- Improve ComfyUI-workflow error handling.

# [1.1.0rc1]
- Support multi-select and boolean set operations on characters and picture sets
  * Union, Overlap, Difference or Unique
- Include Import Folders in the UI together with reference folders
- Add context menus to the ImageGrid and the sidebar

# [1.1.0b1]
- Support reference folders: add folders to include in app but not import into database folder
- Add statistics sidebar in Image Grid
- Lots of bugfixes
# [1.0.4]
- Fix issue where the sort menu didn't show entries until the first character was created

# [1.0.3]
- Attempt at fixing the sort menu not showing any entries.

# [1.0.2]
- Fix problem where the "update available" check thought 1.0.1rc3 was newer than 1.0.1.

# [1.0.1]
- Updated two dependencies (pillow and npm_and_yarn) due to vulnerabilities
- Shifted to a self-contained Python way of generating SSL certs so we don't rely on external OpenSSL.

# [1.0.0]
- Improved tagging interface
- Improved speed and reliability of image uploads
- Support more file formats
- Make the choice of tagger(s) optional
- Improved keyboard shortcuts
- Improved PixlStash tagger
- Many bug fixes

# [1.0.0rc5] - 2026-04-08:
- Fixed git tag to ensure a proper build

# [1.0.0rc4] - 2026-04-07:
- Add filter on tag prediction confidence (find pictures the tagger is unsure of for specific tags)
- Many UI improvements
- Many bugfixes for stacks, keyboard shortcuts, ComfyUI workflows
- Update custom tagger

# [1.0.0rc3] - 2026-04-01:
- Fix missing docker image depedency

# [1.0.0rc2] - 2026-03-28:
- Very quick update to fix a last minute regression in grid refresh progress bar.

# [1.0.0rc1] - 2026-03-28
- **Project System:** Big change to allow the creation of projects and association of pictures, sets and characters with projects.
- **Fast Multi-Tagging:** Add tags and toggle existing tags on multiple selected images in one go. With auto-complete and keyboard shortcuts.
- **More keyboard shortcuts and shortcut overview:** A friendly dialog with a list of available keyboard shortcuts.
- **Search and filtering on ComfyUI metadata:** model names, loras, prompt text.
- **Better ComfyUI workflow validation:** recognise input nodes better.
- **Much improved import:** Automatically assign to current project.
- **Improved VRAM-handling**
- **Cleaned up API with online documentation**
- **Fixed Florence-2 loading issues**
- **Loads of other bugfixes**

# [1.0.0b4] - 2026-03-22
# [1.0.0b3] - 2026-03-21

### Added
- **Server bootstrapping on first run:** set image path, username/password and watch folders
- **Minor UI improvements:** copy button for tokens, 

### Fixed
- **Florence-2 failed on newer transformer versions:** important compatibility fix to let
  PixlStash run properly on newer transformers.

### Added
- **ComfyUI workflow metadata:** LoRA names, model name, prompt text and
  seed are now extracted from embedded ComfyUI workflows and stored in the
  database.
- **ComfyUI search filters:** pictures can now be filtered by model
  or LoRA directly from the toolbar.
- **Text embedding enrichment:** ComfyUI UNET model, LoRAs and prompt are included
  in the text embedding so AI search can match on generation metadata.
- **Original filename preservation:** the original file name is stored on
  import and returned in the `Content-Disposition` header on download. An
  option to preserve the original name during export is also available.

### Changed
- Default VRAM budget raised from 4 GB to 6 GB.
- Windows: falls back to `python -m pixlstash.app` when the installed
  entry-point executable is not found.

### Fixed
- Fixed a TOCTOU race condition in worker futures.
- Fixed grid refresh failures after tag or score changes in the image
  overlay.
- ESC now correctly closes the overlay when the face assignment UI is open.
- Fixed the overlay chrome not hiding when clicking a picture in the overlay.
- Character list now refreshes immediately after adding or removing a
  character assignment.
- Smart score is preserved when changing character assignment or score in
  the overlay.
- Prevent spurious re-import of thumbnails already in the vault when
  dragging into the sidebar.
