// Why a run would not happen, in the owner's words, with what to do about it.
//
// `POST /workflows/run/preflight` answers in codes and payloads rather than in
// prose (`pixlstash/services/workflow_run_service.py`), precisely so that one
// batch mixing several cards can be grouped and acted on. This is the one place
// that turns a code into a sentence, shared by the Run popup and the Make more
// popup so the two never word the same refusal differently.
//
// `fix` names an action the popup offers; `null` means the sentence is all
// there is to say and a help link stands beside it.
//
// Not everything drawn here is a refusal: `blocking: false` is a fact about the
// run that IS about to happen (a bypassed LoRA, #1463), which the same notice
// draws in the warning hue and without the "can't run" lead.

/**
 * The optional stages a run can skip (`skip_stages`), as a row names them. The
 * one spelling, for the Run popup, the Workflow tab and the notices below.
 */
export const STAGE_LABELS = {
  upscale: "Upscale",
  face_detailer: "Face detailer",
  seed_variance: "Seed variance",
  intermediate_save: "Intermediate save",
};

/** ComfyUI never answered, so nothing at all is known about the graph. */
export const UNCHECKED_CODES = ["comfyui_unreachable", "comfyui_not_configured"];

/**
 * A checkpoint or diffusion model on the shelf that the running ComfyUI's
 * ComfyUI-PixlStash is too old to load (#1923). `can_update`: PixlStash can
 * update the nodes there and restart ComfyUI (`usePixlstashPackUpdate`);
 * otherwise the person does, and this says so.
 */
export const PACK_OUTDATED = "pack_outdated";
export const PACK_OUTDATED_ACTION =
  "Update ComfyUI-PixlStash, then restart ComfyUI.";

/** A model file the graph names that this machine does not have. */
export const MISSING_MODELS = "missing_models";

/**
 * Where a missing model is not, from its `on_shelf` (sent only when true):
 * without it, in neither PixlStash nor ComfyUI; with it, on the shelf, but
 * this ComfyUI cannot load it from there. `on_cloud` is sent, as false, only
 * when the run goes to Comfy Cloud, which loads none of the owner's files.
 */
export function missingModelWhere(model) {
  if (model?.upload_sha256) return "can be uploaded to Comfy Cloud";
  if (model?.upload_refused) return "cannot be uploaded to Comfy Cloud";
  if (model?.on_cloud === false) return "not on Comfy Cloud";
  return model?.on_shelf
    ? "on your model shelf, but this ComfyUI cannot load it from there"
    : "not in PixlStash or in ComfyUI";
}

/** A LoRA Run uploads to Comfy Cloud first: nothing is wrong. */
export const CLOUD_LORA_SUPPORTED = "cloud_lora_supported";
/** A LoRA that cannot be uploaded there, and what to do about it. */
export const CLOUD_LORA_REFUSED = "cloud_lora_refused";

/**
 * *notes* for a dialog whose Run uploads LoRAs by itself: each LoRA that only
 * has to be uploaded, or cannot be, is taken out of the note that calls it
 * missing and said in a note of its own.
 *
 * @param {Array<Object>} notes - refusals and `loras_bypassed` notes.
 * @returns {Array<Object>}
 */
export function withCloudLoras(notes) {
  const supported = new Map();
  const refused = new Map();
  const rest = [];
  for (const note of notes) {
    if (![MISSING_MODELS, LORAS_BYPASSED].includes(note?.code)) {
      rest.push(note);
      continue;
    }
    const others = (note.models || []).filter((model) => {
      if (model?.upload_sha256) supported.set(model.upload_sha256, model);
      else if (model?.upload_refused) {
        refused.set(model.file, { ...model, skipped: note.code === LORAS_BYPASSED });
      } else return true;
      return false;
    });
    if (others.length === (note.models || []).length) rest.push(note);
    else if (others.length) rest.push({ ...note, models: others });
  }
  return [
    ...rest,
    ...[...refused.values()].map((model) => ({ code: CLOUD_LORA_REFUSED, model })),
    ...(supported.size
      ? [{ code: CLOUD_LORA_SUPPORTED, models: [...supported.values()] }]
      : []),
  ];
}

/** Node classes this ComfyUI lacks; `packs` names a pack PixlStash can install. */
export const MISSING_NODES = "missing_nodes";

/**
 * A model file the graph names that PixlStash is still downloading: put in
 * while it was on its way, and refused until it lands. Each carries `percent`.
 */
