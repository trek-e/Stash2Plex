"""Pydantic response models and GUID helpers for the Plex Custom Metadata Provider protocol.

These models reflect the JSON envelope structure Plex expects from a registered
metadata provider agent.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

AGENT_ID = "tv.plex.agents.custom.stash2plex"
AGENT_SCHEME = "tv.plex.agents.custom.stash2plex"


def build_guid(scene_id: str | int) -> str:
    """Build a Plex custom agent GUID for a Stash scene ID."""
    return f"{AGENT_SCHEME}://movie/{scene_id}"


def parse_guid(guid: str | None) -> str | None:
    """Extract the Stash scene ID from a Plex custom agent GUID.

    Accepts ``tv.plex.agents.custom.stash2plex://movie/{id}`` or
    ``tv.plex.agents.custom.stash2plex://{id}``, returning ``None`` otherwise.
    """
    if not guid or not isinstance(guid, str):
        return None
    prefix = f"{AGENT_SCHEME}://"
    if not guid.startswith(prefix):
        return None

    rest = guid[len(prefix) :].split("?", 1)[0].split("#", 1)[0]
    if rest.startswith("movie/"):
        scene_id = rest[len("movie/") :].rstrip("/")
        if scene_id and "/" not in scene_id:
            return scene_id
        return None

    scene_id = rest.rstrip("/")
    if not scene_id or scene_id == "movie" or "/" in scene_id:
        return None
    return scene_id


class MediaProviderScheme(BaseModel):
    """A URI scheme supported by a media type."""

    model_config = ConfigDict(populate_by_name=True)

    scheme: str


class MediaProviderType(BaseModel):
    """A media type (e.g., 1 = Movie, 2 = TV Show) with its supported schemes."""

    model_config = ConfigDict(populate_by_name=True)

    type: int
    Scheme: list[MediaProviderScheme] = Field(default_factory=list)


class MediaProviderFeature(BaseModel):
    """A capability feature advertised by the provider (e.g., match, metadata, images)."""

    model_config = ConfigDict(populate_by_name=True)

    type: str
    key: str


class MediaProviderResponse(BaseModel):
    """Root MediaProvider object returned by the GET / manifest endpoint."""

    model_config = ConfigDict(populate_by_name=True)

    identifier: str
    title: str
    version: str
    Types: list[MediaProviderType] = Field(default_factory=list)
    Feature: list[MediaProviderFeature] = Field(default_factory=list)


class PlexRole(BaseModel):
    """A cast/performer entry in Plex metadata."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    tag: str
    role: str | None = None
    thumb: str | None = None


class PlexTag(BaseModel):
    """A generic tag entry (Genre, Director, Writer, Producer, Collection) in Plex metadata."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    tag: str


class PlexRating(BaseModel):
    """A rating entry in Plex metadata."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    image: str
    value: float
    type: str


class PlexImage(BaseModel):
    """An image entry (coverPoster, background, etc.) in Plex metadata."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    type: str
    url: str
    alt: str | None = None


class PlexGuid(BaseModel):
    """An external GUID entry in Plex metadata."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    id: str


class MetadataItem(BaseModel):
    """A single movie/scene item in a Plex MediaContainer response."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    ratingKey: str
    key: str
    guid: str
    type: str = "movie"
    title: str
    originalTitle: str | None = None
    titleSort: str | None = None
    summary: str | None = None
    tagline: str | None = None
    contentRating: str | None = None
    studio: str | None = None
    year: int | None = None
    originallyAvailableAt: str | None = None
    duration: int | None = None
    rating: float | None = None
    audienceRating: float | None = None
    thumb: str | None = None
    art: str | None = None
    isAdult: bool | None = None
    Genre: list[PlexTag] | None = None
    Director: list[PlexTag] | None = None
    Writer: list[PlexTag] | None = None
    Producer: list[PlexTag] | None = None
    Collection: list[PlexTag] | None = None
    Role: list[PlexRole] | None = None
    Rating: list[PlexRating] | None = None
    Image: list[PlexImage] | None = None
    Guid: list[PlexGuid] | None = None


class MediaContainerResponse(BaseModel):
    """Generic MediaContainer wrapper returned by match and metadata endpoints."""

    model_config = ConfigDict(populate_by_name=True, extra="allow")

    size: int = 0
    identifier: str = ""
    Metadata: list[MetadataItem | dict[str, Any]] = Field(default_factory=list)
    offset: int | None = None
    totalSize: int | None = None
