"""Spine tests for the PSN-to-ORM translation layer (PsnApiService).

The sync pipeline's network calls live in token_keeper; PsnApiService is the
translation layer beneath it. Its classmethods take already-fetched PSN library
objects (TrophyTitle, trophy data, etc.) and write Game / ProfileGame / Trophy /
EarnedTrophy rows. That makes it the most valuable *and* most testable slice of
sync: no HTTP, no Redis, no threads, just duck-typed PSN inputs -> asserted DB.

`update_profilegame_stats` is the bridge to badge eval: it derives
ProfileGame.has_plat (and the trophy counts) from EarnedTrophy rows, which is
exactly the signal badge evaluation reads.

PSN objects are faked with SimpleNamespace shaped to the attributes each method
touches (verified against psn_api_service.py).
"""

import logging
from types import SimpleNamespace

import pytest
from django.utils import timezone

from trophies.models import EarnedTrophy, Game, ProfileGame, Trophy
from trophies.services.psn_api_service import PsnApiService
from trophies.sync_utils import sync_signal_suppressor
from tests.factories import GameFactory, ProfileFactory, ProfileGameFactory, TrophyFactory

pytestmark = pytest.mark.django_db


# --- fake PSN objects ---------------------------------------------------------


def _counts(bronze=0, silver=0, gold=0, platinum=0):
    return SimpleNamespace(bronze=bronze, silver=silver, gold=gold, platinum=platinum)


def fake_trophy_title(**overrides):
    data = dict(
        np_communication_id="NPWR00001_00",
        np_service_name="trophy2",
        trophy_set_version="01.00",
        title_name="Test Game",
        title_detail="Detail",
        title_icon_url="http://example.com/icon.png",
        title_platform=[SimpleNamespace(value="PS5")],
        has_trophy_groups=False,
        defined_trophies=_counts(bronze=10, silver=5, gold=2, platinum=1),
        # used by create_or_update_profile_game:
        progress=0,
        hidden_flag=False,
        earned_trophies=_counts(),
        last_updated_datetime=timezone.now(),
    )
    data.update(overrides)
    return SimpleNamespace(**data)


def fake_trophy_data(**overrides):
    data = dict(
        trophy_id=1,
        trophy_set_version="01.00",
        trophy_type=SimpleNamespace(value="bronze"),
        trophy_name="A Trophy",
        trophy_detail="Do the thing",
        trophy_icon_url="http://example.com/t.png",
        trophy_group_id="default",
        trophy_progress_target_value=None,
        trophy_reward_name=None,
        trophy_reward_img_url=None,
        trophy_rarity=SimpleNamespace(value=3),
        trophy_earn_rate=50.0,
        # used by create_or_update_earned_trophy_from_trophy_data:
        earned=False,
        trophy_hidden=False,
        progress=None,
        progress_rate=None,
        progressed_date_time=None,
        earned_date_time=None,
    )
    data.update(overrides)
    return SimpleNamespace(**data)


# --- Game translation ---------------------------------------------------------


def test_create_or_update_game_creates_with_mapped_fields():
    tt = fake_trophy_title()

    game, created, needs_trophy_update = PsnApiService.create_or_update_game(tt)

    assert created is True
    assert needs_trophy_update is True  # new game always needs trophies
    assert game.np_communication_id == "NPWR00001_00"
    assert game.title_name == "Test Game"
    assert game.title_platform == ["PS5"]
    assert game.defined_trophies == {"bronze": 10, "silver": 5, "gold": 2, "platinum": 1}


def test_create_or_update_game_flags_trophy_update_on_version_change():
    PsnApiService.create_or_update_game(fake_trophy_title(trophy_set_version="01.00"))

    _, created, needs_trophy_update = PsnApiService.create_or_update_game(
        fake_trophy_title(trophy_set_version="02.00")
    )

    assert created is False
    assert needs_trophy_update is True  # version bumped -> trophies must refresh


def test_an_all_zero_psn_total_never_wipes_a_real_one():
    # PSN's blank-payload flake: six games had their totals copied over with zeros (Nov 2026).
    game = GameFactory(np_communication_id="NPWR00001_00",
                       defined_trophies={"bronze": 10, "silver": 3, "gold": 1, "platinum": 1})

    PsnApiService.create_or_update_game(fake_trophy_title(defined_trophies=_counts()))

    game.refresh_from_db()
    assert game.defined_trophies == {"bronze": 10, "silver": 3, "gold": 1, "platinum": 1}


