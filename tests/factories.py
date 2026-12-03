"""Shared factory-boy factories.

Build valid model instances in one line so individual tests stay focused on the
behavior under test, not on assembling fixtures. Start small (the objects the
engine touches most) and grow this as the spine test suite expands.

    from tests.factories import ProfileFactory
    profile = ProfileFactory()                 # also creates a linked CustomUser
    profile = ProfileFactory(psn_username="x") # override any field
"""

import factory
from django.utils import timezone

from trophies.models import (
    Badge,
    BadgeSeries,
    Comment,
    Company,
    Concept,
    ConceptBundle,
    ConceptCompany,
    ConceptGenre,
    ConceptTrophyGroup,
    EarnedTrophy,
    Game,
    GroupBadge,
    Genre,
    IGDBMatch,
    Profile,
    ProfileGame,
    ProfileTrophyGroup,
    Review,
    Stage,
    Trophy,
    TrophyGroup,
    UserBadge,
    UserBadgeProgress,
    UserConceptRating,
    PlatformGroup,
    BadgeSeries,
    GroupBadge,
)
from users.models import CustomUser


class UserFactory(factory.django.DjangoModelFactory):
    """A CustomUser created through the manager's create_user (email-based auth)."""

    class Meta:
        model = CustomUser

    email = factory.Sequence(lambda n: f"user{n}@example.com")
    # CustomUser still carries AbstractUser's unique `username`; give it a unique
    # value so creating multiple users in one test doesn't collide on ''.
    username = factory.Sequence(lambda n: f"user{n}")

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        # Route through create_user so password hashing + email normalization run
        # exactly as they do in production (USERNAME_FIELD is email).
        password = kwargs.pop("password", "password123")
        return model_class.objects.create_user(password=password, **kwargs)


class ProfileFactory(factory.django.DjangoModelFactory):
    """A LINKED Profile. psn_username must match ^[a-zA-Z0-9_-]{3,16}$ and be unique.

    `is_linked=True` is set here rather than left on the model default, which is False. The docstring has
    always called this a linked profile and dozens of tests pass `is_linked=True` explicitly to get what
    they thought they already had -- but the leaderboards gate their whole population on that flag, so a
    default-unlinked factory silently produced profiles that no board would ever rank. Pass
    `is_linked=False` for the unverified case; several tests already do, and they still get it.
    """

    class Meta:
        model = Profile

    user = factory.SubFactory(UserFactory)
    psn_username = factory.Sequence(lambda n: f"hunter{n:04d}")
    is_linked = True
    #: Declared so the mirror below can READ it. `LazyAttribute` only sees declared attributes, so
    #: without this the factory raised whenever a caller did NOT pass `total_trophies`.
    total_trophies = 0
    #: MIRRORS whatever the caller passed for `total_trophies`, unless they set it themselves.
    #:
    #: The two differ on a real profile only for a hunter who hides games -- `total_trophies` honours
    #: `hide_hiddens`, this does not -- so equal is the right default for a fixture that is not about
    #: hiding. It matters because the Trophies board RANKS on this one: without the mirror, every
    #: `ProfileFactory(total_trophies=N)` in the suite produced a hunter no board would show, and the
    #: failure reads as "the board is broken" rather than "the fixture seeded the wrong column".
    total_trophies_raw = factory.LazyAttribute(lambda o: o.total_trophies)


class ConceptFactory(factory.django.DjangoModelFactory):
    """A Concept. Only concept_id is required; unified_title drives the slug."""

    class Meta:
        model = Concept

    concept_id = factory.Sequence(lambda n: f"CUSA{n:05d}")
    unified_title = factory.Sequence(lambda n: f"Test Game {n}")


class ConceptTrophyGroupFactory(factory.django.DjangoModelFactory):
    """A trophy group on a Concept. trophy_group_id 'default' = base game."""

    class Meta:
        model = ConceptTrophyGroup

    concept = factory.SubFactory(ConceptFactory)
    trophy_group_id = "default"
    display_name = "Base Game"


class UserConceptRatingFactory(factory.django.DjangoModelFactory):
    """A rating. concept_trophy_group=None means a base-game rating."""

    class Meta:
        model = UserConceptRating

    profile = factory.SubFactory(ProfileFactory)
    concept = factory.SubFactory(ConceptFactory)
    concept_trophy_group = None
    difficulty = 5
    grindiness = 5
    hours_to_platinum = 20
    fun_ranking = 7
    overall_rating = 4.0


class ReviewFactory(factory.django.DjangoModelFactory):
    """A review. concept defaults to the CTG's concept so the two stay consistent."""

    class Meta:
        model = Review

    profile = factory.SubFactory(ProfileFactory)
    concept_trophy_group = factory.SubFactory(ConceptTrophyGroupFactory)
    concept = factory.SelfAttribute("concept_trophy_group.concept")
    body = "A valid review body, comfortably over the minimum length for testing."
    recommended = True


