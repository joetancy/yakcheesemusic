"""Library file layout: /music/Artist/Album/[NN - ]Title.ext (Phase 5/§14)."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

_INVALID = re.compile(r'[\\/:*?"<>|]')


def sanitize(name: str, fallback: str = "Unknown") -> str:
    name = _INVALID.sub("_", (name or "").strip().rstrip("."))
    name = re.sub(r"\s+", " ", name).strip()
    return name or fallback


def library_path(
    music_dir: str,
    artist: str,
    album: str,
    title: str,
    ext: str,
    track_number: int | None = None,
) -> Path:
    artist_d = sanitize(artist, "Unknown Artist")
    album_d = sanitize(album, "Unknown Album")
    # Linux filesystems distinguish case, but music players treat these as the
    # same artist/album. Reuse the spelling of an existing directory so new
    # downloads join it instead of creating e.g. "Album" and "album".
    root = Path(music_dir)
    artist_d, album_d = consolidate_album_folders(root, artist_d, album_d)
    base = sanitize(title, "Unknown Title")
    if track_number:
        base = f"{track_number:02d} - {base}"
    ext = ext if ext.startswith(".") else f".{ext}"
    return root / artist_d / album_d / (base + ext)


def _matching_directories(parent: Path, name: str) -> list[Path]:
    try:
        return sorted(
            (p for p in parent.iterdir() if p.is_dir() and p.name.casefold() == name.casefold()),
            key=lambda p: (p.name.casefold(), p.name),
        )
    except OSError:
        return []


def _merge_directory_contents(source: Path, destination: Path) -> None:
    """Merge a duplicate folder recursively without overwriting any files."""
    destination.mkdir(parents=True, exist_ok=True)
    for child in list(source.iterdir()):
        target = next(
            (p for p in destination.iterdir() if p.is_dir() and p.name.casefold() == child.name.casefold()),
            None,
        ) if child.is_dir() else None
        if child.is_dir():
            if target is None:
                target = destination / child.name
                shutil.move(str(child), str(target))
            else:
                _merge_directory_contents(child, target)
                child.rmdir()
        else:
            place_file(child, destination / child.name)
    source.rmdir()


def consolidate_album_folders(root: Path, artist: str, album: str) -> tuple[str, str]:
    """Merge case-only artist and album duplicates and return their chosen names."""
    artist_matches = _matching_directories(root, artist)
    if artist_matches:
        artist_dir = next((p for p in artist_matches if p.name == artist), artist_matches[0])
        for duplicate in artist_matches:
            if duplicate != artist_dir:
                _merge_directory_contents(duplicate, artist_dir)
        album_matches = _matching_directories(artist_dir, album)
        if album_matches:
            album_dir = next((p for p in album_matches if p.name == album), album_matches[0])
            for duplicate in album_matches:
                if duplicate != album_dir:
                    _merge_directory_contents(duplicate, album_dir)
            return artist_dir.name, album_dir.name
        return artist_dir.name, album
    return artist, album


def resolve_casefold_path(path: str) -> Path | None:
    """Resolve an existing path when one or more components differ by case."""
    candidate = Path(path)
    if candidate.exists():
        return candidate

    parts = candidate.parts
    current = Path(parts[0]) if candidate.is_absolute() else Path()
    remaining = parts[1:] if candidate.is_absolute() else parts
    for part in remaining:
        exact = current / part
        if exact.exists():
            current = exact
            continue
        try:
            matches = sorted(
                (child for child in current.iterdir() if child.name.casefold() == part.casefold()),
                key=lambda child: (child.name.casefold(), child.name),
            )
        except OSError:
            return None
        if not matches:
            return None
        current = matches[0]
    return current if current.exists() else None


def place_file(src: Path, dest: Path) -> Path:
    """Move download into library, renaming on collision. Never overwrite."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    final = dest
    i = 2
    while final.exists():
        final = dest.with_name(f"{dest.stem} ({i}){dest.suffix}")
        i += 1
    shutil.move(str(src), str(final))
    return final


