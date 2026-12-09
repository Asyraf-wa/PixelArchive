#!/usr/bin/env python3
"""Fail if an installed dependency has a licence that would stop MIT distribution.

Run in an environment with only runtime deps installed (CI: `uv sync --no-dev --all-extras`).
See AGENTS.md rule 2. Allowed exceptions go in ALLOW with a reason.
"""

import re
import sys
from importlib.metadata import Distribution, distributions

# Strong copyleft / non-commercial / source-available. LGPL is fine for Python imports.
BLOCKED = re.compile(
    r"(?<!L)(?<!Lesser )\bA?GPL\b|GNU General Public|Affero|Non-?Commercial|\bCC[- ]BY[- ]NC|SSPL|"
    r"Business Source|BUSL",
    re.IGNORECASE,
)
# package name -> reason we accept it anyway
ALLOW: dict[str, str] = {}
SELF = {"pixelarchive"}


def licence_text(dist: Distribution) -> str:
    meta = dist.metadata
    parts = [meta.get("License-Expression") or "", (meta.get("License") or "").splitlines()[0:1]]
    flat = [parts[0], *(parts[1] or [])]
    flat += [c for c in meta.get_all("Classifier") or [] if c.startswith("License ::")]
    return " | ".join(p for p in flat if p)


def main() -> int:
    bad: list[str] = []
    unknown: list[str] = []
    for dist in sorted(distributions(), key=lambda d: (d.metadata["Name"] or "").lower()):
        name = (dist.metadata["Name"] or "").lower()
        if name in SELF or name in ALLOW:
            continue
        text = licence_text(dist)
        if not text:
            unknown.append(name)
        elif BLOCKED.search(text):
            # "LGPL" / "GNU Lesser General Public" must not trip the GPL rule.
            if re.search(r"LGPL|Lesser General Public", text, re.IGNORECASE) and not re.search(
                r"Affero|AGPL", text, re.IGNORECASE
            ):
                continue
            bad.append(f"{name} {dist.version}: {text}")
    for name in unknown:
        print(f"warning: no licence metadata for {name}; check it by hand")
    if bad:
        print("Blocked licences (see AGENTS.md rule 2):")
        for line in bad:
            print(f"  {line}")
        return 1
    print("licence check passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