def test_a_wiped_total_is_restored_by_the_next_good_walk():
    game = GameFactory(np_communication_id="NPWR00001_00",
                       defined_trophies={"bronze": 0, "silver": 0, "gold": 0, "platinum": 0})

    PsnApiService.create_or_update_game(fake_trophy_title())

    game.refresh_from_db()
    assert game.defined_trophies == {"bronze": 10, "silver": 5, "gold": 2, "platinum": 1}


def test_a_changed_real_total_is_still_written():
    game = GameFactory(np_communication_id="NPWR00001_00",
                       defined_trophies={"bronze": 24, "silver": 12, "gold": 3, "platinum": 1})

    PsnApiService.create_or_update_game(fake_trophy_title(defined_trophies=_counts(bronze=24, silver=13, gold=3, platinum=1)))

    game.refresh_from_db()
    assert game.defined_trophies == {"bronze": 24, "silver": 13, "gold": 3, "platinum": 1}


# --- Short-list re-fetch (needs_list_refetch) ------------------------------------


@pytest.fixture
def refetch_store(fake_redis, monkeypatch):
    # The real store behind the cooldown, faked whole: patching the method would hide WHICH key it claims.
    monkeypatch.setattr('trophies.services.psn_api_service.redis_client', fake_redis)
    return fake_redis


def test_a_list_longer_than_our_rows_is_refetched(refetch_store):
    # Grime II, Nov 2026: PSN lists 41 trophies (a 1-trophy DLC pack, version still 01.00); we held 40 rows.
    assert PsnApiService.needs_list_refetch(7, psn_defined_total=41, stored_trophy_rows=40) is True
    assert 0 < refetch_store.ttl('list_refetch:7') <= 24 * 60 * 60


def test_a_short_list_refetches_once_per_cooldown(refetch_store):
    assert PsnApiService.needs_list_refetch(7, 41, 40) is True
    # The next walk inside the window must not re-queue, or a list one fetch cannot complete
    # would re-fetch on every walk.
    assert PsnApiService.needs_list_refetch(7, 41, 40) is False


def test_the_cooldown_is_per_game(refetch_store):
    assert PsnApiService.needs_list_refetch(7, 41, 40) is True
    assert PsnApiService.needs_list_refetch(8, 18, 17) is True


def test_a_short_list_is_retried_after_the_cooldown(refetch_store):
    # A failed job or an aborted walk leaves the rows short, so the list flags again: the signal is
    # never used up, which is why it compares rows, not the stored total.
    PsnApiService.needs_list_refetch(7, 41, 40)
    refetch_store.delete('list_refetch:7')  # the window expiring

    assert PsnApiService.needs_list_refetch(7, 41, 40) is True


@pytest.mark.parametrize('psn_total, rows', [
    (66, 66),  # complete: BioShock PS3
    (40, 41),  # a hunter reporting an older, smaller copy of the list
    (0, 23),   # PSN's blank payload
])
def test_a_list_we_already_hold_is_left_alone_and_spends_no_cooldown(refetch_store, psn_total, rows):
    assert PsnApiService.needs_list_refetch(7, psn_total, rows) is False
    assert not refetch_store.exists('list_refetch:7')


