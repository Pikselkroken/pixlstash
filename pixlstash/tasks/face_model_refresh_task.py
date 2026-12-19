"""Refresh face embeddings in place when the InsightFace model pack changes.

When a user switches ``insightface_model_pack`` (e.g. ``buffalo_l`` → ``auraface``)
the existing :class:`~pixlstash.db_models.face.Face` rows still hold embeddings
from the old pack. The detector (SCRFD-10G) is the **same** in both supported
packs, so the detections are essentially identical and only the recognition
embedding changes.

This task therefore refreshes ``features`` + ``model_pack`` **in place** on the
existing rows, preserving each row's ``character_id`` (the manual identity
assignment) and the row identity. It does NOT delete-and-reinsert as the default
path, because that would wipe manual character assignments.

Matching strategy (per picture):

1. Match new detections to existing rows by ``(frame_index, face_index)`` - the
   extractor assigns ``face_index`` deterministically by sorted bbox position, so
   with an identical detector the indices line up.
2. Any remaining unmatched pairs are matched by bbox IoU (handles a rare ordering
   or count delta between runs).
3. Genuinely new detections are inserted; existing rows with no match are removed
   (logged), respecting ``UniqueConstraint(picture_id, frame_index, face_index)``.

The same task is the owner's "Detect faces again" (``redetect=True``, queued by
``POST /pictures/detect`` with ``target: "faces"``). A re-detection follows a
change the pack refresh never sees - typically a rotate, which moves every box -
so three things differ there: the index match of step 1 also needs the two
boxes to overlap (a face found above another must not take over its row and
its person), leftovers are also matched by embedding similarity (a turned face
embeds alike, its box does not overlap), and an existing face that names a
person and matches nothing is kept as it was - old box, old embedding - rather
than removed, so a re-detection never takes a person off a picture. The cost
of that last rule is a stale box beside the new unnamed one when the turned
face did not match; the owner reassigns it.

A pack refresh treats a video's later frames (``frame_index > 0``) the same
way for the first two rules when their faces were stored before frames were
read by time: the index match needs the boxes to overlap, and a face that
names a person and matches nothing is kept. Those frames were read by OpenCV
frame-number seeks, which on a clip whose frame rate varies land on another
frame than the time-based read of today, so a stored ``frame_index`` may name
a different picture of the scene. The kept face's old embedding belongs to
the old pack and cannot sit beside the new pack's, so it is dropped: the face
stays as a box with its person, like a hand-drawn one, and the stale-pack
finder does not select the picture again. Frame 0 is the first frame under
both reads, so a still and a clip's first frame are matched as before.

Overlapping boxes do not prove the frame is the same, though: another person
can sit where the named one sat. So each later frame is also read the old
way, and on a frame where the two reads differ a face that names a person is
not matched by index or box at all, by a pack refresh or a redetect. It is
kept apart as above, and only a redetect's embedding match, which finds the
same person, can still move it.

All of this concerns only faces stored before frames were read by time. A
face read by time carries ``Face.frame_sampler`` and is matched as a still's
faces are. The old read runs only for a clip that still holds a named,
unstamped face with an embedding on a later frame. A face the refresh matches
or adds is stamped. After a pack refresh a clip no longer needs the check. A
named face a redetect could not place stays unstamped on its old frame, so its
clip keeps the check until that face is placed.
"""

from __future__ import annotations

import os
import threading

import cv2
import numpy as np
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select

from pixlstash.database import DBPriority
from pixlstash.db_models.face import FRAME_SAMPLER_BY_TIME, Face
from pixlstash.pixl_logging import get_logger
from pixlstash.tasks.base_task import BaseTask, QueueType, TaskPriority
from pixlstash.tasks.face_extraction_task import CROP_EXPAND_SCALE, FaceExtractionTask
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.image_processing.video_utils import VideoUtils
from pixlstash.utils.insightface_model_utils import DEFAULT_MODEL_PACK
from pixlstash.utils.sql_chunking import chunked

logger = get_logger(__name__)

# Minimum IoU for the fallback bbox match to be accepted as the same face.
_IOU_MATCH_THRESHOLD = 0.3
# Minimum cosine similarity for the redetect-only embedding match. Measured on
# the repo's sample pictures (buffalo_l): the largest face before and after a
# quarter turn scored 0.75-0.91 whenever the sideways face had been detected as
# a face at all; junk detections of a sideways picture scored about 0.
_EMBEDDING_MATCH_THRESHOLD = 0.5
# Detector confidence for "Try more sensitive", offered when a redetect added no
# face. The extractor and every other run use 0.25 (FaceExtractionTask); lower
# finds smaller, turned or partly hidden faces, and more that are not faces.
SENSITIVE_DET_THRESH = 0.1
# Two reads of a video frame are the same frame when no block of a
# _SAME_FRAME_GRID-square grid of block means differs by more than
# _SAME_FRAME_MAX_DIFF levels. Two reads of one frame differ far less; another
# face in a box changes its blocks by tens of levels.
_SAME_FRAME_GRID = 32
_SAME_FRAME_MAX_DIFF = 4


