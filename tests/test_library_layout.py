"""The library layout: where a picture belongs, whether it still does, and the
engine that acts on the answer (v1.11 Phases 4a and 4b).

The first half is pure functions, so every case is a dict of names and a folder
path. The second half puts files on a disk and a session over them - still no
``Server``, because the engine takes a session and a root and nothing else.
"""

import json
import os
import time
import unicodedata
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from sqlmodel import Session, SQLModel, create_engine, select

from pixlstash.db_models import (
    Character,
    Face,
    Picture,
    PictureProjectMember,
    PictureSet,
    PictureSetMember,
    Project,
    Tag,
    TagPrediction,
)
from pixlstash.db_models.external_move_review import ExternalMoveReview
from pixlstash.db_models.library_settings import LibrarySettings
from pixlstash.db_models import DeletedFileLog
from pixlstash.db_models.picture_move import PictureMove
from pixlstash.db_models.reference_folder import ReferenceFolder
from pixlstash.routes.library_layout import _MIGRATION_BATCH_ID_RE
from pixlstash.services import layout_migration_service as migration
from pixlstash.services import layout_move_service as engine
from pixlstash.services import move_reconciliation_service as reconciliation
from pixlstash.services import picture_changes_service as changes
from pixlstash.db_models.operation import Operation
from pixlstash.services.operation_log_service import (
    FACET_LOCATION,
    FACET_SCORE,
    apply_state_in_session,
    capture_state_in_session,
    record_operation_in_session,
    redo_in_session,
    undo_in_session,
)
from pixlstash.utils.caption_file_utils import xmp_sidecars
from pixlstash.utils.image_processing.image_utils import (
    ORIENTED_CACHE_SUFFIX,
    WATERMARK_CACHE_SUFFIX,
    ImageUtils,
)
from pixlstash.utils.library_layout import (
    DEFAULT_LAYOUT,
    Facet,
    Layout,
    MoveOutcome,
    folder_name,
    format_layout,
    is_true,
    match_destination,
    migrate_destination,
    parse_layout,
    read_named_components,
    reconcile_move,
    relocate,
    render,
)
from pixlstash.utils.unprocessable_image_registry import UnprocessableImageRegistry

# The library the cases below are judged against: two projects, two people, one
# set. Names, not rows - the model never sees the database.
KNOWN = {
    Facet.PROJECT: ["2024 Shoots", "Client Nordvik"],
    Facet.PERSON: ["Mira", "Aled"],
    Facet.SET: ["mira-lora-v3"],
}


def facets(*, projects=(), people=(), sets=(), tags=()):
    """Build the per-facet names of one picture."""
    return {
        Facet.PROJECT: list(projects),
        Facet.PERSON: list(people),
        Facet.SET: list(sets),
        Facet.TAG: list(tags),
    }


# --- The case that makes the release safe, tested first ---------------------


@pytest.mark.parametrize(
    "folder",
    [
        "",  # a flat library, everything at the root
        "_unsorted",  # a folder of the owner's own
        "Holiday/best",  # two of them
        "Mira and Aled",  # nearly a person's name, but not one
        "Holiday/2024 Shoots",  # a project name, but not where the layout looks
    ],
)
def test_a_path_the_layout_cannot_read_is_never_false(folder):
    """A path that does not parse can never be false, whatever the picture is.

    This is what makes a hand-placed file a permanent override and what means
    an existing flat library needs no migration.
    """
    picture = facets(projects=["Client Nordvik"], people=["Aled"])
    assert is_true(folder, picture, DEFAULT_LAYOUT, KNOWN) is True


def test_an_unreadable_path_stays_true_even_with_nothing_to_file_it_by():
    assert is_true("_unsorted", facets(), DEFAULT_LAYOUT, KNOWN) is True


@pytest.mark.parametrize(
    "folder",
    ["2024 Shoots/../Mira", "./2024 Shoots/Mira", "2024 Shoots/Mira/..", ".."],
)
def test_an_unnormalised_path_is_refused_whole_rather_than_tidied_up(folder):
    """Dropping the ``..`` would fabricate a level the path does not have.

    ``2024 Shoots/../Mira`` is a picture in ``Mira`` and nothing else; reading a
    project level out of it would return false - a move - for a picture that
    never left one.
    """
    picture = facets(projects=["Client Nordvik"], people=["Mira"])
    assert is_true(folder, picture, DEFAULT_LAYOUT, KNOWN) is True
    # The same path without the traversal is read, and is false.
    assert is_true("2024 Shoots/Mira", picture, DEFAULT_LAYOUT, KNOWN) is False


# --- render -----------------------------------------------------------------


def test_render_fills_both_segments():
    picture = facets(projects=["2024 Shoots"], people=["Mira"])
    assert render(picture, DEFAULT_LAYOUT) == "2024 Shoots/Mira"


def test_an_unfilled_segment_becomes_global_only_when_a_later_one_is_filled():
    """The set picture gets a Global project level; the project picture does not.

    Both directions matter. Writing the placeholder is what puts every person
    and set folder at one depth and gives an unprojected picture a folder to
    move out of; dropping the trailing one is what keeps a project with no
    person as ``2024 Shoots`` rather than ``2024 Shoots/Global``.
    """
    assert (
        render(facets(sets=["mira-lora-v3"]), DEFAULT_LAYOUT) == "Global/mira-lora-v3"
    )
    assert render(facets(projects=["2024 Shoots"]), DEFAULT_LAYOUT) == "2024 Shoots"


def test_a_picture_nothing_files_is_unfiled_rather_than_global():
    """The unfiled sweep stays an opt-in: Global must not swallow its case."""
    assert render(facets(), DEFAULT_LAYOUT) == DEFAULT_LAYOUT.unfiled
    assert migrate_destination("2024", facets(), DEFAULT_LAYOUT) is None


def test_global_stops_being_true_when_a_project_arrives():
    """The whole reason Global is in the layout's language rather than decoration."""
    vocab = {Facet.PROJECT: ["Client · Nordvik"], Facet.PERSON: ["Mira"]}
    mira = {Facet.PERSON: ["Mira"]}
    assert is_true("Global/Mira", mira, LAYOUT, vocab)
    assert relocate("Global/Mira", mira, LAYOUT, vocab) is None

    projected = {Facet.PROJECT: ["Client · Nordvik"], Facet.PERSON: ["Mira"]}
    assert not is_true("Global/Mira", projected, LAYOUT, vocab)
    assert relocate("Global/Mira", projected, LAYOUT, vocab) == "Client · Nordvik/Mira"
    # The owner's own tail below the layout travels, as it does for any move.
    assert (
        relocate("Global/Mira/2026-08", projected, LAYOUT, vocab)
        == "Client · Nordvik/Mira/2026-08"
    )


def test_an_existing_person_folder_at_the_old_depth_still_reads_true():
    """No churn for a library laid out before Global existed."""
    mira = {Facet.PERSON: ["Mira"]}
    vocab = {Facet.PROJECT: ["Client · Nordvik"], Facet.PERSON: ["Mira"]}
    assert is_true("Mira", mira, LAYOUT, vocab)
    assert relocate("Mira", mira, LAYOUT, vocab) is None


def test_moving_a_picture_into_global_takes_its_project_off():
    """The mirror of render: Global reads as "no project", not as off-layout."""
    vocab = {Facet.PROJECT: ["Client · Nordvik"], Facet.PERSON: ["Mira"]}
    held = {Facet.PROJECT: ["Client · Nordvik"], Facet.PERSON: ["Mira"]}
    moved = reconcile_move("Client · Nordvik/Mira", "Global/Mira", held, LAYOUT, vocab)
    assert moved.outcome is MoveOutcome.UNAMBIGUOUS
    assert moved.removals == ((Facet.PROJECT, "Client · Nordvik"),)
    assert moved.additions == ()

    # And back out of it, which is an addition and nothing else.
    back = reconcile_move(
        "Global/Mira", "Client · Nordvik/Mira", {Facet.PERSON: ["Mira"]}, LAYOUT, vocab
    )
    assert back.outcome is MoveOutcome.UNAMBIGUOUS
    assert back.additions == ((Facet.PROJECT, "Client · Nordvik"),)
    assert back.removals == ()


def test_the_first_facet_that_applies_wins_within_a_segment():
    picture = facets(projects=["2024 Shoots"], people=["Mira"], sets=["mira-lora-v3"])
    assert render(picture, DEFAULT_LAYOUT) == "2024 Shoots/Mira"


def test_the_first_value_of_a_facet_wins():
    picture = facets(projects=["2024 Shoots", "Client Nordvik"])
    assert render(picture, DEFAULT_LAYOUT) == "2024 Shoots"


def test_a_picture_with_nothing_to_file_it_by_goes_to_the_unfiled_folder():
    """Never the library root: that is where an unmigrated flat library lives."""
    assert render(facets(), DEFAULT_LAYOUT) == DEFAULT_LAYOUT.unfiled


def test_render_never_escapes_the_library_root():
    """A name is one folder level however many separators the owner typed."""
    picture = facets(projects=["../../etc"], people=["Mira/2024"])
    assert render(picture, DEFAULT_LAYOUT).split("/") == [".._.._etc", "Mira_2024"]


def test_an_unfiled_folder_that_could_escape_the_root_is_refused():
    """``unfiled`` reaches ``render``'s output verbatim, so it is validated once."""
    for bad in ["../../etc", "/etc/passwd", "Generations/_Inbox", ""]:
        with pytest.raises(ValueError):
            Layout(segments=DEFAULT_LAYOUT.segments, unfiled=bad)


def test_a_bare_string_where_a_list_of_names_belongs_is_refused():
    """``str`` is a ``Sequence[str]``, so this would silently render ``M/``."""
    with pytest.raises(TypeError):
        render({Facet.PROJECT: "Mira"}, DEFAULT_LAYOUT)


# --- is_true: the case table from DECISIONS.md ------------------------------


def test_import_moves_nothing_because_the_path_is_where_the_assignment_came_from():
    picture = facets(projects=["2024 Shoots"], people=["Mira"])
    assert is_true(render(picture, DEFAULT_LAYOUT), picture, DEFAULT_LAYOUT, KNOWN)


def test_adding_a_second_project_leaves_the_folder_true():
    """It is still in the first one, whichever ``render`` would pick today."""
    picture = facets(projects=["Client Nordvik", "2024 Shoots"], people=["Mira"])
    assert is_true("2024 Shoots/Mira", picture, DEFAULT_LAYOUT, KNOWN) is True


def test_removing_the_project_the_folder_is_named_after_makes_it_false():
    picture = facets(projects=["Client Nordvik"], people=["Mira"])
    assert is_true("2024 Shoots/Mira", picture, DEFAULT_LAYOUT, KNOWN) is False


def test_swapping_the_person_the_folder_is_named_after_makes_it_false():
    picture = facets(projects=["2024 Shoots"], people=["Aled"])
    assert is_true("2024 Shoots/Mira", picture, DEFAULT_LAYOUT, KNOWN) is False


def test_a_folder_of_the_owners_own_below_the_layout_is_not_judged():
    """``2024 Shoots / Mira / 2026-08`` is still a Mira picture in that project."""
    picture = facets(projects=["2024 Shoots"], people=["Mira"])
    assert is_true("2024 Shoots/Mira/2026-08", picture, DEFAULT_LAYOUT, KNOWN) is True


def test_a_component_below_the_last_segment_is_not_judged_even_when_known():
    """The layout has run out of segments, so ``Aled`` here is the owner's own."""
    picture = facets(projects=["2024 Shoots"], people=["Mira"])
    assert is_true("2024 Shoots/Mira/Aled", picture, DEFAULT_LAYOUT, KNOWN) is True


def test_a_skipped_segment_stays_skipped_when_the_picture_gains_one():
    """Nothing is re-derived: gaining a project does not move the set picture."""
    picture = facets(projects=["2024 Shoots"], sets=["mira-lora-v3"])
    assert is_true("mira-lora-v3", picture, DEFAULT_LAYOUT, KNOWN) is True


def test_a_deeper_segment_is_judged_even_when_an_earlier_one_was_skipped():
    picture = facets(sets=["mira-lora-v3"], people=["Aled"])
    assert is_true("Mira", picture, DEFAULT_LAYOUT, KNOWN) is False


def test_where_a_component_can_be_read_two_ways_a_true_reading_wins():
    """A name that is both a project and a person errs towards leaving it alone."""
    known = {Facet.PROJECT: ["Mira"], Facet.PERSON: ["Mira"], Facet.SET: []}
    assert is_true("Mira", facets(people=["Mira"]), DEFAULT_LAYOUT, known) is True


def test_a_name_the_library_no_longer_knows_freezes_its_folder():
    """Delete the entity and its name leaves the layout's language."""
    picture = facets(people=["Mira"])
    without_the_project = {**KNOWN, Facet.PROJECT: ["Client Nordvik"]}
    assert is_true("2024 Shoots/Mira", picture, DEFAULT_LAYOUT, KNOWN) is False
    assert is_true("2024 Shoots/Mira", picture, DEFAULT_LAYOUT, without_the_project)


# --- is_true: the unfiled folder --------------------------------------------


def test_the_unfiled_folder_stops_being_true_the_moment_something_files_it():
    unfiled = DEFAULT_LAYOUT.unfiled
    assert is_true(unfiled, facets(), DEFAULT_LAYOUT, KNOWN) is True
    assert is_true(unfiled, facets(people=["Mira"]), DEFAULT_LAYOUT, KNOWN) is False


def test_a_tree_below_a_folder_that_happens_to_be_named_like_the_unfiled_one():
    """The owner's own folders keep the override even under that name."""
    picture = facets(people=["Mira"])
    folder = f"{DEFAULT_LAYOUT.unfiled}/2019/holiday"
    assert is_true(folder, picture, DEFAULT_LAYOUT, KNOWN) is True


# --- folder names -----------------------------------------------------------


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Client Nordvik", "Client Nordvik"),
        ("Mira/2024", "Mira_2024"),
        ("back\\slash", "back_slash"),
        ("colon:name", "colon_name"),
        ("bell\x07name", "bell_name"),
        ("del\x7fname", "del_name"),
        ("trailing dot.", "trailing dot"),
        ("  padded  ", "padded"),
        ("..", "_unnamed"),
        ("///", "___"),
        ("", "_unnamed"),
        ("CON", "_CON"),
        ("com4.raw", "_com4.raw"),
        ("Connor", "Connor"),
    ],
)
def test_folder_name(name, expected):
    assert folder_name(name) == expected


def test_matching_ignores_case_and_unicode_form():
    """Windows and macOS are case-insensitive, and macOS decomposes accents.

    Asserted on a folder that must come out **false**: a decomposed name that
    simply failed to match would read as an unparseable path and pass either
    way, which is no test of the normalisation at all.
    """
    composed = unicodedata.normalize("NFC", "Renée")
    decomposed = unicodedata.normalize("NFD", composed)
    assert composed != decomposed
    known = {Facet.PERSON: [composed, "Aled"]}
    layout = Layout(segments=((Facet.PERSON,),))
    assert is_true(decomposed.upper(), facets(people=[composed]), layout, known) is True
    assert is_true(decomposed.upper(), facets(people=["Aled"]), layout, known) is False


def test_windows_separators_are_read_as_folder_levels():
    picture = facets(projects=["Client Nordvik"], people=["Mira"])
    assert is_true("2024 Shoots\\Mira", picture, DEFAULT_LAYOUT, KNOWN) is False


# --- the layout itself ------------------------------------------------------


def test_the_new_library_default_is_project_then_person_or_set():
    assert DEFAULT_LAYOUT.segments == ((Facet.PROJECT,), (Facet.PERSON, Facet.SET))
    assert DEFAULT_LAYOUT.unfiled == "Unassigned"


# ===========================================================================
# v1.11 Phase 4b - the move engine
#
# The rule under test is the same sentence, now with files on a disk behind it:
# **a picture moves only when its folder stops being true.** Almost every
# assertion below is therefore a *negative* one - nothing moved - because that
# is what the release promises. The positives are the two the design bundle's
# table calls moves: removing the project a picture's folder is named after,
# and swapping one for another.
#
# Still no ``Server``. The engine takes a session and a root, so a temp folder
# and a file-backed SQLite engine exercise the whole of it, undo included, at a
# fraction of the cost of standing an environment up - and this module's own
# environment already gives the pure half everything it needs.
# ===========================================================================

LAYOUT = DEFAULT_LAYOUT
VOCAB = {
    Facet.PROJECT: ["2024 Shoots", "Client · Nordvik"],
    Facet.PERSON: ["Mira"],
    Facet.SET: ["mira-lora-v3"],
}


# ---------------------------------------------------------------------------
# The rule, as a pure function
# ---------------------------------------------------------------------------


def test_a_still_true_folder_never_moves():
    """The headline negative: a second project is not a reason to move."""
    facets = {
        Facet.PROJECT: ["2024 Shoots", "Client · Nordvik"],
        Facet.PERSON: ["Mira"],
    }
    assert relocate("2024 Shoots/Mira", facets, LAYOUT, VOCAB) is None


def test_removing_the_project_the_folder_names_moves_it():
    facets = {Facet.PROJECT: ["Client · Nordvik"], Facet.PERSON: ["Mira"]}
    assert (
        relocate("2024 Shoots/Mira", facets, LAYOUT, VOCAB) == "Client · Nordvik/Mira"
    )


def test_a_move_carries_the_owners_own_subfolders_across():
    """The artboard's own example: ``2026-08`` is nobody's business but theirs."""
    facets = {Facet.PROJECT: ["Client · Nordvik"], Facet.PERSON: ["Mira"]}
    assert (
        relocate("2024 Shoots/Mira/2026-08", facets, LAYOUT, VOCAB)
        == "Client · Nordvik/Mira/2026-08"
    )


def test_an_off_layout_folder_is_a_permanent_override():
    facets = {Facet.PROJECT: ["Client · Nordvik"]}
    assert relocate("Holiday/2024 Shoots", facets, LAYOUT, VOCAB) is None
    assert relocate("", facets, LAYOUT, VOCAB) is None


def test_the_unfiled_folder_empties_itself_when_something_files_the_picture():
    assert relocate("Unassigned", {}, LAYOUT, VOCAB) is None
    assert (
        relocate("Unassigned", {Facet.PERSON: ["Mira"]}, LAYOUT, VOCAB) == "Global/Mira"
    )


def test_losing_every_assignment_files_the_picture_as_unfiled():
    assert relocate("2024 Shoots", {}, LAYOUT, VOCAB) == "Unassigned"