def test_the_library_walk_refetches_groups_and_trophies_for_a_short_list():
    """`_profile_refresh_slow_path` must ask needs_list_refetch with the rows we hold and route the
    answer into BOTH the group sync and the trophy sync. Read as an AST, never imported: importing
    token_keeper builds a live TokenKeeper at module level (tokens, worker threads, Redis)."""
    import ast
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / 'trophies' / 'token_keeper.py').read_text(encoding='utf-8')
    walks = [n for n in ast.walk(ast.parse(source))
             if isinstance(n, ast.FunctionDef) and n.name == '_profile_refresh_slow_path']
    assert len(walks) == 1, '_profile_refresh_slow_path is gone or duplicated: repoint this test'
    walk = walks[0]

    def loads(node, name):
        return any(isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, ast.Load) for n in ast.walk(node))

    def assigned(name):
        found = [n for n in ast.walk(walk) if isinstance(n, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)]
        assert len(found) == 1, f'expected one assignment to {name} in the walk, found {len(found)}'
        return found[0]

    short = assigned('list_short')
    assert loads(short.value, 'game_created'), 'a new game must skip the check (it is fetched anyway)'
    calls = [n for n in ast.walk(short.value) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == 'needs_list_refetch']
    assert calls, 'list_short no longer asks needs_list_refetch'
    kwargs = {k.arg: k.value for k in calls[0].keywords}
    # By keyword, so a swap (which inverts the check) cannot pass silently.
    assert 'psn_defined_total' in kwargs and loads(kwargs['psn_defined_total'], 'title'), (
        "psn_defined_total must be PSN's total for the walked title"
    )
    assert 'stored_trophy_rows' in kwargs and loads(kwargs['stored_trophy_rows'], 'db_trophy_rows_by_game'), (
        'stored_trophy_rows must be the Trophy rows we hold'
    )
    # Counted over the walk's titles: a profile-scoped count misses every game new to this hunter
    # (no ProfileGame yet), reads 0 rows, and flagged each one as short on an initial sync.
    rows = assigned('db_trophy_rows_by_game').value
    assert loads(rows, 'trophy_titles') and not loads(rows, 'profile'), (
        "the row count must cover the walk's titles, not the profile's existing games"
    )

    assert loads(assigned('needs_groups').value, 'list_short'), 'a short list no longer re-fetches its groups'

    # The branch that queues sync_trophies: the If whose own body appends to games_to_resync.
    resync = [n for n in ast.walk(walk) if isinstance(n, ast.If) and any(
        isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and isinstance(s.value.func, ast.Attribute)
        and s.value.func.attr == 'append' and loads(s.value.func.value, 'games_to_resync') for s in n.body)]
    assert len(resync) == 1, 'expected one branch queueing sync_trophies in the walk'
    assert loads(resync[0].test, 'list_short'), 'a short list no longer re-fetches its trophies'


def test_create_or_update_game_respects_lock_title():
    game = GameFactory(
        np_communication_id="NPWR00001_00", title_name="Curated Name", lock_title=True
    )

    PsnApiService.create_or_update_game(fake_trophy_title(title_name="PSN Raw Name"))

    game.refresh_from_db()
    assert game.title_name == "Curated Name"  # lock_title preserved the admin value


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_a_blank_psn_title_never_overwrites_a_real_one(blank):
    # PSN intermittently sends a blank trophyTitleName; copying it wiped good titles (Nov 2026).
    game = GameFactory(np_communication_id="NPWR00001_00", title_name="Rising Dusk")

    PsnApiService.create_or_update_game(fake_trophy_title(title_name=blank))

    game.refresh_from_db()
    assert game.title_name == "Rising Dusk"


def test_a_real_rename_still_goes_through():
    game = GameFactory(np_communication_id="NPWR00001_00", title_name="Old Name")

    PsnApiService.create_or_update_game(fake_trophy_title(title_name="New Name"))

    game.refresh_from_db()
    assert game.title_name == "New Name"


def test_a_blank_title_is_filled_by_the_next_walk_that_names_it():
    game = GameFactory(np_communication_id="NPWR00001_00", title_name="")

    PsnApiService.create_or_update_game(fake_trophy_title(title_name="Rising Dusk"))

    game.refresh_from_db()
    assert game.title_name == "Rising Dusk"


def test_a_none_title_creates_a_blank_game_instead_of_crashing():
    # psnawp types title_name `str | None`; the column is NOT NULL.
    game, created, _ = PsnApiService.create_or_update_game(fake_trophy_title(title_name=None))

    assert created is True
    assert game.title_name == ""


# --- ProfileGame translation --------------------------------------------------


def test_create_or_update_profile_game_maps_fields():
    profile = ProfileFactory()
    game = GameFactory()
    tt = fake_trophy_title(
        progress=42, hidden_flag=False, earned_trophies=_counts(bronze=3, platinum=0)
    )

    pg, created, drifted = PsnApiService.create_or_update_profile_game(profile, game, tt)

    assert created is True
    assert drifted == []  # a fresh row was written by the create, not by the drift path
    assert pg.progress == 42
    assert pg.earned_trophies == {"bronze": 3, "silver": 0, "gold": 0, "platinum": 0}


def test_create_or_update_profile_game_increments_played_count_once():
    # Regression guard: played_count is maintained solely by the ProfileGame
    # post_save signal. create_or_update_profile_game must NOT also increment it
    # (that double-counted to 2 per new link before the fix).
    profile = ProfileFactory()
    game = GameFactory()

    PsnApiService.create_or_update_profile_game(profile, game, fake_trophy_title())

    game.refresh_from_db()
    assert game.played_count == 1