export const MODELS_DOWNLOADING = "models_downloading";

/**
 * Installing a file, restarting ComfyUI or waiting for a download is a trip
 * away from the keyboard, so each stops the batch.
 */
export const BLOCKS_BATCH = [MISSING_MODELS, PACK_OUTDATED, MODELS_DOWNLOADING];

/**
 * Not a refusal: a LoRA loader the server took out of the graph (#1463).
 *
 * A LoRA is optional, so a missing one is bypassed and the run happens without
 * it, where a missing checkpoint still blocks. It has no reason code of its own
 * because it is not a reason — `RunGroup.bypassed_loras` carries it, beside
 * `substitutions`. `bypassNotice` turns it into the reason shape so it can be
 * drawn by the same notice the refusals use, in the one place the owner is
 * already reading why this run is not quite what the card says.
 */
export const LORAS_BYPASSED = "loras_bypassed";

/**
 * Not a refusal: a LoRA loader the OWNER skipped for this run.
 *
 * The same `bypassed_loras` list carries these, with `requested: true`, beside
 * the ones the server bypassed on its own (`requested: false`, a file this
 * ComfyUI does not have). They are said differently because they ARE
 * different: one is a fact to be warned about, the other is the owner's own
 * choice read back, in the popup's word for it: removed.
 */
export const LORAS_SKIPPED = "loras_skipped";

/**
 * Not a refusal either: a recipe LoRA that found no loader to go in (#1478).
 *
 * A saved recipe's LoRAs are matched onto the graph's loaders by digest, then
 * by basename, then onto the free loaders left in order; one with nowhere left
 * to go — a three-LoRA recipe on a two-loader member of its stack, or a LoRA
 * the shelf cannot identify at all — is reported on `RunGroup.unplaced_loras`
 * rather than dropped in silence. The run still goes ahead, so it is drawn in
 * the warning hue with Edit LoRAs… as its fix: adding a loader is a workflow
 * edit, and that dialog is where it is made.
 */
const LORAS_UNPLACED = "loras_unplaced";

/**
 * A picture input nothing answered (#1457; it replaced `fixed_input_deleted`).
 *
 * The Run popup draws it in its Pictures section, as an empty slot, and not as
 * a refusal notice: decision 7 of the issue is that a pin whose picture has
 * gone is "no picture yet", not an error.
 */
export const PICTURE_INPUT_UNFILLED = "picture_input_unfilled";

/**
 * Not a refusal either: a custom node the server replaced (#1463).
 *
 * A seed node (rgthree's `Seed (rgthree)` and its kin) or a text node (WAS's
 * `Text Multiline`, `CR Text`, `Textbox`, `PrimitiveStringMultiline`) this ComfyUI lacks: its link becomes
 * a literal, so the run goes ahead without the pack. `RunGroup.replaced_nodes` carries it.
 */
const NODES_REPLACED = "nodes_replaced";

/**
 * Not a refusal either: a LoRA this ComfyUI lacks, loaded through the
 * ComfyUI-PixlStash loader by its hash (`RunGroup.swapped_loaders`). The run
 * gets the LoRA; the graph that runs is not the one the card names.
 */
const LORAS_FETCHED = "loras_fetched";

/**
 * Not refusals either (`RunGroup.flags`, #1620): a model the run was asked for
 * and could not load, so the workflow's own runs in its place, and one loaded
 * in place of a model of another family.
 */
const MODEL_NOT_APPLIED = "model_not_applied";
const FAMILY_MISMATCH = "family_mismatch";

/**
 * Where the ComfyUI-PixlStash node pack lives, and how to get it.
 *
 * The backend says the same in `PIXLSTASH_PACK_INSTALL_HINT`
 * (`comfyui_recipe_service.py`). Its classes all start with `PixlStash`, the
 * same rule the server's `PIXLSTASH_NODE_PREFIX` follows.
 */
export const PIXLSTASH_PACK_URL =
  "https://github.com/Pikselkroken/ComfyUI-PixlStash";
export const PIXLSTASH_PACK_INSTALL =
  'Install ComfyUI-PixlStash from ComfyUI Manager (search "PixlStash") or ' +
  "from github.com/Pikselkroken/ComfyUI-PixlStash, then restart ComfyUI.";
const PIXLSTASH_NODE_PREFIX = "PixlStash";