def test_drift_is_offered_but_never_a_move():
    """Still true where it is, and not where ``render`` would put it."""
    facets = {
        Facet.PROJECT: ["Client · Nordvik", "2024 Shoots"],
        Facet.PERSON: ["Mira"],
    }
    assert relocate("2024 Shoots/Mira/2026-08", facets, LAYOUT, VOCAB) is None
    assert (
        match_destination("2024 Shoots/Mira/2026-08", facets, LAYOUT, VOCAB)
        == "Client · Nordvik/Mira/2026-08"
    )


def test_drift_is_not_offered_on_the_owners_own_folder():
    facets = {Facet.PROJECT: ["2024 Shoots"]}
    assert match_destination("Holiday", facets, LAYOUT, VOCAB) is None


def test_drift_is_not_offered_where_the_folder_is_already_right():
    facets = {Facet.PROJECT: ["2024 Shoots"], Facet.PERSON: ["Mira"]}
    assert match_destination("2024 Shoots/Mira", facets, LAYOUT, VOCAB) is None


# ---------------------------------------------------------------------------
# Serialisation
# ---------------------------------------------------------------------------


def test_layout_round_trips_through_its_stored_form():
    assert format_layout(DEFAULT_LAYOUT) == "project/person,set"
    assert parse_layout("project/person,set") == DEFAULT_LAYOUT


def test_no_layout_is_spelled_none_and_empty_string_alike():
    assert parse_layout(None) is None
    assert parse_layout("") is None


def test_an_unknown_facet_is_refused_rather_than_dropped():
    with pytest.raises(ValueError, match="not a layout facet"):
        parse_layout("project/mood")


def test_an_unsafe_unfiled_name_is_refused():
    with pytest.raises(ValueError):
        parse_layout("project", "../escape")


# ---------------------------------------------------------------------------
# reconcile_move - the mirror, for moves made outside PixlStash (v1.11 Phase 5)
# ---------------------------------------------------------------------------


def test_read_named_components_stops_at_the_first_unknown():
    assert read_named_components(["2024 Shoots", "random"], DEFAULT_LAYOUT, KNOWN) == [
        (Facet.PROJECT, "2024 Shoots")
    ]


def test_read_named_components_is_empty_for_the_owners_own_folder():
    assert read_named_components(["_unsorted"], DEFAULT_LAYOUT, KNOWN) == []


def test_read_named_components_refuses_to_guess_a_folder_name_collision():
    """Two entities that render to the same folder are unreadable, not a coin flip.

    ``folder_name`` is documented many-to-one (``Client: Nordvik`` and
    ``Client_ Nordvik`` both become ``Client_ Nordvik``). Silently picking
    whichever the vocabulary happened to list last would add a picture to a
    different project than the one whose folder it is actually in.
    """
    known = {
        Facet.PROJECT: ["Client: Nordvik", "Client_ Nordvik"],
        Facet.PERSON: [],
        Facet.SET: [],
    }
    assert read_named_components(["Client_ Nordvik"], DEFAULT_LAYOUT, known) == []


def test_a_folder_name_collision_is_off_layout_not_a_guess():
    known = {
        Facet.PROJECT: ["Client: Nordvik", "Client_ Nordvik"],
        Facet.PERSON: [],
        Facet.SET: [],
    }
    picture = facets(projects=["Client: Nordvik"])
    reconciled = reconcile_move(
        "Client: Nordvik", "Client_ Nordvik", picture, DEFAULT_LAYOUT, known
    )
    assert reconciled.outcome == MoveOutcome.OFF_LAYOUT
    assert reconciled.removals == ()
    assert reconciled.additions == ()


def test_a_third_colliding_name_does_not_undo_the_ambiguity_a_second_one_raised():
    """The collision flag is sticky: A, B, C sharing a key must not resolve to C."""
    # ":" and "|" are both in the unsafe-character class, so all three fold to
    # the same folder name "Client_ Nordvik" (space preserved, punctuation
    # replaced).
    known = {
        Facet.PROJECT: ["Client: Nordvik", "Client_ Nordvik", "Client| Nordvik"],
        Facet.PERSON: [],
        Facet.SET: [],
    }
    assert read_named_components(["Client_ Nordvik"], DEFAULT_LAYOUT, known) == []


def test_a_name_appearing_twice_identically_is_not_a_collision():
    known = {
        Facet.PROJECT: ["2024 Shoots", "2024 Shoots"],
        Facet.PERSON: [],
        Facet.SET: [],
    }
    assert read_named_components(["2024 Shoots"], DEFAULT_LAYOUT, known) == [
        (Facet.PROJECT, "2024 Shoots")
    ]


def test_a_project_swap_is_unambiguous_when_the_picture_had_exactly_one():
    picture = facets(projects=["2024 Shoots"])
    reconciled = reconcile_move(
        "2024 Shoots", "Client Nordvik", picture, DEFAULT_LAYOUT, KNOWN
    )
    assert reconciled.outcome == MoveOutcome.UNAMBIGUOUS
    assert reconciled.removals == ((Facet.PROJECT, "2024 Shoots"),)
    assert reconciled.additions == ((Facet.PROJECT, "Client Nordvik"),)


def test_leaving_a_shared_project_folder_is_ambiguous():
    """A folder holds a picture once; a project can share it (DECISIONS.md)."""
    picture = facets(projects=["2024 Shoots", "Client Nordvik"])
    reconciled = reconcile_move(
        "2024 Shoots", "Client Nordvik", picture, DEFAULT_LAYOUT, KNOWN
    )
    assert reconciled.outcome == MoveOutcome.AMBIGUOUS
    assert reconciled.removals == ((Facet.PROJECT, "2024 Shoots"),)
    # Already a member of "Client Nordvik" - nothing new to add.
    assert reconciled.additions == ()


def test_gaining_a_person_the_picture_never_had_is_unambiguous():
    """An addition is never ambiguous: it cannot make any folder untrue."""
    picture = facets(projects=["2024 Shoots"])
    reconciled = reconcile_move(
        "2024 Shoots", "2024 Shoots/Mira", picture, DEFAULT_LAYOUT, KNOWN
    )
    assert reconciled.outcome == MoveOutcome.UNAMBIGUOUS
    assert reconciled.removals == ()
    assert reconciled.additions == ((Facet.PERSON, "Mira"),)


def test_a_folder_naming_nothing_known_is_off_layout_and_touches_nothing():
    picture = facets(projects=["2024 Shoots"])
    reconciled = reconcile_move(
        "2024 Shoots", "_unsorted", picture, DEFAULT_LAYOUT, KNOWN
    )
    assert reconciled.outcome == MoveOutcome.OFF_LAYOUT
    assert reconciled.removals == ()
    assert reconciled.additions == ()


def test_landing_at_the_root_is_off_layout():
    picture = facets(projects=["2024 Shoots"])
    reconciled = reconcile_move("2024 Shoots", "", picture, DEFAULT_LAYOUT, KNOWN)
    assert reconciled.outcome == MoveOutcome.OFF_LAYOUT


def test_only_the_owners_own_subfolder_changing_reconciles_to_nothing():
    picture = facets(projects=["2024 Shoots"], people=["Mira"])
    reconciled = reconcile_move(
        "2024 Shoots/Mira/2026-08",
        "2024 Shoots/Mira/2026-09",
        picture,
        DEFAULT_LAYOUT,
        KNOWN,
    )
    assert reconciled.outcome == MoveOutcome.NONE
    assert reconciled.removals == ()
    assert reconciled.additions == ()


def test_arriving_at_the_unfiled_folder_is_a_deliberate_unambiguous_removal():
    picture = facets(projects=["2024 Shoots"])
    reconciled = reconcile_move(
        "2024 Shoots", DEFAULT_LAYOUT.unfiled, picture, DEFAULT_LAYOUT, KNOWN
    )
    assert reconciled.outcome == MoveOutcome.UNAMBIGUOUS
    assert reconciled.removals == ((Facet.PROJECT, "2024 Shoots"),)
    assert reconciled.additions == ()


def test_a_cross_facet_swap_within_one_segment_reconciles_both_sides():
    """Person and Set share a segment; a folder can name either."""
    picture = facets(sets=["mira-lora-v3"])
    reconciled = reconcile_move("mira-lora-v3", "Mira", picture, DEFAULT_LAYOUT, KNOWN)
    assert reconciled.outcome == MoveOutcome.UNAMBIGUOUS
    assert reconciled.removals == ((Facet.SET, "mira-lora-v3"),)
    assert reconciled.additions == ((Facet.PERSON, "Mira"),)


# ---------------------------------------------------------------------------
# The engine, against a real folder tree
# ---------------------------------------------------------------------------


def _require_symlinks(tmp_path, *, directory: bool):
    """Skip unless this host can actually create the kind of link the case needs.

    The house pattern (`tests/test_views_links.py`): probe rather than test
    `os.name`, so the case still runs on a Windows host with Developer Mode or
    admin rights, and skips with the real `OSError` on one without. Both hazards
    below need a link to *exist* to be reachable at all, so a host that cannot
    make one is not exposed to them - failing there would report a platform
    limitation as a bug in the engine.
    """
    probe = tmp_path / "symlink-probe"
    try:
        os.symlink(
            str(tmp_path if directory else __file__),
            str(probe),
            target_is_directory=directory,
        )
    except OSError as exc:
        kind = "directory" if directory else "file"
        pytest.skip(f"this host cannot create a {kind} symlink: {exc}")
    os.remove(probe)


@pytest.fixture
def library(tmp_path):
    """A library root with a layout, one project, one person, and one picture.

    The picture is at ``2024 Shoots/Mira/2026-08/0412.png`` - the design
    bundle's own example, so the tail-preservation assertions are the drawn
    case rather than an invented one.
    """
    root = tmp_path / "Generations"
    # ``as_posix`` so the URL carries forward slashes on Windows too: a raw
    # ``C:\\...\\vault.db`` inside a ``sqlite:///`` URL is a backslash escape
    # sequence waiting to be read as one.
    engine_ = create_engine(f"sqlite:///{(tmp_path / 'vault.db').as_posix()}")
    SQLModel.metadata.create_all(engine_)
    try:
        with Session(engine_) as session:
            session.add(LibrarySettings(layout=format_layout(DEFAULT_LAYOUT)))
            project = Project(name="2024 Shoots")
            other = Project(name="Client · Nordvik")
            person = Character(name="Mira")
            session.add_all([project, other, person])
            session.commit()

            folder = root / "2024 Shoots" / "Mira" / "2026-08"
            folder.mkdir(parents=True)
            (folder / "0412.png").write_bytes(b"pixels")

            picture = Picture(
                file_path="2024 Shoots/Mira/2026-08/0412.png",
                original_file_name="0412.png",
                project_id=project.id,
            )
            session.add(picture)
            session.commit()
            session.add(
                PictureProjectMember(picture_id=picture.id, project_id=project.id)
            )
            session.add(Face(picture_id=picture.id, character_id=person.id))
            session.commit()
            yield {
                "session": session,
                "root": str(root),
                "picture_id": picture.id,
                "project_id": project.id,
                "other_project_id": other.id,
                "person_id": person.id,
            }

    finally:
        # Windows will not delete a file another handle still has open, and
        # ``tmp_path`` cleanup is what would hit it. Disposing the pool is also
        # the rule this repo learned the hard way: anything that used to die
        # with a per-test engine leaks once the engine outlives the test body.
        engine_.dispose()


def _swap_project(library):
    """Take the picture out of the project its folder is named after."""
    session = library["session"]
    # Scoped to this picture. An unfiltered delete works today only because the
    # fixture has one membership row, and would quietly remove another
    # picture's the moment the fixture grew - which is how a test starts passing
    # for the wrong reason.
    for member in session.exec(
        select(PictureProjectMember).where(
            PictureProjectMember.picture_id == library["picture_id"]
        )
    ).all():
        session.delete(member)
    session.add(
        PictureProjectMember(
            picture_id=library["picture_id"], project_id=library["other_project_id"]
        )
    )
    picture = session.get(Picture, library["picture_id"])
    picture.project_id = library["other_project_id"]
    session.add(picture)
    session.commit()


def test_adding_a_second_project_plans_nothing(library):
    session = library["session"]
    session.add(
        PictureProjectMember(
            picture_id=library["picture_id"], project_id=library["other_project_id"]
        )
    )
    session.commit()
    plan, skipped = engine.plan_moves(session, [library["picture_id"]], library["root"])
    assert plan == []
    assert skipped == []


def test_a_library_with_no_layout_plans_nothing(library):
    session = library["session"]
    settings = session.exec(select(LibrarySettings)).first()
    settings.layout = None
    session.add(settings)
    session.commit()
    _swap_project(library)
    assert engine.plan_moves(session, [library["picture_id"]], library["root"]) == (
        [],
        [],
    )


def test_swapping_the_project_moves_the_file_and_keeps_the_owners_subfolder(library):
    session, root = library["session"], library["root"]
    _swap_project(library)

    plan, skipped = engine.plan_moves(session, [library["picture_id"]], root)
    assert skipped == []
    assert len(plan) == 1, "counted before it happens"

    moved = engine.apply_moves(session, plan, image_root=root)
    session.commit()
    assert moved == [library["picture_id"]]

    destination = os.path.join(root, "Client · Nordvik", "Mira", "2026-08", "0412.png")
    assert os.path.isfile(destination)
    assert not os.path.exists(
        os.path.join(root, "2024 Shoots", "Mira", "2026-08", "0412.png")
    )
    picture = session.get(Picture, library["picture_id"])
    assert picture.file_path == "Client · Nordvik/Mira/2026-08/0412.png"
    # The stored form is ``/``-separated on every platform. This one only bites
    # on Windows, which is why the file is on the OS-sensitive list: everything
    # that reads a library picture's path - the thumbnail sibling, the layout's
    # own component split, the grid's URL - assumes forward slashes, and
    # ``os.path.relpath`` hands back backslashes there.
    assert "\\" not in picture.file_path


def test_the_thumbnail_follows_the_file(library):
    """A library picture's thumbnail is keyed by its RELATIVE stored path, and
    the mover has to hand ``get_thumbnail_path`` exactly that form: the name is
    a hash of the string. Handing it the absolute path would look for a name
    nobody wrote, find nothing, blank the stored dimensions and strand a bitmap
    nothing ever collects."""
    from pixlstash.utils.image_processing.image_utils import ImageUtils

    session, root = library["session"], library["root"]
    picture = session.get(Picture, library["picture_id"])
    old_thumb = ImageUtils.get_thumbnail_path(root, picture.file_path)
    os.makedirs(os.path.dirname(old_thumb), exist_ok=True)
    with open(old_thumb, "wb") as handle:
        handle.write(b"thumbnail")
    picture.thumbnail_width = 320
    picture.thumbnail_height = 200
    session.add(picture)
    session.commit()

    _swap_project(library)
    plan, _ = engine.plan_moves(session, [library["picture_id"]], root)
    engine.apply_moves(session, plan, image_root=root)
    session.commit()

    picture = session.get(Picture, library["picture_id"])
    new_thumb = ImageUtils.get_thumbnail_path(root, picture.file_path)
    assert os.path.isfile(new_thumb), new_thumb
    assert not os.path.exists(old_thumb)
    # Carried, so the stored dimensions are still true and nothing re-renders.
    assert picture.thumbnail_width == 320


def test_an_emptied_folder_is_kept(library):
    session, root = library["session"], library["root"]
    _swap_project(library)
    plan, _ = engine.plan_moves(session, [library["picture_id"]], root)
    engine.apply_moves(session, plan, image_root=root)
    session.commit()
    assert os.path.isdir(os.path.join(root, "2024 Shoots", "Mira", "2026-08"))


def test_every_move_is_journalled(library):
    session, root = library["session"], library["root"]
    _swap_project(library)
    plan, _ = engine.plan_moves(session, [library["picture_id"]], root)
    engine.apply_moves(session, plan, image_root=root)
    session.commit()

    rows = session.exec(select(PictureMove)).all()
    assert len(rows) == 1
    assert rows[0].old_path == "2024 Shoots/Mira/2026-08/0412.png"
    assert rows[0].new_path == "Client · Nordvik/Mira/2026-08/0412.png"
    assert rows[0].consumed is False


def test_the_scan_claims_our_own_move_and_not_the_owners(library):
    session, root = library["session"], library["root"]
    _swap_project(library)
    plan, _ = engine.plan_moves(session, [library["picture_id"]], root)
    engine.apply_moves(session, plan, image_root=root)
    session.commit()

    ours = (
        "2024 Shoots/Mira/2026-08/0412.png",
        "Client · Nordvik/Mira/2026-08/0412.png",
    )
    theirs = ("Holiday/x.png", "Holiday/2025/x.png")
    claimed = engine.claim_own_moves(session, [ours, theirs])
    session.commit()
    assert claimed == {ours}

    # Consumed once and only once: a second, genuine move between the same two
    # folders is the owner's and must not be waved through as ours.
    assert engine.claim_own_moves(session, [ours]) == set()


def test_undo_puts_the_file_back(library):
    session, root = library["session"], library["root"]
    _swap_project(library)
    plan, _ = engine.plan_moves(session, [library["picture_id"]], root)

    before = capture_state_in_session(session, [library["picture_id"]])
    engine.apply_moves(session, plan, image_root=root)
    after = capture_state_in_session(session, [library["picture_id"]])
    operation = record_operation_in_session(
        session,
        op_type=engine.OP_LAYOUT_MOVE,
        before=before,
        after=after,
        commit=False,
    )
    session.commit()
    assert operation is not None

    import json

    recorded = json.loads(operation.before_state)
    assert FACET_LOCATION in recorded[str(library["picture_id"])]

    apply_state_in_session(session, recorded, "undo", image_root=root)
    session.commit()

    assert os.path.isfile(
        os.path.join(root, "2024 Shoots", "Mira", "2026-08", "0412.png")
    )
    assert not os.path.exists(
        os.path.join(root, "Client · Nordvik", "Mira", "2026-08", "0412.png")
    )
    picture = session.get(Picture, library["picture_id"])
    assert picture.file_path == "2024 Shoots/Mira/2026-08/0412.png"


XMP_FILES = ["0412.png.xmp", "0412.xmp"]


def _write_xmp_files(folder):
    for name in XMP_FILES:
        with open(os.path.join(folder, name), "w") as handle:
            handle.write(name)