def test_profile_game_accepts_a_correction_with_an_unchanged_timestamp():
    # Regression guard for the frozen-row bug (The Long Dark, NPWR13317_00). PSN revised this
    # title's earned counts and progress IN PLACE without moving last_updated_datetime. The
    # update gated solely on that timestamp, so the correction could never land and the row sat
    # at an impossible 111% for five months, failing every `progress == 100` completion test.
    frozen = timezone.now()
    profile = ProfileFactory()
    game = GameFactory()
    ProfileGameFactory(
        profile=profile,
        game=game,
        progress=111,
        earned_trophies={"bronze": 67, "silver": 16, "gold": 4, "platinum": 1},
        last_updated_datetime=frozen,
    )

    # Same timestamp, corrected numbers -- exactly what PSN serves for this title today.
    _, _, drifted = PsnApiService.create_or_update_profile_game(
        profile,
        game,
        fake_trophy_title(
            progress=100,
            earned_trophies=_counts(bronze=56, silver=15, gold=4, platinum=1),
            defined_trophies=_counts(bronze=56, silver=15, gold=4, platinum=1),
            last_updated_datetime=frozen,
        ),
    )

    pg = ProfileGame.objects.get(profile=profile, game=game)
    assert pg.progress == 100  # the completion tests can see him again
    assert pg.earned_trophies == {"bronze": 56, "silver": 15, "gold": 4, "platinum": 1}
    # The caller reads this to put the row into touched_profilegame_ids, which is what gets the
    # badge/contract credit re-evaluated. Fixing the number alone would not have paid him.
    assert "progress" in drifted


@pytest.mark.parametrize("psn_progress,stored", [(111, 100), (-5, 0)])
def test_profile_game_clamps_impossible_psn_progress(psn_progress, stored):
    # A percentage outside 0-100 is Sony's arithmetic contradicting itself mid-restructure. On the
    # create path we have no EarnedTrophy rows to outrank it with, so the clamped value stands.
    profile = ProfileFactory()
    game = GameFactory()

    pg, _, _ = PsnApiService.create_or_update_profile_game(
        profile,
        game,
        fake_trophy_title(
            progress=psn_progress,
            earned_trophies=_counts(bronze=67, silver=16, gold=4, platinum=1),
            defined_trophies=_counts(bronze=56, silver=15, gold=4, platinum=1),
        ),
    )

    assert ProfileGame.objects.get(pk=pg.pk).progress == stored


def test_impossible_payload_defers_to_our_own_rows_rather_than_inventing_completion():
    # An earned count that outnumbers the defined count does NOT mean the hunter holds the whole
    # list: trophies from a group PSN dropped can outnumber base-game trophies they are still
    # missing. Clamping such a row to 100 would invent a completion and hand out badge, contract
    # and plat-card credit for an unfinished game, so our own EarnedTrophy denorms outrank the
    # payload. Floored, so it reads 100 only when nothing is unearned.
    profile = ProfileFactory()
    game = GameFactory()
    ProfileGameFactory(
        profile=profile,
        game=game,
        progress=50,
        earned_trophies_count=34,
        unearned_trophies_count=3,  # three trophies of the live list still missing
    )

    PsnApiService.create_or_update_profile_game(
        profile,
        game,
        fake_trophy_title(
            progress=127,
            earned_trophies=_counts(bronze=20, silver=5, gold=8, platinum=1),
            defined_trophies=_counts(bronze=20, silver=5, gold=4, platinum=1),
        ),
    )

    assert ProfileGame.objects.get(profile=profile, game=game).progress == 91  # 34*100//37


def test_impossible_payload_with_in_range_progress_still_defers_and_warns(caplog):
    # The contradiction is earned > defined; `progress` itself happens to look plausible. The
    # payload is still untrustworthy, so the same fallback applies, and the warning names both
    # totals because the overshoot is what says the title's list moved under Sony.
    profile = ProfileFactory()
    game = GameFactory()
    ProfileGameFactory(
        profile=profile,
        game=game,
        progress=64,
        earned_trophies_count=30,
        unearned_trophies_count=0,
    )

    with caplog.at_level(logging.WARNING, logger="psn_api"):
        PsnApiService.create_or_update_profile_game(
            profile,
            game,
            fake_trophy_title(
                progress=64,  # in range, so a range check alone would wave this through
                earned_trophies=_counts(bronze=25, silver=5, gold=3, platinum=1),
                defined_trophies=_counts(bronze=20, silver=5, gold=4, platinum=1),
            ),
        )

    assert ProfileGame.objects.get(profile=profile, game=game).progress == 100  # 30*100//30
    assert any(
        "earned=34 defined=30" in r.getMessage() for r in caplog.records
    ), "the contradiction that names the incident class was not logged"


