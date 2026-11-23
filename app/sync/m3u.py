"""Physical .m3u playlist files for players, generated from DB state.

Matches the existing library convention:
  <music>/_Playlists/<Name>.m3u with #EXTINF entries and paths relative
  to the _Playlists dir (e.g. ../Artist/Album/01 - Title.flac).
Only downloaded files (local_path exists on disk) are included, in
playlist order. Old Yubal files are never touched (different filenames).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Playlist, PlaylistTrack
from app.sync.library import resolve_casefold_path, sanitize

log = logging.getLogger("yakcheesemusic")

HEADER = "#EXTM3U"


def m3u_path(playlist_dir: str, playlist: Playlist) -> Path:
    base = sanitize(
        playlist.name or f"playlist-{playlist.id}", f"playlist-{playlist.id}"
    )
    plain = Path(playlist_dir) / f"{base}.m3u"
    dodge = Path(playlist_dir) / f"{base} [{playlist.id}].m3u"
    if plain.exists() and _is_ours(plain, playlist):
        if dodge.exists() and _is_ours(dodge, playlist):
            # stale dodge file from before the fix — consolidate to plain
            try:
                dodge.unlink()
                log.info("playlist=%s removed stale %s", playlist.name, dodge)
            except OSError:
                pass
        return plain
    if plain.exists():
        return dodge  # foreign file — don't touch it
    if dodge.exists():
        return dodge  # orphan dodge from an earlier run — reuse it
    return plain


def _is_ours(path: Path, playlist: Playlist) -> bool:
    """Our files start with #EXTM3U / #PLAYLIST:<name>."""
    try:
        with open(path, encoding="utf-8") as f:
            header = f.readline().strip()
            second = f.readline().strip()
    except OSError:
        return False
    return header == HEADER and second == f"#PLAYLIST:{playlist.name}"


def _display(artist: str, title: str) -> str:
    return " - ".join(p for p in [artist.strip(), title.strip()] if p).replace(
        "\n", " "
    )


def generate_m3u(
    db: Session, playlist_id: int, music_dir: str, playlist_dir: str
) -> dict:
    playlist = db.get(Playlist, playlist_id)
    if not playlist:
        raise ValueError(f"Playlist {playlist_id} not found")
    Path(playlist_dir).mkdir(parents=True, exist_ok=True)
    members = (
        db.execute(
            select(PlaylistTrack)
            .where(
                PlaylistTrack.playlist_id == playlist_id, PlaylistTrack.active.is_(True)
            )
            .order_by(PlaylistTrack.position)
        )
        .scalars()
        .all()
    )
    lines = [HEADER, f"#PLAYLIST:{playlist.name}"]
    included = 0
    missing = 0
    repaired_paths = 0
    for m in members:
        t = m.track
        if not t or not t.local_path:
            missing += 1
            continue
        local_path = t.local_path
        if not os.path.exists(local_path):
            actual_path = resolve_casefold_path(local_path)
            if actual_path is None or not actual_path.is_file():
                missing += 1
                log.warning(
                    "playlist=%s track=%s m3u skipped missing path=%s",
                    playlist.name,
                    t.id,
                    local_path,
                )
                continue
            local_path = str(actual_path)
            t.local_path = local_path
            repaired_paths += 1
        artist = t.artist or m.source_artist
        title = t.title or m.source_title
        secs = int(t.duration_ms // 1000) if t.duration_ms else -1
        rel = os.path.relpath(local_path, playlist_dir)
        lines.append(f"#EXTINF:{secs},{_display(artist, title)}")
        lines.append(rel)
        included += 1
    dest = m3u_path(playlist_dir, playlist)
    tmp = dest.with_suffix(".m3u.tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(tmp, dest)
    if repaired_paths:
        db.commit()
    log.info(
        "playlist=%s m3u=%s included=%s missing=%s repaired_paths=%s",
        playlist.name,
        dest,
        included,
        missing,
        repaired_paths,
    )
    return {"path": str(dest), "included": included, "missing": missing}
