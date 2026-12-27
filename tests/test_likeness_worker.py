import tempfile
import os
import time
from datetime import datetime, timezone

import numpy as np
import pytest

from pixlstash.pixl_logging import get_logger
from pixlstash.server import Server
from pixlstash.services.scrapheap_service import purge_scrapheap_pictures
from pixlstash.tasks.likeness_task import LikenessTask
from pixlstash.tasks.missing_likeness_finder import MissingLikenessFinder
from pixlstash.tasks.task_type import TaskType
from pixlstash.db_models.picture import LikenessParameter, Picture
from pixlstash.db_models.quality import Quality
from pixlstash.db_models.picture_likeness import PictureLikeness, PictureLikenessQueue
from pixlstash.utils.image_processing.image_utils import ImageUtils
from pixlstash.utils.likeness.likeness_parameter_utils import LikenessParameterUtils
from pixlstash.utils.likeness.likeness_utils import BulkCandidateArrays, LikenessUtils
from pixlstash.vault import Vault
from sqlalchemy import delete, func
from sqlmodel import select


# Configure logging for the module
logger = get_logger(__name__)


def test_likeness_worker():
    with tempfile.TemporaryDirectory() as temp_dir:
        image_root = os.path.join(temp_dir, "images")
        os.makedirs(image_root, exist_ok=True)
        server_config_path = os.path.join(temp_dir, "server-config.json")
        print("Launching server for likeness worker test...")
        with Server(server_config_path) as server:
            print("Server started for likeness worker test.")
            server.vault.import_default_data(add_tagger_test_images=True)
            # Get all pictures
            pictures = server.vault.db.run_task(
                lambda session: Picture.find(
                    session, select_fields=Picture.metadata_fields()
                )
            )
            assert pictures and len(pictures) >= 2, (
                "No pictures found in the database. Test requires at least two pictures."
            )

            quality_pictures = [pic for pic in pictures if pic.file_path]
            assert quality_pictures, (
                "Expected at least one picture with file_path for quality calculation."
            )
            quality_paths = [
                ImageUtils.resolve_picture_path(
                    server.vault.db.image_root, pic.file_path
                )
                for pic in quality_pictures
            ]
            assert any(os.path.exists(path) for path in quality_paths), (
                "Expected at least one quality-processable picture file to exist on disk."
            )

            # Register futures for every downstream worker BEFORE waiting on
            # quality so we don't miss completions for fast-running pipelines.
            # get_worker_future resolves on success AND on failure (the worker
            # writes a sentinel row and reports the pid as "changed"), so we
            # always get a deterministic completion signal - no polling races.
            embedding_pictures = [pic for pic in pictures if pic.file_path]
            params_pictures = [
                pic for pic in pictures if pic.file_path and pic.width and pic.height
            ]
            quality_futures = {
                pic.id: server.vault.get_worker_future(
                    TaskType.QUALITY, Picture, pic.id, "quality"
                )
                for pic in quality_pictures
            }
            embedding_futures = {
                pic.id: server.vault.get_worker_future(
                    TaskType.IMAGE_EMBEDDING, Picture, pic.id, "image_embedding"
                )
                for pic in embedding_pictures
            }
            params_futures = {
                pic.id: server.vault.get_worker_future(
                    TaskType.LIKENESS_PARAMETERS,
                    Picture,
                    pic.id,
                    "likeness_parameters",
                )
                for pic in params_pictures
            }
            logger.info(
                "Queued futures: quality=%d image_embedding=%d likeness_parameters=%d",
                len(quality_futures),
                len(embedding_futures),
                len(params_futures),
            )

            def _wait_all(label, futures, per_stage_timeout):
                deadline = time.time() + per_stage_timeout
                for pid, future in futures.items():
                    remaining = deadline - time.time()
                    if remaining <= 0:
                        raise AssertionError(
                            f"Timed out waiting for {label} on picture id={pid} "
                            f"(stage timeout={per_stage_timeout}s)."
                        )
                    try:
                        future.result(timeout=remaining)
                    except Exception as exc:
                        raise AssertionError(
                            f"Worker future for {label} on picture id={pid} "
                            f"failed: {exc!r}"
                        ) from exc

            _wait_all("QUALITY", quality_futures, 120)
            logger.info("All quality computations completed.")
            _wait_all("IMAGE_EMBEDDING", embedding_futures, 120)
            logger.info("All image embedding computations completed.")
            _wait_all("LIKENESS_PARAMETERS", params_futures, 120)
            logger.info("All likeness parameter computations completed.")

            # Diagnostic: log which pictures (if any) are still missing one of
            # the three likeness candidate fields.  These are pictures where
            # the embedding task wrote a failure sentinel (e.g. decode error)
            # or where width/height were never set; they are legitimately
            # excluded from the likeness candidate pool by
            # LikenessTask.count_total_candidates.
            def fetch_missing_prereqs(session):
                rows = session.exec(
                    select(
                        Picture.id,
                        Picture.image_embedding,
                        Picture.likeness_parameters,
                        Picture.perceptual_hash,
                    ).where(
                        (Picture.image_embedding.is_(None))
                        | (Picture.likeness_parameters.is_(None))
                        | (Picture.perceptual_hash.is_(None))
                    )
                ).all()
                return [
                    {
                        "id": int(r[0]),
                        "image_embedding_missing": r[1] is None,
                        "likeness_parameters_missing": r[2] is None,
                        "perceptual_hash_missing": r[3] is None,
                    }
                    for r in rows
                ]

            missing = server.vault.db.run_task(fetch_missing_prereqs)
            if missing:
                logger.warning(
                    "%d picture(s) excluded from likeness candidate pool "
                    "(embedding/parameter pipeline reported them as done but "
                    "left fields unset): %s",
                    len(missing),
                    missing,
                )
            # Get all unique pairs (a < b)
            pairs = []
            ids = sorted([pic.id for pic in pictures])
            for i, a in enumerate(ids):
                for b in ids[i + 1 :]:
                    pairs.append((a, b))
            logger.info(f"Queued {len(pairs)} likeness pairs for processing.")
            # Start the likeness worker

            def fetch_queue_remaining(session):
                return session.exec(
                    select(func.count()).select_from(PictureLikenessQueue)
                ).one()

            timeout = time.time() + 120
            remaining = server.vault.db.run_task(fetch_queue_remaining)
            while remaining and time.time() < timeout:
                time.sleep(0.5)
                remaining = server.vault.db.run_task(fetch_queue_remaining)
            assert not remaining, (
                f"Timed out waiting for likeness queue to drain. Remaining={remaining}"
            )
            # Check that all likeness results are present
            likeness_results = server.vault.db.run_task(
                lambda session: PictureLikeness.find(session)
            )
            result_pairs = set(
                (r.picture_id_a, r.picture_id_b) for r in likeness_results
            )
            if not likeness_results:
                logger.warning(
                    "No likeness results were produced; gating may have filtered all pairs."
                )
            for a, b in result_pairs:
                assert (a, b) in pairs, f"Unexpected likeness pair produced: ({a}, {b})"

            # Print table of likeness scores with descriptions
            pic_map = {pic.id: pic for pic in pictures}
            logger.info("\nLikeness Table:")
            logger.info(f"{'Desc A':<30} | {'Desc B':<30} | {'Likeness':<10}")
            logger.info("-" * 110)
            for r in likeness_results:
                pic_a = pic_map.get(r.picture_id_a)
                pic_b = pic_map.get(r.picture_id_b)
                desc_a = (pic_a.description or "") if pic_a else "?"
                desc_b = (pic_b.description or "") if pic_b else "?"
                logger.info(f"{desc_a:<30} | {desc_b:<30} | {r.likeness:<10.4f}")


