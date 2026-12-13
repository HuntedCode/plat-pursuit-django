"""
Roadmap system service layer.

Each ConceptTrophyGroup gets its own Roadmap (one for the base game, one
per DLC). They share a Concept for navigation purposes but otherwise
publish, lock, accumulate notes, and revision history independently.

This module is the read-side + lifecycle helper:
  - retrieval helpers for the public detail page, the editor, and the
    workshop CTA on game-detail
  - publish / unpublish toggles
  - snapshot/overlay helpers used by the lock+merge flow
  - workshop summary used by the staff CTA

Editor mutations (steps / trophy guides / scalar fields) flow through the
editor's BranchProxy + lock/merge cycle in `roadmap_merge_service`. The
direct-CRUD helpers that previously lived here were removed when we
collapsed RoadmapTab into Roadmap.
"""
from __future__ import annotations

import logging
import re

from django.db import transaction
from django.db.models import Count, Prefetch

from trophies.services.concept_merge import hold_concept

logger = logging.getLogger('psn_api')


def _cache_as_queryset(base_queryset, overlay_items):
    """Wrap an in-memory overlay list as a Django prefetch-cache value.

    Django stores prefetched results as a QuerySet whose `_result_cache`
    is pre-populated, NOT as a raw list. `RelatedManager.get_queryset()`
    returns that cache directly, so storing a list means `.all()` works
    (lists iterate fine) but `.filter() / .count() / .exists()` crash:
    they expect a QuerySet method and find a `list` instead.

    Wrapping the overlay as a real QuerySet keeps `.all()` overlay-aware
    (cache iteration yields the overlay items) AND keeps `.filter()` etc.
    non-crashing — they clone the queryset, drop the cache, and run a
    fresh DB query. The DB results won't reflect synthetic-id branch
    objects, so any caller that genuinely needs overlay-aware filtering
    must iterate `.all()` in Python; everywhere else just stops 500-ing.
    """
    qs = base_queryset._chain()
    qs._result_cache = list(overlay_items)
    qs._prefetch_done = True
    return qs


