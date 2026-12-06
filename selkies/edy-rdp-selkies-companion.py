#!/usr/bin/python3
# SPDX-License-Identifier: BSD-3-Clause
#
# edy-rdp-selkies-companion enable|disable <uid> -- the ONE-SHOT provisioning helper of the Selkies companion account
# (docs/SELKIES.md "Separate account"). Run only by systemd as edy-rdp-selkies-companion-enable@<uid>.service /
# edy-rdp-selkies-companion-disable@<uid>.service, which are started by the root broker for its CALLER's uid. It
# re-validates everything itself (decimal uid, uid policy, cockpit-guac-rdp membership, name, collisions, groups) and
# writes the result words (never a password) to /run/edy-rdp-selkies-secret/companion-<uid>.json (root, 0600).
import logging
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import edy_rdp_companion as C           # noqa: E402
import edy_rdp_selkies_broker as B      # noqa: E402


def main(argv):
    logging.basicConfig(level=logging.INFO, format="%(levelname)s edy-rdp-selkies-companion %(message)s", stream=sys.stderr)
    if len(argv) != 3:
        return 2
    cfg = B.Config.from_env()
    return C.run_helper(argv[1], argv[2], cfg, B.in_group)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