def _move_the_picture(library, how="match", also=()):
    """Move the fixture's picture to where its new project puts it, and with the
    task the *also* pictures too. Returns the id of the recorded operation."""
    from pixlstash.tasks.layout_move_task import LayoutMoveTask

    session = library["session"]
    vault = _StubVault(session, library["root"])
    picture = session.get(Picture, library["picture_id"])
    if how == "match":
        # Only a picture that is still in its old project too gets the offer.
        session.add(
            PictureProjectMember(
                picture_id=picture.id, project_id=library["other_project_id"]
            )
        )
        picture.project_id = library["other_project_id"]
        session.commit()
        return engine.move_to_match(vault, [picture.id])[2]
    _swap_project(library)
    if how == "migration":
        return migration.run_migration_pass(vault)["operation_id"]
    return LayoutMoveTask(vault, [picture, *also])._run_task()["operation"]


@pytest.mark.parametrize(
    "how, raw_file_in",
    [
        ("match", None),
        ("task", None),
        ("migration", None),
        ("match", "2024 Shoots"),
        ("match", "Client · Nordvik"),
    ],
)
def test_a_move_its_undo_and_its_redo_carry_the_xmp_files(library, how, raw_file_in):
    """``0412.xmp`` may be about the raw file of that name, so it stays when one
    is in either folder. ``0412.png.xmp`` can only be about the picture."""
    session, root = library["session"], library["root"]
    old = os.path.join(root, "2024 Shoots", "Mira", "2026-08")
    _write_xmp_files(old)
    if raw_file_in:
        folder = os.path.join(root, raw_file_in, "Mira", "2026-08")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "0412.cr2"), "w"):
            pass
    carried = XMP_FILES[:1] if raw_file_in else XMP_FILES

    def folder_and_xmp_files():
        picture = session.get(Picture, library["picture_id"])
        # The stored path has forward slashes, also on Windows.
        folder = os.path.normpath(
            os.path.dirname(os.path.join(root, picture.file_path))
        )
        return folder, sorted(n for n in os.listdir(folder) if n.endswith(".xmp"))

    operation_id = _move_the_picture(library, how)
    new, xmp_files = folder_and_xmp_files()
    assert (new != old, xmp_files) == (True, carried)

    undo_in_session(session, operation_id, image_root=root)
    assert folder_and_xmp_files() == (old, XMP_FILES)
    for name in XMP_FILES:
        with open(os.path.join(old, name)) as handle:
            assert handle.read() == name

    redo_in_session(session, image_root=root)
    assert folder_and_xmp_files() == (new, carried)


@pytest.mark.parametrize(
    "written", ["before the move", "after the move", "where its own would go"]
)
def test_undo_leaves_the_xmp_files_the_move_did_not_bring(library, written):
    """They stay in the new folder, also when the move journal is long gone."""
    session, root = library["session"], library["root"]
    old = os.path.join(root, "2024 Shoots", "Mira", "2026-08")
    new = os.path.join(root, "Client · Nordvik", "Mira", "2026-08")
    os.makedirs(new)
    if written == "where its own would go":
        _write_xmp_files(old)
    if written != "after the move":
        _write_xmp_files(new)
    operation_id = _move_the_picture(library)
    if written == "after the move":
        _write_xmp_files(new)
    for name in os.listdir(old):
        os.remove(os.path.join(old, name))
    for row in session.exec(select(PictureMove)).all():
        session.delete(row)
    session.commit()

    undo_in_session(session, operation_id, image_root=root)

    assert os.listdir(old) == ["0412.png"]
    assert sorted(os.listdir(new)) == XMP_FILES


def test_redo_leaves_the_xmp_files_the_move_did_not_bring(library):
    session, root = library["session"], library["root"]
    old = os.path.join(root, "2024 Shoots", "Mira", "2026-08")
    new = os.path.join(root, "Client · Nordvik", "Mira", "2026-08")
    undo_in_session(session, _move_the_picture(library), image_root=root)
    _write_xmp_files(old)

    redo_in_session(session, image_root=root)

    assert os.listdir(new) == ["0412.png"]
    assert sorted(os.listdir(old)) == XMP_FILES


@pytest.mark.parametrize("how", ["match", "task", "migration"])
def test_a_move_its_undo_and_its_redo_carry_caption_files_no_row_names(library, how):
    """With caption sync off, the default, the rows name no caption file."""
    session, root = library["session"], library["root"]
    old = os.path.join(root, "2024 Shoots", "Mira", "2026-08")
    names = ["0412.caption", "0412.txt", "0412_tags.txt"]
    for name in names:
        with open(os.path.join(old, name), "w") as handle:
            handle.write(name)

    def folder_and_caption_files():
        picture = session.get(Picture, library["picture_id"])
        assert (picture.tags_file, picture.description_file) == (None, None)
        folder = os.path.normpath(
            os.path.dirname(os.path.join(root, picture.file_path))
        )
        return folder, sorted(n for n in os.listdir(folder) if n != "0412.png")

    operation_id = _move_the_picture(library, how)
    new, captions = folder_and_caption_files()
    assert (new != old, captions) == (True, names)

    undo_in_session(session, operation_id, image_root=root)
    assert folder_and_caption_files() == (old, names)

    redo_in_session(session, image_root=root)
    assert folder_and_caption_files() == (new, names)


@pytest.mark.parametrize(
    "picture, carried",
    [
        ("0412.png", ["0412.txt", "0412_caption.txt"]),
        ("0412_tags.png", ["0412_tags_caption.txt"]),
    ],
)
def test_a_caption_file_two_pictures_could_claim_stays(tmp_path, picture, carried):
    """``0412_tags.txt`` is the tags of ``0412.png`` or the caption of
    ``0412_tags.png``."""
    for name in [
        "0412.png",
        "0412.txt",
        "0412_caption.txt",
        "0412_tags.png",
        "0412_tags.txt",
        "0412_tags_caption.txt",
    ]:
        (tmp_path / name).write_text(name)

    found = xmp_sidecars(str(tmp_path / picture), {})

    assert [os.path.basename(path) for path in found] == carried


def test_two_pictures_of_one_name_moved_together_leave_their_shared_xmp_files(library):
    """In the new folder ``0412.xmp`` could be about either picture."""
    session, root = library["session"], library["root"]
    folders = {
        "0412.png": os.path.join(root, "2024 Shoots", "Mira", "2026-08"),
        "0412.jpg": os.path.join(root, "Autumn", "Mira", "2026-08"),
    }
    os.makedirs(folders["0412.jpg"])
    with open(os.path.join(folders["0412.jpg"], "0412.jpg"), "wb") as handle:
        handle.write(b"pixels")
    for name, folder in folders.items():
        for xmp in (f"{name}.xmp", "0412.xmp"):
            with open(os.path.join(folder, xmp), "w") as handle:
                handle.write(name)
    picture = Picture(
        file_path="Autumn/Mira/2026-08/0412.jpg",
        original_file_name="0412.jpg",
        project_id=library["other_project_id"],
    )
    session.add_all([Project(name="Autumn"), picture])
    session.commit()
    session.add(
        PictureProjectMember(
            picture_id=picture.id, project_id=library["other_project_id"]
        )
    )
    session.add(Face(picture_id=picture.id, character_id=library["person_id"]))
    session.commit()
    operation_id = _move_the_picture(library, "task", also=[picture])

    new = os.path.join(root, "Client · Nordvik", "Mira", "2026-08")
    assert sorted(os.listdir(new)) == [
        "0412.jpg",
        "0412.jpg.xmp",
        "0412.png",
        "0412.png.xmp",
    ]

    undo_in_session(session, operation_id, image_root=root)

    assert os.listdir(new) == []
    for name, folder in folders.items():
        assert sorted(os.listdir(folder)) == sorted([name, f"{name}.xmp", "0412.xmp"])
        with open(os.path.join(folder, "0412.xmp")) as handle:
            assert handle.read() == name


def test_a_move_and_its_undo_drop_the_renders_at_the_path_they_leave(library):
    """A file at one of the picture's render names may be a picture renamed
    there instead, and that one stays."""
    session, root = library["session"], library["root"]
    old = "2024 Shoots/Mira/2026-08/0412.png"
    stale = ImageUtils.render_cache_path(root, old, WATERMARK_CACHE_SUFFIX)
    with open(stale, "wb") as fh:
        fh.write(b"a render")
    renamed = f"2024 Shoots/Mira/2026-08/0412{ORIENTED_CACHE_SUFFIX}.png"
    with open(os.path.join(root, renamed), "wb") as fh:
        fh.write(b"a picture")
    session.add(Picture(file_path=renamed, original_file_name="0412.png"))
    session.commit()
    _swap_project(library)
    plan, _ = engine.plan_moves(session, [library["picture_id"]], root)

    before = capture_state_in_session(session, [library["picture_id"]])
    engine.apply_moves(session, plan, image_root=root)
    after = capture_state_in_session(session, [library["picture_id"]])
    operation = record_operation_in_session(
        session, op_type=engine.OP_LAYOUT_MOVE, before=before, after=after
    )
    session.commit()

    assert not os.path.exists(stale)
    assert os.path.isfile(os.path.join(root, renamed))

    moved = session.get(Picture, library["picture_id"]).file_path
    cached = ImageUtils.render_cache_path(root, moved, ORIENTED_CACHE_SUFFIX)
    with open(cached, "wb") as fh:
        fh.write(b"a render")
    undo_in_session(session, operation.id, image_root=root)
    session.commit()

    assert session.get(Picture, library["picture_id"]).file_path == old
    assert not os.path.exists(cached)
    assert os.path.isfile(os.path.join(root, renamed))


def test_a_move_keeps_a_picture_renamed_to_its_render_name_before_a_scan(library):
    """No row names a file the owner renamed since the last scan, but it holds
    the picture's bytes, so it is not taken for a render."""
    session, root = library["session"], library["root"]
    renamed = os.path.join(
        root, f"2024 Shoots/Mira/2026-08/0412{WATERMARK_CACHE_SUFFIX}.png"
    )
    with open(renamed, "wb") as fh:
        fh.write(b"another picture")
    session.add(
        Picture(
            file_path="2024 Shoots/Mira/2026-08/0413.png",
            original_file_name="0413.png",
            pixel_sha=ImageUtils.calculate_hash_from_file_path(renamed),
            size_bytes=os.path.getsize(renamed),
        )
    )
    session.commit()
    _swap_project(library)
    plan, _ = engine.plan_moves(session, [library["picture_id"]], root)

    engine.apply_moves(session, plan, image_root=root)
    session.commit()

    moved = session.get(Picture, library["picture_id"]).file_path
    assert moved != "2024 Shoots/Mira/2026-08/0412.png"
    assert os.path.isfile(renamed)


def test_renaming_a_project_renames_the_folder_and_moves_no_files(library):
    session, root = library["session"], library["root"]
    project = session.get(Project, library["project_id"])
    project.name = "2024 Shoots (archive)"
    session.add(project)
    session.commit()

    renamed = engine.rename_entity_folders(
        session,
        Facet.PROJECT,
        "2024 Shoots",
        "2024 Shoots (archive)",
        entity_id=library["project_id"],
        image_root=root,
    )
    session.commit()
    assert renamed == 1
    assert os.path.isfile(
        os.path.join(root, "2024 Shoots (archive)", "Mira", "2026-08", "0412.png")
    )
    assert not os.path.exists(os.path.join(root, "2024 Shoots"))
    picture = session.get(Picture, library["picture_id"])
    # The picture is in the SAME place under a new name. Nothing about its
    # position in the tree changed, which is the whole point.
    assert picture.file_path == "2024 Shoots (archive)/Mira/2026-08/0412.png"
    assert "\\" not in picture.file_path, "a rename must not native-ise the path"

    # And it is still true there, so the engine has nothing to do afterwards.
    assert engine.plan_moves(session, [library["picture_id"]], root) == ([], [])


def test_a_rename_is_journalled_so_the_scan_does_not_read_it_as_intent(library):
    session, root = library["session"], library["root"]
    engine.rename_entity_folders(
        session,
        Facet.PROJECT,
        "2024 Shoots",
        "Renamed",
        entity_id=library["project_id"],
        image_root=root,
    )
    session.commit()
    rows = session.exec(select(PictureMove)).all()
    assert [row.reason for row in rows] == ["rename"]


def test_a_taken_destination_is_declined_not_overwritten(library):
    session, root = library["session"], library["root"]
    blocker = os.path.join(root, "Client · Nordvik", "Mira", "2026-08")
    os.makedirs(blocker)
    with open(os.path.join(blocker, "0412.png"), "wb") as handle:
        handle.write(b"somebody else's file")
    _swap_project(library)

    plan, skipped = engine.plan_moves(session, [library["picture_id"]], root)
    assert plan == []
    assert skipped == [(library["picture_id"], "destination_taken")]
    with open(os.path.join(blocker, "0412.png"), "rb") as handle:
        assert handle.read() == b"somebody else's file"


def _spell_the_project_folder(library, on_disk: str) -> None:
    """Respell the project's directory and its rows without renaming the entity.

    Standing in for a case-insensitive filesystem, where the directory really
    written is ``2024 shoots`` while the layout spells the project ``2024
    Shoots`` and ``is_true`` attributes it anyway. Simulated rather than
    observed so the tests below are just as sharp on a case-SENSITIVE runner,
    which is what CI is: there the buggy code skipped the folder outright, and
    on a case-insensitive one it renamed the folder and repointed nothing.
    """
    session, root = library["session"], library["root"]
    os.rename(os.path.join(root, "2024 Shoots"), os.path.join(root, on_disk))
    picture = session.get(Picture, library["picture_id"])
    picture.file_path = picture.file_path.replace("2024 Shoots/", f"{on_disk}/", 1)
    session.add(picture)
    session.commit()


def test_a_folder_spelled_differently_is_renamed_under_its_real_name(library):
    """The severe one: the rename must claim the directory that is really there.

    Matching on the joined path finds a directory whose real spelling differs
    on a case-insensitive filesystem, renames THAT, and then repoints nothing -
    because the rows underneath carry the real spelling. Every picture under the
    folder is left naming a path with no file at it, which the purge sweep
    deletes within the hour along with its metadata.
    """
    session, root = library["session"], library["root"]
    _spell_the_project_folder(library, "2024 shoots")

    project = session.get(Project, library["project_id"])
    project.name = "2025 Shoots"
    session.add(project)
    renamed = engine.rename_entity_folders(
        session,
        Facet.PROJECT,
        "2024 Shoots",
        "2025 Shoots",
        entity_id=library["project_id"],
        image_root=root,
    )

    assert renamed == 1
    assert os.path.isfile(
        os.path.join(root, "2025 Shoots", "Mira", "2026-08", "0412.png")
    )
    # The row is the point. A rename that moved the directory and left this
    # naming the old one is the data-loss case.
    assert (
        session.get(Picture, library["picture_id"]).file_path
        == "2025 Shoots/Mira/2026-08/0412.png"
    )


@pytest.mark.parametrize(
    ("on_disk", "stored"),
    [
        ("2024 shoots", "2024 Shoots"),
        ("ørsted", "Ørsted"),
        # The Kelvin sign, which normalises to a plain K.
        ("Kelvin", "\u212aelvin"),
    ],
)
def test_a_row_spelled_unlike_its_folder_follows_the_rename(
    library, monkeypatch, on_disk, stored
):
    """A move into a folder already there under another spelling stores the
    project's spelling, and the rename must still take that row along.

    Windows and macOS read both spellings as one folder; ``_is_same_directory``
    is replaced so a case-sensitive runner does too.
    """
    session, root = library["session"], library["root"]
    _spell_the_project_folder(library, on_disk)
    folder = os.path.join(root, on_disk, "Mira", "2026-08")
    with open(os.path.join(folder, "0412.txt"), "w", encoding="utf-8") as handle:
        handle.write("a caption")
    picture = session.get(Picture, library["picture_id"])
    picture.file_path = f"{stored}/Mira/2026-08/0412.png"
    picture.description_file = os.path.join(root, stored, "Mira", "2026-08", "0412.txt")
    project = session.get(Project, library["project_id"])
    project.name = "Archive"
    session.add_all([picture, project])
    monkeypatch.setattr(
        engine,
        "_is_same_directory",
        lambda left, right: left.casefold() == right.casefold(),
    )

    renamed = engine.rename_entity_folders(
        session,
        Facet.PROJECT,
        stored,
        "Archive",
        entity_id=library["project_id"],
        image_root=root,
    )

    assert renamed == 1
    picture = session.get(Picture, library["picture_id"])
    assert picture.file_path == "Archive/Mira/2026-08/0412.png"
    assert os.path.isfile(os.path.join(root, picture.file_path))
    assert os.path.isfile(picture.description_file)


def test_a_rename_leaves_rows_of_a_second_folder_spelled_alike(library):
    """On a case-sensitive filesystem the two spellings are two folders."""
    session, root = library["session"], library["root"]
    other = os.path.join(root, "2024 shoots")
    if os.path.exists(other):
        pytest.skip("this filesystem reads both spellings as one folder")
    os.makedirs(other)
    with open(os.path.join(other, "0500.png"), "wb") as handle:
        handle.write(b"pixels of another picture")
    neighbour = Picture(file_path="2024 shoots/0500.png", original_file_name="0500.png")
    session.add(neighbour)
    session.commit()
    neighbour_id = neighbour.id

    engine.rename_entity_folders(
        session,
        Facet.PROJECT,
        "2024 Shoots",
        "Archive",
        entity_id=library["project_id"],
        image_root=root,
    )

    assert (
        session.get(Picture, library["picture_id"]).file_path
        == "Archive/Mira/2026-08/0412.png"
    )
    assert session.get(Picture, neighbour_id).file_path == "2024 shoots/0500.png"


def test_a_rename_that_only_changes_case_is_made_not_refused(library):
    """``2024 shoots`` -> ``2024 SHOOTS`` is the entity's own folder, not a rival."""
    session, root = library["session"], library["root"]
    _spell_the_project_folder(library, "2024 shoots")

    project = session.get(Project, library["project_id"])
    project.name = "2024 SHOOTS"
    session.add(project)
    renamed = engine.rename_entity_folders(
        session,
        Facet.PROJECT,
        "2024 Shoots",
        "2024 SHOOTS",
        entity_id=library["project_id"],
        image_root=root,
    )

    assert renamed == 1
    assert os.path.isfile(
        os.path.join(root, "2024 SHOOTS", "Mira", "2026-08", "0412.png")
    )
    assert (
        session.get(Picture, library["picture_id"]).file_path
        == "2024 SHOOTS/Mira/2026-08/0412.png"
    )