/**
 * A sampler or scheduler this ComfyUI does not list (a node pack's `res_2s`).
 * The Run popup offers each its replacement and asks again, so it is a
 * refusal only where nothing picks one.
 */
export const MISSING_CHOICES = "missing_choices";

/** One value per `fix`, so a caller switches on a constant and not on prose. */
export const FIX_SETTINGS = "settings";
/** Sign up for a Comfy Cloud plan that takes the owner's own LoRAs. */
export const FIX_CLOUD_PLAN = "cloud_plan";
export const FIX_DROP_LORA = "drop-lora";
export const FIX_EDIT_LORAS = "edit-loras";
export const FIX_INSTALL_PACK = "install-pack";
export const FIX_UPDATE_PIXLSTASH_PACK = "update-pixlstash-pack";

function names(list, key) {
  return (list || [])
    .map((item) => (typeof item === "string" ? item : item?.[key]))
    .filter(Boolean);
}

/** A flag's model, by file name alone: the folder is ComfyUI's business. */
function modelName(file) {
  return String(file || "").split(/[\\/]/).pop();
}

/** What runs in place of a model that could not be loaded, and why. */
function notAppliedSentence({ now, was, reason }) {
  const wanted = modelName(now);
  const instead = was ? `uses ${modelName(was)} instead` : "goes ahead without it";
  switch (reason) {
    // Named by its hash alone, which tells the owner nothing.
    case "not_on_shelf":
      return "A model chosen for this run is no longer on your model shelf, so the run uses the workflow's own instead.";
    case "no_loader":
      return `This workflow has no loader for ${wanted}, so the run ${instead}.`;
    case "several_on_comfyui":
      return `ComfyUI has ${wanted} in more than one folder, so the run ${instead}.`;
    default:
      return `ComfyUI does not have ${wanted}, so the run ${instead}.`;
  }
}

/** Why one ComfyUI-PixlStash node may not run, as the pre-flight said. */
function pixlstashNodeSentence(node) {
  const title = node.title || node.class_type || "A PixlStash node";
  switch (node.why) {
    case "not_in_library":
      return `${title} names a ${node.kind} this library does not have. Choose one in ComfyUI.`;
    case "unreadable_id":
      return `${title} takes its ${node.kind} from another node, so PixlStash cannot check it is in this library.`;
    case "picks_its_own_picture":
      return `${title} would pick its own pictures, because this run gives it none.`;
    case "per_hub_checkpoint":
      return `${title} names a checkpoint by its shelf number, so it runs only from an imported workflow file.`;
    default:
      return `${title} is a PixlStash node this version does not know how to run.`;
  }
}

/**
 * One refusal, read - or one notice, when `blocking` comes back false.
 *
 * @param {{code: string}} reason - a group's reason, code plus its payload.
 * @returns {{code: string, text: string, fix: ?string, files: Array<Object>,
 *   blocking: boolean, retry: boolean}}
 */