def human_size(n: int) -> str:
    n = n or 0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def make_readable(path: str) -> None:
    """Players (navidrome/jellyfin, uid 1000) must read root-written files."""
    import logging
    import os

    try:
        os.chmod(path, 0o644)
    except OSError as e:
        logging.getLogger("yakcheesemusic").warning("chmod failed for %s: %s", path, e)


def replace_previous_file(old: str | None, new: str, music_dir: str) -> bool:
    """Remove the superseded file after a successful re-download.
    Returns True when something was removed."""
    import logging
    import os
    from app.sync.prune import prune_empty_parents

    if not old or old == new or not os.path.exists(old):
        return False
    try:
        os.remove(old)
    except OSError as e:
        logging.getLogger("yakcheesemusic").warning(
            "could not remove superseded %s: %s", old, e
        )
        return False
    try:
        prune_empty_parents(old, music_dir)
    except Exception:
        pass
    return True


def playlist_usage(db, playlist_id: int) -> tuple[int, int]:
    """(bytes_on_disk, files_with_local_path) for active memberships."""
    import os
    from sqlalchemy import select
    from app.db.models import PlaylistTrack

    total, files = 0, 0
    rows = (
        db.execute(
            select(PlaylistTrack).where(
                PlaylistTrack.playlist_id == playlist_id, PlaylistTrack.active.is_(True)
            )
        )
        .scalars()
        .all()
    )
    for m in rows:
        t = m.track
        if t and t.local_path and os.path.exists(t.local_path):
            try:
                total += os.path.getsize(t.local_path)
                files += 1
            except OSError:
                pass
    return total, files


def run_library_rescan(session_factory, job_id: int, remove: bool = True) -> None:
    """Verify every completed track's file; damaged ones are removed (or
    flagged when remove=False) and reset to pending for re-download."""
    import logging
    import os
    from datetime import datetime, timezone
    from sqlalchemy import select
    from app.audio.probe import check_playable
    from app.db.models import SyncJob, Track
    from app.sync.prune import prune_empty_parents
    from app.config import get_settings

    log = logging.getLogger("yakcheesemusic")
    music_dir = get_settings().music_dir
    db = session_factory()
    try:
        job = db.get(SyncJob, job_id)
        rows = (
            db.execute(select(Track).where(Track.status == "completed")).scalars().all()
        )
        targets = [(t.id, t.local_path) for t in rows if t.local_path]
        log.info(
            "job=%s action=rescan status=start files=%s remove=%s",
            job_id,
            len(targets),
            remove,
        )
        if job:
            job.tracks_seen = len(targets)
            db.commit()
        damaged, errors = [], []
        for tid, path in targets:
            reason = check_playable(path or "")
            if reason is None:
                continue
            t = db.get(Track, tid)
            if remove and path and os.path.exists(path):
                try:
                    os.remove(path)
                    try:
                        prune_empty_parents(path, music_dir)
                    except Exception:
                        pass
                except OSError as e:
                    errors.append(f"{path}: {e}")
                    continue
            if t and remove:
                t.local_path = None
                t.status = "pending"
            damaged.append(f"{path} ({reason})")
            if remove:
                db.commit()
        if job:
            job.tracks_downloaded = len(damaged)
            job.tracks_failed = len(errors)
            if damaged or errors:
                job.error = "; ".join((damaged + errors)[:10])
            job.status = "success" if not errors else "failed"
            job.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
        log.info(
            "job=%s action=rescan status=done damaged=%s errors=%s",
            job_id,
            len(damaged),
            len(errors),
        )
    except Exception as e:
        log.exception("job=%s action=rescan status=error", job_id)
        try:
            job = db.get(SyncJob, job_id)
            if job:
                from datetime import datetime, timezone

                job.status = "failed"
                job.error = str(e)[:1000]
                job.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
                db.commit()
        except Exception:
            pass
    finally:
        db.close()


AUDIO_EXTS = {
    ".flac",
    ".mp3",
    ".m4a",
    ".aac",
    ".ogg",
    ".opus",
    ".wav",
    ".wv",
    ".ape",
    ".alac",
    ".mp4",
    ".oga",
    ".aif",
    ".aiff",
}