def test_a_sibling_spelled_differently_still_blocks_the_rename(library):
    """The other direction: a folder that is not this entity's is not claimed.

    ``os.path.exists`` cannot see it on a case-sensitive filesystem, so the
    rename would put two folders the layout reads as one name side by side.
    """
    session, root = library["session"], library["root"]
    rival = os.path.join(root, "2025 shoots")
    os.makedirs(rival)

    project = session.get(Project, library["project_id"])
    project.name = "2025 Shoots"
    session.add(project)
    renamed = engine.rename_entity_folders(
        session,
        Facet.PROJECT,
        "2024 Shoots",
        "2025 Shoots",
        entity_id=library["project_id"],
        image_root=root,
    )

    assert renamed == 0
    assert os.path.isdir(rival)
    assert os.path.isfile(
        os.path.join(root, "2024 Shoots", "Mira", "2026-08", "0412.png")
    )
    assert (
        session.get(Picture, library["picture_id"]).file_path
        == "2024 Shoots/Mira/2026-08/0412.png"
    )


def test_a_rename_that_cannot_name_its_own_entity_is_refused_loudly(library):
    """No id, no rename. The exclusion is by primary key or it is nothing.

    Without an id the only thing left to tell this entity's row from a second
    entity of the same name is the name itself - which is the comparison that
    renamed the wrong person's folder. A caller that cannot say which row it is
    renaming has a bug, and it must not degrade quietly back into that.
    """
    session, root = library["session"], library["root"]
    with pytest.raises(ValueError, match="entity_id"):
        engine.rename_entity_folders(
            session,
            Facet.PROJECT,
            "2024 Shoots",
            "2025 Shoots",
            entity_id=None,
            image_root=root,
        )
    assert os.path.isdir(os.path.join(root, "2024 Shoots"))


def test_a_file_sharing_the_folders_name_does_not_hide_the_folder(library):
    """A directory outranks a file, even one spelled exactly as the layout does.

    Taking the first entry that matches lets an unrelated file stand in for the
    entity's real folder: the rename then finds a non-directory, skips it, and
    silently does not happen - the folder stays under a name the library no
    longer knows and its pictures drop out of the layout.

    The two names collide through the LIGATURE rather than through case. That
    is not decoration: ``_match_key`` folds ``ﬁ`` to ``fi``, an expansion no
    filesystem's case-insensitive comparison performs, because those tables map
    one character to one character and cannot produce two. So the collision the
    matcher sees is real on every platform while the two entries stay separate
    on every platform - including the Windows runners, where two names
    differing only in case cannot both exist and creating the second would
    error the module out before a single assertion ran.
    """
    session, root = library["session"], library["root"]
    real = "Field Notes"
    written = "ﬁeld Notes"
    assert engine._match_key(real) == engine._match_key(written)
    assert real != written

    _spell_the_project_folder(library, real)
    # Spelled exactly as the layout writes the entity's name, so the old "exact
    # name wins" short-circuit returned THIS deterministically, whatever order
    # the directory happens to be listed in.
    try:
        with open(os.path.join(root, written), "wb") as handle:
            handle.write(b"not a folder")
    except OSError as exc:  # pragma: no cover - not seen on Linux or Windows
        pytest.skip(f"this filesystem stores the two names as one entry: {exc}")

    project = session.get(Project, library["project_id"])
    project.name = "Field Trip"
    session.add(project)
    renamed = engine.rename_entity_folders(
        session,
        Facet.PROJECT,
        written,
        "Field Trip",
        entity_id=library["project_id"],
        image_root=root,
    )

    assert renamed == 1
    assert os.path.isfile(
        os.path.join(root, "Field Trip", "Mira", "2026-08", "0412.png")
    )
    assert (
        session.get(Picture, library["picture_id"]).file_path
        == "Field Trip/Mira/2026-08/0412.png"
    )
    # The owner's file is not ours to touch.
    assert os.path.isfile(os.path.join(root, written))


def test_a_file_at_the_destination_still_blocks_the_rename(library):
    """The control on the ranking above: preferring directories must not stop a
    FILE from being a collision.

    ``os.rename`` onto an existing file is not a rename this may make, and the
    destination question is "is anything already called that", not "is a folder".
    """
    session, root = library["session"], library["root"]
    with open(os.path.join(root, "2025 shoots"), "wb") as handle:
        handle.write(b"the owner's own file")

    project = session.get(Project, library["project_id"])
    project.name = "2025 Shoots"
    session.add(project)
    renamed = engine.rename_entity_folders(
        session,
        Facet.PROJECT,
        "2024 Shoots",
        "2025 Shoots",
        entity_id=library["project_id"],
        image_root=root,
    )

    assert renamed == 0
    assert os.path.isfile(
        os.path.join(root, "2024 Shoots", "Mira", "2026-08", "0412.png")
    )
    with open(os.path.join(root, "2025 shoots"), "rb") as handle:
        assert handle.read() == b"the owner's own file"


def test_a_file_spelled_exactly_like_the_destination_is_a_collision(caplog, library):
    """The destination question ranks the opposite way round from the source one.

    Looking for the entity's folder a directory must win. Asking whether the
    destination is taken the exact spelling must win: otherwise the source
    directory itself comes back as the best key match, reads as "not taken", and
    the rename goes ahead into an ``os.rename`` that cannot succeed - the folder
    keeps its old name and its pictures go off-layout, reported as a failed
    syscall rather than as the collision it is.

    Built from the ligature for the same reason as the test above: on the
    Windows runners a directory and a file whose names differ only in case
    cannot both exist.
    """
    session, root = library["session"], library["root"]
    real = "ﬁeld Notes"
    destination = "Field Notes"
    assert engine._match_key(real) == engine._match_key(destination)

    _spell_the_project_folder(library, real)
    try:
        with open(os.path.join(root, destination), "wb") as handle:
            handle.write(b"the owner's own file")
    except OSError as exc:  # pragma: no cover - not seen on Linux or Windows
        pytest.skip(f"this filesystem stores the two names as one entry: {exc}")

    project = session.get(Project, library["project_id"])
    project.name = destination
    session.add(project)
    with caplog.at_level("WARNING", logger=engine.logger.name):
        renamed = engine.rename_entity_folders(
            session,
            Facet.PROJECT,
            real,
            destination,
            entity_id=library["project_id"],
            image_root=root,
        )

    assert renamed == 0
    # The refusal has to be the DELIBERATE one. Reaching os.rename and having it
    # fail leaves the same folder on disk, so the count alone cannot tell a
    # handled collision from a syscall we should never have attempted.
    messages = [record.getMessage() for record in caplog.records]
    assert any("already exists" in message for message in messages), messages
    assert not any("could not rename" in message for message in messages), messages

    assert os.path.isdir(os.path.join(root, real))
    with open(os.path.join(root, destination), "rb") as handle:
        assert handle.read() == b"the owner's own file"


def test_renaming_one_of_two_people_of_the_same_name_touches_no_folder(library):
    """Two people really can be called Mira, and only one of them was renamed.

    The self-exclusion has to be by primary key. Excluding every row still
    holding the old name excludes the OTHER Mira too, so the name reads as
    unambiguous and her folder is renamed out from under her.
    """
    session, root = library["session"], library["root"]
    person = session.get(Character, library["person_id"])
    session.add(Character(name="Mira"))
    session.commit()

    person.name = "Mira K"
    session.add(person)
    # Deliberately NOT committed: the caller must not commit before the rename.
    renamed = engine.rename_entity_folders(
        session,
        Facet.PERSON,
        "Mira",
        "Mira K",
        entity_id=person.id,
        image_root=root,
    )

    assert renamed == 0
    assert os.path.isfile(
        os.path.join(root, "2024 Shoots", "Mira", "2026-08", "0412.png")
    )
    assert (
        session.get(Picture, library["picture_id"]).file_path
        == "2024 Shoots/Mira/2026-08/0412.png"
    )


def test_a_rename_driven_before_the_callers_commit_lands_whole(library):
    """How the routes call it: the name change is pending, and this commits it.

    The directory rename and the ``file_path`` rewrites that describe it have to
    land in ONE commit with the name that caused them - a commit that lands only
    two of the three leaves the pictures naming paths that do not exist. The
    ``rollback`` is the assertion: anything still uncommitted dies there.
    """
    session, root = library["session"], library["root"]
    project = session.get(Project, library["project_id"])
    project.name = "2024 Shoots (archive)"
    session.add(project)

    assert (
        engine.rename_entity_folders(
            session,
            Facet.PROJECT,
            "2024 Shoots",
            "2024 Shoots (archive)",
            entity_id=library["project_id"],
            image_root=root,
        )
        == 1
    )
    session.rollback()

    assert session.get(Project, library["project_id"]).name == "2024 Shoots (archive)"
    assert (
        session.get(Picture, library["picture_id"]).file_path
        == "2024 Shoots (archive)/Mira/2026-08/0412.png"
    )


def test_a_symlinked_source_is_refused(library, tmp_path):
    _require_symlinks(tmp_path, directory=False)
    session, root = library["session"], library["root"]
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"not the library's")
    source = os.path.join(root, "2024 Shoots", "Mira", "2026-08", "0412.png")
    os.unlink(source)
    os.symlink(str(outside), source)
    _swap_project(library)

    plan, skipped = engine.plan_moves(session, [library["picture_id"]], root)
    assert plan == []
    assert skipped == [(library["picture_id"], "source_is_symlink")]
    assert outside.read_bytes() == b"not the library's"


def test_a_symlinked_destination_folder_is_refused(library, tmp_path):
    """The source is not the only path a move can escape through.

    The rendered folder names cannot escape lexically - ``folder_name`` strips
    every separator - but a directory that already exists inside the root can be
    a symlink, and ``os.makedirs(exist_ok=True)`` follows one. Without the
    check the file would be written outside the library while the row went on
    naming a path inside it.
    """
    _require_symlinks(tmp_path, directory=True)
    session, root = library["session"], library["root"]
    outside = tmp_path / "another-volume"
    outside.mkdir()
    os.symlink(
        str(outside), os.path.join(root, "Client · Nordvik"), target_is_directory=True
    )
    _swap_project(library)

    plan, skipped = engine.plan_moves(session, [library["picture_id"]], root)
    assert plan == []
    assert skipped == [(library["picture_id"], "destination_outside_root")]
    assert list(outside.iterdir()) == [], "nothing was written outside the library"
    assert os.path.isfile(
        os.path.join(root, "2024 Shoots", "Mira", "2026-08", "0412.png")
    )


def test_a_reference_folder_without_a_layout_is_left_alone(library, tmp_path):
    session = library["session"]
    external = tmp_path / "their-library"
    (external / "2024 Shoots").mkdir(parents=True)
    (external / "2024 Shoots" / "a.png").write_bytes(b"pixels")
    folder = ReferenceFolder(folder=str(external), label="theirs")
    session.add(folder)
    session.commit()
    picture = Picture(
        file_path=str(external / "2024 Shoots" / "a.png"),
        reference_folder_id=folder.id,
    )
    session.add(picture)
    session.commit()

    plan, skipped = engine.plan_moves(session, [picture.id], library["root"])
    assert plan == []
    assert skipped == []


def test_placement_puts_a_new_picture_where_render_says(library):
    session = library["session"]
    picture_set = PictureSet(name="mira-lora-v3")
    session.add(picture_set)
    session.commit()
    assert (
        engine.placement_subfolder(
            session,
            library["root"],
            project_id=library["project_id"],
            set_id=picture_set.id,
        )
        == "2024 Shoots/mira-lora-v3"
    )


def test_placement_is_the_unfiled_folder_when_nothing_files_it(library):
    session = library["session"]
    assert engine.placement_subfolder(session, library["root"]) == "Unassigned"


def test_placement_is_nothing_at_all_without_a_layout(library):
    session = library["session"]
    settings = session.exec(select(LibrarySettings)).first()
    settings.layout = None
    session.add(settings)
    session.commit()
    assert (
        engine.placement_subfolder(
            session, library["root"], project_id=library["project_id"]
        )
        == ""
    )


def test_a_set_member_keeps_the_layout_reading_it(library):
    """A picture filed by set alone sits one level deep, not two."""
    session, root = library["session"], library["root"]
    picture_set = PictureSet(name="mira-lora-v3")
    session.add(picture_set)
    session.commit()
    folder = os.path.join(root, "mira-lora-v3")
    os.makedirs(folder)
    with open(os.path.join(folder, "b.png"), "wb") as handle:
        handle.write(b"pixels")
    picture = Picture(file_path="mira-lora-v3/b.png")
    session.add(picture)
    session.commit()
    session.add(PictureSetMember(set_id=picture_set.id, picture_id=picture.id))
    session.commit()

    assert engine.plan_moves(session, [picture.id], root) == ([], [])

    for member in session.exec(select(PictureSetMember)).all():
        session.delete(member)
    session.commit()
    plan, _ = engine.plan_moves(session, [picture.id], root)
    assert len(plan) == 1
    assert plan[0].stored_path == "Unassigned/b.png"


# ---------------------------------------------------------------------------
# The trigger: what wakes the engine, and what must not
# ---------------------------------------------------------------------------


@pytest.fixture
def stamped(library):
    """*library*'s session with the assignment-change flush hooks attached.

    The hooks are what the writer thread installs on every task session
    (``database._attach_session_hooks``); attaching them here is the same wiring
    without the cost of a ``Server``.
    """
    from sqlalchemy import event as sa_event

    from pixlstash.database import (
        _after_flush_layout_marker,
        _before_flush_layout_tracker,
    )

    session = library["session"]
    sa_event.listen(session, "before_flush", _before_flush_layout_tracker)
    sa_event.listen(session, "after_flush", _after_flush_layout_marker)
    try:
        yield library
    finally:
        sa_event.remove(session, "before_flush", _before_flush_layout_tracker)
        sa_event.remove(session, "after_flush", _after_flush_layout_marker)


def _due(session, picture_id):
    session.expire_all()
    return session.get(Picture, picture_id).layout_check_due_at


def test_a_membership_change_stamps_the_picture_due(stamped):
    session = stamped["session"]
    assert _due(session, stamped["picture_id"]) is None
    session.add(
        PictureProjectMember(
            picture_id=stamped["picture_id"], project_id=stamped["other_project_id"]
        )
    )
    session.commit()
    assert _due(session, stamped["picture_id"]) is not None


def test_a_rating_change_stamps_nothing(stamped):
    """The rule is about the FOLDER, not about anything changing."""
    session = stamped["session"]
    picture = session.get(Picture, stamped["picture_id"])
    picture.score = 5
    session.add(picture)
    session.commit()
    assert _due(session, stamped["picture_id"]) is None


def test_a_second_change_pushes_the_check_out_again(stamped):
    """The debounce IS the re-stamp: remove-then-add settles into one move.

    Asserted by planting a sentinel rather than by comparing two clock readings.
    ``second >= first`` is true of a marker that never writes at all - it passed
    with the whole re-stamp deleted - and two commits a microsecond apart make
    the strict ``>`` a flake waiting to happen. Overwriting a stamp that is
    already set is the behaviour, so that is what is checked.
    """
    session = stamped["session"]
    session.add(
        PictureProjectMember(
            picture_id=stamped["picture_id"], project_id=stamped["other_project_id"]
        )
    )
    session.commit()
    assert _due(session, stamped["picture_id"]) is not None

    sentinel = 1.0
    picture = session.get(Picture, stamped["picture_id"])
    picture.layout_check_due_at = sentinel
    session.add(picture)
    session.commit()

    for member in session.exec(select(PictureProjectMember)).all():
        session.delete(member)
    session.commit()
    second = _due(session, stamped["picture_id"])
    assert second is not None and second != sentinel, (
        "the second change must re-stamp, not leave the first stamp standing"
    )


def test_nothing_is_stamped_in_a_library_with_no_layout(stamped):
    session = stamped["session"]
    settings = session.exec(select(LibrarySettings)).first()
    settings.layout = None
    session.add(settings)
    session.commit()
    session.info.pop("_library_has_layout", None)

    session.add(
        PictureProjectMember(
            picture_id=stamped["picture_id"], project_id=stamped["other_project_id"]
        )
    )
    session.commit()
    assert _due(session, stamped["picture_id"]) is None


def test_a_flush_changing_more_pictures_than_sqlite_binds_stamps_them_all(stamped):
    """One flush can change more pictures than SQLite binds values in one statement.

    A smart set whose rule matches that many pictures adds every membership in
    one flush. The tracker counts project and set memberships alike, so project
    memberships stand in here. 32766 is SQLite's default cap, which the Python
    bundled with the desktop app is built with; Debian's SQLite raises it, so
    the test sets it.
    """
    import sqlite3

    from sqlalchemy import func, insert

    session = stamped["session"]
    cap = 32766
    session.connection().connection.driver_connection.setlimit(
        sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, cap
    )
    session.connection().execute(
        insert(Picture.__table__),
        [
            {"file_path": f"bulk/{i}.png", "original_file_name": f"{i}.png"}
            for i in range(cap)
        ],
    )
    session.add_all(
        PictureProjectMember(picture_id=pid, project_id=stamped["other_project_id"])
        for pid in session.exec(select(Picture.id)).all()
    )
    session.commit()

    unstamped = session.exec(
        select(func.count())
        .select_from(Picture)
        .where(Picture.layout_check_due_at.is_(None))
    ).one()
    assert unstamped == 0


def test_a_person_landing_on_a_picture_stamps_it(stamped):
    """How an unfiled drop-to-person import leaves ``Unassigned`` on its own."""
    session = stamped["session"]
    other = Character(name="Someone Else")
    session.add(other)
    session.commit()
    session.add(
        Face(picture_id=stamped["picture_id"], character_id=other.id, face_index=1)
    )
    session.commit()
    assert _due(session, stamped["picture_id"]) is not None


def test_taking_a_person_off_a_picture_stamps_it(stamped):
    """The face that named the folder is gone, so the folder may have stopped
    being true - and a deleted row has no attribute history to say so.

    Reached from the untag route and from the face-model refresh, both of which
    delete the row rather than null it. Without this the picture is never
    revisited and its folder keeps a name nobody on it answers to.
    """
    session = stamped["session"]
    face = session.exec(
        select(Face).where(Face.picture_id == stamped["picture_id"])
    ).first()
    assert face.character_id is not None
    session.delete(face)
    session.commit()
    assert _due(session, stamped["picture_id"]) is not None


