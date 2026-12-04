"""Stable 64-bit hashing used for content tokens and seeding.

FNV-1a is implemented directly so results never depend on PYTHONHASHSEED.
"""

MASK64 = 0xFFFFFFFFFFFFFFFF
FNV_OFFSET = 0xCBF29CE484222325
FNV_PRIME = 0x100000001B3


def fnv1a(*parts, seed=FNV_OFFSET):
    h = seed
    for p in parts:
        if isinstance(p, int):
            p = str(p)
        if isinstance(p, str):
            p = p.encode("utf-8")
        for b in p:
            h ^= b
            h = (h * FNV_PRIME) & MASK64
        h ^= 0xFF
        h = (h * FNV_PRIME) & MASK64
    return h


def token8(*parts):
    """8-byte content token for a speaker frame."""
    return fnv1a(*parts).to_bytes(8, "little").hex()


def token16(*parts):
    """16-byte account token (binds source + position + mapping)."""
    return (fnv1a(*parts, seed=0x2545F491).to_bytes(8, "little").hex()
            + fnv1a(*parts, seed=0xCBCB2E9D).to_bytes(8, "little").hex())


class Prng:
    """xorshift32, seeded deterministically (no hash-randomisation)."""

    def __init__(self, seed):
        s = fnv1a(str(seed)) if not isinstance(seed, int) else seed
        self.state = (s or 0x9E3779B9) & 0xFFFFFFFF

    def next32(self):
        s = self.state
        s ^= (s << 13) & 0xFFFFFFFF
        s ^= s >> 17
        s ^= (s << 5) & 0xFFFFFFFF
        self.state = s & 0xFFFFFFFF
        return self.state

    def below(self, n):
        return self.next32() % n

    def uniform(self):
        return self.next32() / 4294967296.0