export function readReason(reason) {
  const code = String(reason?.code || "");
  const read = (text, fix = null, files = [], blocking = true) => ({
    code,
    text,
    fix,
    files,
    blocking,
    // Settings opens over the popup and nothing tells it when it closes, so a
    // code fixed somewhere else needs a Retry of its own to re-ask.
    retry: UNCHECKED_CODES.includes(code),
  });
  switch (code) {
    case CLOUD_LORA_SUPPORTED: {
      const models = reason.models || [];
      const files = names(models, "file").map((file) => file.split(/[\\/]/).pop());
      const one = files.length === 1;
      const unsure = models.some((model) => model.upload_unsure);
      return {
        ...read(
          `${files.join(", ")}. Run uploads ${one ? "it" : "them"} to your Comfy Cloud account first.` +
            (unsure
              ? " PixlStash could not check your plan: only Creator and Pro take your own LoRAs."
              : ""),
          null,
          [],
          false,
        ),
        lead: unsure
          ? `${one ? "LoRA" : "LoRAs"} ready to upload:`
          : `${one ? "LoRA" : "LoRAs"} supported:`,
        ok: !unsure,
      };
    }
    case CLOUD_LORA_REFUSED: {
      const { file, upload_needs_plan: plan, upload_refused: why, skipped } = reason.model;
      const help = plan
        ? "Your Comfy Cloud plan does not take your own LoRAs. Sign up for Creator or Pro to use it there."
        : why;
      return {
        ...read(
          `${String(file).split(/[\\/]/).pop()}. ${help}` +
            (skipped ? " Until then the run goes ahead without it." : ""),
          plan ? FIX_CLOUD_PLAN : null,
          [],
          false,
        ),
        lead: plan ? "LoRA not supported:" : "LoRA cannot be uploaded:",
        // Its file, or the plan, is put right somewhere else.
        retry: true,
      };
    }
    case LORAS_BYPASSED: {
      const files = (reason.models || []).filter(Boolean);
      const count = files.length;
      return read(
        `${count === 1 ? "A LoRA this workflow uses is" : `${count} LoRAs this workflow uses are`} not ${files.some((file) => file.on_cloud === false) ? "on Comfy Cloud" : "in this ComfyUI"}, so ${count === 1 ? "its loader is" : "their loaders are"} skipped and the run goes ahead without ${count === 1 ? "it" : "them"}. The result will look different.`,
        null,
        files,
        false,
      );
    }
    case NODES_REPLACED: {
      // Named by class, once each, in the sentence: a node is not a file, and
      // the files list would draw it as one.
      const of = (kind) => [
        ...new Set(
          names(
            (reason.nodes || []).filter(
              (node) => (node?.replacement || "seed") === kind,
            ),
            "class_type",
          ),
        ),
      ];
      const sentence = (nodes, kind, instead) =>
        nodes.length
          ? `This ComfyUI does not have ${nodes.length === 1 ? `the ${kind} node` : `the ${kind} nodes`} ${nodes.join(", ")}, so PixlStash ${instead} instead. The run goes ahead without ${nodes.length === 1 ? "it" : "them"}.`
          : "";
      return read(
        [
          sentence(of("seed"), "seed", "writes the seed straight into the sampler"),
          sentence(of("text"), "text", "writes the text straight into what it fed"),
        ]
          .filter(Boolean)
          .join(" "),
        null,
        [],
        false,
      );
    }
    case MODEL_NOT_APPLIED: {
      // Two loaders of one file are two flags that say the same.
      const said = new Set((reason.flags || []).map(notAppliedSentence));
      return read(
        `${[...said].join(" ")} The result will look different.`,
        null,
        [],
        false,
      );
    }
    case FAMILY_MISMATCH: {
      const said = new Set(
        (reason.flags || []).map(
          (flag) =>
            `${modelName(flag.now)} is made for ${flag.now_base_model}, but it replaces ${modelName(flag.was)}, made for ${flag.was_base_model}.`,
        ),
      );
      return read(
        `${[...said].join(" ")} The run may fail or look wrong.`,
        null,
        [],
        false,
      );
    }
    case LORAS_FETCHED: {
      const files = [
        ...new Set(
          (reason.loaders || [])
            .map((loader) => String(loader?.file || "").split(/[\\/]/).pop())
            .filter(Boolean),
        ),
      ];
      if (!files.length) {
        // A loader the server named no file for: still said, without a subject.
        return read(
          "A LoRA this ComfyUI does not have loads through the ComfyUI-PixlStash LoRA loader, which fetches it by hash.",
          null,
          [],
          false,
        );
      }
      return read(
        `${files.length === 1 ? `${files[0]} is` : `${files.join(", ")} are`} not in this ComfyUI, so ${files.length === 1 ? "it loads" : "they load"} through the ComfyUI-PixlStash LoRA loader, which fetches ${files.length === 1 ? "it" : "them"} by hash.`,
        null,
        [],
        false,
      );
    }
    case LORAS_SKIPPED: {
      const files = (reason.models || []).filter(Boolean);
      return read(
        `Removed from this run: ${files.map((model) => model.file).filter(Boolean).join(", ")}.`,
        null,
        [],
        false,
      );
    }
    case "lora_not_skippable": {
      // Blocking: a stacker whose other LoRAs are present, or a loader nothing
      // can be rewired around. The server's own sentence says which.
      const file = String(reason.file || "").split(/[\\/]/).pop();
      const said = String(reason.text || reason.detail || reason.message || "").trim();
      return read(
        `${file || "This LoRA"} cannot be removed from this run. ${said || "Its loader cannot be taken out of this graph."} Put it back, or edit the workflow's LoRAs.`,
      );
    }
    case "stage_not_skippable": {
      // Blocking, never a full run instead: the owner asked for this run
      // without the stage (#1621). The server's sentence already says which
      // stage and which node, so it is the whole notice when there is one.
      // A stage this client has no name for is not guessed at.
      const stage = STAGE_LABELS[reason.stage]?.toLowerCase();
      const said = String(reason.message || "").trim();
      return read(
        said ||
          (stage
            ? `The ${stage} pass cannot be switched off for this run.`
            : "One of this workflow's passes cannot be switched off for this run."),
      );
    }
    case LORAS_UNPLACED: {
      // Shaped like the bypass's `models` so the notice's file list draws
      // them: the file, then the server's own reason for it.
      const loras = (reason.loras || []).filter(Boolean);
      const files = loras.map((lora) => ({
        file: String(lora.filename || "").split(/[\\/]/).pop() || "a LoRA",
        reason: lora.reason || "",
      }));
      const count = files.length;
      // Two causes and two fixes: a LoRA with no loader left wants one added;
      // one the shelf cannot identify has a loader and wants the file on the
      // shelf. Each LoRA's own line says which it is.
      const unnamed = loras.filter((lora) => !lora.sha256).length;
      const lead =
        unnamed === count
          ? `${count === 1 ? "A LoRA this recipe names is" : `${count} LoRAs this recipe names are`} missing from your model shelf, so ${count === 1 ? "it is" : "they are"} not applied. Put the ${count === 1 ? "file" : "files"} on the shelf, or take ${count === 1 ? "it" : "them"} off the recipe.`
          : unnamed === 0
            ? `${count === 1 ? "A LoRA this recipe names has" : `${count} LoRAs this recipe names have`} no loader to go in on this workflow, so ${count === 1 ? "it is" : "they are"} not applied. Add a loader to the workflow, or take ${count === 1 ? "it" : "them"} off the recipe.`
            : `${count} LoRAs this recipe names are not applied. Each one below says why.`;
      return read(
        lead,
        FIX_EDIT_LORAS,
        files,
        false,
      );
    }
    case "comfyui_not_configured":
      return read(
        "PixlStash has no ComfyUI address to run this on.",
        FIX_SETTINGS,
      );
    case "comfyui_unreachable":
      return read("ComfyUI did not answer, so its graph could not be checked.");
    case MISSING_MODELS: {
      // A file in neither place is not one ComfyUI alone is short of.
      const files = (reason.models || []).filter(Boolean).map((file) =>
        file.downloading || file.reason
          ? file
          : { ...file, reason: missingModelWhere(file) },
      );
      // A caller may fold the files still downloading in (the Edit tab's one
      // notice per card): they are not missing, and are said apart.
      const count = files.filter((file) => !file.downloading).length;
      const coming = files.length - count;
      return read(
        [
          count ? `${count} ${count === 1 ? "model is" : "models are"} missing.` : "",
          coming
            ? `${coming} ${coming === 1 ? "model is" : "models are"} still downloading.`
            : "",
        ]
          .filter(Boolean)
          .join(" "),
        null,
        files,
      );
    }
    case MODELS_DOWNLOADING: {
      const files = (reason.models || [])
        .filter(Boolean)
        .map((file) => ({ ...file, downloading: true }));
      const one = files.length === 1;
      if (files.some((file) => file.uploading)) {
        return read(
          `${one ? "A LoRA it needs is" : `${files.length} LoRAs it needs are`} still being uploaded to Comfy Cloud. Run it once ${one ? "it is" : "they are"} there: the Tasks list in the title bar shows how far.`,
          null,
          files,
        );
      }
      return read(
        `${one ? "A model it needs is" : `${files.length} models it needs are`} still downloading. Run it once ${one ? "it has" : "they have"} finished: the Tasks list in the title bar shows how far.`,
        null,
        files,
      );
    }
    case PACK_OUTDATED: {
      const files = (reason.models || []).filter(Boolean);
      const one = files.length === 1;
      const said = `ComfyUI's PixlStash nodes are too old to load ${one ? "this model" : "these models"} from your shelf.`;
      return reason.can_update
        ? read(said, FIX_UPDATE_PIXLSTASH_PACK, files)
        : read(`${said} ${PACK_OUTDATED_ACTION}`, null, files);
    }
    case MISSING_CHOICES: {
      const values = (reason.choices || [])
        .map(
          (choice) =>
            `the ${choice.field === "sampler_name" ? "sampler" : choice.field} ${choice.value}`,
        )
        .join(", ");
      return read(
        `This ComfyUI does not have ${values}. Set another in the workflow's Parameters.`,
      );
    }
    case MISSING_NODES: {
      const nodes = names(reason.nodes, "name");
      const ours = nodes.filter((n) => n.startsWith(PIXLSTASH_NODE_PREFIX));
      const others = nodes.filter((n) => !ours.includes(n));
      const sentences = [];
      // A pack PixlStash can have ComfyUI-Manager install (#2054).
      const packs = (reason.packs || []).filter((pack) => pack?.id);
      if (others.length) {
        const from = packs.length
          ? `, from ${packs.map((pack) => pack.name || pack.id).join(", ")}`
          : "";
        sentences.push(
          `This ComfyUI does not have ${others.length === 1 ? "the node" : "the nodes"} ${others.join(", ")}${from}.`,
        );
      }
      if (ours.length) {
        sentences.push(
          `${ours.join(", ")} ${ours.length === 1 ? "comes" : "come"} from the ComfyUI-PixlStash node pack, which this ComfyUI does not have. ${PIXLSTASH_PACK_INSTALL}`,
        );
      }
      return read(sentences.join(" "), packs.length ? FIX_INSTALL_PACK : null);
    }
    case "no_lora_loader":
      // Fires only for a LoRA addressed to a slot (`loras`), so taking it out
      // is a fix that works; Add LoRA puts one in a loader of its own instead.
      return read(
        "This workflow has no LoRA loader, so the LoRA has nowhere to go.",
        FIX_DROP_LORA,
      );
    case "lora_not_insertable":
      // An added LoRA (`add_loras`) the run could not splice in. The server's
      // sentence says why - no model source to add it after, or the file is
      // not on this ComfyUI and ComfyUI-PixlStash is not there to fetch it.
      return read(
        reason.detail
          ? `The LoRA cannot be added to this workflow. ${reason.detail}`
          : "The LoRA cannot be added to this workflow.",
        FIX_DROP_LORA,
      );
    case "pixlstash_nodes": {
      // One sentence per refused ComfyUI-PixlStash node (#1521), named by its
      // title; an older server sends no `nodes` and gets the old sentence.
      const nodes = (reason.nodes || []).filter(Boolean);
      if (!nodes.length) {
        return read("This graph calls back into PixlStash, so PixlStash will not run it.");
      }
      return read(nodes.map(pixlstashNodeSentence).join(" "));
    }
    case "unwired_inputs": {
      // A required input with nothing connected, which ComfyUI would refuse
      // the whole run for. Named by the node's title, else its class.
      const said = (reason.inputs || [])
        .filter(Boolean)
        .map((input) => `${input.field} on ${input.title || input.class_type}`);
      const what = said.length ? [...new Set(said)].join(", ") : "one of its inputs";
      return read(
        `Nothing is connected to ${what}, so ComfyUI would refuse to run this. Open it in ComfyUI and connect it, or go back to an earlier version of the workflow.`,
      );
    }
    case "no_save_node":
      return read("This graph saves no picture or video, so a run would produce nothing to keep.");
    case "a1111":
      return read("This picture was made in A1111 or Forge, so there is no ComfyUI graph to run.");
    case "ui_format":
      return read(
        reason.detail
          ? `PixlStash could not turn this ComfyUI workflow into one it can run: ${reason.detail}. Open it in ComfyUI from here and PixlStash converts it there.`
          : "PixlStash could not turn this ComfyUI workflow into one it can run. Open it in ComfyUI from here and PixlStash converts it there.",
      );
    case PICTURE_INPUT_UNFILLED: {
      // Named by `title`, never by `slot_label`: the label is a topology hash.
      // The fix is choosing a picture, which the Run popup offers in its own
      // Pictures section rather than as a button here - so this sentence is
      // what a popup WITHOUT that section (Make more like these) says.
      const titles = names(reason.inputs, "title");
      const what = titles.length ? titles.join(", ") : "one of its picture inputs";
      return read(
        `This workflow needs a picture chosen for ${what}. Run it on its own to choose one.`,
      );
    }
    case "no_runnable_source":
      return read("Nothing on this machine can produce a graph for this workflow.");
    case "mask_not_read":
      // The Edit tab's selection on a workflow that never reads its MASK:
      // refused rather than run over the whole picture.
      return read(
        String(reason.message || "").trim() ||
          "This workflow does not use a mask, so it would change the whole picture.",
      );
    case "faces_not_chained":
      // Several faces on a detailer that cannot run once per face.
      return read(
        String(reason.message || "").trim() ||
          "This workflow cannot do several faces. Pick one face, or another face detailer.",
      );
    case "extend_not_read":
      // The Edit tab's extension on a workflow with no pad the open picture
      // feeds: refused rather than run without extending anything.
      return read(
        String(reason.message || "").trim() ||
          "This workflow does not extend pictures. Choose an outpaint workflow, or clear the extension.",
      );
    default:
      return read("This workflow cannot be run just now.");
  }
}