def test_removing_a_face_that_named_nobody_stamps_nothing(stamped):
    """The narrowing has to survive: face DETECTION must not wake the engine.

    Detection writes and rewrites unassigned faces constantly. Stamping on every
    deleted face rather than on what it carried would put the whole library
    through the layout check for work that changed no assignment.
    """
    session = stamped["session"]
    face = Face(picture_id=stamped["picture_id"], character_id=None, face_index=7)
    session.add(face)
    session.commit()
    picture = session.get(Picture, stamped["picture_id"])
    picture.layout_check_due_at = None
    session.add(picture)
    session.commit()

    session.delete(face)
    session.commit()
    assert _due(session, stamped["picture_id"]) is None


def test_the_task_finds_only_what_is_due(stamped):
    from pixlstash.tasks.layout_move_task import LayoutMoveTask

    session = stamped["session"]
    session.add(
        PictureProjectMember(
            picture_id=stamped["picture_id"], project_id=stamped["other_project_id"]
        )
    )
    session.commit()
    due_at = _due(session, stamped["picture_id"])

    assert LayoutMoveTask.find_due_pictures(session, 10, due_at - 1) == []
    found = LayoutMoveTask.find_due_pictures(session, 10, due_at + 1)
    assert [picture.id for picture in found] == [stamped["picture_id"]]


def test_a_move_that_did_not_land_is_offered_again_later(stamped, monkeypatch):
    """A file sitting where the destination folder must go makes the rename
    fail and the picture keeps its old folder. The check has to stay owed, or
    the finder never offers the picture again and its folder stays untrue."""
    from pixlstash.tasks.layout_move_finder import LayoutMoveFinder

    session, root = stamped["session"], stamped["root"]
    picture_id = stamped["picture_id"]
    _swap_project(stamped)
    blocker = os.path.join(root, "Client · Nordvik")
    with open(blocker, "wb") as handle:
        handle.write(b"not a folder")
    clock = [_due(session, picture_id)]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    finder = LayoutMoveFinder(_StubVault(session, root))

    task = finder.find_task()
    task.run()
    finder.on_task_complete(task, None)
    assert finder.find_task() is None, "not again on the very next cycle"

    os.remove(blocker)
    clock[0] += 3600
    task = finder.find_task()
    assert task is not None, "the move that did not land is never tried again"
    task.run()
    session.expire_all()
    assert session.get(Picture, picture_id).file_path == (
        "Client · Nordvik/Mira/2026-08/0412.png"
    )


# ---------------------------------------------------------------------------
# The paths that can lose a file
# ---------------------------------------------------------------------------


def test_a_failure_after_the_moves_puts_every_file_back(library):
    """The rollback has to cover the caller's whole transaction, not the loop.

    Everything after ``apply_moves`` can raise - two state captures, the
    operation row, the flag clear, the commit - and the writer thread then rolls
    the session back. A row left naming a path with no file at it is not
    cosmetic: ``MissingFilePurgeFinder`` deletes it within the hour and the
    picture's tags, sets and score go with it.
    """
    session, root = library["session"], library["root"]
    _swap_project(library)
    plan, _ = engine.plan_moves(session, [library["picture_id"]], root)
    assert plan

    applied: list = []
    engine.apply_moves(session, plan, image_root=root, applied=applied)
    assert applied, "the move reached the disk"
    assert os.path.isfile(
        os.path.join(root, "Client · Nordvik", "Mira", "2026-08", "0412.png")
    )

    engine.rollback_applied_moves(applied, root)
    session.rollback()

    assert os.path.isfile(
        os.path.join(root, "2024 Shoots", "Mira", "2026-08", "0412.png")
    )
    assert not os.path.exists(
        os.path.join(root, "Client · Nordvik", "Mira", "2026-08", "0412.png")
    )
    assert session.get(Picture, library["picture_id"]).file_path == (
        "2024 Shoots/Mira/2026-08/0412.png"
    )


def test_the_rollback_brings_the_thumbnail_back_too(library):
    """A bitmap left at the new name is stranded: nothing sweeps by anything but
    a row's *current* path, and the row still claims a thumbnail so
    ``MissingThumbnailFinder`` will not render a fresh one either."""
    from pixlstash.utils.image_processing.image_utils import ImageUtils

    session, root = library["session"], library["root"]
    picture = session.get(Picture, library["picture_id"])
    old_thumb = ImageUtils.get_thumbnail_path(root, picture.file_path)
    os.makedirs(os.path.dirname(old_thumb), exist_ok=True)
    with open(old_thumb, "wb") as handle:
        handle.write(b"thumbnail")

    _swap_project(library)
    plan, _ = engine.plan_moves(session, [library["picture_id"]], root)
    applied: list = []
    engine.apply_moves(session, plan, image_root=root, applied=applied)
    engine.rollback_applied_moves(applied, root)
    session.rollback()

    assert os.path.isfile(old_thumb)


def test_renaming_a_person_leaves_a_same_named_sets_folder_alone(library):
    """Under the default layout a person and a set both sit one level down, so a
    folder name alone cannot say which of them wrote it.

    Renaming the person must not claim the set's folder: doing so drags the
    set's rows to a name that is not theirs and leaves the engine planning a
    second move to undo it - two file operations on the owner's disk for a
    change to an entity nobody touched.
    """
    session, root = library["session"], library["root"]
    picture_set = PictureSet(name="Summer")
    person = Character(name="Summer")
    session.add_all([picture_set, person])
    session.commit()

    folder = os.path.join(root, "2024 Shoots", "Summer")
    os.makedirs(folder)
    with open(os.path.join(folder, "s.png"), "wb") as handle:
        handle.write(b"pixels")
    # In the project AND the set, so `2024 Shoots/Summer/` is true of it and the
    # engine has nothing to do - which is what makes the assertion at the end
    # about the rename rather than about the rule.
    member = Picture(
        file_path="2024 Shoots/Summer/s.png", project_id=library["project_id"]
    )
    session.add(member)
    session.commit()
    session.add(PictureSetMember(set_id=picture_set.id, picture_id=member.id))
    session.add(
        PictureProjectMember(picture_id=member.id, project_id=library["project_id"])
    )
    session.commit()

    person.name = "Summer B"
    session.add(person)
    session.commit()
    renamed = engine.rename_entity_folders(
        session,
        Facet.PERSON,
        "Summer",
        "Summer B",
        entity_id=person.id,
        image_root=root,
    )

    assert renamed == 0
    assert os.path.isdir(folder)
    assert session.get(Picture, member.id).file_path == "2024 Shoots/Summer/s.png"
    # And nothing is queued to move, which is the failure the rename would cause.
    assert engine.plan_moves(session, [member.id], root) == ([], [])


def test_move_to_match_takes_the_offer_and_records_one_undo(library):
    session, root = library["session"], library["root"]
    session.add(
        PictureProjectMember(
            picture_id=library["picture_id"], project_id=library["other_project_id"]
        )
    )
    picture = session.get(Picture, library["picture_id"])
    picture.project_id = library["other_project_id"]
    session.add(picture)
    session.commit()

    report = engine.describe_drift(session, [library["picture_id"]], root)
    entry = report[library["picture_id"]]
    assert entry["current_folder"] == "2024 Shoots/Mira/2026-08"
    assert entry["suggested_folder"] == "Client · Nordvik/Mira/2026-08"

    plan, skipped = engine.plan_match_moves(session, [library["picture_id"]], root)
    assert len(plan) == 1 and skipped == []
    engine.apply_moves(session, plan, image_root=root)
    session.commit()
    assert os.path.isfile(
        os.path.join(root, "Client · Nordvik", "Mira", "2026-08", "0412.png")
    )


def test_move_to_match_skips_a_picture_that_already_matches(library):
    session, root = library["session"], library["root"]
    plan, skipped = engine.plan_match_moves(session, [library["picture_id"]], root)
    assert plan == []
    assert skipped == [(library["picture_id"], "already_matches")]


def test_restore_location_refuses_a_path_outside_the_root(library, tmp_path):
    session, root = library["session"], library["root"]
    outside = tmp_path / "elsewhere" / "0412.png"
    assert (
        engine.restore_location(
            session, library["picture_id"], str(outside), image_root=root
        )
        is False
    )
    assert session.get(Picture, library["picture_id"]).file_path == (
        "2024 Shoots/Mira/2026-08/0412.png"
    )
    assert not outside.exists()


def test_restore_location_refuses_a_recorded_none(library):
    session, root = library["session"], library["root"]
    assert (
        engine.restore_location(session, library["picture_id"], None, image_root=root)
        is False
    )


def test_restore_location_is_idempotent(library):
    """Applying the recorded path twice is a no-op, which is what makes undo
    converge on a file something else has since moved rather than drift."""
    session, root = library["session"], library["root"]
    assert (
        engine.restore_location(
            session,
            library["picture_id"],
            "2024 Shoots/Mira/2026-08/0412.png",
            image_root=root,
        )
        is False
    )


def test_the_journal_is_pruned_past_its_retention_window(library):
    from datetime import datetime, timedelta, timezone

    from pixlstash.db_models.picture_move import RETENTION_S

    session = library["session"]
    stale = PictureMove(
        picture_id=library["picture_id"],
        old_path="a.png",
        new_path="b.png",
        moved_at=datetime.now(timezone.utc) - timedelta(seconds=RETENTION_S * 2),
    )
    fresh = PictureMove(
        picture_id=library["picture_id"], old_path="c.png", new_path="d.png"
    )
    session.add_all([stale, fresh])
    session.commit()

    assert engine.prune_move_journal(session) == 1
    session.commit()
    assert [row.old_path for row in session.exec(select(PictureMove)).all()] == [
        "c.png"
    ]


# ---------------------------------------------------------------------------
# move_reconciliation_service - classifying and clearing the queue (Phase 5)
# ---------------------------------------------------------------------------


def _reference_folder(library, root="/library/refs", layout=DEFAULT_LAYOUT):
    session = library["session"]
    folder = ReferenceFolder(folder=root, layout=format_layout(layout))
    session.add(folder)
    session.commit()
    return folder.id, root


def _reference_picture(library, folder_id, path, *, project_ids=()):
    session = library["session"]
    project_ids = list(project_ids)
    pic = Picture(
        file_path=path,
        original_file_name=os.path.basename(path),
        reference_folder_id=folder_id,
        project_id=project_ids[0] if project_ids else None,
    )
    session.add(pic)
    session.commit()
    for project_id in project_ids:
        session.add(PictureProjectMember(picture_id=pic.id, project_id=project_id))
    session.commit()
    return pic.id


def test_an_unambiguous_move_is_bucketed_with_its_implied_swap(library):
    session = library["session"]
    folder_id, root = _reference_folder(library)
    old_path = f"{root}/2024 Shoots/a.png"
    new_path = f"{root}/Client · Nordvik/a.png"
    picture_id = _reference_picture(
        library, folder_id, new_path, project_ids=[library["project_id"]]
    )
    reconciliation.record_pending_reviews(session, [(picture_id, old_path, new_path)])
    session.commit()

    summary = reconciliation.pending_summary_in_session(session)
    assert summary["ambiguous"] == []
    assert summary["off_layout"] == []
    assert len(summary["unambiguous"]) == 1
    item = summary["unambiguous"][0]
    assert item["picture_id"] == picture_id
    assert item["removals"] == [{"facet": "project", "name": "2024 Shoots"}]
    assert item["additions"] == [{"facet": "project", "name": "Client · Nordvik"}]

    # Still there: a GET must not consume a row nobody acted on.
    assert session.exec(
        select(ExternalMoveReview).where(ExternalMoveReview.picture_id == picture_id)
    ).first()


def test_leaving_a_shared_project_is_bucketed_ambiguous(library):
    session = library["session"]
    folder_id, root = _reference_folder(library)
    old_path = f"{root}/2024 Shoots/a.png"
    new_path = f"{root}/Client · Nordvik/a.png"
    picture_id = _reference_picture(
        library,
        folder_id,
        new_path,
        project_ids=[library["project_id"], library["other_project_id"]],
    )
    reconciliation.record_pending_reviews(session, [(picture_id, old_path, new_path)])
    session.commit()

    summary = reconciliation.pending_summary_in_session(session)
    assert summary["unambiguous"] == []
    assert len(summary["ambiguous"]) == 1
    item = summary["ambiguous"][0]
    assert item["removals"] == [{"facet": "project", "name": "2024 Shoots"}]
    assert item["current"] == {"project": ["2024 Shoots", "Client · Nordvik"]}


def test_a_move_to_an_unknown_folder_is_bucketed_off_layout(library):
    session = library["session"]
    folder_id, root = _reference_folder(library)
    old_path = f"{root}/2024 Shoots/a.png"
    new_path = f"{root}/_unsorted/a.png"
    picture_id = _reference_picture(
        library, folder_id, new_path, project_ids=[library["project_id"]]
    )
    reconciliation.record_pending_reviews(session, [(picture_id, old_path, new_path)])
    session.commit()

    summary = reconciliation.pending_summary_in_session(session)
    assert summary["unambiguous"] == []
    assert summary["ambiguous"] == []
    assert len(summary["off_layout"]) == 1
    assert summary["off_layout"][0]["removals"] == []
    assert summary["off_layout"][0]["additions"] == []


def test_an_off_layout_row_is_pruned_past_its_retention_window(library):
    """off_layout carries no decision, so it is shown once and then ages out.

    Unlike unambiguous/ambiguous, nothing here waits on the owner - the
    row exists so the screen can say "already followed, nothing to decide"
    at least once, not so it can sit forever as unreachable, unclearable
    state (see docs/backend_architecture.md §24.5).
    """
    from datetime import datetime, timedelta, timezone

    from pixlstash.db_models.picture_move import RETENTION_S

    session = library["session"]
    folder_id, root = _reference_folder(library)
    picture_id = _reference_picture(
        library,
        folder_id,
        f"{root}/_unsorted/a.png",
        project_ids=[library["project_id"]],
    )
    session.add(
        ExternalMoveReview(
            picture_id=picture_id,
            old_path=f"{root}/2024 Shoots/a.png",
            new_path=f"{root}/_unsorted/a.png",
            detected_at=datetime.now(timezone.utc) - timedelta(seconds=RETENTION_S * 2),
        )
    )
    session.commit()

    summary = reconciliation.pending_summary_in_session(session)
    assert summary["off_layout"] == []
    assert (
        session.exec(
            select(ExternalMoveReview).where(
                ExternalMoveReview.picture_id == picture_id
            )
        ).first()
        is None
    )


def test_a_move_that_reconciles_to_nothing_is_pruned_from_the_queue(library):
    session = library["session"]
    folder_id, root = _reference_folder(library)
    old_path = f"{root}/2024 Shoots/2026-08/a.png"
    new_path = f"{root}/2024 Shoots/2026-09/a.png"
    picture_id = _reference_picture(
        library, folder_id, new_path, project_ids=[library["project_id"]]
    )
    reconciliation.record_pending_reviews(session, [(picture_id, old_path, new_path)])
    session.commit()

    summary = reconciliation.pending_summary_in_session(session)
    assert summary == {"unambiguous": [], "ambiguous": [], "off_layout": []}
    assert (
        session.exec(
            select(ExternalMoveReview).where(
                ExternalMoveReview.picture_id == picture_id
            )
        ).first()
        is None
    ), "a row implying nothing must not sit in the queue forever"


def test_a_deleted_pictures_row_is_dropped_rather_than_crashing(library):
    session = library["session"]
    folder_id, root = _reference_folder(library)
    reconciliation.record_pending_reviews(
        session, [(999999, f"{root}/2024 Shoots/a.png", f"{root}/_unsorted/a.png")]
    )
    session.commit()

    assert reconciliation.pending_summary_in_session(session) == {
        "unambiguous": [],
        "ambiguous": [],
        "off_layout": [],
    }


# ---------------------------------------------------------------------------
# The appliers - set and person, the two facets pending_summary never exercises
# ---------------------------------------------------------------------------


def test_add_person_prefers_an_unassigned_face_and_never_steals_one(library):
    """An addition is supposed to be safe. Stealing Sara's face is not."""
    session = library["session"]
    sara = Character(name="Sara (steal-test)")
    mira = Character(name="Mira (steal-test)")
    session.add_all([sara, mira])
    session.commit()

    picture = Picture(file_path="steal-test.png", original_file_name="steal-test.png")
    session.add(picture)
    session.commit()
    sara_face = Face(picture_id=picture.id, character_id=sara.id, face_index=0)
    free_face = Face(picture_id=picture.id, character_id=None, face_index=1)
    session.add_all([sara_face, free_face])
    session.commit()

    changed = reconciliation.add_person(session, picture, mira.id)
    session.commit()

    assert changed is True
    session.refresh(sara_face)
    session.refresh(free_face)
    assert sara_face.character_id == sara.id, "Sara's face must survive an addition"
    assert free_face.character_id == mira.id


def test_add_person_gives_the_first_of_two_equal_faces(library):
    """However the database returns them, the earlier face is taken."""
    session = library["session"]
    mira = Character(name="Mira (tie)")
    picture = Picture(file_path="tie.png", original_file_name="tie.png")
    session.add_all([mira, picture])
    session.commit()
    first = Face(picture_id=picture.id, face_index=0, bbox=[0, 0, 30, 30])
    second = Face(picture_id=picture.id, face_index=1, bbox=[50, 0, 80, 30])
    session.add_all([first, second])
    session.commit()

    session.connection().exec_driver_sql("PRAGMA reverse_unordered_selects = ON")
    assert reconciliation.add_person(session, picture, mira.id) is True
    assert (first.character_id, second.character_id) == (mira.id, None)


def test_add_person_is_a_safe_no_op_when_every_face_already_names_someone(
    library, caplog
):
    """The person left out is logged."""
    session = library["session"]
    sara = Character(name="Sara (no-room)")
    mira = Character(name="Mira (no-room)")
    session.add_all([sara, mira])
    session.commit()

    picture = Picture(file_path="no-room.png", original_file_name="no-room.png")
    session.add(picture)
    session.commit()
    session.add(Face(picture_id=picture.id, character_id=sara.id))
    session.commit()

    name = "pixlstash.services.move_reconciliation_service"
    with caplog.at_level("INFO", logger=name):
        assert reconciliation.add_person(session, picture, mira.id) is False
    faces = session.exec(select(Face).where(Face.picture_id == picture.id)).all()
    assert [f.character_id for f in faces] == [sara.id]
    assert [r.getMessage() for r in caplog.records if r.name == name] == [
        f"Picture {picture.id}: every face in the picture already names someone, "
        f"so person {mira.id} is not added."
    ]


