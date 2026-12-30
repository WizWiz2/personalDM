from collections import Counter

from app.services.entity_identity import identity_key


def namesake_roles(names, roles):
    """IDs needing disambiguation. None = no unique registered role within this name group."""
    keys = {ref: identity_key(name) or name.strip().casefold() for ref, name in names.items()}
    counts = Counter(keys.values())
    pairs = Counter((key, identity_key(roles.get(ref))) for ref, key in keys.items())
    return {ref: (roles.get(ref) if pairs[key, identity_key(roles.get(ref))] == 1 else None)
            for ref, key in keys.items() if counts[key] > 1}
