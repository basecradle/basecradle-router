"""Every host's `vector.yaml` is held to its bytes (#586).

The log forwarder is the edge where a secret is stopped on its way off a server, and its file is
frozen until the Vector step replaces its scrub block on every server at once. A merge that changes
one of these files is installed on that server by the NOC's next `auto-converge` tick, so no edit
lands by accident: it moves a pin here, in the same change, on purpose.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

HOSTS = Path(__file__).resolve().parents[1] / "deploy" / "hosts"

#: Each host's file and its sha256, as of `e209b79`.
PINS = {
    "ai.basecradle.com": "2cb5c176e4ef69115e0e23328d76c7eefa7f11e481a0c4e56f31b0c66f057a54",
    "red.basecradle.com": "2cb5c176e4ef69115e0e23328d76c7eefa7f11e481a0c4e56f31b0c66f057a54",
    "ubuntu-1.landfill.click": "62e9bfa7900a4a58f4562c0f36230fb7d912a948acdd2d17d249fdc2ac53fec4",
}


def test_every_hosts_vector_file_is_its_pinned_bytes() -> None:
    found = {
        path.parent.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(HOSTS.glob("*/vector.yaml"))
    }
    assert found == PINS, (
        "a host's vector.yaml is not its pinned bytes. Moving a pin is a deliberate act: a merged "
        "change to one of these files is installed on that server by the NOC's next converge."
    )
