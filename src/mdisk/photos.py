"""Reads the Photos library, with the burst frames that osxphotos leaves out."""

from typing import Iterable

from ydisk import library
from ydisk.library import LibItem


def with_hidden_frames(photos: Iterable) -> list:
    """Photos shows only the chosen frames of a burst, and osxphotos lists only those. The others are in the
    library all the same, and a Cloud copy of one is nothing new."""
    found = {photo.uuid: photo for photo in photos}
    for photo in list(found.values()):
        for frame in photo.burst_photos:
            if not frame.intrash:
                found.setdefault(frame.uuid, frame)
    return list(found.values())


def load_library() -> list[LibItem]:
    return [item for item in map(library.to_lib_item, with_hidden_frames(library._all_photos())) if item]


def by_uuid(uuids: list[str]) -> list:
    """Unlike osxphotos's photos(), also finds a burst's hidden frames."""
    import osxphotos  # slow to import

    return [photo for photo in osxphotos.PhotosDB().photos_by_uuid(uuids) if not photo.intrash]


def existing_uuids(uuids: list[str]) -> set[str]:
    return library.confirmed_uuids(by_uuid(uuids))


def referenced_uuids(uuids: list[str]) -> set[str]:
    """Those Photos only links to, leaving the file where it was."""
    return {photo.uuid for photo in by_uuid(uuids) if photo.isreference}
