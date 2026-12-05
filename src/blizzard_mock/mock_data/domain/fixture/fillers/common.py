"""Stable, independent random streams for fixture fields."""

import hashlib
import json
import random


def seeded_rng(seed: int, prefix: str, key: str, field: str) -> random.Random:
    payload = json.dumps([seed, prefix, key, field], ensure_ascii=True, separators=(",", ":")).encode()
    return random.Random(int.from_bytes(hashlib.sha256(payload).digest(), "big"))