/**
 * Whether the reasons left on a group still stop it running.
 *
 * Mirrors `workflow_run_service.blocks_group`: an uninspectable ComfyUI is the
 * only thing consent clears, because it is the only one where nothing was
 * established. A missing model is a fact, and there is nothing to consent to.
 *
 * @param {Array<Object>} reasons
 * @param {{allowUnchecked?: boolean}} [options]
 * @returns {boolean}
 */
export function reasonsBlock(reasons, { allowUnchecked = false } = {}) {
  return (reasons || []).some((reason) => {
    const code = String(reason?.code || "");
    return !(allowUnchecked && UNCHECKED_CODES.includes(code));
  });
}

/**
 * The bypassed LoRAs of one pre-flight group, in the reason shape.
 *
 * Kept OUT of `reasons` on purpose: `reasons` empty is the one thing that means
 * "this would run", on both sides of the wire, and a notice that is not a
 * refusal must not make a runnable group look blocked. This only reaches the
 * list a popup draws.
 *
 * @param {{bypassed_loras?: Array<Object>}} group
 * @returns {Array<Object>} zero, one or two entries — the missing files and
 *   the owner's skips are two notices — so a caller can spread it.
 */
export function bypassNotice(group) {
  const all = (group?.bypassed_loras || []).filter(Boolean);
  // `requested` absent is the server's own bypass: that is what the list
  // meant before the owner could skip anything, and it must keep its warning.
  // Not `recipe`: a loader the default recipe leaves out is not a missing
  // file, and has no row in the popup to say anything about.
  const missing = all.filter((model) => !model.requested && !model.recipe);
  const skipped = all.filter((model) => model.requested);
  return [
    ...(missing.length ? [{ code: LORAS_BYPASSED, models: missing }] : []),
    ...(skipped.length ? [{ code: LORAS_SKIPPED, models: skipped }] : []),
  ];
}