def scan_audio_files(music_dir: str) -> list[str]:
    """All audio files under music_dir, sorted. Skips dot-dirs and _Playlists."""
    import os

    out = []
    for root, dirs, files in os.walk(music_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "_Playlists"]
        for fn in files:
            if os.path.splitext(fn)[1].lower() in AUDIO_EXTS:
                out.append(os.path.join(root, fn))
    return sorted(out)


def _md5(path: str) -> str | None:
    import hashlib

    h = hashlib.md5()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def run_library_dedup(
    session_factory, job_id: int, remove: bool = True, non_audio: bool = False
) -> None:
    """Delete audio files no track references (orphans); report byte-identical
    groups. Referenced files are never touched, even when identical.
    With non_audio, unreferenced sidecars (.lrc, .cue, art) go too —
    _Playlists is always protected."""
    import logging
    import os
    from collections import defaultdict
    from datetime import datetime, timezone
    from sqlalchemy import select
    from app.db.models import SyncJob, Track
    from app.sync.prune import prune_empty_parents
    from app.config import get_settings

    log = logging.getLogger("yakcheesemusic")
    music_dir = get_settings().music_dir
    db = session_factory()
    try:
        job = db.get(SyncJob, job_id)
        rows = (
            db.execute(select(Track.local_path).where(Track.local_path.is_not(None)))
            .scalars()
            .all()
        )
        referenced = {p for p in rows if p}
        files = scan_audio_files(music_dir)
        sidecars: list[str] = []
        if non_audio:
            for root, dirs, filenames in os.walk(music_dir):
                dirs[:] = [
                    d for d in dirs if not d.startswith(".") and d != "_Playlists"
                ]
                for fn in filenames:
                    p = os.path.join(root, fn)
                    if (
                        os.path.splitext(fn)[1].lower() not in AUDIO_EXTS
                        and p not in referenced
                    ):
                        sidecars.append(p)
            sidecars.sort()
        log.info(
            "job=%s action=dedup status=start files=%s sidecars=%s remove=%s",
            job_id,
            len(files),
            len(sidecars),
            remove,
        )
        if job:
            job.tracks_seen = len(files) + len(sidecars)
            db.commit()
        orphans = [p for p in files if p not in referenced]
        removed, errors = [], []
        targets = orphans + sidecars
        if remove:
            for p in targets:
                try:
                    os.remove(p)
                    removed.append(p)
                    try:
                        prune_empty_parents(p, music_dir)
                    except Exception:
                        pass
                except OSError as e:
                    errors.append(f"{p}: {e}")
        by_size: dict[int, list[str]] = defaultdict(list)
        for p in files:
            if p in removed:
                continue
            try:
                by_size[os.path.getsize(p)].append(p)
            except OSError:
                pass
        identical = []
        for group in by_size.values():
            if len(group) < 2:
                continue
            by_hash: dict[str, list[str]] = defaultdict(list)
            for p in group:
                h = _md5(p)
                if h:
                    by_hash[h].append(p)
            identical.extend(sorted(g) for g in by_hash.values() if len(g) > 1)
        if job:
            job.tracks_downloaded = len(removed) if remove else len(targets)
            job.tracks_failed = len(errors)
            notes = []
            if orphans:
                notes.append(f"orphans ({len(orphans)}): " + "; ".join(orphans[:10]))
            if sidecars:
                notes.append(f"sidecars ({len(sidecars)}): " + "; ".join(sidecars[:10]))
            for g in identical[:5]:
                notes.append("identical: " + "; ".join(g))
            notes.extend(errors)
            if notes:
                job.error = "; ".join(notes)[:2000]
            job.status = "success" if not errors else "failed"
            job.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
        log.info(
            "job=%s action=dedup status=done orphans=%s sidecars=%s "
            "identical=%s errors=%s",
            job_id,
            len(orphans),
            len(sidecars),
            len(identical),
            len(errors),
        )
    except Exception as e:
        log.exception("job=%s action=dedup status=error", job_id)
        try:
            job = db.get(SyncJob, job_id)
            if job:
                from datetime import datetime, timezone

                job.status = "failed"
                job.error = str(e)[:1000]
                job.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
                db.commit()
        except Exception:
            pass
    finally:
        db.close()