class CommentFactory(factory.django.DjangoModelFactory):
    """A concept-level comment (trophy_id/checklist_id null)."""

    class Meta:
        model = Comment

    profile = factory.SubFactory(ProfileFactory)
    concept = factory.SubFactory(ConceptFactory)
    body = "A test comment."


# --- IGDB enrichment (a Concept's match + its projected developer/genre rows) ---


class CompanyFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Company

    igdb_id = factory.Sequence(lambda n: 1000 + n)
    name = factory.Sequence(lambda n: f"Studio {n}")
    slug = factory.Sequence(lambda n: f"studio-{n}")


class ConceptCompanyFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = ConceptCompany

    concept = factory.SubFactory(ConceptFactory)
    company = factory.SubFactory(CompanyFactory)
    is_developer = True


class GenreFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Genre

    igdb_id = factory.Sequence(lambda n: 2000 + n)
    name = factory.Sequence(lambda n: f"Genre {n}")
    slug = factory.Sequence(lambda n: f"genre-{n}")


class ConceptGenreFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = ConceptGenre

    concept = factory.SubFactory(ConceptFactory)
    genre = factory.SubFactory(GenreFactory)


class IGDBMatchFactory(factory.django.DjangoModelFactory):
    """A Concept's IGDB match. concept is OneToOne, so one per concept."""

    class Meta:
        model = IGDBMatch

    concept = factory.SubFactory(ConceptFactory)
    igdb_id = factory.Sequence(lambda n: 3000 + n)
    igdb_name = factory.Sequence(lambda n: f"IGDB Game {n}")
    status = "auto_accepted"


# --- Badges + gamification ----------------------------------------------------


class BadgeFactory(factory.django.DjangoModelFactory):
    """A badge. tier 1=Bronze, 2=Silver, 3=Gold, 4=Platinum; series_slug groups tiers."""

    class Meta:
        model = Badge

    name = factory.Sequence(lambda n: f"Badge {n}")
    series_slug = factory.Sequence(lambda n: f"series-{n}")
    tier = 1


class UserBadgeFactory(factory.django.DjangoModelFactory):
    """An earned badge. Saving fires the gamification-update signal."""

    class Meta:
        model = UserBadge

    profile = factory.SubFactory(ProfileFactory)
    badge = factory.SubFactory(BadgeFactory)


class UserBadgeProgressFactory(factory.django.DjangoModelFactory):
    """Per-(profile, badge) progress. Saving fires the gamification-update signal."""

    class Meta:
        model = UserBadgeProgress

    profile = factory.SubFactory(ProfileFactory)
    badge = factory.SubFactory(BadgeFactory)
    completed_concepts = 0


# --- Games + badge evaluation inputs ------------------------------------------


class GameFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Game

    title_name = factory.Sequence(lambda n: f"Game {n}")
    np_communication_id = factory.Sequence(lambda n: f"NPWR{n:05d}_00")
    concept = factory.SubFactory(ConceptFactory)
    title_platform = factory.LazyFunction(lambda: ['PS5'])   # current-gen by default; fresh list per instance

    @classmethod
    def _adjust_kwargs(cls, **kwargs):
        """Refuse a scalar `title_platform`, because a caller who passes one gets no other warning.

        `title_platform` is `JSONField(default=list)` and jsonb will happily store the scalar
        `"PS5"`. Django runs no `full_clean` on `create()`, so the wrong shape saves silently and
        every read then works on data the application cannot actually produce.

        This is not hypothetical. Twenty-two call sites across the Game Lists tests passed
        `title_platform='PS5'`, which made `_RANK.get(game.title_platform)` look correct while it
        raised `TypeError: unhashable type: 'list'` against every real row -- a 500 on four
        surfaces, with the whole suite green. Twenty-one were literals and a text sweep found them;
        the twenty-second passed a loop variable and survived, and by then the crash had been fixed
        in a way that made a string return the unknown-platform rank INSTEAD of raising. So the
        remaining instance was silently wrong with nothing to signal it.

        A schema assertion (`the field is a JSONField`) does not close this: the field was always
        correct. What needed pinning was what the tests WRITE into it, which is here.
        """
        platform = kwargs.get('title_platform')
        if platform is not None and not isinstance(platform, list):
            raise TypeError(
                f'GameFactory(title_platform={platform!r}) -- title_platform is a JSONField(list). '
                f'Pass a list of platforms, e.g. [{platform!r}] or ["PS4", "PS5"] for cross-buy. '
                f'A scalar saves without error and silently mis-ranks every cover.'
            )
        return kwargs