def test_a_binned_picture_does_not_hold_back_the_likeness_stage(tmp_path):
    """A picture binned before its quality score is not pending parameter work.

    The quality stage leaves the Scrapheap alone and the parameter finder waits
    for a picture's quality, so such a picture never gets parameters. Counted as
    pending, it kept the likeness parameter row above zero, and
    MissingLikenessFinder, which builds no pairs while any parameter work is
    pending, never ran.
    """
    with Vault(image_root=str(tmp_path)) as vault:

        def add_picture(session, name, deleted):
            session.add(
                Picture(
                    file_path=name,
                    filename=name,
                    format="png",
                    width=64,
                    height=64,
                    deleted=deleted,
                )
            )
            session.commit()

        def pending():
            return vault.db.run_immediate_read_task(
                LikenessParameterUtils.count_pending_parameters
            )

        vault.db.run_task(add_picture, "binned.png", True)
        assert pending() == 0
        # A live picture still waiting for its quality score keeps the stage
        # pending.
        vault.db.run_task(add_picture, "live.png", False)
        assert pending() == 1


def test_a_held_picture_does_not_hold_back_the_likeness_stage(tmp_path):
    """A picture held as unreadable before its quality score is not pending
    parameter work: the quality stage skips held pictures, so the picture gets
    no parameters while the hold lasts."""
    with Vault(image_root=str(tmp_path)) as vault:
        _add_two_unlike_pictures(vault, tmp_path)
        held_path = tmp_path / "held.png"
        held_path.write_bytes(b"not an image")

        def add_held(session):
            picture = Picture(
                file_path="held.png",
                filename="held.png",
                format="png",
                width=64,
                height=64,
            )
            session.add(picture)
            session.commit()
            return picture.id

        held = vault.db.run_task(add_held)
        assert vault.db.unprocessable_images.mark_unprocessable(held, str(held_path))

        def remaining():
            progress = vault.get_worker_progress()
            return progress[TaskType.LIKENESS_PARAMETERS.value]["remaining"]

        assert remaining() == 0
        assert isinstance(MissingLikenessFinder(vault.db).find_task(), LikenessTask)

        # Held after its quality score, the picture is still parameter work:
        # the parameter stage does not read the hold.
        def add_quality(session):
            session.add(Quality(picture_id=held, sharpness=-1.0))
            session.commit()

        vault.db.run_task(add_quality)
        assert remaining() == 1