def test_profile_game_writes_on_a_single_field_drift():
    # The gate compares four PSN-owned fields. Dropping any one of them from the comparison
    # would freeze that field forever, so each must be able to trigger the write on its own.
    profile = ProfileFactory()
    game = GameFactory()
    title = fake_trophy_title(hidden_flag=False)
    PsnApiService.create_or_update_profile_game(profile, game, title)

    moved = timezone.now()
    _, _, drifted = PsnApiService.create_or_update_profile_game(
        profile, game, fake_trophy_title(hidden_flag=True, last_updated_datetime=moved)
    )

    pg = ProfileGame.objects.get(profile=profile, game=game)
    assert sorted(drifted) == ["hidden_flag", "last_updated_datetime"]
    assert pg.hidden_flag is True
    assert pg.last_updated_datetime == moved


def test_profile_game_skips_the_write_when_nothing_moved():
    # The value comparison replaced a timestamp comparison; it must not have cost us the
    # original intent, which was to leave an unchanged row alone. last_sync is auto_now and is
    # listed in update_fields, so a save bumps it.
    profile = ProfileFactory()
    game = GameFactory()
    title = fake_trophy_title(progress=42, earned_trophies=_counts(bronze=3))
    pg, _, _ = PsnApiService.create_or_update_profile_game(profile, game, title)
    first_sync = ProfileGame.objects.get(pk=pg.pk).last_sync

    _, _, drifted = PsnApiService.create_or_update_profile_game(profile, game, title)

    assert drifted == []
    assert ProfileGame.objects.get(pk=pg.pk).last_sync == first_sync


# --- Trophy translation -------------------------------------------------------


def test_create_or_update_trophy_maps_type_value():
    game = GameFactory()
    td = fake_trophy_data(trophy_type=SimpleNamespace(value="gold"), trophy_name="Shiny")

    trophy, created = PsnApiService.create_or_update_trophy_from_trophy_data(game, td)

    assert created is True
    assert trophy.trophy_type == "gold"
    assert trophy.trophy_name == "Shiny"
    assert trophy.game_id == game.id


# --- EarnedTrophy translation -------------------------------------------------


def test_create_earned_trophy_unearned():
    profile = ProfileFactory()
    trophy = TrophyFactory()
    td = fake_trophy_data(earned=False)

    with sync_signal_suppressor():
        et, created = PsnApiService.create_or_update_earned_trophy_from_trophy_data(
            profile, trophy, td
        )

    assert created is True
    assert et.earned is False


def test_earned_trophy_flips_unearned_to_earned():
    profile = ProfileFactory()
    trophy = TrophyFactory(trophy_type="bronze")  # bronze: no platinum notification path
    earned_at = timezone.now()

    with sync_signal_suppressor():
        PsnApiService.create_or_update_earned_trophy_from_trophy_data(
            profile, trophy, fake_trophy_data(earned=False)
        )
        et, created = PsnApiService.create_or_update_earned_trophy_from_trophy_data(
            profile, trophy, fake_trophy_data(earned=True, earned_date_time=earned_at)
        )

    assert created is False
    assert et.earned is True
    assert et.earned_date_time == earned_at


# --- update_profilegame_stats (the bridge to badge eval) ----------------------


def _earned_rows(profile, game, types):
    """Create EarnedTrophy rows (signal-free) for the given trophy types."""
    trophies = [
        Trophy.objects.create(
            game=game, trophy_id=i, trophy_type=t, trophy_name=f"T{i}"
        )
        for i, t in enumerate(types)
    ]
    EarnedTrophy.objects.bulk_create(
        [
            EarnedTrophy(
                profile=profile, trophy=tr, earned=True,
                earned_date_time=timezone.now(),
            )
            for tr in trophies
        ]
    )
    return trophies


def test_update_profilegame_stats_sets_has_plat_when_platinum_earned():
    profile = ProfileFactory()
    game = GameFactory()
    pg = ProfileGame.objects.create(profile=profile, game=game, progress=100)
    _earned_rows(profile, game, ["bronze", "bronze", "platinum"])

    PsnApiService.update_profilegame_stats([pg.id])

    pg.refresh_from_db()
    assert pg.has_plat is True
    assert pg.earned_trophies_count == 3
    assert pg.most_recent_trophy_date is not None


