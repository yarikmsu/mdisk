"""When a photo or video was taken, as written inside the file."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

from ydisk.library import read_taken


def taken_inside(path: Path, kind: str) -> datetime | None:
    """In UTC, or as the camera showed it where the file has no time zone."""
    if kind == "video":
        return _video_date(path)
    taken = read_taken(path)
    if taken.local:
        return taken.local - timedelta(seconds=taken.offset or 0)
    return _digitized(path)


def _video_date(path: Path) -> datetime | None:
    import AVFoundation
    from Foundation import NSURL

    made = AVFoundation.AVURLAsset.URLAssetWithURL_options_(NSURL.fileURLWithPath_(str(path)), None).creationDate()
    when = made.dateValue() if made else None
    return datetime(1970, 1, 1) + timedelta(seconds=round(when.timeIntervalSince1970())) if when else None


def _digitized(path: Path) -> datetime | None:
    """The date Photos takes when the usual one is missing; read_taken doesn't read it."""
    import Quartz
    from Foundation import NSURL

    source = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(str(path)), None)
    if source is None or not Quartz.CGImageSourceGetCount(source):
        return None
    props = Quartz.CGImageSourceCopyPropertiesAtIndex(source, 0, None) or {}
    exif = props.get(Quartz.kCGImagePropertyExifDictionary) or {}
    text, zone = str(exif.get("DateTimeDigitized")), exif.get("OffsetTimeDigitized") or exif.get("OffsetTime")
    try:
        if zone:
            when = datetime.strptime(f"{text} {zone}", "%Y:%m:%d %H:%M:%S %z")
            return when.astimezone(timezone.utc).replace(tzinfo=None)
        return datetime.strptime(text, "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None