def _add_two_unlike_pictures(vault, image_root) -> list[int]:
    """Add two likeness candidates the sweep pairs with nothing: their
    perceptual hashes are opposite, so the phash filter drops the pair. Their
    files exist, so a full restore keeps them."""

    def seed(session):
        pictures = [
            Picture(
                file_path=name,
                filename=name,
                format="png",
                width=64,
                height=64,
                image_embedding=np.ones(8, dtype=np.float32).tobytes(),
                likeness_parameters=np.zeros(
                    len(LikenessParameter), dtype=np.float32
                ).tobytes(),
                perceptual_hash=phash,
                size_bin_index=0,
            )
            for name, phash in (("a.png", "0" * 16), ("b.png", "f" * 16))
        ]
        session.add_all(pictures)
        session.commit()
        return [picture.id for picture in pictures]

    for name in ("a.png", "b.png"):
        (image_root / name).touch()
    return vault.db.run_task(seed)


def test_a_sweep_that_finds_no_pair_lets_the_likeness_finder_rest(tmp_path):
    """No pairs also means "never swept", so a sweep that legitimately finds
    none must not be offered again on every planner turn: the empty tasks kept
    the planner at its minimum interval and one core busy for ever. A library
    that loses its pairs is still swept again."""
    with Vault(image_root=str(tmp_path)) as vault:
        a, b = _add_two_unlike_pictures(vault, tmp_path)
        finder = MissingLikenessFinder(vault.db)
        task = finder.find_task()
        assert isinstance(task, LikenessTask)
        assert task.run()["pairs_written"] == 0
        assert finder.find_task() is None

        def add_pair(session):
            session.add(
                PictureLikeness(
                    picture_id_a=a,
                    picture_id_b=b,
                    likeness=0.9,
                    metric="image_embedding",
                )
            )
            session.commit()

        def drop_pairs(session):
            session.exec(delete(PictureLikeness))
            session.commit()

        vault.db.run_task(add_pair)
        assert finder.find_task() is None
        vault.db.run_task(drop_pairs)
        assert isinstance(finder.find_task(), LikenessTask)