def test_update_profilegame_stats_no_platinum_means_no_plat():
    profile = ProfileFactory()
    game = GameFactory()
    pg = ProfileGame.objects.create(profile=profile, game=game, progress=80)
    # 2 earned + 1 unearned, no platinum
    t_earned = _earned_rows(profile, game, ["bronze", "silver"])
    unearned = Trophy.objects.create(
        game=game, trophy_id=99, trophy_type="gold", trophy_name="Locked"
    )
    EarnedTrophy.objects.create(profile=profile, trophy=unearned, earned=False)

    PsnApiService.update_profilegame_stats([pg.id])

    pg.refresh_from_db()
    assert pg.has_plat is False
    assert pg.earned_trophies_count == 2
    assert pg.unearned_trophies_count == 1


def test_stale_counters_are_repaired_by_the_refresh_the_touched_list_triggers():
    """The repair half of the stale-counter heal. A sync that wrote the rows and died before
    `sync_complete` leaves the counters at their old values; joining the touched list is enough, because
    `update_profilegame_stats` recomputes them from the rows already here (no re-fetch)."""
    profile = ProfileFactory()
    game = GameFactory()
    pg = ProfileGame.objects.create(profile=profile, game=game, earned_trophies_count=0, has_plat=False)
    _earned_rows(profile, game, ["bronze", "gold", "platinum"])

    PsnApiService.update_profilegame_stats([pg.id])

    pg.refresh_from_db()
    assert pg.earned_trophies_count == 3 and pg.has_plat is True


def test_the_walk_touches_a_game_whose_counters_trail_its_rows():
    """The detection half, pinned structurally because importing `token_keeper` runs queries at import
    time (see test_badge_sync_wiring). `has_drift` compares PSN against our EarnedTrophy ROWS, so a game
    whose rows are complete but whose counters were never refreshed shows no drift; without this branch
    its counters, `Profile.total_trophies` and the Shovelware Free board stayed wrong until the game next
    earned a trophy.

    Asserts the branch is an `elif` of the drift check (so it never re-fetches trophies), compares the
    counter against `db_earned_total`, and appends the row to the touched list.
    """
    import ast
    import pathlib

    source = pathlib.Path(__file__).resolve().parents[2] / 'trophies' / 'token_keeper.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    walk = next(n for n in ast.walk(tree)
                if isinstance(n, ast.FunctionDef) and n.name == '_profile_refresh_slow_path')

    def is_counter_check(test):
        return (
            isinstance(test, ast.Compare) and isinstance(test.ops[0], ast.NotEq)
            and isinstance(test.left, ast.Attribute) and test.left.attr == 'earned_trophies_count'
            and isinstance(test.comparators[0], ast.Name) and test.comparators[0].id == 'db_earned_total'
        )

    def appends_to_touched(body):
        return any(
            isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == 'append'
            and isinstance(c.func.value, ast.Name) and c.func.value.id == 'touched_profilegame_ids'
            for stmt in body for c in ast.walk(stmt)
        )

    drift_ifs = [
        n for n in ast.walk(walk)
        if isinstance(n, ast.If) and isinstance(n.test, ast.BoolOp)
        and any(isinstance(v, ast.Name) and v.id == 'has_drift' for v in n.test.values)
    ]
    assert drift_ifs, 'the `has_drift or pgame_created` check moved; retarget this test'

    def elif_chain(node):
        while node.orelse and len(node.orelse) == 1 and isinstance(node.orelse[0], ast.If):
            node = node.orelse[0]
            yield node

    heals = [n for n in elif_chain(drift_ifs[0]) if is_counter_check(n.test)]
    assert heals, 'no elif of the drift check compares the counters against the rows'
    assert appends_to_touched(heals[0].body), 'the stale-counter branch does not join the touched list'


# --- get_db_fingerprint -------------------------------------------------------


def test_get_db_fingerprint_counts_earned_by_type_and_visible_games():
    profile = ProfileFactory()
    game = GameFactory()
    ProfileGame.objects.create(profile=profile, game=game, user_hidden=False)
    ProfileGame.objects.create(
        profile=profile, game=GameFactory(), user_hidden=True
    )  # hidden -> excluded from visible count
    _earned_rows(profile, game, ["bronze", "bronze", "silver", "platinum"])

    bronze, silver, gold, platinum, visible = PsnApiService.get_db_fingerprint(profile)

    assert (bronze, silver, gold, platinum) == (2, 1, 0, 1)
    assert visible == 1  # only the non-hidden ProfileGame
