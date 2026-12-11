#!/usr/bin/env python3
"""Unit tests for folder batch planning (no server needed)."""
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.engine import plan_folder_batches  # noqa: E402


def parent_of(d):
    return d.rsplit("/", 1)[0] if "/" in d else ""


def check(new_dirs, limit):
    batches = plan_folder_batches(set(new_dirs), limit)
    seen = set()
    for parent, tops, dirs in batches:
        # parent must exist (not new) or be created by an earlier batch
        assert parent not in new_dirs or parent in seen, (parent, tops)
        for t in tops:
            assert parent_of(t) == parent
        for d in dirs:
            # every folder's parent is the batch parent, a top, or inside the batch
            assert parent_of(d) == parent or parent_of(d) in dirs, d
        assert not (dirs & seen), "folder created twice"
        assert len(dirs) <= limit or len(tops) == 1 and len(dirs) == 1
        seen |= dirs
    assert seen == set(new_dirs), set(new_dirs) - seen
    return batches


# shape like a NAS share: a few huge top-level trees
dirs = set()
for user in ["brooke", "hermes", "lauren", "lost+found", "luke", "public"]:
    dirs.add(user)
    for a in range(random.randint(0, 40)):
        dirs.add(f"{user}/a{a}")
        for b in range(random.randint(0, 25)):
            dirs.add(f"{user}/a{a}/b{b}")
            if random.random() < 0.2:
                for c in range(10):
                    dirs.add(f"{user}/a{a}/b{b}/c{c}")
b = check(dirs, 150)
print(f"{len(dirs)} folders -> {len(b)} batches, max {max(len(x[2]) for x in b)} per batch")

# deep chain (each level forces a split)
chain = {"/".join(f"d{i}" for i in range(n + 1)) for n in range(400)}
b = check(chain, 50)
print(f"chain of {len(chain)} -> {len(b)} batches")

# new folders under an existing parent only
check({"x/y", "x/y/z", "x/q"}, 150)
check(set(), 150)
print("BATCH TESTS PASSED")