def test_a_late_copy_is_paired_with_its_original_among_unrelated_pictures(
    tmp_path,
):
    """A copy added after its original and dated a year later, with each
    quality value a little off, has an embedding and hash that pass the
    likeness filters, so the sweep pairs it with its original however many
    pictures lie between them in quality or date."""
    rng = np.random.default_rng(7)
    year = 365 * 24 * 3600.0

    def unit(vector):
        return (vector / np.linalg.norm(vector)).astype(np.float32)

    def picture(name, embedding, params, phash):
        return Picture(
            file_path=name,
            filename=name,
            format="png",
            width=64,
            height=64,
            image_embedding=embedding.tobytes(),
            likeness_parameters=params.astype(np.float32).tobytes(),
            perceptual_hash=phash,
            size_bin_index=0,
        )

    def unrelated(i):
        params = rng.random(len(LikenessParameter))
        params[LikenessParameter.DATE] = rng.random() * year
        return picture(
            f"other_{i}.png", unit(rng.normal(size=512)), params, rng.bytes(8).hex()
        )

    original_embedding = unit(rng.normal(size=512))
    original_params = rng.random(len(LikenessParameter))
    original_params[LikenessParameter.DATE] = 0.0
    original_hash = rng.bytes(8).hex()
    # Cosine about 0.95 to the original, three of 64 hash bits flipped.
    copy_embedding = unit(original_embedding + 0.33 * unit(rng.normal(size=512)))
    copy_params = original_params + 0.01
    copy_params[LikenessParameter.DATE] = year
    copy_hash = f"{int(original_hash, 16) ^ 0b111:016x}"

    def add(session, pictures):
        session.add_all(pictures)
        session.commit()
        PictureLikenessQueue.enqueue(session, [p.id for p in pictures])
        session.commit()
        return pictures[0].id

    with Vault(image_root=str(tmp_path), disable_background_workers=True) as vault:
        original = picture(
            "original.png", original_embedding, original_params, original_hash
        )
        others = [unrelated(i) for i in range(300)]
        original_id = vault.db.run_task(lambda s: add(s, [original, *others]))
        finder = MissingLikenessFinder(vault.db)
        assert finder.find_task().run()["pairs_written"] == 0
        assert finder.find_task() is None

        copy = picture("copy.png", copy_embedding, copy_params, copy_hash)
        copy_id = vault.db.run_task(lambda s: add(s, [copy]))
        finder.find_task().run()

        pairs = vault.db.run_task(
            lambda s: s.exec(
                select(PictureLikeness.picture_id_a, PictureLikeness.picture_id_b)
            ).all()
        )
        assert (original_id, copy_id) in [tuple(pair) for pair in pairs]


def test_a_picture_with_many_lookalikes_keeps_only_its_closest_pairs():
    """A queued picture that passes the likeness filters with more than TOP_K
    others yields only its TOP_K closest pairs, so the pairs a batch holds do
    not grow with the number of pictures that look alike."""
    helper = LikenessUtils(None)
    count = helper.TOP_K + 50
    rng = np.random.default_rng(11)
    noise = np.linspace(0.05, 0.3, count + 1)[:, None]
    embeddings = rng.normal(size=512) + noise * rng.normal(size=(count + 1, 512))
    emb_norm = embeddings / np.linalg.norm(embeddings, axis=1, keepdims=True)
    emb_norm = emb_norm.astype(np.float32)
    ids = np.arange(1, count + 2, dtype=np.int64)
    bulk = BulkCandidateArrays(
        ids=ids,
        param_matrix=np.zeros((count + 1, len(LikenessParameter)), np.float32),
        emb_norm=emb_norm,
        phash_vec=np.zeros(count + 1, np.uint64),
        id_to_idx={int(pid): row for row, pid in enumerate(ids)},
        read_at=datetime.now(timezone.utc),
    )

    pairs = helper.compute_bulk_likeness([1], bulk)

    assert len(pairs) == helper.TOP_K
    closest = ids[1:][np.argsort(-(emb_norm[1:] @ emb_norm[0]))][: helper.TOP_K]
    assert {pair.picture_id_b for pair in pairs} == set(closest.tolist())