class ProfileGameFactory(factory.django.DjangoModelFactory):
    """A profile's play record for a game. has_plat / progress drive badge eval."""

    class Meta:
        model = ProfileGame

    profile = factory.SubFactory(ProfileFactory)
    game = factory.SubFactory(GameFactory)
    progress = 0
    has_plat = False
    most_recent_trophy_date = factory.LazyFunction(timezone.now)


class StageFactory(factory.django.DjangoModelFactory):
    """A badge stage. Add concepts via stage.concepts.add(...)."""

    class Meta:
        model = Stage

    series_slug = factory.Sequence(lambda n: f"series-{n}")
    stage_number = 1


class ConceptBundleFactory(factory.django.DjangoModelFactory):
    """A bundle of concepts acting as one qualifier on a stage. Add members via
    bundle.concepts.add(...)."""

    class Meta:
        model = ConceptBundle

    stage = factory.SubFactory(StageFactory)
    label = "Bundle"


class TrophyFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Trophy

    game = factory.SubFactory(GameFactory)
    trophy_id = factory.Sequence(lambda n: n)
    trophy_type = "bronze"
    trophy_name = factory.Sequence(lambda n: f"Trophy {n}")


class TrophyGroupFactory(factory.django.DjangoModelFactory):
    """A game's trophy group. 'default' is the base game; '001', '002'... are DLC."""

    class Meta:
        model = TrophyGroup

    game = factory.SubFactory(GameFactory)
    trophy_group_id = "default"
    trophy_group_name = factory.Sequence(lambda n: f"Group {n}")


class EarnedTrophyFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = EarnedTrophy

    profile = factory.SubFactory(ProfileFactory)
    trophy = factory.SubFactory(TrophyFactory)
    earned = True
    earned_date_time = factory.LazyFunction(timezone.now)


# ── Badge rebuild (grouping-badge subsystem) ─────────────────────────────────
class PlatformGroupFactory(factory.django.DjangoModelFactory):
    """A platform-compatibility group. Defaults to a PS4/PS5 'Ultra HD'-style group."""

    class Meta:
        model = PlatformGroup
        django_get_or_create = ('key',)

    key = factory.Sequence(lambda n: f"group-{n}")
    name = factory.Sequence(lambda n: f"Group {n}")
    platforms = factory.LazyFunction(lambda: ['PS4', 'PS5'])
    exclude_delisted = False


class BadgeSeriesFactory(factory.django.DjangoModelFactory):
    """A series definition (the abstract layer). completion_policy='all' by default."""

    class Meta:
        model = BadgeSeries
        django_get_or_create = ('series_slug',)

    series_slug = factory.Sequence(lambda n: f"bseries-{n}")
    name = factory.Sequence(lambda n: f"Badge Series {n}")
    badge_type = 'series'
    completion_policy = 'all'


class GroupBadgeFactory(factory.django.DjangoModelFactory):
    """An earnable per-group badge (BadgeSeries x PlatformGroup). Live by default so eval picks it up."""

    class Meta:
        model = GroupBadge

    series = factory.SubFactory(BadgeSeriesFactory)
    platform_group = factory.SubFactory(PlatformGroupFactory)
    is_live = True


class CuratedBadgeFactory(GroupBadgeFactory):
    """A curated badge over `stages` (a list of Stage). Its platform group is the seeded look-only row, remade here
    because a transactional test wipes migration-seeded rows."""

    platform_group = factory.SubFactory(
        PlatformGroupFactory, key=PlatformGroup.CURATED_KEY, name='Curated',
        platforms=['PS3', 'PSVITA', 'PS4', 'PS5'], sort_order=100, is_active=False,
    )
    is_curated = True
    name = factory.Sequence(lambda n: f"Curated {n}")

    @factory.post_generation
    def stages(self, create, extracted, **kwargs):
        if create and extracted:
            self.stages.set(extracted)


class ProfileTrophyGroupFactory(factory.django.DjangoModelFactory):
    """A profile's standing in a game trophy group. progress=100 = base list finished (the base bar)."""

    class Meta:
        model = ProfileTrophyGroup

    profile = factory.SubFactory(ProfileFactory)
    trophy_group = factory.SubFactory(TrophyGroupFactory)
    progress = 100
    last_trophy_at = factory.LazyFunction(timezone.now)


def bot_api_client():
    """An APIClient authenticated as the Discord bot (IsDiscordBot matches on the token key)."""
    from django.conf import settings
    from rest_framework.authtoken.models import Token
    from rest_framework.test import APIClient

    user = UserFactory()
    Token.objects.filter(user=user).delete()
    token = Token.objects.create(user=user, key=settings.BOT_API_KEY)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f'Token {token.key}')
    return client
