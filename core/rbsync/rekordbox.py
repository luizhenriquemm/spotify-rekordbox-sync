"""All rekordbox ``master.db`` access.

Every read and every write in this project goes through this module, and it is
the only place that imports pyrekordbox. That boundary exists because writing
to rekordbox's database is the highest-risk thing this application does:
the file is SQLCipher-encrypted, rekordbox maintains per-row update sequence
numbers that its own sync logic depends on, and a corrupted library is a real
loss for a DJ.

Three rules are enforced here rather than left to callers:

1. Rekordbox must not be running. Concurrent writers corrupt the database.
2. A verified backup is taken before any mutation.
3. Every mutation for one Apply commits as a single transaction, or rolls back.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import psutil
from pyrekordbox import Rekordbox6Database
from pyrekordbox.config import get_config
from pyrekordbox.db6.database import SPECIAL_PLAYLIST_IDS

from .keys import to_camelot
from .models import LocalTrack, RbPlaylist

log = logging.getLogger(__name__)

IS_WINDOWS = os.name == "nt"

SPOTIFY_FOLDER = "Spotify"
BACKUP_PREFIX = "master_"
# The state of the library before this tool ever wrote to it. Kept apart from
# the rolling backups and never pruned: after ten syncs every rolling backup is
# itself post-rbsync, so without this there is nothing to go back to.
ORIGINAL_PREFIX = "original_"
BACKUP_KEEP = 10

# rekordbox runs SQLite in WAL mode, so recent commits live in these sidecars
# rather than in master.db. A backup of the main file alone can be hours stale,
# and a restore that leaves a newer -wal behind simply replays it.
SIDECARS = ("-wal", "-shm")

# Rekordbox marks folders with Attribute == 1; ordinary playlists use 0.
ATTR_PLAYLIST = 0
ATTR_FOLDER = 1

# My Tag column holding "Energy N", "Dance N" and "Mood N" (1..10). One column
# for all three: rekordbox allows only four, and most libraries use them.
FEATURE_COLUMN = "Vibe"
# Also recognised, so an existing column is reused rather than a second made.
FEATURE_COLUMN_NAMES = {"vibe", "energy"}
FEATURE_KINDS = ("Energy", "Dance", "Mood")
DEFAULT_COLUMN_NAME = "Untitled Column"
MAX_MY_TAG_COLUMNS = 4
_ENERGY_RE = re.compile(r"\benergy\s*(\d{1,2})\b", re.IGNORECASE)


def feature_tag_name(kind: str, level: int) -> str:
    return f"{kind} {level}"


def parse_feature_tag(name: str) -> tuple[str, int] | None:
    """("Energy", 8) for "Energy 8"; None for anything else."""
    match = re.fullmatch(r"\s*(energy|dance|mood)\s*(\d{1,2})\s*", name or "", re.IGNORECASE)
    if not match or not 1 <= int(match.group(2)) <= 10:
        return None
    return match.group(1).capitalize(), int(match.group(2))


def energy_tag_name(level: int) -> str:
    return feature_tag_name("Energy", level)


def parse_energy_tag(name: str) -> int | None:
    match = re.fullmatch(r"\s*energy\s*(\d{1,2})\s*", name or "", re.IGNORECASE)
    if not match or not 1 <= int(match.group(1)) <= 10:
        return None
    return int(match.group(1))


def comment_energy(comment: str) -> int | None:
    """Energy written into the comment by Mixed In Key ("9A - Energy 6")."""
    match = _ENERGY_RE.search(comment or "")
    if not match or not 1 <= int(match.group(1)) <= 10:
        return None
    return int(match.group(1))


class RekordboxError(RuntimeError):
    """Base class for rekordbox access failures."""


class RekordboxRunning(RekordboxError):
    """Rekordbox is open, so writing would risk corrupting the library."""


class BackupFailed(RekordboxError):
    """A pre-write backup could not be produced or verified."""


class DatabaseNotFound(RekordboxError):
    """No rekordbox database could be located."""


def is_rekordbox_running() -> bool:
    """True if a rekordbox process is currently running.

    Matched on the exact process name rather than a bundle id so it works
    across macOS and Windows and across rekordbox 6 and 7. Exact, not a
    substring: third-party tools such as "Rekordbox Library Fixer" carry the
    word in their name and do not lock the database.
    """
    for process in psutil.process_iter(["name"]):
        try:
            name = (process.info.get("name") or "").lower()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if name in _REKORDBOX_PROCESS_NAMES:
            return True
    return False


_REKORDBOX_PROCESS_NAMES = frozenset({"rekordbox", "rekordbox.exe"})


def default_database_path() -> Path:
    """Locate the installed rekordbox database."""
    for profile in ("rekordbox7", "rekordbox6"):
        try:
            path = get_config(profile, "db_path")
        except Exception:  # pragma: no cover - depends on local install
            continue
        if path and Path(path).exists():
            return Path(path)
    for fallback in _fallback_database_paths():
        if fallback.exists():
            return fallback
    raise DatabaseNotFound("could not locate rekordbox master.db")


def _fallback_database_paths() -> list[Path]:
    """Where rekordbox keeps its database when pyrekordbox cannot say."""
    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA")
        roots = [Path(appdata)] if appdata else []
        roots.append(Path.home() / "AppData" / "Roaming")
        return [root / "Pioneer" / "rekordbox" / "master.db" for root in roots]
    return [Path.home() / "Library" / "Pioneer" / "rekordbox" / "master.db"]


def backup_database(db_path: str | Path, backup_dir: str | Path) -> Path:
    """Copy the database aside and verify the copy before returning.

    Verification is not ceremony: a backup that silently truncated is worse
    than no backup, because it invites the user to trust it.
    """
    source = Path(db_path)
    if not source.exists():
        raise BackupFailed(f"database not found: {source}")

    directory = Path(backup_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = _unique_backup_path(directory, BACKUP_PREFIX)

    _copy_database_set(source, target)

    if not target.exists():
        raise BackupFailed(f"backup was not created: {target}")
    expected = source.stat().st_size
    actual = target.stat().st_size
    if actual != expected:
        raise BackupFailed(
            f"backup size mismatch: expected {expected} bytes, got {actual}"
        )
    return target


def _copy_database_set(source: Path, target: Path) -> None:
    """Copy a SQLite database together with its write-ahead-log sidecars.

    The three files are one logical state; copying only the first captures the
    database as of its last checkpoint, not as it is now.
    """
    shutil.copy2(source, target)
    for suffix in SIDECARS:
        sidecar = Path(f"{source}{suffix}")
        companion = Path(f"{target}{suffix}")
        if sidecar.exists():
            shutil.copy2(sidecar, companion)
        else:
            companion.unlink(missing_ok=True)


def _unique_backup_path(directory: Path, prefix: str) -> Path:
    """A backup filename that cannot collide with an existing one.

    Timestamps are second-resolution, so two backups in the same second would
    otherwise overwrite each other — which can destroy the very file a restore
    is reading from.
    """
    stamp = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    candidate = directory / f"{prefix}{stamp}.db"
    counter = 2
    while candidate.exists():
        candidate = directory / f"{prefix}{stamp}-{counter}.db"
        counter += 1
    return candidate


def prune_backups(backup_dir: str | Path, keep: int = BACKUP_KEEP) -> None:
    """Keep only the newest ``keep`` rolling backups.

    Only files with the rolling prefix are considered, so the baseline copy and
    anything else in the folder survive.
    """
    directory = Path(backup_dir)
    if not directory.exists():
        return
    backups = sorted(directory.glob(f"{BACKUP_PREFIX}*.db"), key=lambda p: p.name)
    for stale in backups[:-keep] if keep > 0 else backups:
        stale.unlink(missing_ok=True)
        for suffix in SIDECARS:
            Path(f"{stale}{suffix}").unlink(missing_ok=True)


def ensure_baseline_backup(db_path: str | Path, backup_dir: str | Path) -> Path | None:
    """Take a one-time copy of the library as it was before rbsync touched it.

    Returns the baseline path, creating it if this is the first write.
    """
    directory = Path(backup_dir)
    directory.mkdir(parents=True, exist_ok=True)
    existing = sorted(directory.glob(f"{ORIGINAL_PREFIX}*.db"))
    if existing:
        return existing[0]

    source = Path(db_path)
    if not source.exists():
        raise BackupFailed(f"database not found: {source}")

    target = _unique_backup_path(directory, ORIGINAL_PREFIX)
    _copy_database_set(source, target)
    if target.stat().st_size != source.stat().st_size:
        target.unlink(missing_ok=True)
        raise BackupFailed("baseline backup did not copy completely")
    log.info("baseline backup written to %s", target)
    return target


def list_backups(backup_dir: str | Path) -> list[dict]:
    """Every backup on disk, newest first, with the baseline flagged."""
    directory = Path(backup_dir)
    if not directory.exists():
        return []
    entries: list[dict] = []
    for path in directory.glob("*.db"):
        try:
            stat = path.stat()
        except OSError:
            continue
        entries.append(
            {
                "name": path.name,
                "path": str(path),
                "size": stat.st_size,
                "createdAt": datetime.fromtimestamp(stat.st_mtime).isoformat(
                    timespec="seconds"
                ),
                "isOriginal": path.name.startswith(ORIGINAL_PREFIX),
            }
        )
    return sorted(entries, key=lambda entry: entry["name"], reverse=True)


def restore_backup(
    backup_path: str | Path, db_path: str | Path, backup_dir: str | Path
) -> Path:
    """Put a backup back in place of the live database.

    Restoring is itself a destructive change, so the current database is copied
    aside first — going back must be as reversible as going forward.
    """
    source = Path(backup_path)
    target = Path(db_path)

    if not source.exists():
        raise BackupFailed(f"backup not found: {source}")
    if source.stat().st_size == 0:
        raise BackupFailed(f"backup is empty: {source}")
    if is_rekordbox_running():
        raise RekordboxRunning(
            "Rekordbox is running. Quit rekordbox completely before restoring — "
            "replacing the database underneath it will corrupt your library."
        )

    safety = backup_database(target, backup_dir) if target.exists() else None

    # Replace the whole set. Removing a sidecar the backup did not have is as
    # important as copying one it did: a leftover -wal replays its commits on
    # top of the file just restored.
    _copy_database_set(source, target)
    if target.stat().st_size != source.stat().st_size:
        if safety is not None:
            _copy_database_set(safety, target)
        raise BackupFailed("restore did not copy completely; original left in place")
    return target


def ensure_safe_to_write(db_path: str | Path, backup_dir: str | Path) -> Path:
    """Run the full pre-write gate. Returns the verified backup path."""
    if is_rekordbox_running():
        raise RekordboxRunning(
            "Rekordbox is running. Quit rekordbox completely and try again — "
            "writing while it is open can corrupt your library."
        )
    # Before anything else, preserve the pre-rbsync state exactly once.
    ensure_baseline_backup(db_path, backup_dir)
    backup = backup_database(db_path, backup_dir)
    prune_backups(backup_dir)
    return backup


def _as_float(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


class RekordboxLibrary:
    """A handle on the rekordbox collection."""

    def __init__(self, db: Rekordbox6Database, path: Path) -> None:
        self._db = db
        self.path = path
        self._closed = False

    @classmethod
    def open(cls, path: str | Path | None = None) -> "RekordboxLibrary":
        target = Path(path) if path else default_database_path()
        if not target.exists():
            raise DatabaseNotFound(f"database not found: {target}")
        db = Rekordbox6Database(path=str(target), unlock=True)
        return cls(db, target)

    # --- reads -------------------------------------------------------------

    def load_tracks(self) -> list[LocalTrack]:
        """Read the whole collection into plain value objects.

        The matcher needs random access to every track anyway, and detaching
        from the ORM here keeps the SQLAlchemy session out of the rest of the
        codebase.
        """
        tracks: list[LocalTrack] = []
        for content in self._db.get_content().all():
            tracks.append(
                LocalTrack(
                    id=str(content.ID),
                    title=content.Title or "",
                    artist=content.ArtistName or "",
                    # DjmdContent.Length is stored in seconds.
                    length_seconds=_as_float(content.Length),
                    isrc=(content.ISRC or "").strip(),
                    folder_path=content.FolderPath or "",
                    file_name=content.FileNameL or "",
                    bit_rate=_as_int(content.BitRate),
                    file_size=_as_int(content.FileSize),
                    analysed=_as_int(content.Analysed),
                    # rekordbox stores BPM multiplied by 100.
                    bpm=round(_as_float(content.BPM) / 100.0, 2),
                    # Always Camelot: rekordbox stores whichever notation its
                    # preferences use, and DJs mix by Camelot number.
                    key=to_camelot(content.KeyName or ""),
                    comment=content.Commnt or "",
                )
            )
        return tracks

    # --- feature tags (energy, dance, mood) -----------------------------------

    def _feature_column(self, create: bool):
        """The My Tag column the Energy, Dance and Mood tags live under.

        rekordbox allows four columns, so all three kinds share one. An existing
        "Vibe" (or older "Energy") column is used; a free slot gets a new one; a
        column still carrying rekordbox's default name is taken over, since
        nobody chose that name. Columns the user named are never repurposed.
        """
        columns = [
            t for t in self._db.get_my_tag(ParentID="root").all()
            if _as_int(t.Attribute) == ATTR_FOLDER
        ]
        for column in columns:
            if (column.Name or "").strip().lower() in FEATURE_COLUMN_NAMES:
                return column
        if not create:
            return None
        if len(columns) < MAX_MY_TAG_COLUMNS:
            seq = max((_as_int(c.Seq) for c in columns), default=0) + 1
            return self._add_my_tag(FEATURE_COLUMN, parent_id="root", seq=seq, attribute=ATTR_FOLDER)
        for column in sorted(columns, key=lambda c: _as_int(c.Seq)):
            if (column.Name or "").strip() == DEFAULT_COLUMN_NAME:
                column.Name = FEATURE_COLUMN
                return column
        raise RekordboxError(
            "rekordbox allows four My Tag columns and all four are named. Rename one "
            f'to "{FEATURE_COLUMN}" in rekordbox (My Tag settings) and try again.'
        )

    def _add_my_tag(self, name: str, parent_id: str, seq: int, attribute: int):
        from pyrekordbox.db6 import tables

        now = datetime.now()
        tag = tables.DjmdMyTag.create(
            ID=str(self._db.generate_unused_id(tables.DjmdMyTag, is_28_bit=True)),
            Seq=seq,
            Name=name,
            Attribute=attribute,
            ParentID=str(parent_id),
            UUID=str(uuid.uuid4()),
            created_at=now,
            updated_at=now,
        )
        self._db.add(tag)
        self._db.flush()
        return tag

    def feature_tags(self) -> dict[str, dict[str, int]]:
        """content_id -> {"Energy": 7, "Dance": 6, "Mood": 3} as currently tagged."""
        column = self._feature_column(create=False)
        if column is None:
            return {}
        by_tag = {
            str(tag.ID): parsed
            for tag in self._db.get_my_tag(ParentID=str(column.ID)).all()
            if (parsed := parse_feature_tag(tag.Name or "")) is not None
        }
        result: dict[str, dict[str, int]] = {}
        for link in self._db.get_my_tag_songs().all():
            parsed = by_tag.get(str(link.MyTagID))
            if parsed is not None:
                kind, level = parsed
                result.setdefault(str(link.ContentID), {})[kind] = level
        return result

    def energy_tags(self) -> dict[str, int]:
        """content_id -> energy level currently tagged through My Tags."""
        return {
            content_id: kinds["Energy"]
            for content_id, kinds in self.feature_tags().items()
            if "Energy" in kinds
        }

    def set_energy_tags(self, levels: dict[str, int]) -> int:
        return self.set_feature_tags({cid: {"Energy": level} for cid, level in levels.items()})

    def set_feature_tags(self, levels: dict[str, dict[str, int]]) -> int:
        """Tag tracks with "Energy N", "Dance N" and "Mood N".

        Each kind given replaces that kind's previous tag on the track; kinds not
        given are left as they are. Returns how many tracks changed. Tracks that
        already carry exactly these tags are untouched, so re-running is a no-op.
        """
        from pyrekordbox.db6 import tables

        wanted = {
            str(content_id): {
                kind: min(10, max(1, int(level)))
                for kind, level in kinds.items()
                if kind in FEATURE_KINDS and level is not None
            }
            for content_id, kinds in levels.items()
        }
        wanted = {cid: kinds for cid, kinds in wanted.items() if kinds}
        if wanted:
            # A plan can name tracks deleted from rekordbox since; tagging them
            # would leave tag rows pointing at nothing.
            ids = list(wanted)
            present: set[str] = set()
            # In chunks: SQLite caps the number of bound variables per query,
            # and an energy scan passes the whole collection.
            for start in range(0, len(ids), 900):
                present.update(
                    str(row[0])
                    for row in self._db.query(tables.DjmdContent.ID)
                    .filter(tables.DjmdContent.ID.in_(ids[start:start + 900]))
                    .all()
                )
            wanted = {cid: kinds for cid, kinds in wanted.items() if cid in present}
        if not wanted:
            return 0

        column = self._feature_column(create=True)
        children = self._db.get_my_tag(ParentID=str(column.ID)).all()
        tags: dict[tuple[str, int], object] = {}
        for tag in children:
            parsed = parse_feature_tag(tag.Name or "")
            if parsed is not None:
                tags[parsed] = tag
        tag_ids = {str(tag.ID): key for key, tag in tags.items()}
        next_seq = max((_as_int(t.Seq) for t in children), default=0) + 1

        links_by_content: dict[str, dict[str, list]] = {}
        for link in self._db.get_my_tag_songs().all():
            key = tag_ids.get(str(link.MyTagID))
            if key is not None:
                links_by_content.setdefault(str(link.ContentID), {}).setdefault(key[0], []).append(link)

        changed = 0
        for content_id, kinds in wanted.items():
            current = links_by_content.get(content_id, {})
            track_changed = False
            for kind, level in kinds.items():
                existing = current.get(kind, [])
                if [tag_ids[str(l.MyTagID)][1] for l in existing] == [level]:
                    continue
                for link in existing:
                    self._db.delete(link)
                if (kind, level) not in tags:
                    tags[(kind, level)] = self._add_my_tag(
                        feature_tag_name(kind, level), parent_id=str(column.ID),
                        seq=next_seq, attribute=ATTR_PLAYLIST,
                    )
                    tag_ids[str(tags[(kind, level)].ID)] = (kind, level)
                    next_seq += 1
                now = datetime.now()
                self._db.add(
                    tables.DjmdSongMyTag.create(
                        ID=str(self._db.generate_unused_id(tables.DjmdSongMyTag, is_28_bit=True)),
                        MyTagID=str(tags[(kind, level)].ID),
                        ContentID=content_id,
                        TrackNo=1,
                        UUID=str(uuid.uuid4()),
                        created_at=now,
                        updated_at=now,
                    )
                )
                track_changed = True
            changed += 1 if track_changed else 0
        return changed

    def list_playlists(self) -> list[RbPlaylist]:
        return [
            RbPlaylist(id=str(p.ID), name=p.Name or "", parent_id=str(p.ParentID or "root"))
            for p in self._db.get_playlist().all()
        ]

    def playlist_tree(self) -> list[dict]:
        """The whole rekordbox playlist tree: folders, playlists and counts.

        Track counts come from one pass over the song-playlist table rather than
        a query per playlist — a real library has hundreds of playlists, and
        per-playlist queries make this take seconds instead of milliseconds.
        """
        counts: dict[str, int] = {}
        for song in self._db.get_playlist_songs().all():
            key = str(song.PlaylistID)
            counts[key] = counts.get(key, 0) + 1

        nodes = []
        for playlist in self._db.get_playlist().all():
            nodes.append(
                {
                    "id": str(playlist.ID),
                    "name": playlist.Name or "",
                    "parentId": str(playlist.ParentID or "root"),
                    "isFolder": int(playlist.Attribute or 0) == ATTR_FOLDER,
                    "trackCount": counts.get(str(playlist.ID), 0),
                    "seq": int(playlist.Seq or 0),
                }
            )
        return nodes

    def find_playlist(
        self, name: str, parent_id: str | None = None, attribute: int | None = None,
    ) -> RbPlaylist | None:
        """The first playlist with this name, optionally under ``parent_id``.

        ``attribute`` restricts the kind (ATTR_FOLDER, ATTR_PLAYLIST): a folder
        and a playlist may share a name, and writing to the wrong kind fails.
        """
        for playlist in self._db.get_playlist().all():
            if (playlist.Name or "") != name:
                continue
            if parent_id is not None and str(playlist.ParentID or "root") != str(parent_id):
                continue
            if attribute is not None and _as_int(playlist.Attribute) != attribute:
                continue
            return RbPlaylist(
                id=str(playlist.ID),
                name=playlist.Name or "",
                parent_id=str(playlist.ParentID or "root"),
            )
        return None

    def playlist_by_id(self, playlist_id: str) -> RbPlaylist | None:
        """A normal playlist with this id, or None if gone or not a playlist."""
        playlist = self._db.get_playlist(ID=str(playlist_id))
        if playlist is None or _as_int(playlist.Attribute) != ATTR_PLAYLIST:
            return None
        return RbPlaylist(
            id=str(playlist.ID),
            name=playlist.Name or "",
            parent_id=str(playlist.ParentID or "root"),
        )

    def playlist_content_ids(self, playlist_id: str) -> list[str]:
        """Content ids in a playlist, in track order."""
        songs = self._db.get_playlist_songs(PlaylistID=str(playlist_id)).all()
        songs = sorted(songs, key=lambda s: _as_int(s.TrackNo))
        return [str(s.ContentID) for s in songs]

    # --- writes ------------------------------------------------------------

    def ensure_folder(self, name: str = SPOTIFY_FOLDER) -> RbPlaylist:
        """Return the named top-level playlist folder, creating it if absent."""
        existing = self.find_playlist(name, parent_id="root", attribute=ATTR_FOLDER)
        if existing is not None:
            return existing
        created = self._db.create_playlist_folder(name)
        return RbPlaylist(
            id=str(created.ID), name=created.Name or name, parent_id=str(created.ParentID or "root")
        )

    def ensure_playlist(self, name: str, parent_id: str) -> RbPlaylist:
        """Return the named playlist under ``parent_id``, creating it if absent."""
        existing = self.find_playlist(name, parent_id=parent_id, attribute=ATTR_PLAYLIST)
        if existing is not None:
            return existing
        created = self._db.create_playlist(name, parent=str(parent_id))
        return RbPlaylist(
            id=str(created.ID),
            name=created.Name or name,
            parent_id=str(created.ParentID or parent_id),
        )

    def add_tracks(self, playlist_id: str, content_ids: list[str]) -> int:
        """Append tracks that are not already in the playlist.

        Returns the number actually added. Skipping tracks already present is
        what makes re-syncing an unchanged playlist a no-op instead of steadily
        filling it with duplicates.
        """
        present = set(self.playlist_content_ids(playlist_id))
        added = 0
        for content_id in content_ids:
            if str(content_id) in present:
                continue
            content = self._db.get_content(ID=str(content_id))
            if content is None:
                # Deleted from rekordbox since the plan was made. pyrekordbox
                # would fail on it and take the whole sync down with it.
                log.warning("skipping content %s: no longer in rekordbox", content_id)
                continue
            self._db.add_to_playlist(str(playlist_id), content)
            present.add(str(content_id))
            added += 1
        return added

    def remove_tracks(self, playlist_id: str, content_ids: list[str]) -> int:
        """Remove the named tracks from a playlist, leaving the rest in place."""
        targets = {str(cid) for cid in content_ids}
        if not targets:
            return 0
        # Not pyrekordbox's remove_from_playlist: it commits halfway through,
        # which would make an Apply that fails later only partly roll back.
        songs = sorted(
            self._db.get_playlist_songs(PlaylistID=str(playlist_id)).all(),
            key=lambda song: song.TrackNo or 0,
        )
        removed = 0
        kept = []
        for song in songs:
            if str(song.ContentID) in targets:
                self._db.delete(song)
                removed += 1
            else:
                kept.append(song)
        if not removed:
            return 0

        now = datetime.now()
        moved = []
        with self._db.registry.disabled():
            for track_no, song in enumerate(kept, start=1):
                if song.TrackNo != track_no:
                    song.TrackNo = track_no
                    song.updated_at = now
                    moved.append(song)
        if moved:
            self._db.registry.on_move(moved)
        return removed

    def missing_from_xml(self) -> int:
        """How many database playlists are absent from rekordbox's tree file."""
        xml = getattr(self._db, "playlist_xml", None)
        if xml is None:
            return 0
        return sum(
            1
            for playlist in self._db.get_playlist().all()
            if str(playlist.ID) not in SPECIAL_PLAYLIST_IDS
            and xml.get(playlist.ID) is None
        )

    def register_missing_in_xml(self) -> int:
        """Add database playlists that are missing from masterPlaylists6.xml.

        rekordbox reads its playlist tree from that file as well as from the
        database. pyrekordbox commits the database first and updates the XML
        afterwards, so a process that dies in between leaves playlists that
        exist but are invisible in rekordbox. This puts them back in the tree.
        """
        xml = getattr(self._db, "playlist_xml", None)
        if xml is None:
            return 0

        added = 0
        for playlist in self._db.get_playlist().all():
            if str(playlist.ID) in SPECIAL_PLAYLIST_IDS:
                continue
            if xml.get(playlist.ID) is not None:
                continue
            xml.add(
                str(playlist.ID),
                str(playlist.ParentID or "root"),
                int(playlist.Attribute or 0),
                playlist.updated_at,
            )
            added += 1

        if added:
            xml.save()
            log.info("registered %d playlist(s) in masterPlaylists6.xml", added)
        return added

    def commit(self) -> None:
        self._db.commit()

    def rollback(self) -> None:
        self._db.rollback()

    @contextmanager
    def transaction(self):
        """Commit everything inside the block, or roll all of it back.

        An Apply is all-or-nothing on purpose: a partially written playlist is
        harder for the user to reason about than one that was never written.
        """
        try:
            yield self
        except Exception:
            self.rollback()
            raise
        else:
            self.commit()

    def close(self) -> None:
        if self._closed:
            return
        try:
            self._db.close()
        finally:
            self._closed = True

    def __enter__(self) -> "RekordboxLibrary":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
