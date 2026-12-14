"""Allocate the next git tag within the configured release line."""
import re
import subprocess


# The archived Plane publisher already used these patches in the shared registry.
ARCHIVED_PATCH_FLOORS = {"0.2": 3}


def git(*args):
    return subprocess.check_output(("git", *args), text=True).strip()


def select_tag(line, tags, same_revision):
    part = r"(?:0|[1-9][0-9]*)"
    if not re.fullmatch(rf"{part}\.{part}", line):
        raise ValueError(f"Invalid major.minor release line: {line!r}")
    pattern = re.compile(rf"v{re.escape(line)}\.({part})")
    matching = [tag for tag in tags if pattern.fullmatch(tag)]
    floor = ARCHIVED_PATCH_FLOORS.get(line, -1)
    available = {tag: int(tag.rsplit(".", 1)[1]) for tag in matching}
    already_tagged = sorted(
        tag for tag in set(available).intersection(same_revision) if available[tag] > floor
    )
    if already_tagged:
        if len(already_tagged) != 1:
            raise ValueError(f"Multiple release tags for this revision: {already_tagged}")
        return already_tagged[0], False
    latest_patch = max(floor, max(available.values(), default=-1))
    return f"v{line}.{latest_patch + 1}", True


if __name__ == "__main__":
    from pathlib import Path

    revision = git("rev-parse", "HEAD")
    line = Path("VERSION").read_text().strip()
    tags = git("tag", "--list").splitlines()
    current = git("tag", "--points-at", revision).splitlines()
    tag, create = select_tag(line, tags, current)
    if create:
        # No force update. A concurrent writer attempting the same patch fails.
        subprocess.run(("git", "push", "origin", f"{revision}:refs/tags/{tag}"), check=True)
    print(tag)