def test_a_full_restore_lets_the_likeness_finder_sweep_again(tmp_path):
    """A full restore swaps the database under the running finder, and the
    restored library has no pairs. It is swept again even when the library had
    none before the restore either, and a restore in mid-sweep does not leave
    the finder offering empty tasks."""
    # Without workers, the restore starts no planner whose own likeness
    # finder could seed the queue for this one.
    with Vault(image_root=str(tmp_path), disable_background_workers=True) as vault:
        _add_two_unlike_pictures(vault, tmp_path)
        snapshot = vault.snapshot_service.create_snapshot("MANUAL")

        def restore():
            report = vault.restore_service.restore_full(snapshot.id)
            assert not report.errors, report.errors

        finder = MissingLikenessFinder(vault.db)
        assert finder.find_task().run()["pairs_written"] == 0
        assert finder.find_task() is None

        restore()
        assert isinstance(finder.find_task(), LikenessTask)

        # Restore again before that sweep has run.
        restore()
        task = finder.find_task()
        assert isinstance(task, LikenessTask)
        assert task.run()["pairs_written"] == 0
        assert finder.find_task() is None


def _add_look_alikes(vault, names) -> list[int]:
    """Add likeness candidates that all pair with one another: the same
    parameters, perceptual hash and embedding."""

    def seed(session):
        pictures = [
            Picture(
                file_path=name,
                filename=name,
                format="png",
                width=64,
                height=64,
                image_embedding=np.ones(8, dtype=np.float32).tobytes(),
                likeness_parameters=np.zeros(
                    len(LikenessParameter), dtype=np.float32
                ).tobytes(),
                perceptual_hash="0" * 16,
                size_bin_index=0,
            )
            for name in names
        ]
        session.add_all(pictures)
        session.commit()
        return [picture.id for picture in pictures]

    return vault.db.run_task(seed)


def _partners(vault, picture_id) -> set[int]:
    """The pictures stored in a likeness pair with ``picture_id``."""

    def read(session):
        pairs = session.exec(
            select(PictureLikeness.picture_id_a, PictureLikeness.picture_id_b)
        ).all()
        return {b if a == picture_id else a for a, b in pairs if picture_id in (a, b)}

    return vault.db.run_task(read)


def test_a_picture_ready_during_a_sweep_is_paired(tmp_path):
    """A sweep scores every batch against the candidates it read when it
    started. A look-alike that becomes ready after that read, while the sweep
    runs, is still paired with the pictures before it."""
    with Vault(image_root=str(tmp_path), disable_background_workers=True) as vault:
        first, second = _add_look_alikes(vault, ["a.png", "b.png"])
        finder = MissingLikenessFinder(vault.db)
        task = finder.find_task()
        assert isinstance(task, LikenessTask)

        # Its parameters land, which queues it, before the task runs.
        (late,) = _add_look_alikes(vault, ["c.png"])
        vault.db.run_task(LikenessParameterUtils.reset_likeness_for_pictures, [late])
        task.run()
        while (task := finder.find_task()) is not None:
            task.run()

        assert _partners(vault, late) == {first, second}


@pytest.mark.parametrize("step", ["compute_bulk_likeness", "write_results"])
def test_a_batch_cut_off_before_its_pairs_are_stored_is_compared_again(
    tmp_path, monkeypatch, step
):
    """A sweep can end inside a batch, when the app is killed or a write fails.
    The batch's pictures are compared after the next start, also in a library
    that already has pairs and so gets no new sweep of everything."""

    def fail(*_args):
        raise MemoryError("cut off")

    with Vault(image_root=str(tmp_path), disable_background_workers=True) as vault:
        first, second = _add_look_alikes(vault, ["a.png", "b.png"])
        finder = MissingLikenessFinder(vault.db)
        assert finder.find_task().run()["pairs_written"] == 1

        (late,) = _add_look_alikes(vault, ["c.png"])
        vault.db.run_task(LikenessParameterUtils.reset_likeness_for_pictures, [late])
        with monkeypatch.context() as cut_off:
            cut_off.setattr(LikenessUtils, step, fail)
            with pytest.raises(MemoryError):
                finder.find_task().run()

        finder = MissingLikenessFinder(vault.db)
        while (task := finder.find_task()) is not None:
            task.run()
        assert _partners(vault, late) == {first, second}


