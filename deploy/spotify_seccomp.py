"""Print Docker's default filter with Chromium's ARM64 namespace calls allowed."""

import hashlib
import json
from urllib.request import urlopen


MOBY_DEFAULT = ("https://raw.githubusercontent.com/moby/profiles/"
                "a0fa70805f742f7da15b367770d802ea2a86c68b/seccomp/default.json")
MOBY_SHA256 = "3320527d4568265ac97a077609b1bfd4cfd0d789eeb9239b7e094b1526675406"
CLONE_NEWUSER = 0x10000000
CLONE_NEWPID = 0x20000000
CLONE_NEWNET = 0x40000000
NAMESPACE_FLAGS = 0x7E020080


def chromium_profile(default):
    # Chromium creates its user namespace before forking renderer PID namespaces.
    allowed = CLONE_NEWUSER | CLONE_NEWPID | CLONE_NEWNET
    rules = [
        {"names": ["unshare"], "action": "SCMP_ACT_ALLOW", "includes": {"arches": ["arm64"]},
         "args": [{"index": 0, "op": "SCMP_CMP_EQ", "value": CLONE_NEWUSER}]},
        {"names": ["clone"], "action": "SCMP_ACT_ALLOW", "includes": {"arches": ["arm64"]},
         "args": [{"index": 0, "op": "SCMP_CMP_MASKED_EQ", "value": NAMESPACE_FLAGS & ~allowed, "valueTwo": 0}]},
    ]
    return {**default, "syscalls": [*default["syscalls"], *rules]}


if __name__ == "__main__":
    with urlopen(MOBY_DEFAULT, timeout=15) as response:
        raw = response.read(64 * 1024)
    if hashlib.sha256(raw).hexdigest() != MOBY_SHA256:
        raise SystemExit("The Docker seccomp profile did not match its pinned checksum")
    print(json.dumps(chromium_profile(json.loads(raw))))