def test_add_person_logs_a_picture_with_no_face(library, caplog):
    """Extraction found no face, so there is none to give; that is logged."""
    session = library["session"]
    mira = Character(name="Mira (no-face)")
    picture = Picture(file_path="no-face.png", original_file_name="no-face.png")
    session.add_all([mira, picture])
    session.commit()
    session.add(Face(picture_id=picture.id, face_index=-1))
    session.commit()

    name = "pixlstash.services.move_reconciliation_service"
    with caplog.at_level("INFO", logger=name):
        assert reconciliation.add_person(session, picture, mira.id) is False
    assert picture.pending_character_id is None
    assert [r.getMessage() for r in caplog.records if r.name == name] == [
        f"Picture {picture.id}: no face was found in the picture, so person "
        f"{mira.id} is not added."
    ]


def test_add_person_keeps_a_different_pending_person(library, caplog):
    """The person left out is logged; the pending person itself is not."""
    session = library["session"]
    bob = Character(name="Bob (pending)")
    alice = Character(name="Alice (pending)")
    session.add_all([bob, alice])
    session.commit()

    picture = Picture(
        file_path="pending-bob.png",
        original_file_name="pending-bob.png",
        pending_character_id=bob.id,
    )
    session.add(picture)
    session.commit()

    name = "pixlstash.services.move_reconciliation_service"
    with caplog.at_level("INFO", logger=name):
        assert reconciliation.add_person(session, picture, alice.id) is False
        assert reconciliation.add_person(session, picture, bob.id) is False
    assert picture.pending_character_id == bob.id
    assert [r.getMessage() for r in caplog.records if r.name == name] == [
        f"Picture {picture.id}: the picture is waiting to be linked to another "
        f"person, so person {alice.id} is not added."
    ]


# ---------------------------------------------------------------------------
# Applying a move: each change is made, already true, or reported with a reason
# ---------------------------------------------------------------------------


def _moved_reference_picture(
    library, file_name, new_folder, layout=DEFAULT_LAYOUT, **fields
):
    """Queue a move of a "2024 Shoots" picture to *new_folder*.

    Returns ``(picture_id, review_id)``. *fields* are set on the picture first.
    """
    session = library["session"]
    folder_id, root = _reference_folder(library, layout=layout)
    old_path = f"{root}/2024 Shoots/{file_name}"
    new_path = f"{root}/{new_folder}/{file_name}"
    picture_id = _reference_picture(
        library, folder_id, new_path, project_ids=[library["project_id"]]
    )
    picture = session.get(Picture, picture_id)
    for key, value in fields.items():
        setattr(picture, key, value)
    session.add(picture)
    reconciliation.record_pending_reviews(session, [(picture_id, old_path, new_path)])
    session.commit()
    review = session.exec(
        select(ExternalMoveReview).where(ExternalMoveReview.picture_id == picture_id)
    ).one()
    return picture_id, review.id


def test_a_move_applied_in_part_reports_the_change_it_left_out(library, caplog):
    """The project changes, the person has no face to take, and that is said.

    It is said in the result, not in a log line per picture: an "Apply all"
    over many pictures logs its refusals once, in :func:`apply_reviews`.
    """
    session = library["session"]
    picture_id, review_id = _moved_reference_picture(
        library, "part.png", "Client · Nordvik/Mira"
    )
    session.add(Face(picture_id=picture_id, face_index=-1))
    session.commit()

    name = "pixlstash.services.move_reconciliation_service"
    with caplog.at_level("INFO", logger=name):
        changed, skipped = reconciliation._apply_or_dismiss(
            session, [review_id], apply_changes=True
        )

    assert [r.getMessage() for r in caplog.records if r.name == name] == []

    assert changed == [picture_id]
    assert session.get(Picture, picture_id).project_id == library["other_project_id"]
    assert skipped == [
        {
            "review_id": review_id,
            "reasons": [
                'Person "Mira" was not added: no face was found in the picture.'
            ],
        }
    ]


def test_a_move_with_a_refused_name_changes_nothing(library):
    """The set's name is not unique, so the project swap beside it is not made
    either: the picture stays where it was, as for a locked set."""
    session = library["session"]
    session.add_all([PictureSet(name="Summer"), PictureSet(name="Summer")])
    session.commit()
    picture_id, review_id = _moved_reference_picture(
        library, "refused.png", "Client · Nordvik/Summer"
    )

    changed, skipped = reconciliation._apply_or_dismiss(
        session, [review_id], apply_changes=True
    )

    assert changed == []
    assert session.get(Picture, picture_id).project_id == library["project_id"]
    assert skipped == [
        {
            "review_id": review_id,
            "reasons": [
                'Nothing was changed: set "Summer" could not be added, as more '
                "than one set has that name."
            ],
        }
    ]


def test_a_move_to_the_person_a_picture_already_waits_for_is_not_a_skip(library):
    """Pending for Mira and moved into Mira's folder: nothing is left to do."""
    session = library["session"]
    picture_id, review_id = _moved_reference_picture(
        library,
        "waiting.png",
        "2024 Shoots/Mira",
        pending_character_id=library["person_id"],
    )

    changed, skipped = reconciliation._apply_or_dismiss(
        session, [review_id], apply_changes=True
    )

    assert (changed, skipped) == ([], [])
    assert (
        session.get(Picture, picture_id).pending_character_id == (library["person_id"])
    )


def test_a_move_of_a_picture_in_the_scrapheap_gives_that_reason(library):
    session = library["session"]
    picture_id, review_id = _moved_reference_picture(
        library, "scrapped.png", "Client · Nordvik", deleted=True
    )

    changed, skipped = reconciliation._apply_or_dismiss(
        session, [review_id], apply_changes=True
    )

    assert changed == []
    assert skipped == [
        {
            "review_id": review_id,
            "reasons": ["Nothing was changed: the picture is in the Scrapheap."],
        }
    ]
    assert session.get(Picture, picture_id).project_id == library["project_id"]


def test_a_move_into_a_tag_folder_says_tags_are_not_changed(library):
    """A layout may name tags, but a move only reconciles project, set and person."""
    session = library["session"]
    tagged = Picture(file_path="tagged.png", original_file_name="tagged.png")
    session.add(tagged)
    session.commit()
    session.add(Tag(picture_id=tagged.id, tag="sunset"))
    session.commit()
    _, review_id = _moved_reference_picture(
        library,
        "tag.png",
        "2024 Shoots/sunset",
        layout=Layout(segments=((Facet.PROJECT,), (Facet.TAG,))),
    )

    changed, skipped = reconciliation._apply_or_dismiss(
        session, [review_id], apply_changes=True
    )

    assert changed == []
    assert skipped == [
        {
            "review_id": review_id,
            "reasons": [
                'Nothing was changed: tag "sunset" could not be added, as a move '
                "does not change tags."
            ],
        }
    ]


def test_remove_person_clears_only_that_characters_face(library):
    session = library["session"]
    sara = Character(name="Sara (remove-test)")
    mira = Character(name="Mira (remove-test)")
    session.add_all([sara, mira])
    session.commit()

    picture = Picture(file_path="remove-test.png", original_file_name="remove-test.png")
    session.add(picture)
    session.commit()
    sara_face = Face(picture_id=picture.id, character_id=sara.id, face_index=0)
    mira_face = Face(picture_id=picture.id, character_id=mira.id, face_index=1)
    session.add_all([sara_face, mira_face])
    session.commit()

    assert reconciliation._remove_person(session, picture, sara.id) is True
    session.commit()
    session.refresh(sara_face)
    session.refresh(mira_face)
    assert sara_face.character_id is None
    assert mira_face.character_id == mira.id, "removing Sara must not touch Mira"


def test_add_and_remove_set_membership(library):
    from pixlstash.db_models import PictureSetMember

    session = library["session"]
    picture_set = PictureSet(name="Summer (add-remove-test)")
    session.add(picture_set)
    session.commit()

    picture = session.get(Picture, library["picture_id"])
    assert reconciliation._add_set(session, picture, picture_set.id) is True
    session.commit()
    assert reconciliation._add_set(session, picture, picture_set.id) is False, (
        "adding twice is a no-op"
    )

    assert reconciliation._remove_set(session, picture, picture_set.id) is True
    session.commit()
    members = session.exec(
        select(PictureSetMember).where(
            PictureSetMember.picture_id == picture.id,
            PictureSetMember.set_id == picture_set.id,
        )
    ).all()
    assert members == []


# ---------------------------------------------------------------------------
# Phase 4c: moving an existing library onto its layout
#
# The one gesture in this release that deliberately moves everything, and the
# reason it needs its own cases is that it is NOT the move-when-false rule: a
# flat library parses against nothing, is never false, and is exactly what the
# rule leaves alone. What follows is therefore mostly the cases the rule has no
# opinion on at all.
# ---------------------------------------------------------------------------


def test_the_migration_files_a_flat_library_the_rule_would_never_touch():
    # The headline case. ``relocate`` says None here - correctly, under the
    # rule - and the migration says where it goes.
    assert relocate("", facets(projects=["2024 Shoots"]), DEFAULT_LAYOUT, KNOWN) is None
    assert (
        migrate_destination("", facets(projects=["2024 Shoots"]), DEFAULT_LAYOUT)
        == "2024 Shoots"
    )


def test_the_migration_leaves_a_picture_the_layout_cannot_place():
    # Nothing files it, so ``render`` would answer ``Unassigned``. Sweeping it
    # there is opt-in, not the default.
    assert migrate_destination("", facets(), DEFAULT_LAYOUT) is None
    # ...from wherever it is. A date folder is not a reason to move a picture
    # the layout has no name for.
    assert migrate_destination("2024/2024-08-15", facets(), DEFAULT_LAYOUT) is None


def test_the_sweep_puts_the_unplaceable_in_the_unfiled_folder():
    # Asked for, every picture nothing files lands in one folder, flattened
    # like everything else; one already there stays.
    for folder in ("", "2024/2024-08-15", f"{DEFAULT_LAYOUT.unfiled}/2024"):
        assert (
            migrate_destination(folder, facets(), DEFAULT_LAYOUT, sweep_unfiled=True)
            == DEFAULT_LAYOUT.unfiled
        )
    assert (
        migrate_destination(
            DEFAULT_LAYOUT.unfiled, facets(), DEFAULT_LAYOUT, sweep_unfiled=True
        )
        is None
    )
    # And it changes nothing for a picture the layout can place.
    assert (
        migrate_destination(
            "", facets(projects=["2024 Shoots"]), DEFAULT_LAYOUT, sweep_unfiled=True
        )
        == "2024 Shoots"
    )


def test_the_migration_flattens_a_folder_of_the_owners_own():
    """The migration is the one gesture where a folder of the owner's own is not
    an override. A dated library - what most libraries are before they have a
    layout - would otherwise migrate nothing at all, since none of ``2024/
    2024-08-15`` names anything the layout knows. ``match_destination`` keeps
    refusing the same folders: the rule never sweeps them, the button does."""
    filed = facets(projects=["2024 Shoots"])
    for folder in ("_unsorted", "2024/2024-08-15", "Archive/2019/Weddings"):
        assert migrate_destination(folder, filed, DEFAULT_LAYOUT) == "2024 Shoots"
        assert match_destination(folder, filed, DEFAULT_LAYOUT, KNOWN) is None
    # The automatic rule still leaves them alone.
    assert relocate("2024/2024-08-15", filed, DEFAULT_LAYOUT, KNOWN) is None


def test_the_migration_leaves_a_picture_already_where_the_layout_wants_it():
    assert (
        migrate_destination(
            "2024 Shoots/Mira",
            facets(projects=["2024 Shoots"], people=["Mira"]),
            DEFAULT_LAYOUT,
        )
        is None
    )


def test_the_migration_flattens_the_owners_own_subfolders_too():
    """Unlike ``relocate``, which carries ``2026-08`` across. The migration
    puts every picture exactly where ``render`` says, and a date tail was the
    arrangement the layout replaces; two files of one name meeting is what the
    suffix rule is for."""
    assert (
        migrate_destination(
            "2024 Shoots/Mira/2026-08",
            facets(projects=["Client Nordvik"], people=["Mira"]),
            DEFAULT_LAYOUT,
        )
        == "Client Nordvik/Mira"
    )
    assert (
        relocate(
            "2024 Shoots/Mira/2026-08",
            facets(projects=["Client Nordvik"], people=["Mira"]),
            DEFAULT_LAYOUT,
            KNOWN,
        )
        == "Client Nordvik/Mira/2026-08"
    )
    # Even when the prefix is already right: a subfolder below it is not where
    # the layout puts the picture.
    assert (
        migrate_destination(
            "Client Nordvik/Mira/raw",
            facets(projects=["Client Nordvik"], people=["Mira"]),
            DEFAULT_LAYOUT,
        )
        == "Client Nordvik/Mira"
    )


def test_the_unfiled_folder_is_not_a_level_the_migration_nests_under():
    filed = facets(projects=["2024 Shoots"])
    assert migrate_destination(DEFAULT_LAYOUT.unfiled, filed, DEFAULT_LAYOUT) == (
        "2024 Shoots"
    )
    # And at depth: nothing of the old path survives, ``Unassigned`` included, so
    # no permanent ``Unassigned`` is ever left inside a project folder.
    assert (
        migrate_destination(f"{DEFAULT_LAYOUT.unfiled}/2026-08", filed, DEFAULT_LAYOUT)
        == "2024 Shoots"
    )


def test_a_path_the_layout_cannot_read_is_not_migrated_either():
    # Refused whole rather than tidied up, exactly as ``is_true`` refuses it.
    # Rewriting the prefix would silently drop the tail it could not parse.
    assert (
        migrate_destination(
            "2024 Shoots/../Mira", facets(projects=["2024 Shoots"]), DEFAULT_LAYOUT
        )
        is None
    )


def _plant(library, relative_path, *, filed=True):
    """Put one more picture on the disk and in the database. Returns its id."""
    session, root = library["session"], library["root"]
    absolute = os.path.join(root, *relative_path.split("/"))
    os.makedirs(os.path.dirname(absolute), exist_ok=True)
    with open(absolute, "wb") as handle:
        handle.write(relative_path.encode())
    picture = Picture(
        file_path=relative_path,
        original_file_name=os.path.basename(relative_path),
        project_id=library["project_id"] if filed else None,
    )
    session.add(picture)
    session.commit()
    if filed:
        session.add(
            PictureProjectMember(
                picture_id=picture.id, project_id=library["project_id"]
            )
        )
        session.add(Face(picture_id=picture.id, character_id=library["person_id"]))
        session.commit()
    return picture.id


def _settled(library):
    """Put the fixture's picture where the migration would put it.

    The fixture keeps it under the owner's own ``2026-08`` folder for the
    rule's tail-carrying tests; the migration flattens that folder, so a test
    counting *other* moves settles it first.
    """
    session, root = library["session"], library["root"]
    old = os.path.join(root, "2024 Shoots", "Mira", "2026-08", "0412.png")
    new = os.path.join(root, "2024 Shoots", "Mira", "0412.png")
    os.replace(old, new)
    picture = session.get(Picture, library["picture_id"])
    picture.file_path = "2024 Shoots/Mira/0412.png"
    session.add(picture)
    session.commit()


def test_the_migration_plans_a_flat_library_and_leaves_the_unfilable(library):
    session, root = library["session"], library["root"]
    _settled(library)
    filed = _plant(library, "0001.png")
    unfilable = _plant(library, "0002.png", filed=False)

    plan, skipped, examined, last_id = migration.plan_migration(session, root)

    assert skipped == []
    assert examined == 3  # the fixture's picture plus these two
    assert last_id == max(filed, unfilable)
    # The fixture's own picture is already where the layout wants it, and the
    # unfilable one stays put, so exactly one move is planned.
    assert [move.picture_id for move in plan] == [filed]
    assert plan[0].stored_path == "2024 Shoots/Mira/0001.png"


def test_a_collision_is_suffixed_and_never_overwrites_the_file_already_there(library):
    session, root = library["session"], library["root"]
    first = _plant(library, "a/0001.png")
    second = _plant(library, "b/0001.png")

    # ``a/`` and ``b/`` are folders of the owner's own, and the migration
    # flattens them, so two files of one name arrive at one folder: the second
    # is suffixed in the plan, not refused.
    plan, skipped, _examined, _last = migration.plan_migration(session, root)
    assert skipped == []
    moved = {move.picture_id: move.stored_path for move in plan}
    assert moved[first] == "2024 Shoots/Mira/0001.png"
    assert moved[second] == "2024 Shoots/Mira/0001-2.png"

    # And a file already sitting at the destination is never the one renamed.
    third = _plant(library, "0001.png")
    fourth_path = os.path.join(root, "2024 Shoots", "Mira", "0001.png")
    os.makedirs(os.path.dirname(fourth_path), exist_ok=True)
    with open(fourth_path, "wb") as handle:
        handle.write(b"somebody else's file")

    plan, _skipped, _examined, _last = migration.plan_migration(session, root)
    moved = {move.picture_id: move.stored_path for move in plan}
    assert moved[first] == "2024 Shoots/Mira/0001-2.png"
    assert moved[second] == "2024 Shoots/Mira/0001-3.png"
    assert moved[third] == "2024 Shoots/Mira/0001-4.png"

    migration.apply_moves(session, plan, image_root=root)
    session.commit()
    # The file that was already sitting there is untouched, which is the whole
    # point of suffixing the file being moved rather than the one in the way.
    with open(fourth_path, "rb") as handle:
        assert handle.read() == b"somebody else's file"
    for name in ("0001-2.png", "0001-3.png", "0001-4.png"):
        assert os.path.isfile(os.path.join(root, "2024 Shoots", "Mira", name))


def test_the_automatic_path_still_refuses_a_taken_destination(library):
    """``uniquify`` is opt-in: the rule's own moves must not start renaming."""
    session, root = library["session"], library["root"]
    _swap_project(library)
    taken = os.path.join(root, "Client · Nordvik", "Mira", "2026-08", "0412.png")
    os.makedirs(os.path.dirname(taken), exist_ok=True)
    with open(taken, "wb") as handle:
        handle.write(b"in the way")

    plan, skipped = engine.plan_moves(session, [library["picture_id"]], root)
    assert plan == []
    assert skipped == [(library["picture_id"], "destination_taken")]