def test_a_picture_queued_again_while_its_batch_runs_stays_queued(
    tmp_path, monkeypatch
):
    """A picture whose embedding or parameters change while its batch is being
    compared is compared once more: the batch used the old values."""
    real = LikenessUtils.compute_bulk_likeness

    with Vault(image_root=str(tmp_path), disable_background_workers=True) as vault:
        first, _ = _add_look_alikes(vault, ["a.png", "b.png"])

        def compute(self, queued_ids, bulk):
            pairs = real(self, queued_ids, bulk)
            vault.db.run_task(
                LikenessParameterUtils.reset_likeness_for_pictures, [first]
            )
            return pairs

        finder = MissingLikenessFinder(vault.db)
        monkeypatch.setattr(LikenessUtils, "compute_bulk_likeness", compute)
        finder.find_task().run()

        queued = vault.db.run_task(
            lambda s: s.exec(select(PictureLikenessQueue.picture_id)).all()
        )
        assert queued == [first]


def test_a_picture_changed_during_a_sweep_is_compared_by_its_new_values(tmp_path):
    """A sweep reads the embeddings when it starts. A picture that gets a new
    embedding after that read, for example because it was rotated, is compared
    by the new one. The pictures that did not change still pair."""
    with Vault(image_root=str(tmp_path), disable_background_workers=True) as vault:
        first, second, changed = _add_look_alikes(vault, ["a.png", "b.png", "c.png"])
        finder = MissingLikenessFinder(vault.db)
        task = finder.find_task()

        def change(session):
            unlike = np.array([1, -1] * 4, dtype=np.float32)
            session.get(Picture, changed).image_embedding = unlike.tobytes()
            session.commit()
            PictureLikenessQueue.enqueue(session, [changed])
            session.commit()

        vault.db.run_task(change)
        task.run()
        while (task := finder.find_task()) is not None:
            task.run()

        assert _partners(vault, changed) == set()
        assert _partners(vault, first) == {second}


