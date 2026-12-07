"""Mapping helpers from StashScene domain models to Plex MetadataItem models."""

from __future__ import annotations

import os
import re

from provider.models import (
    MetadataItem,
    PlexGuid,
    PlexImage,
    PlexRating,
    PlexRole,
    PlexTag,
    build_guid,
)
from shared_lib.stash_client import StashScene

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _extract_title(scene: StashScene) -> str:
    """Resolve display title from scene.title, first file basename, or scene ID."""
    if scene.title:
        return scene.title
    if scene.files:
        first_file = scene.files[0]
        if first_file.path:
            basename = os.path.basename(first_file.path.replace("\\", "/"))
            if basename:
                return basename
        if first_file.basename:
            return first_file.basename
    return f"Scene {scene.id}"


def _extract_date_and_year(date_str: str | None) -> tuple[str | None, int | None]:
    """Extract (originallyAvailableAt, year) from a Stash date string."""
    if not date_str or not isinstance(date_str, str):
        return None, None
    cleaned = date_str.strip()
    if _ISO_DATE_RE.fullmatch(cleaned):
        return cleaned, int(cleaned[:4])
    if len(cleaned) >= 4 and cleaned[:4].isdigit():
        return None, int(cleaned[:4])
    return None, None


def scene_to_images(scene: StashScene, base_url: str) -> list[PlexImage]:
    """Build PlexImage list (coverPoster and background) when screenshot_url is present."""
    if not scene.screenshot_url:
        return []
    base = base_url.rstrip("/")
    image_url = f"{base}/proxy/images/scene/{scene.id}"
    alt = scene.title or ""
    return [
        PlexImage(type="coverPoster", url=image_url, alt=alt),
        PlexImage(type="background", url=image_url, alt=alt),
    ]


def scene_to_metadata_item(
    scene: StashScene,
    base_url: str,
    collection_source: str = "studio",
) -> MetadataItem:
    """Convert a StashScene into a Plex MetadataItem."""
    base = base_url.rstrip("/")
    guid = build_guid(scene.id)
    title = _extract_title(scene)
    originally_available_at, year = _extract_date_and_year(scene.date)
    studio_name = scene.studio.name if scene.studio and scene.studio.name else None

    roles = [
        PlexRole(
            tag=p.name,
            role="",
            order=idx,
            image=(f"{base}/proxy/images/performer/{p.id}" if p.image_path else None),
        )
        for idx, p in enumerate(scene.performers)
        if p.name
    ]

    genres = [PlexTag(tag=t.name) for t in scene.tags if t.name]

    if collection_source == "studio" and studio_name:
        collections = [PlexTag(tag=studio_name)]
    elif collection_source == "groups":
        collections = [PlexTag(tag=g.name) for g in scene.groups if g.name]
    else:
        collections = []

    ratings = (
        [
            PlexRating(
                image="imdb://image.rating",
                type="audience",
                value=round(scene.rating100 / 10.0, 1),
            )
        ]
        if scene.rating100 is not None
        else []
    )

    proxy_scene_img = f"{base}/proxy/images/scene/{scene.id}" if scene.screenshot_url else None
    images = scene_to_images(scene, base)

    return MetadataItem(
        ratingKey=scene.id,
        key=f"/library/metadata/{scene.id}",
        guid=guid,
        type="movie",
        title=title,
        originallyAvailableAt=originally_available_at,
        year=year,
        summary=scene.details,
        studio=studio_name,
        Role=roles,
        Genre=genres,
        Collection=collections,
        Rating=ratings,
        thumb=proxy_scene_img,
        art=proxy_scene_img,
        Image=images,
        Guid=[PlexGuid(id=guid)],
    )