def test_the_migration_is_resumable_by_id_and_idempotent_when_rerun(library):
    session, root = library["session"], library["root"]
    _settled(library)
    first = _plant(library, "0001.png")
    second = _plant(library, "0002.png")

    # One picture per pass, exactly as the route's windows work.
    cursor, moved = 0, []
    for _ in range(4):
        plan, _skipped, examined, last_id = migration.plan_migration(
            session, root, after_id=cursor, limit=1
        )
        moved.extend(migration.apply_moves(session, plan, image_root=root))
        session.commit()
        if examined < 1:
            break
        cursor = last_id
    assert sorted(moved) == sorted([first, second])

    # Re-running finishes nothing because there is nothing left: a picture
    # already where the layout wants it plans no move. That is the resumability
    # story - no checkpoint table, just an idempotent plan.
    plan, skipped, _examined, _last = migration.plan_migration(session, root)
    assert (plan, skipped) == ([], [])


def test_one_undo_puts_every_migrated_file_back(library):
    session, root = library["session"], library["root"]
    first = _plant(library, "0001.png")
    second = _plant(library, "sub/0002.png")

    plan, _skipped, _examined, _last = migration.plan_migration(session, root)
    targets = [move.picture_id for move in plan]
    before = capture_state_in_session(session, targets)
    migration.apply_moves(session, plan, image_root=root)
    after = capture_state_in_session(session, targets)
    operation = record_operation_in_session(
        session,
        op_type=engine.OP_LAYOUT_MOVE,
        before=before,
        after=after,
        batch_id=migration.new_batch_id(),
        commit=False,
    )
    session.commit()
    assert operation is not None
    assert os.path.isfile(os.path.join(root, "2024 Shoots", "Mira", "0001.png"))

    import json

    apply_state_in_session(
        session, json.loads(operation.before_state), "undo", image_root=root
    )
    session.commit()
    assert session.get(Picture, first).file_path == "0001.png"
    assert session.get(Picture, second).file_path == "sub/0002.png"
    assert os.path.isfile(os.path.join(root, "0001.png"))
    assert os.path.isfile(os.path.join(root, "sub", "0002.png"))


def test_a_migration_batch_id_is_one_this_route_would_accept_back():
    """Minted here, validated there. The two must not drift apart, or a client
    echoing the id it was given loses the grouping that makes the run one undo."""
    assert _MIGRATION_BATCH_ID_RE.match(migration.new_batch_id())
    assert not _MIGRATION_BATCH_ID_RE.match("cli-anything")


def test_a_destination_on_another_volume_is_refused_rather_than_attempted(
    library, monkeypatch
):
    """A mount point inside the library is not a slow move, it is no move:
    ``publish_no_clobber`` claims the name with ``os.link`` and then
    ``os.replace`` (on Windows, ``os.rename``), and each raises EXDEV. So it has to leave the plan, or the
    file silently stays put while the pass reports a clean finish.

    Forced through ``same_device``, which exists as its own function for exactly
    this - `tmp_path` puts both directories on one filesystem on every machine
    this suite runs on, so the real branch is unreachable here.
    """
    session, root = library["session"], library["root"]
    _settled(library)
    moving = _plant(library, "0001.png")

    plan, skipped, _examined, _last = migration.plan_migration(session, root)
    assert [move.picture_id for move in plan] == [moving] and skipped == []

    monkeypatch.setattr(migration, "same_device", lambda source, target: False)
    plan, skipped, _examined, _last = migration.plan_migration(session, root)
    assert plan == []
    assert skipped == [(moving, "destination_other_volume")]
    # The claim it took while planning is given back, so a later picture of the
    # same name is not refused for a move that is never going to happen.
    assert not os.path.exists(os.path.join(root, "2024 Shoots", "Mira", "0001.png"))

    preview = migration.preview_in_session(session, root)
    assert preview["picture_count"] == 0
    assert preview["cross_volume_count"] == 1
    assert preview["skipped_counts"] == {"destination_other_volume": 1}


def test_the_device_probe_reads_a_folder_that_does_not_exist_yet(library):
    """The destination folder the migration is about to create has no device of
    its own; the one it will get is its nearest existing ancestor's."""
    root = library["root"]
    assert migration._nearest_existing(
        os.path.join(root, "not", "yet", "created")
    ) == os.path.abspath(root)


def test_the_preview_counts_the_move_without_making_it(library):
    session, root = library["session"], library["root"]
    _settled(library)
    filed = _plant(library, "0001.png")
    _plant(library, "0002.png", filed=False)

    preview = migration.preview_in_session(session, root)

    assert preview["layout"] == format_layout(DEFAULT_LAYOUT)
    # The fixture's picture is already in place and the unfiled one stays put.
    assert preview["picture_count"] == 1
    assert preview["folder_count"] == 1
    assert preview["samples"] == [
        {"picture_id": filed, "from": "0001.png", "to": "2024 Shoots/Mira/0001.png"}
    ]
    assert preview["collision_count"] == 0
    assert preview["cross_volume_count"] == 0
    assert preview["skipped_counts"] == {}
    # Nothing moved: it is a count, and the file is still where it was.
    assert os.path.isfile(os.path.join(root, "0001.png"))


def test_the_sweep_is_previewed_and_run_with_the_same_flag(library):
    session, root = library["session"], library["root"]
    _settled(library)
    loose = _plant(library, "2024/0002.png", filed=False)

    assert migration.preview_in_session(session, root)["picture_count"] == 0
    preview = migration.preview_in_session(session, root, sweep_unfiled=True)
    assert preview["picture_count"] == 1
    assert preview["samples"] == [
        {"picture_id": loose, "from": "2024/0002.png", "to": "Unassigned/0002.png"}
    ]
    assert [row["path"] for row in preview["tree"] if row["is_new"]] == ["Unassigned"]

    result = migration.run_migration_pass(
        _StubVault(session, root), after_id=0, sweep_unfiled=True
    )
    assert result["moved_picture_ids"] == [loose]
    assert session.get(Picture, loose).file_path == "Unassigned/0002.png"
    assert os.path.isfile(os.path.join(root, "Unassigned", "0002.png"))


def test_the_preview_counts_a_collision_and_names_the_suffixed_path(library):
    session, root = library["session"], library["root"]
    _plant(library, "0001.png")
    taken = os.path.join(root, "2024 Shoots", "Mira", "0001.png")
    os.makedirs(os.path.dirname(taken), exist_ok=True)
    with open(taken, "wb") as handle:
        handle.write(b"somebody else's file")

    preview = migration.preview_in_session(session, root)
    assert preview["collision_count"] == 1
    assert preview["collisions"][0]["to"] == "2024 Shoots/Mira/0001-2.png"


def test_the_preview_of_a_library_with_no_layout_is_zero_rather_than_absent(library):
    session, root = library["session"], library["root"]
    settings = session.exec(select(LibrarySettings)).first()
    settings.layout = None
    session.add(settings)
    session.commit()

    preview = migration.preview_in_session(session, root)
    assert preview["layout"] is None
    # Every cost reads as a number, because the screen reads them all
    # unconditionally and a missing key is a rendering bug, not a state.
    assert preview["picture_count"] == 0
    assert preview["cross_volume_count"] == 0
    assert preview["skipped_counts"] == {}
    assert preview["tree"] == []


def _drawable_library(library):
    """A tree with something of every kind in it, for the preview's ``tree``.

    Five folders end up worth a row, and the two that do not are the point as
    much as the five: the library root, which is never a row of its own, and
    ``2024 Shoots``, which holds no picture and receives none because the layout
    only ever puts things one level below it.
    """
    session = library["session"]
    # The fixture's own picture leaves 2024 Shoots/Mira/2026-08 for the other
    # project. The migration flattens, so the owner's own 2026-08 tail is not
    # carried: it lands in Client · Nordvik/Mira.
    _swap_project(library)
    _plant(library, "0001.png")  # root -> 2024 Shoots/Mira
    _plant(library, "0002.png", filed=False)  # nothing files it, so it stays
    # An owner's own folder, flattened too, and named so it sorts ahead of
    # every busier folder: a cap that ordered by path would keep it.
    _plant(library, "00 Loose/0003.png")  # -> 2024 Shoots/Mira

    # A person with no folder on disk yet, so one row comes back is_new.
    nova = Character(name="Nova")
    session.add(nova)
    session.commit()
    with_nova = _plant(library, "0005.png", filed=False)
    picture = session.get(Picture, with_nova)
    picture.project_id = library["project_id"]
    session.add(picture)
    session.add(
        PictureProjectMember(picture_id=with_nova, project_id=library["project_id"])
    )
    session.add(Face(picture_id=with_nova, character_id=nova.id))
    session.commit()


def test_the_preview_draws_the_tree_the_layout_would_make(library):
    session, root = library["session"], library["root"]
    _drawable_library(library)

    tree = migration.preview_in_session(session, root)["tree"]

    assert tree == [
        {
            # The library root itself. Three pictures sit here and two leave;
            # without this row that was invisible (#1161).
            "path": "",
            "name": "",
            "depth": 0,
            "have": 3,
            "arriving": 0,
            "leaving": 2,
            "is_new": False,
        },
        {
            "path": "00 Loose",
            "name": "00 Loose",
            "depth": 0,
            "have": 1,
            "arriving": 0,
            "leaving": 1,
            "is_new": False,
        },
        {
            "path": "2024 Shoots/Mira",
            "name": "Mira",
            "depth": 1,
            "have": 0,
            "arriving": 2,
            "leaving": 0,
            "is_new": False,
        },
        {
            "path": "2024 Shoots/Mira/2026-08",
            "name": "2026-08",
            "depth": 2,
            "have": 1,
            "arriving": 0,
            "leaving": 1,
            "is_new": False,
        },
        {
            "path": "2024 Shoots/Nova",
            "name": "Nova",
            "depth": 1,
            "have": 0,
            "arriving": 1,
            "leaving": 0,
            "is_new": True,
        },
        {
            "path": "Client · Nordvik/Mira",
            "name": "Mira",
            "depth": 1,
            "have": 0,
            "arriving": 1,
            "leaving": 0,
            "is_new": True,
        },
    ]


def test_the_tree_draws_the_library_root_when_pictures_are_in_it(library):
    """Three pictures sit at the root and two of them leave it, and that is a row.

    It was left out until #1161 on the grounds that the root is what every path
    is relative to. But with the unfiled sweep off the root is exactly where the
    pictures the layout cannot place stay, and a tree drawing every folder
    except that one read as "nothing was left behind". It is still not
    synthetic: it is a row only while pictures are actually in it, which is the
    same rule every other row is in the list under.
    """
    session, root = library["session"], library["root"]
    _drawable_library(library)

    tree = migration.preview_in_session(session, root)["tree"]
    (root_row,) = [entry for entry in tree if entry["path"] == ""]
    assert root_row["have"] == 3
    assert root_row["leaving"] == 2
    assert root_row["is_new"] is False
    assert [entry["path"] for entry in tree] == sorted(
        entry["path"] for entry in tree
    ), "path order is what lets the screen indent on depth without re-sorting"


def test_the_tree_is_never_capped(library):
    """A tree of sixty rows and "...and 299 more folders" was the version before
    this one, and the 299 were the date folders the owner wanted to check."""
    session, root = library["session"], library["root"]
    _drawable_library(library)
    for n in range(80):
        _plant(library, f"2024/2024-08-{n:02d}/{n:04d}.png")

    preview = migration.preview_in_session(session, root)
    assert (
        len([row for row in preview["tree"] if row["path"].startswith("2024/")]) == 80
    )
    assert "tree_truncated" not in preview


def test_the_tree_of_an_empty_library_is_empty_rather_than_a_root_row(library):
    session, root = library["session"], library["root"]
    for picture in session.exec(select(Picture)).all():
        session.delete(picture)
    session.commit()

    preview = migration.preview_in_session(session, root)
    assert preview["tree"] == []


def test_a_suffixed_picture_carries_its_sidecar_under_the_same_suffix(library):
    """A sidecar pairs with its picture by stem, so the collision suffix has to
    reach it too - otherwise it lands beside a picture it no longer names, on
    top of the sidecar of whatever file was already sitting there."""
    session, root = library["session"], library["root"]
    moving = _plant(library, "0001.png")
    with open(os.path.join(root, "0001.txt"), "w") as handle:
        handle.write("a caption")
    session.get(Picture, moving).tags_file = os.path.join(root, "0001.txt")
    session.commit()

    # Somebody else's 0001.png is already where the layout would put ours, with
    # its own sidecar beside it.
    taken = os.path.join(root, "2024 Shoots", "Mira")
    os.makedirs(taken, exist_ok=True)
    for name, body in (("0001.png", b"theirs"), ("0001.txt", b"their caption")):
        with open(os.path.join(taken, name), "wb") as handle:
            handle.write(body)

    plan, _skipped, _examined, _last = migration.plan_migration(session, root)
    migration.apply_moves(session, plan, image_root=root)
    session.commit()

    assert session.get(Picture, moving).tags_file == os.path.join(taken, "0001-2.txt")
    assert os.path.isfile(os.path.join(taken, "0001-2.txt"))
    with open(os.path.join(taken, "0001.txt"), "rb") as handle:
        assert handle.read() == b"their caption"


def test_a_move_that_keeps_the_file_name_keeps_the_sidecar_name(library):
    """The 4b path is unchanged by the suffix logic above: same name, same
    sidecar name, only the folder moves."""
    session, root = library["session"], library["root"]
    folder = os.path.join(root, "2024 Shoots", "Mira", "2026-08")
    with open(os.path.join(folder, "0412.txt"), "w") as handle:
        handle.write("a caption")
    session.get(Picture, library["picture_id"]).tags_file = os.path.join(
        folder, "0412.txt"
    )
    session.commit()
    _swap_project(library)

    plan, _skipped = engine.plan_moves(session, [library["picture_id"]], root)
    engine.apply_moves(session, plan, image_root=root)
    session.commit()

    moved_to = os.path.join(root, "Client · Nordvik", "Mira", "2026-08", "0412.txt")
    assert session.get(Picture, library["picture_id"]).tags_file == moved_to
    assert os.path.isfile(moved_to)


class _StubVault:
    """Just enough vault for ``run_migration_pass``: a root, a writer and holds.

    ``run_task`` runs the closure on this session rather than queueing it,
    which is the only reason this file can exercise the pass at all without a
    ``Server``. What is under test is the pass's own arithmetic — the cursor,
    ``done``, the batch grouping and what lands in ``skipped`` — none of which
    is about the queue.
    """

    def __init__(self, session, image_root):
        self.image_root = image_root
        self.db = self
        self.unprocessable_images = UnprocessableImageRegistry()
        self._session = session

    def run_task(self, fn, *args, priority=None):
        return fn(self._session, *args)

    def run_immediate_read_task(self, fn, *args):
        return fn(self._session, *args)


def test_the_run_reports_a_cursor_and_only_says_done_at_the_end(library):
    """The mutation this covers: hardcoding ``done`` to True moved 200 pictures
    and told the client the library was migrated. Nothing else in the suite
    calls ``run_migration_pass`` on a library with pictures in it."""
    session, root = library["session"], library["root"]
    _settled(library)
    vault = _StubVault(session, root)
    planted = [_plant(library, f"{n:04d}.png") for n in range(1, 4)]

    # The window covers the fixture's own picture too, so the first pass sees
    # it and one of the planted ones.
    first = migration.run_migration_pass(vault, after_id=0, limit=2)
    assert first["done"] is False, "there are pictures behind the window"
    assert first["examined"] == 2
    assert first["next_after_id"] == planted[0]
    assert first["operation_id"] is not None

    moved = list(first["moved_picture_ids"])
    cursor, passes = first["next_after_id"], 1
    while True:
        result = migration.run_migration_pass(vault, after_id=cursor, limit=2)
        moved.extend(result["moved_picture_ids"])
        passes += 1
        assert result["next_after_id"] >= cursor, "the cursor must never go back"
        if result["done"]:
            break
        cursor = result["next_after_id"]
    assert passes > 1, "done must not be true on the first window"
    assert sorted(moved) == sorted(planted)
    for picture_id in planted:
        assert session.get(Picture, picture_id).file_path.startswith(
            "2024 Shoots/Mira/"
        )


def test_every_pass_of_one_migration_is_one_undo(library):
    """The acceptance criterion, and it needs *two* passes to mean anything: one
    `batch_id` over both, and undoing either reverts them together."""
    session, root = library["session"], library["root"]
    vault = _StubVault(session, root)
    planted = [_plant(library, f"{n:04d}.png") for n in range(1, 4)]
    batch_id = migration.new_batch_id()

    cursor, operations = 0, []
    while True:
        result = migration.run_migration_pass(
            vault, after_id=cursor, limit=2, batch_id=batch_id, source="ui"
        )
        if result["operation_id"] is not None:
            operations.append(result["operation_id"])
        if result["done"]:
            break
        cursor = result["next_after_id"]

    assert len(operations) == 2, "the point is that this is more than one row"
    rows = session.exec(select(Operation).where(Operation.id.in_(operations))).all()
    assert {row.batch_id for row in rows} == {batch_id}

    # Undoing the *later* one reverts the whole batch, which is what makes the
    # run a single Ctrl+Z rather than one per pass.
    undo_in_session(session, operations[-1], image_root=root)
    for picture_id in planted:
        picture = session.get(Picture, picture_id)
        assert picture.file_path == f"{planted.index(picture_id) + 1:04d}.png"
        assert os.path.isfile(os.path.join(root, picture.file_path))


def _log_change(session, picture_id, score, **operation_context):
    """Record one undoable change to *picture_id*'s score in the History."""
    record_operation_in_session(
        session,
        op_type="test.change",
        before={str(picture_id): {FACET_SCORE: score - 1}},
        after={str(picture_id): {FACET_SCORE: score}},
        **operation_context,
    )