def test_write_blob_updates_skips_hard_deleted_pictures():
    """Regression: a likeness batch containing a picture hard-deleted mid-flight
    (e.g. scrapheap 'delete forever' racing a queued LikenessParametersTask)
    must skip the missing id and still persist the survivors, not raise
    StaleDataError and lose the whole batch."""
    from pixlstash.utils.likeness.likeness_parameter_utils import (
        LikenessParameterUtils,
    )

    with tempfile.TemporaryDirectory() as temp_dir:
        server_config_path = os.path.join(temp_dir, "server-config.json")
        with Server(server_config_path) as server:
            # Stop the background WorkPlanner BEFORE seeding: otherwise it finds
            # the freshly seeded rows and runs a QualityTask, whose
            # QualityUtils.update_quality deliberately resets
            # likeness_parameters/size_bin_index to NULL for every picture it
            # writes quality for. That clobbers the write under test and makes
            # the assertion below flaky. Seeding after the stop means no finder
            # ever sees these rows.
            server.vault._work_planner.stop()

            def _seed(session):
                # Seed pictures that look fully processed to the background
                # pipeline. The Server runs live finders, and a picture with
                # pending quality work gets a sentinel Quality written for its
                # unloadable file - and update_quality resets size_bin_index
                # as part of that, racing (and clobbering) the very column this
                # test asserts on. Pre-filling metadata, Quality, and likeness
                # columns keeps every finder idle so only write_blob_updates
                # touches the rows.
                rows = [
                    Picture(
                        file_path=f"lk_{i}.jpg",
                        filename=f"lk_{i}.jpg",
                        format="jpg",
                        width=64,
                        height=64,
                        likeness_parameters=b"\x00\x00\x00\x00",
                        size_bin_index=1,
                    )
                    for i in range(3)
                ]
                session.add_all(rows)
                session.commit()
                for r in rows:
                    session.refresh(r)
                    session.add(Quality(picture_id=r.id, sharpness=1.0))
                session.commit()
                return [r.id for r in rows]

            ids = server.vault.db.run_task(_seed)
            assert len(ids) == 3
            live_ids, deleted_id = ids[:2], ids[2]

            def _hard_delete(session):
                session.delete(session.get(Picture, deleted_id))
                session.commit()

            server.vault.db.run_task(_hard_delete)

            # The batch still carries the now-deleted id, as a task computed
            # before the delete would.
            updates = [
                {
                    "id": pid,
                    "likeness_parameters": b"\x00\x00\x00\x00",
                    "size_bin_index": 2,
                }
                for pid in ids
            ]

            # Must NOT raise even though one id no longer matches a live row.
            server.vault.db.run_task(
                lambda s: LikenessParameterUtils.write_blob_updates(s, updates)
            )

            # Survivors persisted; the deleted picture stays gone.
            written = server.vault.db.run_task(
                lambda s: {pid: s.get(Picture, pid).size_bin_index for pid in live_ids}
            )
            assert written == {pid: 2 for pid in live_ids}, written
            assert (
                server.vault.db.run_task(lambda s: s.get(Picture, deleted_id)) is None
            )

            # The task's next write queues the same ids for new likeness pairs.
            server.vault.db.run_task(
                LikenessParameterUtils.reset_likeness_for_pictures, ids
            )
            queued = server.vault.db.run_task(
                lambda s: set(s.exec(select(PictureLikenessQueue.picture_id)).all())
            )
            assert queued == set(live_ids)


def test_a_picture_deleted_for_good_mid_sweep_leaves_the_other_pairs(tmp_path):
    """A sweep scores every batch against the candidates it read when it
    started. A candidate deleted for good after that read has no pairs left to
    write, and the queued pictures are still paired with the others."""
    with Vault(image_root=str(tmp_path), disable_background_workers=True) as vault:

        def add_look_alike(session, name):
            picture = Picture(
                file_path=name,
                filename=name,
                format="png",
                width=64,
                height=64,
                image_embedding=np.ones(8, dtype=np.float32).tobytes(),
                likeness_parameters=np.zeros(
                    len(LikenessParameter), dtype=np.float32
                ).tobytes(),
                perceptual_hash="0" * 16,
                size_bin_index=0,
            )
            session.add(picture)
            session.commit()
            return picture.id

        def bin_picture(session, picture_id):
            session.get(Picture, picture_id).deleted = True
            session.commit()

        def partners(session, picture_id):
            pairs = session.exec(
                select(PictureLikeness.picture_id_a, PictureLikeness.picture_id_b)
            ).all()
            return {
                b if a == picture_id else a for a, b in pairs if picture_id in (a, b)
            }

        first, second, gone = (
            vault.db.run_task(add_look_alike, name)
            for name in ("a.png", "b.png", "c.png")
        )
        finder = MissingLikenessFinder(vault.db)
        while (task := finder.find_task()) is not None:
            task.run()

        # A new look-alike's parameters land, which queues it, and the next
        # sweep reads the candidates before the Scrapheap is emptied.
        new = vault.db.run_task(add_look_alike, "d.png")
        vault.db.run_task(LikenessParameterUtils.reset_likeness_for_pictures, [new])
        task = finder.find_task()
        assert isinstance(task, LikenessTask)
        vault.db.run_task(bin_picture, gone)
        purge_scrapheap_pictures(vault, [gone], include_protected=False)

        task.run()
        while (task := finder.find_task()) is not None:
            task.run()

        assert vault.db.run_task(partners, new) == {first, second}