def _bbox_iou(a, b) -> float:
    """Return the intersection-over-union of two ``[x1, y1, x2, y2]`` boxes."""
    if not a or not b or len(a) != 4 or len(b) != 4:
        return 0.0
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    if union <= 0:
        return 0.0
    return inter / union


def _embedding_similarity(a, b) -> float:
    """Return the cosine similarity of two float32 embedding blobs (0 if unusable)."""
    if not a or not b or len(a) != len(b):
        return 0.0
    va = np.frombuffer(a, dtype=np.float32)
    vb = np.frombuffer(b, dtype=np.float32)
    denom = float(np.linalg.norm(va) * np.linalg.norm(vb))
    if denom <= 0.0:
        return 0.0
    return float(np.dot(va, vb)) / denom


def _read_by_frame_number(face: Face) -> bool:
    """True for a face on a video's later frame stored before frames were read
    by time, whose ``frame_index`` may name another frame than the one read now.
    """
    return face.frame_index > 0 and face.frame_sampler != FRAME_SAMPLER_BY_TIME


class FaceModelRefreshTask(BaseTask):
    """Re-compute face embeddings for a batch of pictures and update in place.

    Args:
        database: Vault database instance.
        engine: :class:`~pixlstash.inference.engine.InferenceEngine` providing the
            currently configured ``insightface_model_pack``.
        pictures: Pictures whose faces should be refreshed to the current pack.
        redetect: The owner asked for these pictures to be detected again (see
            the module docstring); runs ahead of background work.
        sensitive: Detect at ``SENSITIVE_DET_THRESH`` instead of the default.
        origin_client_id: The requesting tab, for the completion event.
    """

    _IMAGE_EXTS = FaceExtractionTask._IMAGE_EXTS
    _VIDEO_EXTS = FaceExtractionTask._VIDEO_EXTS
    # Upper bound on frames fed to one batched detect+recognise call. Bounds peak
    # memory (loaded frames held at once) while still batching the recognition
    # pass across many faces in a single ONNX call.
    _DETECT_BATCH_IMAGES = 64

    def __init__(
        self,
        database,
        engine,
        pictures: list,
        redetect: bool = False,
        origin_client_id: str | None = None,
        sensitive: bool = False,
    ):
        picture_ids = [pic.id for pic in (pictures or []) if getattr(pic, "id", None)]
        super().__init__(
            task_type="FaceModelRefreshTask",
            params={
                "picture_ids": picture_ids,
                "batch_size": len(picture_ids),
                "redetect": redetect,
                "sensitive": sensitive,
                "origin_client_id": origin_client_id,
            },
        )
        self._redetect = redetect
        self._det_thresh = SENSITIVE_DET_THRESH if sensitive else None
        self._db = database
        self._engine = engine
        self._pictures = pictures or []
        # Per picture, the later video frames whose old frame-number read is
        # another frame than today's (``_frames_read_elsewhere``).
        self._moved_frames: dict[int, set[int]] = {}
        # Pictures with a named face found before frames were read by time
        # (``_pictures_with_legacy_named_faces``): only these need that check.
        self._legacy_named: set[int] = set()
        # Pictures whose frames were read by time, so their faces are stamped.
        self._time_sampled: set[int] = set()
        self._insightface_app = None
        self._cpu_spillover_enabled = False
        self._stop_event = threading.Event()

    @property
    def priority(self) -> TaskPriority:
        # Lower than initial FACE_EXTRACTION (HIGH) so refresh never preempts the
        # processing of brand-new pictures. A redetect is a click waiting on its
        # answer, so it sits with extraction instead of behind tagging.
        return TaskPriority.HIGH if self._redetect else TaskPriority.MEDIUM

    @property
    def queue_type(self) -> QueueType:
        return QueueType.GPU

    def allow_cpu_spillover(self) -> bool:
        return True

    def enable_cpu_spillover(self) -> None:
        self._cpu_spillover_enabled = True

    def on_cancel(self) -> None:
        self._stop_event.set()

    def _init_insightface_app(self) -> None:
        if self._insightface_app is None:
            self._insightface_app = FaceExtractionTask.get_or_init_insightface(
                self._engine, cpu_spillover=self._cpu_spillover_enabled
            )

    def _load_detection_units(self, pic) -> list:
        """Load the frames to run detection on for one picture (no inference).

        Returns a list of ``(frame_index, image, inv_scale)`` tuples - one per
        image, or one per sampled frame for a video. The image is a BGR
        ``np.ndarray`` already scaled down to ``INFERENCE_MAX_SIDE``; ``inv_scale``
        maps detected bboxes back to original-pixel space. Returns an empty list
        when the picture cannot be loaded or is an unsupported type.

        Decoupling load from inference lets the caller batch the (expensive)
        recognition pass across every frame in the picture batch in a single
        ONNX call, instead of one call per image as before.
        """
        file_path = str(
            ImageUtils.resolve_picture_path(self._db.image_root, pic.file_path)
        )
        ext = os.path.splitext(file_path)[1].lower()
        units: list[tuple[int, object, float]] = []
        # Same routing as the extractor, so both sample an animated GIF across
        # the same frames.
        is_multiframe = FaceExtractionTask._is_multiframe(file_path)

        if ext in self._IMAGE_EXTS and not is_multiframe:
            img, inv_scale = ImageUtils.load_image_bgr_reduced(
                file_path, FaceExtractionTask.INFERENCE_MAX_SIDE
            )
            if img is None:
                logger.warning(
                    "FaceModelRefreshTask: could not load image %s (picture %s); "
                    "skipping.",
                    file_path,
                    pic.id,
                )
                return []
            units.append((0, img, inv_scale))
        elif is_multiframe:
            # The frames extraction sampled, so each face is found at the
            # frame_index it was stored at. They are at native resolution (no
            # reduction), so bboxes are already in original-pixel space:
            # inv_scale == 1.0.
            frames = FaceExtractionTask._sampled_video_frames(file_path)
            self._time_sampled.add(pic.id)
            if pic.id in self._legacy_named:
                self._moved_frames[pic.id] = self._frames_read_elsewhere(
                    file_path, frames
                )
            for frame_index, frame in frames:
                units.append((frame_index, frame, 1.0))
            if not units:
                logger.warning(
                    "FaceModelRefreshTask: no frames in video %s (picture %s).",
                    file_path,
                    pic.id,
                )
        else:
            logger.warning(
                "FaceModelRefreshTask: unsupported extension for %s (picture %s).",
                file_path,
                pic.id,
            )
            return []

        return units

    @staticmethod
    def _frames_read_elsewhere(file_path: str, frames: list) -> set[int]:
        """The later frames among *frames* (``(frame_index, bgr)`` pairs) that
        the old frame-number read gives as another frame.

        Extraction used to read frame ``n`` with an OpenCV frame-number seek,
        which on a clip whose frame rate varies lands on another moment than
        today's time-based read, so a face stored then may have been found on
        another frame. Each later frame is read that way again and compared on
        a coarse grid (``_SAME_FRAME_MAX_DIFF``). A frame the old read cannot
        give, or whose seek the decoder refuses, counts as another frame.
        """
        moved: set[int] = set()
        later = [(n, frame) for n, frame in frames if n > 0]
        if not later:
            return moved
        cap = VideoUtils.open_capture(file_path)
        try:
            for frame_index, frame in later:
                if not cap.set(cv2.CAP_PROP_POS_FRAMES, frame_index):
                    logger.warning(
                        "FaceModelRefreshTask: the decoder refused a seek to "
                        "frame %s (CAP_PROP_POS_FRAMES) of %s; the frame counts "
                        "as read elsewhere, so its named faces are not matched "
                        "by position.",
                        frame_index,
                        file_path,
                    )
                    moved.add(frame_index)
                    continue
                ok, old = cap.read()
                if ok and old is not None and old.shape == frame.shape:
                    grid = (_SAME_FRAME_GRID, _SAME_FRAME_GRID)
                    a = cv2.resize(old, grid, interpolation=cv2.INTER_AREA)
                    b = cv2.resize(frame, grid, interpolation=cv2.INTER_AREA)
                    diff = int(np.abs(a.astype(np.int16) - b.astype(np.int16)).max())
                    if diff <= _SAME_FRAME_MAX_DIFF:
                        continue
                else:
                    diff = None
                logger.info(
                    "FaceModelRefreshTask: frame %s of %s was read as another "
                    "frame before (difference %s); its named faces are not "
                    "matched by position.",
                    frame_index,
                    file_path,
                    diff,
                )
                moved.add(frame_index)
        finally:
            cap.release()
        return moved

    def _faces_from_detections(self, pic, frame_index, image, inv_scale, detections):
        """Build (unindexed) Face objects for one frame's detections.

        ``face_index`` is left at the ``-1`` sentinel here; the caller assigns it
        per frame by sorted bbox position once all of a picture's frames have been
        assembled (the same sorted-bbox rule the extractor uses).
        """
        model_pack = getattr(self._engine, "insightface_model_pack", DEFAULT_MODEL_PACK)
        face_expand_fraction = max(0.0, CROP_EXPAND_SCALE - 1.0)
        faces: list[Face] = []
        for det in detections:
            expanded = Face.expand_face_bbox(
                det.bbox, image.shape[1], image.shape[0], face_expand_fraction
            )
            detail = Face.widen_face_bbox(
                det.bbox, image.shape[1], image.shape[0], face_expand_fraction
            )
            if inv_scale != 1.0 and expanded:
                expanded = [v * inv_scale for v in expanded]
                detail = [v * inv_scale for v in detail]
            features_bytes = None
            if getattr(det, "embedding", None) is not None:
                features_bytes = det.embedding.astype("float32").tobytes()
            faces.append(
                Face(
                    picture_id=pic.id,
                    face_index=-1,
                    bbox=expanded,
                    detail_bbox=detail,
                    character_id=None,
                    frame_index=frame_index,
                    features=features_bytes,
                    model_pack=model_pack,
                    frame_sampler=(
                        FRAME_SAMPLER_BY_TIME if pic.id in self._time_sampled else None
                    ),
                )
            )
        return faces

    @staticmethod
    def _assign_face_indices(faces: list) -> list:
        """Assign face_index per frame by sorted bbox position (extractor rule).

        Mutates the faces in place (sets ``face_index``) so ``(frame_index,
        face_index)`` lines up across packs, and returns the same list.
        """
        by_frame: dict[int, list[Face]] = {}
        for f in faces:
            by_frame.setdefault(f.frame_index, []).append(f)
        for frame_faces in by_frame.values():
            frame_faces.sort(
                key=lambda f: (
                    (f.bbox[1], f.bbox[0], f.bbox[3], f.bbox[2])
                    if f.bbox
                    else (0, 0, 0, 0)
                )
            )
            for idx, f in enumerate(frame_faces):
                f.face_index = idx
        return faces

    def _detect_batch(self, pictures: list) -> dict:
        """Detect faces across a batch of pictures with batched recognition.

        Loads each picture's frame(s), runs detect+recognise in bounded chunks
        (so the recognition ONNX call batches across many faces at once instead
        of one call per image), and assembles per-picture Face objects with
        ``face_index`` assigned by the extractor's sorted-bbox rule.

        Returns ``{picture_id: list[Face]}``. A picture maps to an empty list
        when it produced no usable detections - including an unsupported type or
        a file that reads but will not decode (``_load_detection_units`` returns
        ``[]`` and logs); the refresh writer turns that into a sentinel row
        stamped with the new pack, so it is not re-selected forever. A picture
        is OMITTED from the dict when its file cannot be read at all, on a
        transient failure (an exception while loading frames, or a
        batched-detection error for its chunk), or when a stop or GPU preemption
        comes before all its frames are detected, so the caller leaves its rows
        stale for the finder to retry rather than wiping faces on a blip. A file
        that cannot be read is held out of the finders until its folder is back
        or the file changes, after a few tries when the read can succeed later
        as it is (a network drive failing for a moment); one missing from a
        folder that is there is left to the missing-file purge.
        """
        # Flat work list: one entry per frame, tagged with its picture so results
        # can be regrouped after the batched detect.
        units: list[
            tuple[object, int, object, float]
        ] = []  # (pic, frame_idx, img, inv)
        loaded_picture_ids: set[int] = set()
        for pic in pictures:
            if self._stop_event.is_set():
                break
            if pic.id is None:
                continue
            try:
                pic_units = self._load_detection_units(pic)
            except Exception as exc:
                logger.warning(
                    "FaceModelRefreshTask: loading frames failed for picture %s: %s",
                    pic.id,
                    exc,
                )
                continue
            if not pic_units:
                file_path = str(
                    ImageUtils.resolve_picture_path(self._db.image_root, pic.file_path)
                )
                try:
                    ImageUtils.require_readable(file_path)
                except OSError as exc:
                    logger.warning(
                        "FaceModelRefreshTask: cannot read %s (picture %s): %s; "
                        "its faces are kept for a later refresh.",
                        file_path,
                        pic.id,
                        exc,
                    )
                    registry = self._db.unprocessable_images
                    if not registry.mark_unreachable(pic.id, file_path):
                        registry.mark_unprocessable(
                            pic.id,
                            file_path,
                            reason="the file cannot be read",
                            error=exc,
                        )
                    continue
            self._db.unprocessable_images.read_succeeded(pic.id)
            loaded_picture_ids.add(pic.id)
            for frame_index, img, inv_scale in pic_units:
                units.append((pic, frame_index, img, inv_scale))

        # Every successfully loaded picture starts with an empty face list, so a
        # picture with zero detections still maps to [] (a real no-faces signal),
        # while a picture that never loaded is absent entirely.
        faces_by_picture: dict[int, list[Face]] = {
            pid: [] for pid in loaded_picture_ids
        }

        for start in range(0, len(units), self._DETECT_BATCH_IMAGES):
            if self._stop_event.is_set():
                # A picture with a frame left undetected would read as "no
                # faces" and lose its rows, so it stays stale like a failed chunk.
                for pic, _fi, _img, _inv in units[start:]:
                    faces_by_picture.pop(pic.id, None)
                break
            chunk = units[start : start + self._DETECT_BATCH_IMAGES]
            images = [img for (_pic, _fi, img, _inv) in chunk]
            try:
                detections = FaceExtractionTask.detect_faces_in_images(
                    self._insightface_app, images, det_thresh=self._det_thresh
                )
            except Exception as exc:
                # A whole-chunk detection failure must not silently drop the
                # pictures in it as "no faces" (that would wipe their rows). Log
                # and remove them from the result so they stay stale and are
                # re-selected by the finder.
                logger.error(
                    "FaceModelRefreshTask: batched detection failed for a chunk "
                    "of %d frames: %s",
                    len(images),
                    exc,
                    exc_info=True,
                )
                for pic, _fi, _img, _inv in chunk:
                    faces_by_picture.pop(pic.id, None)
                continue
            for (pic, frame_index, img, inv_scale), dets in zip(chunk, detections):
                if pic.id not in faces_by_picture:
                    # Removed by a sibling chunk's failure above.
                    continue
                faces_by_picture[pic.id].extend(
                    self._faces_from_detections(pic, frame_index, img, inv_scale, dets)
                )

        # Assign face_index per picture (per frame) now that all frames are in.
        for pid in list(faces_by_picture.keys()):
            self._assign_face_indices(faces_by_picture[pid])
        return faces_by_picture

    def _run_task(self) -> dict:
        if not self._pictures:
            return {"changed_count": 0, "picture_ids": [], "new_faces": 0}

        model_pack = getattr(self._engine, "insightface_model_pack", DEFAULT_MODEL_PACK)
        self._init_insightface_app()

        # Detect across the whole batch with batched recognition rather than one
        # detect_faces_in_images call per image. BatchedFaceRunner runs detection
        # per image (RetinaFace is inherently batch=1) but collects every aligned
        # face crop and runs ONE recognition (embedding) ONNX call across all of
        # them. Feeding it the batch's frames together therefore replaces N
        # single-crop recognition calls with one - the hot path for a full
        # re-embedding sweep (CLAUDE.md throughput/batching practice). The crops
        # are normalised to a fixed recogniser input size, so mixed source-image
        # sizes batch cleanly.
        self._legacy_named = self._db.run_immediate_read_task(
            self._pictures_with_legacy_named_faces,
            [pic.id for pic in self._pictures if pic.id is not None],
        )
        new_faces_by_picture = self._detect_batch(self._pictures)

        # Collect (picture_id, Future) for each dispatched write so we can block
        # on the commits BEFORE run() returns. on_task_complete releases the
        # finder's claim the moment run() returns; if we returned while the
        # model_pack-updating writes were still queued (fire-and-forget), the
        # stale-pack finder would re-select the same rows and re-run full GPU
        # detection on them. Blocking on .result() keeps the claim alive until
        # the commit lands.
        pending: list[tuple[int, object]] = []
        for pic in self._pictures:
            if pic.id is None:
                continue
            if pic.id not in new_faces_by_picture:
                # Load/detect failed or was skipped for this picture (already
                # logged in _detect_batch); leave its rows stale so the finder
                # re-selects it rather than wiping faces on a transient failure.
                continue
            new_faces = new_faces_by_picture[pic.id]
            future = self._db.submit_task(
                self._refresh_picture_faces,
                pic.id,
                new_faces,
                model_pack,
                self._redetect,
                self._moved_frames.get(pic.id, set()),
                priority=DBPriority.HIGH,
            )
            pending.append((pic.id, future))

        # Block on the write commits. A picture is only counted as changed once
        # its in-place refresh has actually committed. A write that raised (e.g.
        # a persistent DB failure) is logged with context and NOT counted - the
        # row keeps the old pack, so the finder will correctly re-select it for
        # another attempt instead of the failure being silently masked.
        changed_ids: list[int] = []
        new_faces = 0
        for picture_id, future in pending:
            try:
                new_faces += future.result() or 0
            except Exception as exc:
                logger.error(
                    "FaceModelRefreshTask: in-place refresh did not commit for "
                    "picture %s (model_pack=%s): %s",
                    picture_id,
                    model_pack,
                    exc,
                    exc_info=True,
                )
                continue
            changed_ids.append(picture_id)

        # `new_faces` counts faces that match no stored one: zero is the cue
        # for the owner's "Try more sensitive".
        return {
            "changed_count": len(changed_ids),
            "picture_ids": sorted(changed_ids),
            "new_faces": new_faces,
        }

    @staticmethod
    def _pictures_with_legacy_named_faces(session, picture_ids: list[int]) -> set[int]:
        """The pictures among *picture_ids* holding a face that names a person,
        carries an embedding and sits on a later video frame read before frames
        were read by time (``Face.frame_sampler`` NULL).

        Only such a face can have been found on another frame than the one read
        now (``_frames_read_elsewhere``). A face without an embedding is never
        matched, so it needs no check.
        """
        found: set[int] = set()
        for chunk in chunked(picture_ids):
            found.update(
                session.exec(
                    select(Face.picture_id)
                    .where(
                        col(Face.picture_id).in_(chunk),
                        Face.frame_index > 0,
                        col(Face.character_id).is_not(None),
                        col(Face.features).is_not(None),
                        col(Face.frame_sampler).is_(None),
                    )
                    .distinct()
                ).all()
            )
        return found

    @staticmethod
    def _match_existing(
        existing: list[Face],
        new_faces: list[Face],
        redetect: bool = False,
        moved_frames: set[int] | frozenset[int] = frozenset(),
    ):
        """Pair existing rows with new detections.

        Returns ``(pairs, unmatched_new, unmatched_existing)`` where ``pairs`` is a
        list of ``(existing_face, new_face)``. Matching is by
        ``(frame_index, face_index)`` first, then by bbox IoU for the leftovers.
        With ``redetect``, or on a video's later frame stored before frames were
        read by time, the index match also needs the boxes to overlap. With
        ``redetect`` the last leftovers are matched by embedding similarity
        within the same frame and pack. A face
        that names a person on one of *moved_frames*, read as another frame
        before, is matched by embedding only: an overlapping box there may be
        another person's. A face read by time (``Face.frame_sampler``) was
        found on the frame read now, so *moved_frames* do not concern it.
        """

        def placed(ef: Face) -> bool:
            return (
                ef.character_id is None
                or ef.frame_sampler == FRAME_SAMPLER_BY_TIME
                or ef.frame_index not in moved_frames
            )

        existing_by_key = {(f.frame_index, f.face_index): f for f in existing}
        pairs: list[tuple[Face, Face]] = []
        unmatched_new: list[Face] = []
        matched_existing: set[int] = set()

        for nf in new_faces:
            key = (nf.frame_index, nf.face_index)
            ef = existing_by_key.get(key)
            if (
                ef is not None
                and id(ef) not in matched_existing
                and placed(ef)
                and (
                    not (redetect or _read_by_frame_number(ef))
                    or _bbox_iou(ef.bbox, nf.bbox) >= _IOU_MATCH_THRESHOLD
                )
            ):
                pairs.append((ef, nf))
                matched_existing.add(id(ef))
            else:
                unmatched_new.append(nf)

        leftover_existing = [f for f in existing if id(f) not in matched_existing]

        # Fallback: greedily match leftovers by IoU within the same frame.
        still_unmatched_new: list[Face] = []
        for nf in unmatched_new:
            best_ef = None
            best_iou = _IOU_MATCH_THRESHOLD
            for ef in leftover_existing:
                if (
                    ef.frame_index != nf.frame_index
                    or id(ef) in matched_existing
                    or not placed(ef)
                ):
                    continue
                iou = _bbox_iou(ef.bbox, nf.bbox)
                if iou >= best_iou:
                    best_iou = iou
                    best_ef = ef
            if best_ef is not None:
                pairs.append((best_ef, nf))
                matched_existing.add(id(best_ef))
            else:
                still_unmatched_new.append(nf)

        if redetect:
            unmatched_new = still_unmatched_new
            still_unmatched_new = []
            for nf in unmatched_new:
                best_ef = None
                best_sim = _EMBEDDING_MATCH_THRESHOLD
                for ef in leftover_existing:
                    if (
                        ef.frame_index != nf.frame_index
                        or ef.model_pack != nf.model_pack
                        or id(ef) in matched_existing
                    ):
                        continue
                    sim = _embedding_similarity(ef.features, nf.features)
                    if sim >= best_sim:
                        best_sim = sim
                        best_ef = ef
                if best_ef is not None:
                    pairs.append((best_ef, nf))
                    matched_existing.add(id(best_ef))
                else:
                    still_unmatched_new.append(nf)

        unmatched_existing = [f for f in existing if id(f) not in matched_existing]
        return pairs, still_unmatched_new, unmatched_existing

    @staticmethod
    def _reindex_avoiding_reserved(
        pairs: list, unmatched_new: list, reserved: dict
    ) -> None:
        """Assign detected faces collision-free ``face_index`` values per frame.

        The pack-refresh sweep only manages *detected* faces (updated ``pairs`` +
        inserted ``unmatched_new``). Manual annotations are held aside but still
        occupy ``(frame_index, face_index)`` slots that the unique constraint
        forbids reusing. Renumber the detected faces per frame - by sorted bbox
        position, the extractor's ordering rule - to the sequence of indices that
        skips those reserved slots, so an inserted detection can never collide
        with a manually-drawn box (which would raise IntegrityError and leave the
        picture stuck stale).
        """
        by_frame: dict[int, list[Face]] = {}
        for _ef, nf in pairs:
            by_frame.setdefault(nf.frame_index, []).append(nf)
        for nf in unmatched_new:
            by_frame.setdefault(nf.frame_index, []).append(nf)
        for frame_index, faces in by_frame.items():
            blocked = reserved.get(frame_index, set())
            faces.sort(
                key=lambda f: (
                    (f.bbox[1], f.bbox[0], f.bbox[3], f.bbox[2])
                    if f.bbox
                    else (0, 0, 0, 0)
                )
            )
            next_idx = 0
            for f in faces:
                while next_idx in blocked:
                    next_idx += 1
                f.face_index = next_idx
                next_idx += 1

    @classmethod
    def _refresh_picture_faces(
        cls,
        session,
        picture_id: int,
        new_faces: list[Face],
        model_pack: str,
        redetect: bool = False,
        moved_frames: set[int] | frozenset[int] = frozenset(),
    ) -> int:
        """Update one picture's face rows in place, preserving character_id.

        Returns how many detections were inserted as new faces (0 when the
        write did not commit).

        With ``redetect`` a detected face that names a person and matches nothing
        is kept as it is, slot reserved like a manual one, instead of removed.
        A pack refresh keeps such a face too when it is on a video's later
        frame, without its old pack's embedding (``_faces_to_keep``).
        *moved_frames* are the video frames read as another frame before
        (``_frames_read_elsewhere``): a face there that names a person and was
        stored before frames were read by time is not matched by position
        (``_match_existing``). A matched row takes the detection's
        ``frame_sampler``, so it is matched as usual next time.

        Manual annotations - a human-drawn bbox with no embedding
        (``features IS NULL``) - are NOT managed by this pack-refresh sweep: there
        is no embedding to recompute and the detector never produced the box, so
        the refresh must never delete it, move it, or overwrite its bbox. Such
        rows are held aside untouched and their ``(frame_index, face_index)`` slots
        are reserved so re-indexed detections cannot collide with them.
        """
        existing = session.exec(select(Face).where(Face.picture_id == picture_id)).all()

        # Partition existing rows. Sentinels (index -1) carry no detection; manual
        # rows (real index, no embedding) are human annotations to preserve; the
        # rest are detected faces this sweep re-embeds.
        sentinels = [f for f in existing if f.face_index == -1]
        manual_existing = [
            f for f in existing if f.face_index != -1 and f.features is None
        ]
        real_existing = [
            f for f in existing if f.face_index != -1 and f.features is not None
        ]

        # Slots occupied by manual annotations, per frame - detected faces must not
        # be written into these (unique constraint on picture/frame/face_index).
        reserved: dict[int, set[int]] = {}
        for f in manual_existing:
            reserved.setdefault(f.frame_index, set()).add(f.face_index)

        if not new_faces:
            # No faces detected now. Remove the detected rows (their embeddings are
            # stale and the current pack no longer finds them) but KEEP manual
            # annotations - they were never detector output.
            kept = cls._faces_to_keep(
                session, real_existing, picture_id, model_pack, redetect
            )
            if real_existing:
                kept_ids = {id(f) for f in kept}
                for f in real_existing:
                    if id(f) in kept_ids:
                        continue
                    logger.info(
                        "FaceModelRefreshTask: face %s on picture %s no longer "
                        "detected by pack %s; removing.",
                        f.face_index,
                        picture_id,
                        model_pack,
                    )
                    session.delete(f)
            if manual_existing or kept:
                # Picture still holds real (manual or kept) faces, so it is not empty:
                # drop any stray sentinel rather than marking it as no-faces.
                for s in sentinels:
                    session.delete(s)
            elif sentinels:
                for s in sentinels:
                    s.model_pack = model_pack
                    session.add(s)
            else:
                session.add(
                    Face(
                        picture_id=picture_id,
                        face_index=-1,
                        character_id=None,
                        bbox=None,
                        model_pack=model_pack,
                    )
                )
            cls._commit(session, picture_id)
            return 0

        # Real detections exist now - any old sentinel is obsolete.
        for s in sentinels:
            session.delete(s)

        # Match only against detected faces; manual rows are never matched, moved,
        # or deleted by the refresh.
        pairs, unmatched_new, unmatched_existing = cls._match_existing(
            real_existing, new_faces, redetect=redetect, moved_frames=moved_frames
        )

        kept = cls._faces_to_keep(
            session, unmatched_existing, picture_id, model_pack, redetect
        )
        kept_ids = {id(f) for f in kept}
        unmatched_existing = [f for f in unmatched_existing if id(f) not in kept_ids]
        for f in kept:
            reserved.setdefault(f.frame_index, set()).add(f.face_index)

        for f in unmatched_existing:
            logger.info(
                "FaceModelRefreshTask: face %s (char=%s) on picture %s no longer "
                "detected by pack %s; removing.",
                f.face_index,
                f.character_id,
                picture_id,
                model_pack,
            )
            session.delete(f)

        # Renumber the detected faces that will remain (updated + inserted) to
        # indices that skip the reserved manual slots, so a manually-drawn box is
        # never overwritten by an inserted detection.
        cls._reindex_avoiding_reserved(pairs, unmatched_new, reserved)

        # Park the paired rows on unused negative indices first: two rows that
        # trade places (two faces side by side, turned) would otherwise collide
        # on the unique (picture, frame, face_index) key in the per-row UPDATEs.
        for parked, (ef, _nf) in enumerate(pairs):
            ef.face_index = -2 - parked
            session.add(ef)
        session.flush()

        for ef, nf in pairs:
            # Update embedding + pack IN PLACE; preserve character_id and identity.
            ef.features = nf.features
            ef.model_pack = model_pack
            ef.bbox = nf.bbox
            ef.detail_bbox = nf.detail_bbox
            ef.frame_index = nf.frame_index
            ef.face_index = nf.face_index
            ef.frame_sampler = nf.frame_sampler
            session.add(ef)

        # Flush deletes/updates before inserting new rows so the unique
        # constraint on (picture_id, frame_index, face_index) does not collide
        # with a row that is about to be deleted or re-indexed.
        session.flush()

        for nf in unmatched_new:
            session.add(nf)

        return len(unmatched_new) if cls._commit(session, picture_id) else 0

    @classmethod
    def _faces_to_keep(
        cls,
        session,
        faces: list[Face],
        picture_id: int,
        model_pack: str,
        redetect: bool,
    ) -> list[Face]:
        """The unmatched detected faces among *faces* that stay, so a refresh
        never takes a person off a picture only because frames are read
        differently.

        A redetect keeps every face that names a person, as it is. A pack
        refresh keeps one only on a video's later frame stored before frames
        were read by time (``_read_by_frame_number``), where the old
        frame-number seeks may have read another frame than today's
        time-based read, and drops its embedding: it came from the old
        pack, and left in place it would keep the picture stale for the
        finder forever.
        """
        if redetect:
            return cls._keep_assigned(faces, picture_id)
        kept = cls._keep_assigned(
            [f for f in faces if _read_by_frame_number(f)], picture_id
        )
        for f in kept:
            logger.info(
                "FaceModelRefreshTask: face %s on frame %s of picture %s keeps "
                "its person (char=%s) without an embedding; pack %s did not "
                "find it on the frame read now.",
                f.face_index,
                f.frame_index,
                picture_id,
                f.character_id,
                model_pack,
            )
            f.features = None
            f.model_pack = None
            session.add(f)
        return kept

    @staticmethod
    def _keep_assigned(faces: list[Face], picture_id: int) -> list[Face]:
        """The faces among *faces* that name a person, logged as kept."""
        kept = [f for f in faces if f.character_id is not None]
        for f in kept:
            logger.info(
                "FaceModelRefreshTask: face %s (char=%s) on picture %s not found "
                "again; kept so the picture stays with its person.",
                f.face_index,
                f.character_id,
                picture_id,
            )
        return kept

    @staticmethod
    def _commit(session, picture_id: int) -> bool:
        """Commit one picture's write; False when it rolled back on a collision."""
        try:
            session.commit()
            return True
        except IntegrityError as exc:
            # An IntegrityError here is a known, recoverable per-picture data
            # collision (e.g. a transient unique-constraint race on
            # (picture_id, frame_index, face_index)). Roll back and swallow: the
            # rows keep their old pack, so the finder re-selects this picture on
            # the next pass and tries again. Logged at warning with context.
            session.rollback()
            logger.warning(
                "FaceModelRefreshTask: in-place refresh failed for picture %s "
                "(IntegrityError: %s); will be retried by the finder.",
                picture_id,
                exc,
            )
            return False
        except Exception as exc:
            # Any other failure is unexpected. Roll back, log with full context,
            # and RE-RAISE so the failure surfaces on the submit_task future
            # rather than being silently masked. _run_task blocks on that future
            # and excludes the picture from changed_ids; because the row keeps
            # the old model_pack, the finder re-selects it. (The previous code
            # here ran a dead no-op session.get(...) and swallowed the error,
            # which left stale rows the finder re-selected forever with no
            # signal that anything was wrong.)
            session.rollback()
            logger.error(
                "FaceModelRefreshTask: in-place refresh failed for picture %s: %s",
                picture_id,
                exc,
                exc_info=True,
            )
            raise
