"""Curated trophy groups: the id namespace staff-made groups live in.

PSN files some DLC (mostly early PS3) in a list's base group on every endpoint, so staff split it out
by hand into groups of their own (trophies/services/curated_group_service.py). Their ids are `pp001`,
`pp002` ...: PSN only ever issues `default` and three-digit `001`-style ids, so a curated id can never
collide with a real PSN group, even one PSN adds to the same list later. That matters beyond sync:
concept groups, ratings, reviews and Concept.absorb all match groups by the id STRING, and a curated
`001` beside a sibling's PSN `001` would be merged as the same DLC. For the same reason each number is
used for ONE pack site-wide (shared only by versions of a game splitting the same pack), so no concept
merge or concept move can ever fuse two different packs.

Zero-padded so string order is numeric order (`pp002` < `pp010`). Letters sort after digits, so in
every group ordering (whether or not it pulls `default` to the front) curated groups land after PSN's
own `NNN` DLC. No dependencies, so sync (psn_api_service) and the split service can both import it.
"""

from django.db.models import Q

BASE_GROUP = 'default'
CURATED_PREFIX = 'pp'
CURATED_DIGITS = 3
MAX_CURATED_GROUPS = 10 ** CURATED_DIGITS - 1   # pp001..pp999, site-wide


def is_curated_group_id(group_id):
    return bool(group_id) and group_id.startswith(CURATED_PREFIX)


def curated_group_id(number):
    """pp001 for 1. Raises past the namespace rather than minting an id that sorts out of order."""
    if not 1 <= number <= MAX_CURATED_GROUPS:
        raise ValueError(f'Curated group numbers run 1 to {MAX_CURATED_GROUPS}, not {number}.')
    return f'{CURATED_PREFIX}{number:0{CURATED_DIGITS}d}'


def curated_q(field='trophy_group_id'):
    """Q matching curated groups through `field` (e.g. 'trophy__trophy_group_id'). Exclude with ~."""
    return Q(**{f'{field}__startswith': CURATED_PREFIX})