/**
 * The recipe LoRAs of one pre-flight group that found no loader, in the
 * reason shape.
 *
 * Kept out of `reasons` for the reason `bypassNotice` is: the run goes ahead.
 * `workflowId` rides along because the fix is "Edit LoRAs…" on THAT
 * workflow, and in a batch every group is a different one.
 *
 * @param {{workflow_id?: string, unplaced_loras?: Array<Object>}} group
 * @returns {Array<Object>} zero or one entry, so a caller can spread it.
 */
export function unplacedNotice(group) {
  const loras = (group?.unplaced_loras || []).filter(Boolean);
  return loras.length
    ? [{ code: LORAS_UNPLACED, loras, workflowId: group?.workflow_id || "" }]
    : [];
}

/**
 * Every repair the server made to one group's graph, as notices (#1463).
 *
 * The server's repair registry is one mechanism with one report per repair;
 * this is its one reading, so a popup spreads this and not each notice. Like
 * `bypassNotice`, the replaced nodes, the LoRA loaders swapped to the
 * ComfyUI-PixlStash loader and the flagged models are kept out of `reasons`:
 * the run goes ahead. The prompt and expression flags are not read, because the
 * Run popup hides a field the graph has no place for.
 *
 * @param {Object} group - one pre-flight group.
 * @returns {Array<Object>}
 */
export function repairNotices(group) {
  const nodes = (group?.replaced_nodes || []).filter(Boolean);
  const loaders = (group?.swapped_loaders || []).filter(Boolean);
  const flagged = (code) => {
    const flags = (group?.flags || []).filter((flag) => flag?.code === code);
    return flags.length ? [{ code, flags }] : [];
  };
  return [
    ...flagged(MODEL_NOT_APPLIED),
    ...flagged(FAMILY_MISMATCH),
    ...bypassNotice(group),
    ...(nodes.length ? [{ code: NODES_REPLACED, nodes }] : []),
    ...(loaders.length ? [{ code: LORAS_FETCHED, loaders }] : []),
  ];
}

