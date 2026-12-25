"""Name and hash the one libpixlstash wheel a release build job made.

Usage::

    python scripts/hash_one_wheel.py <folder> >> "$GITHUB_OUTPUT"

Prints ``wheel=<file name>`` and ``sha256=<hex digest>``, the outputs each
build job in ``libpixlstash-wheels.yml`` hands to the publish job. The publish
job takes only files that match them, so an artifact another job uploaded or
replaced cannot be published.

Exits non-zero unless the folder holds exactly one file, and that file's name
is a plain wheel name: one name and one line for ``$GITHUB_OUTPUT``.
"""

import hashlib
import re
import sys
from pathlib import Path

# libpixlstash-<X.Y.Z>-<python tag>-<abi tag>-<platform tag>.whl, with no
# build tag. ``fullmatch`` also refuses a newline in the name, and ``re.ASCII``
# digits other than 0 to 9.
WHEEL_NAME = re.compile(
    r"libpixlstash-\d+\.\d+\.\d+-[a-z0-9]+-[a-z0-9]+-[a-z0-9_.]+\.whl", re.ASCII
)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: hash_one_wheel.py <folder>", file=sys.stderr)
        return 2
    files = sorted(Path(argv[0]).iterdir())
    if len(files) != 1:
        names = ", ".join(path.name for path in files) or "nothing"
        print(f"expected one wheel in {argv[0]}, found {names}", file=sys.stderr)
        return 1
    wheel = files[0]
    if not wheel.is_file() or not WHEEL_NAME.fullmatch(wheel.name):
        print(f"not a plain libpixlstash wheel: {wheel.name!r}", file=sys.stderr)
        return 1
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    print(f"wheel={wheel.name}")
    print(f"sha256={digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