@pytest.mark.parametrize("how", ["preview", "run"])
def test_a_migration_lists_a_folder_once_for_all_its_xmp_files(
    library, monkeypatch, how
):
    """Once while it plans, also when the preview takes several windows, and the
    new folder once when every picture of the pass is in it."""
    session, root = library["session"], library["root"]
    _settled(library)
    for number in range(1, 4):
        _plant(library, f"000{number}.png")
        with open(os.path.join(root, f"000{number}.xmp"), "w"):
            pass
    new = os.path.join(root, "2024 Shoots", "Mira")
    pictures = ["0001.png", "0002.png", "0003.png", "0412.png"]
    real_listdir = os.listdir
    listed = []

    def listdir(path="."):
        if str(path).startswith(root):
            names = real_listdir(path)
            listed.append((path, sorted(n for n in names if n.endswith(".png"))))
            return names
        return real_listdir(path)

    monkeypatch.setattr(os, "listdir", listdir)
    if how == "preview":
        monkeypatch.setattr(migration, "MIGRATION_BATCH", 2)
        assert migration.preview_in_session(session, root)["picture_count"] == 3
        assert listed == [(root, pictures[:3])]
        return
    migration.run_migration_pass(_StubVault(session, root))
    assert listed == [(root, pictures[:3]), (new, pictures)]
    assert sorted(n for n in real_listdir(new) if n.endswith(".xmp")) == [
        "0001.xmp",
        "0002.xmp",
        "0003.xmp",
    ]


def test_a_pass_refused_for_its_batch_renames_nothing(library, monkeypatch):
    """A later pass of a migration another change has landed on is refused
    before its renames, not after them with every file put back."""
    session, root = library["session"], library["root"]
    _settled(library)
    vault = _StubVault(session, root)
    first = _plant(library, "0001.png")
    batch_id = migration.new_batch_id()
    migration.run_migration_pass(
        vault, after_id=0, limit=2, batch_id=batch_id, source="ui"
    )
    _log_change(session, library["picture_id"], 1)
    _plant(library, "0002.png")
    real_move = migration.move_planned_files
    renamed = []

    def _move(plan, **kwargs):
        renamed.extend(plan)
        return real_move(plan, **kwargs)

    monkeypatch.setattr(migration, "move_planned_files", _move)

    with pytest.raises(HTTPException) as refused:
        migration.run_migration_pass(
            vault, after_id=first, limit=2, batch_id=batch_id, source="ui"
        )
    assert refused.value.status_code == 409
    assert renamed == []
    assert os.path.isfile(os.path.join(root, "0002.png"))


def test_move_to_match_refused_for_its_batch_renames_nothing(library, monkeypatch):
    session, root = library["session"], library["root"]
    session.add(
        PictureProjectMember(
            picture_id=library["picture_id"], project_id=library["other_project_id"]
        )
    )
    session.get(Picture, library["picture_id"]).project_id = library["other_project_id"]
    session.commit()
    batch_id = "cli-match-buried1"
    _log_change(session, library["picture_id"], 1, batch_id=batch_id)
    _log_change(session, library["picture_id"], 2)
    real_apply = engine.apply_moves
    renamed = []

    def _apply(session, plan, **kwargs):
        renamed.extend(plan)
        return real_apply(session, plan, **kwargs)

    monkeypatch.setattr(engine, "apply_moves", _apply)

    with pytest.raises(HTTPException) as refused:
        engine.move_to_match(
            _StubVault(session, root), [library["picture_id"]], batch_id=batch_id
        )
    assert refused.value.status_code == 409
    assert renamed == []
    assert os.path.isfile(
        os.path.join(root, "2024 Shoots", "Mira", "2026-08", "0412.png")
    )


def test_a_planned_file_that_could_not_be_moved_is_reported_not_dropped(
    library, monkeypatch
):
    """Without this the picture is in neither `moved_picture_ids` nor `skipped`,
    the pass still says `done`, and the only trace is a log line — a clean
    finish reported over a file that never moved."""
    session, root = library["session"], library["root"]
    _settled(library)
    vault = _StubVault(session, root)
    stubborn = _plant(library, "0001.png")
    monkeypatch.setattr(migration, "move_planned_files", lambda *a, **k: [])

    result = migration.run_migration_pass(vault, after_id=0, limit=10)
    assert result["moved_picture_ids"] == []
    assert result["skipped"] == [{"picture_id": stubborn, "reason": "move_failed"}]


# ---------------------------------------------------------------------------
# The crash window: a file that moved and a row that did not follow
# ---------------------------------------------------------------------------


def _purge(library, picture_ids):
    """Run one MissingFilePurgeTask over the named pictures."""
    from pixlstash.tasks.missing_file_purge_task import MissingFilePurgeTask

    session, root = library["session"], library["root"]
    pictures = [session.get(Picture, pid) for pid in picture_ids]
    task = MissingFilePurgeTask(_StubVault(session, root), pictures)
    result = task._run_task()
    session.expire_all()
    return result


def test_a_move_that_crashed_before_the_row_was_written_is_repaired_not_purged(
    library,
):
    """The blocking case. The engine journals the move, renames the file, and
    the process dies before the row is repointed. The row names a path with no
    file at it, which is exactly what the purge sweep deletes pictures over,
    and the DeletedFileLog it writes carries file_removed=True, which restore
    reads as *never resurrect*. The journal is what makes it a repair."""
    session, root = library["session"], library["root"]
    picture_id = _plant(library, "0001.png")

    # The rename landed; the transaction that would have recorded it did not.
    landed = os.path.join(root, "2024 Shoots", "Mira", "0001.png")
    os.makedirs(os.path.dirname(landed), exist_ok=True)
    os.replace(os.path.join(root, "0001.png"), landed)
    session.add(
        PictureMove(
            picture_id=picture_id,
            old_path="0001.png",
            new_path="2024 Shoots/Mira/0001.png",
        )
    )
    session.commit()

    result = _purge(library, [picture_id])

    assert result["purged"] == 0
    assert result["repaired"] == 1
    picture = session.get(Picture, picture_id)
    assert picture is not None, "the picture must survive a crashed move"
    assert picture.file_path == "2024 Shoots/Mira/0001.png"
    assert session.exec(select(DeletedFileLog)).all() == []
    # Our own move landing. The scan would have claimed this pair as ours and
    # queued nothing, and a review here is what would have Phase 5 undo Phase
    # 4b's own write - the flip-flop the journal exists to prevent.
    assert session.exec(select(ExternalMoveReview)).all() == []


def test_an_undo_that_crashed_before_the_row_was_written_is_repaired_not_purged(
    library,
):
    """The same window, entered from the other end. An undo puts the file back
    at the path the move took it from, so the journal row that names the pair is
    read backwards: the row's `old_path` is where the file now is."""
    session, root = library["session"], library["root"]
    picture_id = _plant(library, "2024 Shoots/Mira/0002.png")

    # The undo's rename landed; its transaction rolled back.
    os.replace(
        os.path.join(root, "2024 Shoots", "Mira", "0002.png"),
        os.path.join(root, "0002.png"),
    )
    session.add(
        PictureMove(
            picture_id=picture_id,
            old_path="0002.png",
            new_path="2024 Shoots/Mira/0002.png",
        )
    )
    session.commit()

    result = _purge(library, [picture_id])

    assert result["purged"] == 0
    assert result["repaired"] == 1
    assert session.get(Picture, picture_id).file_path == "0002.png"


def test_a_file_the_owner_moved_back_is_queued_for_review_not_only_repointed(library):
    """The same backwards read, with the other cause: the owner dragged the file
    out of the folder PixlStash filed it in, and this sweep noticed before the
    scan did.

    The two subsystems used to disagree about whose move it was. The scan matches
    a journal pair in one direction only, so it would find the reversed pair
    unclaimed, call it the owner's and queue an ``ExternalMoveReview``; this
    sweep read the same row backwards, called it ours, and repointed
    ``file_path`` and nothing else. Whichever ran first decided - and once the
    row is repointed the file is where the row says it is, so the next scan sees
    no move to follow and the reconciliation is lost for good: the Moves screen
    never offers it, and the picture keeps memberships whose folder has stopped
    being true.
    """
    session, root = library["session"], library["root"]
    picture_id = library["picture_id"]
    filed_at = "2024 Shoots/Mira/2026-08/0412.png"

    # PixlStash filed the picture there itself; the scan has not run since, so
    # the row is still unclaimed.
    session.add(
        PictureMove(picture_id=picture_id, old_path="0412.png", new_path=filed_at)
    )
    session.commit()
    # The owner drags it back out to the library root in their file manager.
    os.replace(os.path.join(root, filed_at), os.path.join(root, "0412.png"))

    # The scan's own attribution, on this exact state: not ours.
    assert engine.claim_own_moves(session, [(filed_at, "0412.png")]) == set()

    result = _purge(library, [picture_id])

    assert result["purged"] == 0
    assert result["repaired"] == 1
    assert session.get(Picture, picture_id).file_path == "0412.png"

    queued = session.exec(select(ExternalMoveReview)).all()
    assert [(row.picture_id, row.old_path, row.new_path) for row in queued] == [
        (picture_id, filed_at, "0412.png")
    ]
    # And it reaches the review screen rather than being classified away.
    buckets = reconciliation.pending_summary_in_session(session, root)
    offered = [item for bucket in buckets.values() for item in bucket]
    assert [item["picture_id"] for item in offered] == [picture_id]


def test_a_file_the_owner_really_deleted_is_still_binned(library):
    """The guard must not become a blanket exemption: with no journal row
    naming the path, a missing file's picture goes to the Scrapheap. The
    ledger waits for the Scrapheap to empty."""
    session, root = library["session"], library["root"]
    picture_id = _plant(library, "0003.png")
    os.remove(os.path.join(root, "0003.png"))

    result = _purge(library, [picture_id])

    assert result["purged"] == 1
    assert result["repaired"] == 0
    assert session.get(Picture, picture_id).deleted is True
    assert session.exec(select(DeletedFileLog)).all() == []


def test_another_pictures_journal_row_at_the_same_path_is_not_repair_evidence(
    library,
):
    """Journal rows outlive their move by RETENTION_S, and a path can be reused
    in that window: the engine moved picture A out of `0005.png`, a later
    import put picture B at `0005.png`, and the owner then deleted B. Matched
    on path alone, A's row would repoint B at A's file. B is a deletion."""
    session, root = library["session"], library["root"]
    earlier = _plant(library, "2024 Shoots/Mira/0005.png")
    later = _plant(library, "0005.png")
    os.remove(os.path.join(root, "0005.png"))
    session.add(
        PictureMove(
            picture_id=earlier,
            old_path="0005.png",
            new_path="2024 Shoots/Mira/0005.png",
            consumed=True,
        )
    )
    session.commit()

    result = _purge(library, [later])

    assert result["purged"] == 1
    assert result["repaired"] == 0
    assert session.get(Picture, later).deleted is True
    assert session.get(Picture, earlier).file_path == "2024 Shoots/Mira/0005.png"


def test_a_move_still_in_flight_is_deferred_rather_than_purged(library):
    """A journal row whose other end holds no file either. Something is mid
    flight, or the move failed after the intent was committed; neither is a
    deletion, and the row expires on its own if it never completes."""
    session, root = library["session"], library["root"]
    picture_id = _plant(library, "0004.png")
    os.remove(os.path.join(root, "0004.png"))
    session.add(
        PictureMove(
            picture_id=picture_id,
            old_path="0004.png",
            new_path="2024 Shoots/Mira/0004.png",
        )
    )
    session.commit()

    result = _purge(library, [picture_id])

    assert result["purged"] == 0
    assert result["deferred"] == 1
    assert session.get(Picture, picture_id) is not None
    assert session.exec(select(DeletedFileLog)).all() == []


# ---------------------------------------------------------------------------
# The Media sidebar's Folders tree (#2458): where pictures are filed
# ---------------------------------------------------------------------------


def _file(session, path, **fields):
    picture = Picture(file_path=path, **fields)
    session.add(picture)
    session.commit()
    return picture


def test_the_folders_tree_is_where_pictures_are_filed(library, tmp_path):
    """A folder is drawn only where a picture is filed, nested as on disk, and
    a level the layout reads carries its entity; a set with nothing under its
    own name is no folder, and deleted, reference and root-level pictures add
    nothing."""
    session = library["session"]
    beach = PictureSet(name="Beach")
    empty_set = PictureSet(name="Never filed")
    external = ReferenceFolder(folder=str(tmp_path / "theirs"), label="theirs")
    session.add_all([beach, empty_set, external])
    session.commit()
    _file(session, "2024 Shoots/Beach/b.png")
    _file(session, "Global/Mira/c.png")
    _file(session, "Unassigned/d.png")
    _file(session, "loose.png")
    _file(session, "Gone/e.png", deleted=True)
    _file(
        session,
        str(tmp_path / "theirs" / "Elsewhere" / "f.png"),
        reference_folder_id=external.id,
    )

    project_id, person_id = library["project_id"], library["person_id"]
    assert engine.library_folder_tree(session, library["root"]) == [
        {
            "path": "2024 Shoots",
            "name": "2024 Shoots",
            "kind": "project",
            "entity_id": project_id,
            "project_id": project_id,
            "count": 2,
        },
        {
            "path": "2024 Shoots/Beach",
            "name": "Beach",
            "kind": "set",
            "entity_id": beach.id,
            "project_id": project_id,
            "count": 1,
        },
        {
            "path": "2024 Shoots/Mira",
            "name": "Mira",
            "kind": "character",
            "entity_id": person_id,
            "project_id": project_id,
            "count": 1,
        },
        {
            "path": "2024 Shoots/Mira/2026-08",
            "name": "2026-08",
            "kind": "folder",
            "entity_id": None,
            "project_id": project_id,
            "count": 1,
        },
        {
            "path": "Global",
            "name": "Global",
            "kind": "global",
            "entity_id": None,
            "project_id": None,
            "count": 1,
        },
        {
            "path": "Global/Mira",
            "name": "Mira",
            "kind": "character",
            "entity_id": person_id,
            "project_id": None,
            "count": 1,
        },
        {
            "path": "Unassigned",
            "name": "Unassigned",
            "kind": "unassigned",
            "entity_id": None,
            "project_id": None,
            "count": 1,
        },
    ]


def test_changes_date_people_sets_and_folders(library):
    """The newest edit or import of the pictures in each, whatever the kind of
    edit; an undo is an edit too, a layout move by PixlStash is not, and a label
    the tagger set is not a person's."""
    session, root = library["session"], library["root"]

    def at(seconds):
        return datetime.fromtimestamp(seconds, tz=timezone.utc)

    def edit(picture, seconds, op_type="pictures.tags.add", **fields):
        session.add(
            Operation(
                op_type=op_type,
                target_ids=json.dumps([picture.id]),
                created_at=at(seconds),
                **fields,
            )
        )

    def label(picture, seconds, source):
        session.add(
            TagPrediction(
                picture_id=picture.id,
                tag="hat",
                confidence=0.5,
                model_version="test",
                label_source=source,
                labeled_at=at(seconds),
            )
        )

    tagged = _file(session, "Trips/Rome/a.png", imported_at=at(1000))
    undone = _file(session, "Trips/b.png", imported_at=at(1000))
    reviewed = _file(session, "Reviewed/c.png", imported_at=at(1000))
    imported = _file(session, "Imported/d.png", imported_at=at(6000))
    _file(session, "Binned/kept.png", imported_at=at(1000))
    binned = _file(session, "Binned/e.png", imported_at=at(1000), deleted=True)
    # The newest edit is recorded first: time decides, not the row's id.
    edit(tagged, 5000)
    edit(tagged, 2000)
    edit(undone, 2000, undone_at=at(4000))
    edit(imported, 9000, op_type=engine.OP_LAYOUT_MOVE)
    edit(binned, 7000, op_type="pictures.scrapheap")
    label(reviewed, 3000, "human")
    label(imported, 9000, "model")
    person = Character(name="Ada")
    kept = PictureSet(name="Kept")
    empty = PictureSet(name="Empty")
    session.add_all([person, kept, empty])
    session.commit()
    session.add(Face(picture_id=tagged.id, character_id=person.id))
    session.add(Face(picture_id=undone.id, character_id=person.id))
    session.add(PictureSetMember(set_id=kept.id, picture_id=reviewed.id))
    session.commit()

    folders = changes.folder_changes(session, root)
    entities = changes.entity_changes(session)

    assert {path: round(when) for path, when in folders.items()} == {
        "Trips": 5000,
        "Trips/Rome": 5000,
        "Reviewed": 3000,
        "Imported": 6000,
        "Binned": 7000,
    }
    assert round(entities["characters"][person.id]) == 5000
    assert round(entities["sets"][kept.id]) == 3000
    assert empty.id not in entities["sets"]
    assert round(changes.picture_changes(session)[undone.id]) == 4000


def test_the_folders_tree_nests_by_the_librarys_own_layout(library):
    """Under Project › Person › Set a set's folder sits inside the person's, and
    a name two people share is a plain folder rather than a guess at one."""
    session = library["session"]
    settings = session.exec(select(LibrarySettings)).one()
    settings.layout = "project/person/set"
    beach = PictureSet(name="Beach")
    session.add_all([settings, beach, Character(name="Anna"), Character(name="Anna")])
    session.commit()
    _file(session, "2024 Shoots/Mira/Beach/x.png")
    _file(session, "2024 Shoots/Anna/y.png")
    _file(session, "2024 Shoots/Global/Beach/z.png")

    by_path = {
        folder["path"]: folder
        for folder in engine.library_folder_tree(session, library["root"])
    }
    nested = by_path["2024 Shoots/Mira/Beach"]
    assert (nested["kind"], nested["entity_id"]) == ("set", beach.id)
    assert "2024 Shoots/Beach" not in by_path
    shared = by_path["2024 Shoots/Anna"]
    assert (shared["kind"], shared["entity_id"]) == ("folder", None)
    assert shared["project_id"] == library["project_id"]
    # A Global inside a project is no person within it, not "in no project".
    inner = by_path["2024 Shoots/Global"]
    assert (inner["kind"], inner["project_id"]) == ("folder", library["project_id"])


def test_a_folders_pictures_are_the_ones_its_count_counts(library):
    """Create set and Create person from a Folders row (#3831) take every
    picture filed in that folder and below it, as its count does, and nothing
    from a sibling whose name merely starts the same."""
    session = library["session"]
    inside = _file(session, "Alex/a.png").id
    below = _file(session, "Alex/Extra/b.png").id
    _file(session, "Alexa/c.png")
    _file(session, "Alex/gone.png", deleted=True)

    counts = {
        folder["path"]: folder["count"]
        for folder in engine.library_folder_tree(session, library["root"])
    }
    assert engine.library_folder_picture_ids(session, library["root"], "Alex") == [
        inside,
        below,
    ]
    assert counts["Alex"] == 2
    assert engine.library_folder_picture_ids(
        session, library["root"], "Alex/Extra"
    ) == [below]
    assert engine.library_folder_picture_ids(session, library["root"], "Ale") == []
    assert engine.library_folder_picture_ids(session, library["root"], "") == []
