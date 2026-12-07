"""
shared_lib — Cross-service shared code for Stash2Plex.

Importable by both the Stash plugin (via sys.path at repo root)
and the provider service (via Docker COPY).

NOT the same as the existing shared/ package (Stash binary logging protocol).

Public API:
    PathMapper, PathRule          -- bidirectional path translation
    StashClient, StashScene, ...  -- async Stash GraphQL & image client
"""

from shared_lib.path_mapper import PathMapper, PathRule
from shared_lib.stash_client import (
    StashClient,
    StashClientError,
    StashConnectionError,
    StashFile,
    StashGroup,
    StashPerformer,
    StashQueryError,
    StashScene,
    StashSceneNotFound,
    StashStudio,
    StashTag,
    normalize_stash_url,
)

__all__ = [
    "PathMapper",
    "PathRule",
    "StashClient",
    "StashScene",
    "StashFile",
    "StashStudio",
    "StashPerformer",
    "StashTag",
    "StashGroup",
    "StashClientError",
    "StashConnectionError",
    "StashQueryError",
    "StashSceneNotFound",
    "normalize_stash_url",
]