class RoadmapService:
    """Read-side helpers + lifecycle ops for the per-CTG Roadmap system."""

    YOUTUBE_PATTERN = re.compile(
        r'^https?://(?:www\.)?(?:youtube\.com|youtu\.be)/.+$'
    )

    # ------------------------------------------------------------------ #
    #  Retrieval
    # ------------------------------------------------------------------ #

    @staticmethod
    def _build_roadmap_prefetch():
        """Shared prefetch chain for a single Roadmap's children."""
        from trophies.models import (
            RoadmapAreaMarker, RoadmapCollectibleArea, RoadmapCollectibleItem,
            RoadmapCollectibleSubarea, RoadmapCollectibleType, RoadmapStep,
            RoadmapStepTrophy, TrophyGuide,
        )

        return [
            Prefetch(
                'steps',
                queryset=RoadmapStep.objects.prefetch_related(
                    Prefetch(
                        'step_trophies',
                        queryset=RoadmapStepTrophy.objects.order_by('order'),
                    )
                ).order_by('order'),
            ),
            Prefetch(
                'trophy_guides',
                queryset=TrophyGuide.objects.order_by('order', 'trophy_id'),
            ),
            # Collectible vocabulary + items + area markers + subareas.
            # The reader's Collectibles Tracker section iterates
            # types -> items -> resolves area FK; markers attach directly
            # to areas; subareas attach to areas and items / markers can
            # reference them. Preload all of it to avoid N+1.
            Prefetch(
                'collectible_areas',
                queryset=RoadmapCollectibleArea.objects.prefetch_related(
                    Prefetch(
                        'markers',
                        queryset=RoadmapAreaMarker.objects.order_by('order', 'id'),
                    ),
                    Prefetch(
                        'subareas',
                        queryset=RoadmapCollectibleSubarea.objects.order_by('order', 'id'),
                    ),
                ).order_by('order', 'id'),
            ),
            Prefetch(
                'collectible_types',
                queryset=RoadmapCollectibleType.objects.prefetch_related(
                    Prefetch(
                        'items',
                        queryset=RoadmapCollectibleItem.objects.order_by('order', 'id'),
                    ),
                ).order_by('order', 'id'),
            ),
        ]

    @staticmethod
    def get_roadmap_for_display(concept, trophy_group_id='default'):
        """Get a single PUBLISHED Roadmap for the given CTG, prefetched.

        Returns None if no roadmap exists or it isn't published. Used by the
        public detail page (non-authors), where unpublished roadmaps must
        appear absent.
        """
        from trophies.models import Roadmap

        return (
            Roadmap.objects
            .filter(
                concept=concept,
                concept_trophy_group__trophy_group_id=trophy_group_id,
                status='published',
            )
            .select_related('concept_trophy_group')
            .prefetch_related(*RoadmapService._build_roadmap_prefetch())
            .first()
        )

    @staticmethod
    def get_roadmap_for_preview(concept, trophy_group_id='default'):
        """Get the Roadmap for the given CTG regardless of publish status.

        Used by author preview (`?preview=true`) and the editor entry path,
        where draft content must be visible.
        """
        from trophies.models import Roadmap

        return (
            Roadmap.objects
            .filter(
                concept=concept,
                concept_trophy_group__trophy_group_id=trophy_group_id,
            )
            .select_related('concept_trophy_group')
            .prefetch_related(*RoadmapService._build_roadmap_prefetch())
            .first()
        )

    @staticmethod
    def get_roadmap_for_editor(concept, trophy_group_id='default'):
        """Get-or-create the Roadmap for the given (concept, CTG).

        Each CTG gets its own Roadmap. When a writer opens the editor for a
        CTG that doesn't have one yet, we seed an empty draft on the spot
        so the editor view always has a target to attach the lock to.
        None when the concept has no such group, or is itself gone.
        """
        from trophies.models import Roadmap, ConceptTrophyGroup

        with transaction.atomic():
            if not hold_concept(concept.pk):
                return None
            try:
                ctg = concept.concept_trophy_groups.get(trophy_group_id=trophy_group_id)
            except ConceptTrophyGroup.DoesNotExist:
                return None

            roadmap, _ = Roadmap.objects.get_or_create(
                concept=concept,
                concept_trophy_group=ctg,
            )

        return (
            Roadmap.objects
            .filter(pk=roadmap.pk)
            .select_related('concept_trophy_group')
            .prefetch_related(*RoadmapService._build_roadmap_prefetch())
            .first()
        )

    @staticmethod
    def get_available_ctgs(concept, include_drafts=False):
        """List CTGs that have a Roadmap, with status + stats per CTG.

        Used by the DLC navigation strip on the public detail page (public
        sees only published) and by the staff Workshop CTA dispatcher
        (authors see drafts too via include_drafts=True).

        Returns a list of dicts with:
          - 'ctg': ConceptTrophyGroup
          - 'roadmap': Roadmap
          - 'status': str
          - 'has_content': bool (any steps or trophy guides)
          - 'trophy_group_id': str (the CTG's trophy_group_id)
          - 'step_count': int
          - 'guide_count': int
        """
        from trophies.models import Roadmap

        qs = (
            Roadmap.objects
            .filter(concept=concept)
            .select_related('concept_trophy_group')
            .annotate(
                step_count=Count('steps', distinct=True),
                guide_count=Count('trophy_guides', distinct=True),
            )
            .order_by(
                'concept_trophy_group__sort_order',
                'concept_trophy_group__trophy_group_id',
            )
        )
        if not include_drafts:
            qs = qs.filter(status='published')

        return [
            {
                'ctg': r.concept_trophy_group,
                'roadmap': r,
                'status': r.status,
                'trophy_group_id': r.concept_trophy_group.trophy_group_id,
                'has_content': (r.step_count + r.guide_count) > 0,
                'step_count': r.step_count,
                'guide_count': r.guide_count,
            }
            for r in qs
        ]

    @staticmethod
    def resolve_public_target(concept, requested_trophy_group_id):
        """Pick which CTG a public visitor lands on.

        Logic per the per-CTG publish design:
          - If the requested CTG has a published roadmap, return it.
          - Otherwise fall back to the first published roadmap on the
            concept (typically base, but DLC-only releases work too).
          - If nothing is published, return None — view should 404.

        Returns:
            (roadmap, trophy_group_id, redirected: bool) or (None, None, False)
        """
        # Try the explicitly-requested CTG first.
        roadmap = RoadmapService.get_roadmap_for_display(
            concept, requested_trophy_group_id,
        )
        if roadmap:
            return roadmap, requested_trophy_group_id, False

        # Fall back to any other published roadmap on the concept.
        from trophies.models import Roadmap

        fallback = (
            Roadmap.objects
            .filter(concept=concept, status='published')
            .select_related('concept_trophy_group')
            .order_by(
                'concept_trophy_group__sort_order',
                'concept_trophy_group__trophy_group_id',
            )
            .first()
        )
        if not fallback:
            return None, None, False

        # Re-fetch with the prefetches to match get_roadmap_for_display's
        # contract (the 1-row select_related/order_by query above doesn't
        # carry the children).
        full = (
            Roadmap.objects
            .filter(pk=fallback.pk)
            .select_related('concept_trophy_group')
            .prefetch_related(*RoadmapService._build_roadmap_prefetch())
            .first()
        )
        return full, fallback.concept_trophy_group.trophy_group_id, True

    # ------------------------------------------------------------------ #
    #  Branch overlay (preview rendering of unsaved edits)
    # ------------------------------------------------------------------ #

    @staticmethod
    def apply_branch_overlay(roadmap, branch_payload):
        """Mutate an in-memory Roadmap to reflect uncommitted branch state.

        Used by author preview to show unsaved edits without merging them
        to live records. Replaces the roadmap's prefetched `steps` and
        `trophy_guides` caches with payload-derived instances and updates
        scalar fields. Steps/guides that exist only in the branch (id=None
        in payload) materialize as transient unsaved instances; deleted
        ones are dropped.

        Safe to call only on a roadmap that was prefetched via
        `_build_roadmap_prefetch()`. The roadmap and its children are
        NEVER persisted as a side effect.
        """
        from trophies.models import (
            RoadmapCollectibleArea, RoadmapCollectibleItem,
            RoadmapCollectibleType, RoadmapStep, RoadmapStepTrophy, TrophyGuide,
        )
        from trophies.services.roadmap_merge_service import (
            EDITOR_FIELDS, PUBLISHER_FIELDS, WRITER_FIELDS,
        )

        if not isinstance(branch_payload, dict):
            return roadmap

        # Scalar fields.
        for fld in WRITER_FIELDS + EDITOR_FIELDS + PUBLISHER_FIELDS:
            if fld in branch_payload:
                value = branch_payload[fld]
                if value is None and isinstance(getattr(roadmap, fld, None), str):
                    value = ''
                setattr(roadmap, fld, value)
        # Cached YouTube attribution (server-derived; pushed to branch by
        # the editor's live oEmbed lookup so the preview overlay matches
        # what the published render will show).
        for fld in ('youtube_channel_name', 'youtube_channel_url'):
            if fld in branch_payload:
                setattr(roadmap, fld, branch_payload[fld] or '')

        # Steps.
        live_steps_by_id = {s.id: s for s in roadmap.steps.all()}
        overlay_steps = []
        # Negative synthetic IDs for any new payload step that didn't carry
        # one. These need to be unique across the overlay so HTML anchors
        # and progress dict keys don't collide.
        synthetic_id = -1_000_000
        for index, step_payload in enumerate(branch_payload.get('steps') or []):
            sid = step_payload.get('id')
            if isinstance(sid, int) and sid in live_steps_by_id:
                step = live_steps_by_id[sid]
            else:
                synthetic_id -= 1
                step = RoadmapStep(roadmap=roadmap, id=synthetic_id)

            for fld in ('title', 'description', 'youtube_url'):
                if fld in step_payload:
                    setattr(step, fld, step_payload[fld] or '')
            for fld in ('youtube_channel_name', 'youtube_channel_url'):
                if fld in step_payload:
                    setattr(step, fld, step_payload[fld] or '')
            step.order = step_payload.get('order', index)
            if 'gallery_images' in step_payload:
                step.gallery_images = list(step_payload.get('gallery_images') or [])

            trophy_ids = step_payload.get('trophy_ids')
            if trophy_ids is not None:
                transient_st = [
                    RoadmapStepTrophy(step=step, trophy_id=int(tid), order=i)
                    for i, tid in enumerate(trophy_ids)
                ]
                if not hasattr(step, '_prefetched_objects_cache'):
                    step._prefetched_objects_cache = {}
                step._prefetched_objects_cache['step_trophies'] = (
                    _cache_as_queryset(
                        RoadmapStepTrophy.objects.filter(step=step),
                        transient_st,
                    )
                )
            overlay_steps.append(step)

        # Trophy guides.
        live_guides_by_id = {g.id: g for g in roadmap.trophy_guides.all()}
        overlay_guides = []
        for guide_payload in branch_payload.get('trophy_guides') or []:
            gid = guide_payload.get('id')
            if isinstance(gid, int) and gid in live_guides_by_id:
                guide = live_guides_by_id[gid]
            else:
                guide = TrophyGuide(
                    roadmap=roadmap,
                    trophy_id=int(guide_payload.get('trophy_id') or 0),
                )
            if 'trophy_id' in guide_payload and guide_payload['trophy_id'] is not None:
                guide.trophy_id = int(guide_payload['trophy_id'])
            if 'body' in guide_payload:
                guide.body = guide_payload['body'] or ''
            for fld in ('youtube_url', 'youtube_channel_name', 'youtube_channel_url'):
                if fld in guide_payload:
                    setattr(guide, fld, guide_payload[fld] or '')
            for flag in ('is_missable', 'is_online', 'is_unobtainable'):
                if flag in guide_payload:
                    setattr(guide, flag, bool(guide_payload[flag]))
            if 'phase' in guide_payload:
                guide.phase = guide_payload.get('phase') or ''
            if 'order' in guide_payload:
                guide.order = guide_payload['order']
            if 'gallery_images' in guide_payload:
                guide.gallery_images = list(guide_payload.get('gallery_images') or [])
            overlay_guides.append(guide)

        # Sort by trophy_id so brand-new branch guides (which BranchProxy
        # appends to the end of the payload) land in the same canonical
        # position the editor and published-view sort UI expect, instead of
        # showing up out-of-order under the rest of the list in preview.
        overlay_guides.sort(key=lambda g: g.trophy_id)

        # Collectible areas — overlaid as a separate prefetched relation so
        # the reader's TOC + grouping reflects in-progress edits during
        # ?preview=true. Synthetic-id base picked far apart from steps and
        # types to avoid any chance of collision in client-side keying.
        live_areas_by_id = {a.id: a for a in roadmap.collectible_areas.all()}
        overlay_areas = []
        synthetic_area_id = -3_000_000
        synthetic_marker_id = -5_000_000
        synthetic_subarea_id = -6_000_000
        for area_payload in branch_payload.get('collectible_areas') or []:
            aid = area_payload.get('id')
            if isinstance(aid, int) and aid in live_areas_by_id:
                area = live_areas_by_id[aid]
            else:
                synthetic_area_id -= 1
                area = RoadmapCollectibleArea(roadmap=roadmap, id=synthetic_area_id)
            for fld in ('name', 'slug'):
                if fld in area_payload:
                    setattr(area, fld, area_payload[fld] or '')
            if 'order' in area_payload:
                area.order = area_payload['order']
            if 'created_by_id' in area_payload:
                area.created_by_id = area_payload['created_by_id']

            # Markers — stash as a prefetched cache on the area instance so
            # `area.markers.all()` returns the overlay during preview without
            # hitting the database (which won't reflect unsaved branch edits).
            from trophies.models import RoadmapAreaMarker, RoadmapCollectibleSubarea
            live_markers_by_id = (
                {m.id: m for m in area.markers.all()}
                if isinstance(area.id, int) and area.id > 0
                else {}
            )
            overlay_markers = []
            for marker_payload in area_payload.get('markers') or []:
                mid = marker_payload.get('id')
                if isinstance(mid, int) and mid in live_markers_by_id:
                    m = live_markers_by_id[mid]
                else:
                    synthetic_marker_id -= 1
                    m = RoadmapAreaMarker(area=area, id=synthetic_marker_id)
                if 'trophy_id' in marker_payload:
                    m.trophy_id = marker_payload['trophy_id']
                if 'subarea_id' in marker_payload:
                    # Allow synthetic (negative) ids — the reader's bucket
                    # assembly resolves them via overlay_subareas below.
                    m.subarea_id = marker_payload['subarea_id']
                if 'order' in marker_payload:
                    m.order = marker_payload['order']
                if 'created_by_id' in marker_payload:
                    m.created_by_id = marker_payload['created_by_id']
                overlay_markers.append(m)
            overlay_markers.sort(key=lambda x: (x.order, x.id))
            if not hasattr(area, '_prefetched_objects_cache'):
                area._prefetched_objects_cache = {}
            area._prefetched_objects_cache['markers'] = _cache_as_queryset(
                RoadmapAreaMarker.objects.filter(area=area),
                overlay_markers,
            )

            # Sub-areas — same overlay pattern as markers. Reader needs
            # area.subareas.all() to return the in-progress branch shape
            # during preview, including any negative-id sub-areas the
            # writer just added but hasn't merged.
            live_subareas_by_id = (
                {sa.id: sa for sa in area.subareas.all()}
                if isinstance(area.id, int) and area.id > 0
                else {}
            )
            overlay_subareas = []
            for sa_payload in area_payload.get('subareas') or []:
                sid = sa_payload.get('id')
                if isinstance(sid, int) and sid in live_subareas_by_id:
                    sa = live_subareas_by_id[sid]
                else:
                    synthetic_subarea_id -= 1
                    sa = RoadmapCollectibleSubarea(area=area, id=synthetic_subarea_id)
                for fld in ('name', 'slug'):
                    if fld in sa_payload:
                        setattr(sa, fld, sa_payload[fld] or '')
                if 'order' in sa_payload:
                    sa.order = sa_payload['order']
                if 'created_by_id' in sa_payload:
                    sa.created_by_id = sa_payload['created_by_id']
                overlay_subareas.append(sa)
            overlay_subareas.sort(key=lambda x: (x.order, x.id))
            area._prefetched_objects_cache['subareas'] = _cache_as_queryset(
                RoadmapCollectibleSubarea.objects.filter(area=area),
                overlay_subareas,
            )

            overlay_areas.append(area)
        overlay_areas.sort(key=lambda a: (a.order, a.id))

        # Collectible types + nested items — same id/synthetic-id pattern
        # as steps. Each type carries its own list of items rather than
        # items being a flat top-level list; that mirrors the schema and
        # avoids a separate id-resolution pass.
        live_types_by_id = {ct.id: ct for ct in roadmap.collectible_types.all()}
        # Pre-fetch live items once so the per-type overlay loop doesn't
        # issue N queries — one query, then group by parent type id.
        live_items_by_type = {}
        for live_item in RoadmapCollectibleItem.objects.filter(
            collectible_type__roadmap=roadmap,
        ):
            live_items_by_type.setdefault(live_item.collectible_type_id, {})[live_item.id] = live_item

        overlay_types = []
        synthetic_type_id = -2_000_000
        synthetic_item_id = -4_000_000
        for type_payload in branch_payload.get('collectible_types') or []:
            cid = type_payload.get('id')
            if isinstance(cid, int) and cid in live_types_by_id:
                ctype = live_types_by_id[cid]
            else:
                synthetic_type_id -= 1
                ctype = RoadmapCollectibleType(roadmap=roadmap, id=synthetic_type_id)
            for fld in ('name', 'name_plural', 'slug', 'color', 'icon', 'description'):
                if fld in type_payload:
                    setattr(ctype, fld, type_payload[fld] or '')
            if 'total_count' in type_payload:
                ctype.total_count = type_payload['total_count']
            if 'order' in type_payload:
                ctype.order = type_payload['order']
            if 'created_by_id' in type_payload:
                ctype.created_by_id = type_payload['created_by_id']

            # Per-type item overlay. Uses the same live-id-reuse pattern
            # so a typo edit on an existing item doesn't lose its
            # database-assigned id when previewed.
            live_items_for_this_type = live_items_by_type.get(
                ctype.id if isinstance(ctype.id, int) and ctype.id > 0 else 0,
                {},
            )
            overlay_items = []
            for item_payload in type_payload.get('items') or []:
                iid = item_payload.get('id')
                if isinstance(iid, int) and iid in live_items_for_this_type:
                    item = live_items_for_this_type[iid]
                else:
                    synthetic_item_id -= 1
                    item = RoadmapCollectibleItem(
                        collectible_type=ctype, id=synthetic_item_id,
                    )
                for fld in (
                    'name', 'body',
                    'youtube_url', 'youtube_channel_name', 'youtube_channel_url',
                ):
                    if fld in item_payload:
                        setattr(item, fld, item_payload[fld] or '')
                for flag in ('is_missable', 'is_dlc'):
                    if flag in item_payload:
                        setattr(item, flag, bool(item_payload[flag]))
                if 'gallery_images' in item_payload:
                    item.gallery_images = list(item_payload.get('gallery_images') or [])
                if 'order' in item_payload:
                    item.order = item_payload['order']
                if 'created_by_id' in item_payload:
                    item.created_by_id = item_payload['created_by_id']
                if 'area_id' in item_payload:
                    # Area FK references a live id (positive) OR a synthetic
                    # id (negative) coined above. Either way we just store
                    # the int — preview render code resolves it through
                    # overlay_areas, not the database.
                    item.area_id = item_payload['area_id']
                if 'subarea_id' in item_payload:
                    # Same rationale as area_id: live or synthetic int;
                    # the reader's bucket assembly resolves it.
                    item.subarea_id = item_payload['subarea_id']
                overlay_items.append(item)
            overlay_items.sort(key=lambda i: (i.order, i.id))
            # Stash items as a prefetched cache on the type instance so
            # `ctype.items.all()` returns the overlay rather than hitting
            # the database for live items that don't reflect the branch.
            if not hasattr(ctype, '_prefetched_objects_cache'):
                ctype._prefetched_objects_cache = {}
            ctype._prefetched_objects_cache['items'] = _cache_as_queryset(
                RoadmapCollectibleItem.objects.filter(collectible_type=ctype),
                overlay_items,
            )

            overlay_types.append(ctype)
        overlay_types.sort(key=lambda t: (t.order, t.id))

        if not hasattr(roadmap, '_prefetched_objects_cache'):
            roadmap._prefetched_objects_cache = {}
        roadmap._prefetched_objects_cache['collectible_areas'] = (
            _cache_as_queryset(
                RoadmapCollectibleArea.objects.filter(roadmap=roadmap),
                overlay_areas,
            )
        )
        roadmap._prefetched_objects_cache['collectible_types'] = (
            _cache_as_queryset(
                RoadmapCollectibleType.objects.filter(roadmap=roadmap),
                overlay_types,
            )
        )
        roadmap._prefetched_objects_cache['steps'] = _cache_as_queryset(
            RoadmapStep.objects.filter(roadmap=roadmap),
            overlay_steps,
        )
        roadmap._prefetched_objects_cache['trophy_guides'] = _cache_as_queryset(
            TrophyGuide.objects.filter(roadmap=roadmap),
            overlay_guides,
        )
        return roadmap

    # ------------------------------------------------------------------ #
    #  Progress (used by the public detail page)
    # ------------------------------------------------------------------ #

    @staticmethod
    def compute_progress(roadmap, profile_earned):
        """Compute per-step and overall progress from a prefetched Roadmap.

        Args:
            roadmap: A Roadmap with prefetched steps -> step_trophies
            profile_earned: Dict of trophy_id -> {'earned': bool, ...}

        Returns:
            dict with 'steps' list, 'total_earned', 'total_trophies', 'percentage'
        """
        steps_progress = []
        total_trophies = 0
        total_earned = 0

        for step in roadmap.steps.all():
            step_trophy_ids = [st.trophy_id for st in step.step_trophies.all()]
            step_total = len(step_trophy_ids)
            step_earned = sum(
                1 for tid in step_trophy_ids
                if profile_earned.get(tid, {}).get('earned', False)
            )
            total_trophies += step_total
            total_earned += step_earned
            steps_progress.append({
                'step_id': step.id,
                'earned': step_earned,
                'total': step_total,
                'complete': step_earned == step_total and step_total > 0,
            })

        return {
            'steps': {sp['step_id']: sp for sp in steps_progress},
            'total_earned': total_earned,
            'total_trophies': total_trophies,
            'percentage': round(total_earned / total_trophies * 100) if total_trophies else 0,
        }

    # ------------------------------------------------------------------ #
    #  Publish lifecycle
    # ------------------------------------------------------------------ #

    @staticmethod
    def publish_roadmap(roadmap_id):
        from trophies.models import Roadmap
        try:
            roadmap = Roadmap.objects.get(pk=roadmap_id)
        except Roadmap.DoesNotExist:
            return None, "Roadmap not found."
        roadmap.status = 'published'
        roadmap.save(update_fields=['status', 'updated_at'])
        return roadmap, None

    @staticmethod
    def unpublish_roadmap(roadmap_id):
        from trophies.models import Roadmap
        try:
            roadmap = Roadmap.objects.get(pk=roadmap_id)
        except Roadmap.DoesNotExist:
            return None, "Roadmap not found."
        roadmap.status = 'draft'
        roadmap.save(update_fields=['status', 'updated_at'])
        return roadmap, None

    # ------------------------------------------------------------------ #
    #  Snapshot (used as branch_payload seed + revision snapshots)
    # ------------------------------------------------------------------ #

    @staticmethod
    def snapshot_roadmap(roadmap):
        """Serialize a single Roadmap to the canonical v2 JSON shape.

        Used both as the initial branch_payload when a lock is acquired
        and as the `snapshot` field on RoadmapRevision when an explicit
        save merges. Shape is versioned via `payload_version` so the
        merge service can refuse unknown versions and so future
        migrations can rewrite older snapshots.
        """
        from trophies.models import (
            RoadmapCollectibleArea, RoadmapCollectibleItem,
            RoadmapCollectibleType, RoadmapEditLock, RoadmapStep,
            RoadmapStepTrophy, TrophyGuide,
        )

        # Re-fetch with prefetches to guarantee a tight snapshot pass even
        # when the caller didn't pre-build the prefetch chain.
        rm = (
            type(roadmap).objects
            .filter(pk=roadmap.pk)
            .select_related('concept_trophy_group')
            .prefetch_related(
                Prefetch(
                    'steps',
                    queryset=RoadmapStep.objects.prefetch_related(
                        Prefetch(
                            'step_trophies',
                            queryset=RoadmapStepTrophy.objects.order_by('order'),
                        )
                    ).order_by('order'),
                ),
                Prefetch(
                    'trophy_guides',
                    queryset=TrophyGuide.objects.order_by('order', 'trophy_id'),
                ),
                Prefetch(
                    'collectible_areas',
                    queryset=RoadmapCollectibleArea.objects.order_by('order', 'id'),
                ),
                Prefetch(
                    'collectible_types',
                    queryset=RoadmapCollectibleType.objects.prefetch_related(
                        Prefetch(
                            'items',
                            queryset=RoadmapCollectibleItem.objects.order_by('order', 'id'),
                        )
                    ).order_by('order', 'id'),
                ),
            )
            .first()
        )
        if rm is None:
            rm = roadmap

        return {
            'payload_version': RoadmapEditLock.PAYLOAD_VERSION,
            'roadmap_id': rm.id,
            'concept_id': rm.concept_id,
            'concept_trophy_group_id': rm.concept_trophy_group_id,
            'trophy_group_id': rm.concept_trophy_group.trophy_group_id,
            'status': rm.status,
            'introduction': rm.introduction,
            'general_tips': rm.general_tips,
            'youtube_url': rm.youtube_url,
            'youtube_channel_name': rm.youtube_channel_name,
            'youtube_channel_url': rm.youtube_channel_url,
            'difficulty': rm.difficulty,
            'estimated_hours': rm.estimated_hours,
            'min_playthroughs': rm.min_playthroughs,
            'created_by_id': rm.created_by_id,
            'last_edited_by_id': rm.last_edited_by_id,
            'steps': [
                {
                    'id': step.id,
                    'title': step.title,
                    'description': step.description,
                    'youtube_url': step.youtube_url,
                    'youtube_channel_name': step.youtube_channel_name,
                    'youtube_channel_url': step.youtube_channel_url,
                    'order': step.order,
                    'gallery_images': list(step.gallery_images or []),
                    'created_by_id': step.created_by_id,
                    'last_edited_by_id': step.last_edited_by_id,
                    'trophy_ids': [st.trophy_id for st in step.step_trophies.all()],
                }
                for step in rm.steps.all()
            ],
            'trophy_guides': [
                {
                    'id': tg.id,
                    'trophy_id': tg.trophy_id,
                    'body': tg.body,
                    'youtube_url': tg.youtube_url,
                    'youtube_channel_name': tg.youtube_channel_name,
                    'youtube_channel_url': tg.youtube_channel_url,
                    'order': tg.order,
                    'is_missable': tg.is_missable,
                    'is_online': tg.is_online,
                    'is_unobtainable': tg.is_unobtainable,
                    'phase': tg.phase or '',
                    'gallery_images': list(tg.gallery_images or []),
                    'created_by_id': tg.created_by_id,
                    'last_edited_by_id': tg.last_edited_by_id,
                }
                for tg in rm.trophy_guides.all()
            ],
            'collectible_areas': [
                {
                    'id': area.id,
                    'name': area.name,
                    'slug': area.slug,
                    'order': area.order,
                    'created_by_id': area.created_by_id,
                    'last_edited_by_id': area.last_edited_by_id,
                    # Trophy nav anchors. Share the area's `order` space with
                    # items — render-time interleave by `order` regardless of
                    # kind preserves the playthrough sequence. Each carries
                    # an optional `subarea_id` so the marker can live inside
                    # a sub-area section instead of loose at the area level.
                    'markers': [
                        {
                            'id': m.id,
                            'trophy_id': m.trophy_id,
                            'subarea_id': m.subarea_id,
                            'order': m.order,
                            'created_by_id': m.created_by_id,
                            'last_edited_by_id': m.last_edited_by_id,
                        }
                        for m in area.markers.all()
                    ],
                    # Sub-areas — opt-in second-level grouping inside an
                    # area. Items + markers reference these via subarea_id;
                    # we serialize the sub-area metadata here so the editor
                    # / preview / reader all see the same authoritative shape.
                    'subareas': [
                        {
                            'id': sa.id,
                            'name': sa.name,
                            'slug': sa.slug,
                            'order': sa.order,
                            'created_by_id': sa.created_by_id,
                            'last_edited_by_id': sa.last_edited_by_id,
                        }
                        for sa in area.subareas.all()
                    ],
                }
                for area in rm.collectible_areas.all()
            ],
            'collectible_types': [
                {
                    'id': ct.id,
                    'name': ct.name,
                    'name_plural': ct.name_plural,
                    'slug': ct.slug,
                    'color': ct.color,
                    'icon': ct.icon,
                    'description': ct.description,
                    'total_count': ct.total_count,
                    'order': ct.order,
                    'created_by_id': ct.created_by_id,
                    'last_edited_by_id': ct.last_edited_by_id,
                    'items': [
                        {
                            'id': item.id,
                            'name': item.name,
                            'area_id': item.area_id,
                            'subarea_id': item.subarea_id,
                            'body': item.body,
                            'youtube_url': item.youtube_url,
                            'youtube_channel_name': item.youtube_channel_name,
                            'youtube_channel_url': item.youtube_channel_url,
                            'gallery_images': list(item.gallery_images or []),
                            'is_missable': item.is_missable,
                            'is_dlc': item.is_dlc,
                            'order': item.order,
                            'created_by_id': item.created_by_id,
                            'last_edited_by_id': item.last_edited_by_id,
                        }
                        for item in ct.items.all()
                    ],
                }
                for ct in rm.collectible_types.all()
            ],
        }

    # ------------------------------------------------------------------ #
    #  Workshop summary (staff CTA on game-detail)
    # ------------------------------------------------------------------ #

    @staticmethod
    def get_workshop_summary(roadmap, game, viewer_profile=None):
        """Compute the staff-facing operational summary for a roadmap.

        Args:
            roadmap: A Roadmap instance, or None for "no roadmap yet".
            game: The Game whose detail page is rendering. Used to resolve
                trophy counts per CTG (concept stacks share trophy lists, so
                any game in the concept gives accurate totals).
            viewer_profile: The current viewer's Profile, used to compute
                their open mentions. May be None.
        """
        from collections import Counter
        from trophies.models import RoadmapEditLock, RoadmapNote
        from trophies.services.roadmap_note_service import parse_mention_usernames

        if roadmap is None:
            return {
                'has_roadmap': False,
                'status': None,
                'is_published': False,
            }

        try:
            active_lock = roadmap.edit_lock
            if active_lock and active_lock.is_expired():
                active_lock = None
        except RoadmapEditLock.DoesNotExist:
            active_lock = None

        # Trophy count denominator for the CTG this roadmap covers.
        trophy_counts_by_group = dict(Counter(
            game.trophies.values_list('trophy_group_id', flat=True)
        ))
        ctg_trophy_total = trophy_counts_by_group.get(
            roadmap.concept_trophy_group.trophy_group_id, 0,
        )

        METADATA_FIELDS = (
            'difficulty', 'estimated_hours', 'min_playthroughs',
        )
        step_count = roadmap.steps.count()
        guide_count = roadmap.trophy_guides.count()
        metadata_filled = sum(
            1 for f in METADATA_FIELDS if getattr(roadmap, f, None) not in (None, 0)
        )

        # Notes summary. "My open mentions" re-parses each open note body
        # for the viewer's handle. Cheap at typical guide volumes (sub-50
        # notes); avoids a structured mentions table.
        open_notes = list(
            RoadmapNote.objects
            .filter(roadmap=roadmap, status=RoadmapNote.STATUS_OPEN)
            .only('body')
        )
        my_mentions = 0
        if viewer_profile is not None and viewer_profile.psn_username:
            handle = viewer_profile.psn_username.lower()
            for note in open_notes:
                if handle in {h.lower() for h in parse_mention_usernames(note.body)}:
                    my_mentions += 1

        return {
            'has_roadmap': True,
            'status': roadmap.status,
            'is_published': roadmap.status == 'published',
            'updated_at': roadmap.updated_at,
            'created_at': roadmap.created_at,
            'active_lock': active_lock,
            'contributors': roadmap.contributors(),
            'ctg': roadmap.concept_trophy_group,
            'step_count': step_count,
            'guide_count': guide_count,
            'trophy_total': ctg_trophy_total,
            'guide_pct': round(guide_count / ctg_trophy_total * 100) if ctg_trophy_total else 0,
            'metadata_filled': metadata_filled,
            'metadata_total': len(METADATA_FIELDS),
            'has_introduction': bool(roadmap.introduction),
            'has_general_tips': bool(roadmap.general_tips),
            'open_notes_count': len(open_notes),
            'my_open_mentions': my_mentions,
        }
