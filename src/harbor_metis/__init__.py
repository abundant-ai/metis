"""Metis: Claude Code harnesses for long research tasks.

- MetisV1 (agent `metis-v1`): a controller runs Claude Code in a loop, keeps
  snapshots and a journal on the host, and decides when the run ends.
- MetisV2 (agent `metis-v2`): plain Claude Code plus `snapshot` and
  `snapshots` commands and the `explorer` and `digger` subagents.
"""

from harbor_metis.v1.agent import MetisV1
from harbor_metis.v2.agent import MetisV2

__all__ = ["MetisV1", "MetisV2"]
