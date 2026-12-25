"""A stand-in for claude-kit in offline tests of the pre-flight check.

Tests copy it into a temp folder under the name claude-kit (or claude), with
this Python as the shebang. "claude-kit kits" prints one tab-separated line
per kit from $CLAUDE_KITS_DIR/kits.conf, the way the real claude-kit does:
name, config dir, extra args, aliases; with no kits.conf it fails with exit
1, as the real one does. Anything else would be a launch, so it
refuses and exits 97.

Standard library only, Python 3.10.
"""

import os
import sys
from pathlib import Path


def main(args):
    if args != ["kits"]:
        sys.stderr.write("fake claude-kit: refusing to launch %r in a test\n" % (args,))
        return 97
    conf = Path(os.environ["CLAUDE_KITS_DIR"]) / "kits.conf"
    if not conf.is_file():
        sys.stderr.write("claude-kit: no kits defined: %s not found\n" % conf)
        return 1
    for line in conf.read_text().splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2:
            name, folder, extra = parts[0], parts[1], parts[2] if len(parts) == 3 else ""
            sys.stdout.write("%s\t%s\t%s\t\n" % (name, folder, extra))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