def run_library_quality_prune(
    session_factory, job_id: int, remove: bool = False, floor_kbps: int = 320
) -> None:
    """Remove measured lossy audio below the floor and queue tracked files again.

    Lossless files are kept. Files without reliable codec/bitrate information
    are reported and left alone. Preview mode performs no library mutations.
    """
    import logging
    import os
    from datetime import datetime, timezone
    from sqlalchemy import select
    from app.audio.probe import below_bitrate_floor
    from app.config import get_settings
    from app.db.models import SyncJob, Track
    from app.sync.prune import prune_empty_parents

    log = logging.getLogger("yakcheesemusic")
    music_dir = get_settings().music_dir
    db = session_factory()
    try:
        job = db.get(SyncJob, job_id)
        files = scan_audio_files(music_dir)
        active_paths = {
            path
            for path, in db.execute(
                select(Track.local_path).where(
                    Track.local_path.is_not(None),
                    Track.status.in_(("downloading", "processing")),
                )
            ).all()
            if path
        }
        low_quality: list[tuple[str, str]] = []
        unclassified: list[tuple[str, str]] = []
        for path in files:
            if path in active_paths:
                unclassified.append((path, "active download"))
                continue
            below_floor, description = below_bitrate_floor(path, floor_kbps)
            if below_floor is True:
                low_quality.append((path, description))
            elif below_floor is None:
                unclassified.append((path, description))

        log.info(
            "job=%s action=quality-prune status=start files=%s below_floor=%s remove=%s floor=%skbps",
            job_id,
            len(files),
            len(low_quality),
            remove,
            floor_kbps,
        )
        if job:
            job.tracks_seen = len(files)
            db.commit()

        removed: list[str] = []
        errors: list[str] = []
        if remove:
            for path, _description in low_quality:
                try:
                    os.remove(path)
                except OSError as exc:
                    errors.append(f"{path}: {exc}")
                    continue
                removed.append(path)
                refs = (
                    db.execute(select(Track).where(Track.local_path == path))
                    .scalars()
                    .all()
                )
                for track in refs:
                    track.local_path = None
                    track.format = None
                    track.bitrate = None
                    track.sample_rate = None
                    track.bit_depth = None
                    track.download_provider = None
                    track.download_source_url = None
                    if track.status != "skipped":
                        track.status = "pending"
                db.commit()
                try:
                    prune_empty_parents(path, music_dir)
                except Exception:
                    pass

        if job:
            job.tracks_downloaded = len(removed) if remove else len(low_quality)
            job.tracks_failed = len(errors)
            notes = []
            label = "removed" if remove else "below floor"
            if low_quality:
                notes.append(
                    f"{label} ({len(removed) if remove else len(low_quality)}): "
                    + "; ".join(
                        f"{path} [{quality}]" for path, quality in low_quality[:10]
                    )
                )
            if unclassified:
                notes.append(
                    f"left unchanged (unclassified/active, {len(unclassified)}): "
                    + "; ".join(
                        f"{path} [{reason}]" for path, reason in unclassified[:10]
                    )
                )
            notes.extend(errors)
            job.error = "; ".join(notes)[:2000] or None
            job.status = "success" if not errors else "failed"
            job.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.commit()
        log.info(
            "job=%s action=quality-prune status=done below_floor=%s removed=%s unclassified=%s errors=%s",
            job_id,
            len(low_quality),
            len(removed),
            len(unclassified),
            len(errors),
        )
    except Exception as exc:
        log.exception("job=%s action=quality-prune status=error", job_id)
        try:
            job = db.get(SyncJob, job_id)
            if job:
                job.status = "failed"
                job.error = str(exc)[:1000]
                job.finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
                db.commit()
        except Exception:
            pass
    finally:
        db.close()
