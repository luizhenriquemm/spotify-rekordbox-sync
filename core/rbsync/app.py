"""The service layer shared by the CLI and the JSON-RPC sidecar.

Everything above this line is a transport. Everything below it is a component
with a single job. This module is where they are wired together, and it is the
only place that knows the whole flow.
"""

from __future__ import annotations

import csv
import logging
import ntpath
import os
from dataclasses import dataclass
from pathlib import Path

import httpx

from . import paths
from .branding import default_client_id
from .cache import Cache
from .features import ReccoBeatsClient, resolve_spotify_track, tag_levels
from .matcher import Band, MatchConfig, TrackIndex
from .models import Coverage, SpotifyPlaylist, SpotifyTrack
from .rekordbox import (
    ATTR_FOLDER,
    ATTR_PLAYLIST,
    SPOTIFY_FOLDER,
    RekordboxLibrary,
    backup_database,
    comment_energy,
    default_database_path,
    ensure_baseline_backup,
    ensure_safe_to_write,
    is_rekordbox_running,
    list_backups as _list_backups,
    restore_backup as _restore_backup,
)
from .spotify import PlaylistAccessDenied, SpotifyClient, Tokens, refresh
from .persist import plan_from_json, plan_to_json
from .sync import PlaylistPlan, SyncPlan, plan_playlist, wantlist_rows, wantlist_text
from .tokens import TokenStore

log = logging.getLogger(__name__)

SETTING_CLIENT_ID = "spotify_client_id"
SETTING_AUTO_ACCEPT = "auto_accept"
SETTING_REJECT = "reject"
SETTING_ALLOW_REMOVALS = "allow_removals"
SETTING_ONLY_SYNCABLE = "only_syncable"
SETTING_TAG_FEATURES = "tag_features_on_sync"

# Where macOS mounts external drives. Paths beneath a directory here belong to a
# volume that may simply not be plugged in.
VOLUME_PREFIX = "/Volumes"
IS_WINDOWS = os.name == "nt"


@dataclass(slots=True)
class ApplyResult:
    playlist_id: str
    playlist_name: str
    added: int
    removed: int
    backup_path: str
    # Carried through so the result can say what did not make it, not only what
    # did — "added 0" alone reads as failure when it means "already in sync".
    matched: int = 0
    review: int = 0
    missing: int = 0
    total: int = 0
    # Tracks whose Energy/Dance/Mood My Tags were written or changed.
    tagged: int = 0


def _spotify_error_text(exc: Exception) -> str:
    """A one-line reason a playlist could not be read, for the UI."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code == 404:
            return (
                "Spotify does not share this playlist with apps (it answers 404). "
                "Playlists Spotify makes for you, like Discover Weekly, are not available."
            )
        if code == 429:
            return "Spotify is rate-limiting requests. Try again in a few minutes."
        if code >= 500:
            return f"Spotify had a server error ({code}). Try again later."
        return f"Spotify refused this playlist ({code})."
    return "Could not reach Spotify. Check your internet connection and try again."


def _target_playlist(
    library: RekordboxLibrary,
    folder_id: str,
    playlist: SpotifyPlaylist,
    links: dict[str, str],
    *,
    create: bool,
):
    """The rekordbox playlist a Spotify playlist syncs into.

    Found by the link recorded on an earlier sync, so a renamed Spotify
    playlist keeps writing to the same place. Without a link (first sync, or
    synced before links existed) by name inside the Spotify folder, skipping a
    playlist another Spotify playlist is linked to: two playlists sharing a
    name get "Name" and "Name (2)" instead of being merged. Returns None when
    there is none yet and ``create`` is false.
    """
    linked = links.get(playlist.id)
    if linked:
        found = library.playlist_by_id(linked)
        # Moved out of the Spotify folder means the user took it over (to keep
        # a snapshot, say): leave it alone, as moving always did.
        if found is not None and str(found.parent_id) == str(folder_id):
            return found
    taken = {rb_id for spotify_id, rb_id in links.items() if spotify_id != playlist.id}
    number = 1
    while True:
        name = playlist.name if number == 1 else f"{playlist.name} ({number})"
        found = library.find_playlist(name, parent_id=folder_id, attribute=ATTR_PLAYLIST)
        if found is None:
            return library.ensure_playlist(name, folder_id) if create else None
        if found.id not in taken:
            return found
        number += 1


class AppService:
    def __init__(self, db_path: Path | None = None, cache: Cache | None = None) -> None:
        self._db_path = Path(db_path) if db_path else None
        self.cache = cache or Cache(paths.cache_path())
        self.tokens = TokenStore(paths.tokens_path())
        self._index: TrackIndex | None = None
        self._track_count = 0

    # --- configuration -----------------------------------------------------

    @property
    def db_path(self) -> Path:
        """Which rekordbox database to use.

        ``RBSYNC_DB_PATH`` exists so the app can be pointed at a copy — for
        testing a sync without any risk to the real library.
        """
        if self._db_path is None:
            override = os.environ.get("RBSYNC_DB_PATH")
            self._db_path = Path(override) if override else default_database_path()
        return self._db_path

    def match_config(self) -> MatchConfig:
        """Thresholds come from settings; the defaults are only defaults."""
        return MatchConfig(
            auto_accept=float(self.cache.get_setting(SETTING_AUTO_ACCEPT, "0.88")),
            reject=float(self.cache.get_setting(SETTING_REJECT, "0.62")),
        )

    def allow_removals(self) -> bool:
        return self.cache.get_setting(SETTING_ALLOW_REMOVALS, "0") == "1"

    def tag_features_on_sync(self) -> bool:
        """Write Energy, Dance and Mood My Tags when importing. On by default."""
        return self.cache.get_setting(SETTING_TAG_FEATURES, "1") == "1"

    def only_syncable(self) -> bool:
        """Hide playlists Spotify will not serve. On by default.

        Since February 2026 Spotify returns contents only for playlists the user
        owns or collaborates on; the rest answer 403 and cannot be synced at
        all, so listing them is just noise.
        """
        return self.cache.get_setting(SETTING_ONLY_SYNCABLE, "1") == "1"

    def client_id(self) -> str:
        """A Client ID the user set, otherwise the one bundled with the build."""
        return (self.cache.get_setting(SETTING_CLIENT_ID, "") or "").strip() or default_client_id()

    def status(self) -> dict:
        return {
            "db_path": str(self.db_path) if self._safe_db_path() else None,
            "rekordbox_running": is_rekordbox_running(),
            "tracks_indexed": self._track_count,
            "authenticated": self.tokens.load() is not None,
            "client_id_set": bool(self.client_id()),
            "client_id_is_bundled": not (self.cache.get_setting(SETTING_CLIENT_ID, "") or "").strip(),
            "selected_playlists": self.cache.get_selected_playlists(),
            "log_path": str(paths.log_path()),
        }

    def _safe_db_path(self) -> bool:
        try:
            self.db_path
            return True
        except Exception:
            return False

    # --- library -----------------------------------------------------------

    def load_library(self, progress=None) -> int:
        """Read the rekordbox collection and build the match index."""
        if progress:
            progress("Opening rekordbox database")
        with RekordboxLibrary.open(self.db_path) as library:
            tracks = library.load_tracks()
        if progress:
            progress(f"Indexing {len(tracks)} tracks")
        self._index = TrackIndex(tracks, self.match_config())
        self._track_count = len(tracks)
        return self._track_count

    @property
    def index(self) -> TrackIndex:
        if self._index is None:
            self.load_library()
        assert self._index is not None
        return self._index

    # --- spotify -----------------------------------------------------------

    def spotify(self) -> SpotifyClient:
        tokens = self.tokens.load()
        if tokens is None:
            raise RuntimeError("Not connected to Spotify. Run the sign-in flow first.")
        if tokens.expired and tokens.refresh_token:
            tokens = refresh(self.client_id(), tokens)
            self.tokens.save(tokens)
        return SpotifyClient(tokens)

    @staticmethod
    def _playlist_to_json(playlist: SpotifyPlaylist) -> dict:
        return {
            "id": playlist.id,
            "name": playlist.name,
            "track_count": playlist.track_count,
            "owner": playlist.owner,
            "snapshot_id": playlist.snapshot_id,
            "owner_id": playlist.owner_id,
            "collaborative": playlist.collaborative,
        }

    @staticmethod
    def _playlist_from_json(data: dict) -> SpotifyPlaylist:
        return SpotifyPlaylist(
            id=data.get("id", ""),
            name=data.get("name", ""),
            track_count=int(data.get("track_count") or 0),
            owner=data.get("owner", ""),
            snapshot_id=data.get("snapshot_id", ""),
            owner_id=data.get("owner_id", ""),
            collaborative=bool(data.get("collaborative")),
        )

    def cached_playlists(self) -> list[SpotifyPlaylist]:
        """The last known playlist list, for painting the UI before the fetch."""
        return [self._playlist_from_json(item) for item in self.cache.get_playlists()]

    def list_playlists(self) -> list[SpotifyPlaylist]:
        client = self.spotify()
        try:
            playlists = client.list_playlists()
            if not self.only_syncable():
                self.cache.save_playlists([self._playlist_to_json(p) for p in playlists])
                return playlists
            me = client.current_user_id()
            # Collaborative playlists are readable even when owned by someone
            # else, so filtering on ownership alone would hide working ones.
            visible = [
                p for p in playlists
                if p.collaborative or not p.owner_id or not me or p.owner_id == me
            ]
            self.cache.save_playlists([self._playlist_to_json(p) for p in visible])
            return visible
        finally:
            client.close()

    # --- plan caching ------------------------------------------------------

    def plan_fingerprint(self) -> str:
        """Identifies everything a plan's outcome depends on, except the playlist.

        If any of these change, a stored plan could write something different
        from what it says, so it must be recomputed rather than reused.
        """
        config = self.match_config()
        return ":".join(
            [
                str(self._track_count),
                f"{config.auto_accept:.4f}",
                f"{config.reject:.4f}",
                "1" if self.allow_removals() else "0",
                self.cache.decisions_marker(),
            ]
        )

    def cached_plans(self, playlist_ids: list[str]) -> list[PlaylistPlan]:
        """Stored plans for these playlists, without touching the network."""
        plans: list[PlaylistPlan] = []
        for playlist_id in playlist_ids:
            stored = self.cache.get_plan(playlist_id)
            if stored is None:
                continue
            try:
                plans.append(plan_from_json(stored.payload))
            except Exception:  # noqa: BLE001 - a bad payload is just a cache miss
                log.warning("discarding unreadable stored plan for %s", playlist_id)
                self.cache.delete_plan(playlist_id)
        return plans

    def stored_plan_state(self, playlist_ids: list[str]) -> dict[str, dict]:
        """Per-playlist metadata about what is stored, for the UI to show."""
        state: dict[str, dict] = {}
        fingerprint = self.plan_fingerprint()
        for playlist_id in playlist_ids:
            stored = self.cache.get_plan(playlist_id)
            if stored is None:
                continue
            state[playlist_id] = {
                "snapshotId": stored.snapshot_id,
                "createdAt": stored.created_at,
                "fingerprintMatches": stored.fingerprint == fingerprint,
            }
        return state

    # --- planning ----------------------------------------------------------

    def plan(self, playlist_ids: list[str], progress=None, force: bool = False) -> SyncPlan:
        """Build a preview of what syncing the given playlists would do.

        A plan stored from an earlier run is reused when nothing that affects
        its outcome has changed: the playlist's Spotify snapshot, the match
        settings, the recorded decisions and the size of the collection.
        """
        fingerprint = self.plan_fingerprint()
        client = self.spotify()
        try:
            all_playlists = {p.id: p for p in client.list_playlists()}
            links = self.cache.get_playlist_links()
            plans: list[PlaylistPlan] = []
            with RekordboxLibrary.open(self.db_path) as library:
                folder = library.find_playlist(SPOTIFY_FOLDER, parent_id="root", attribute=ATTR_FOLDER)
                for position, playlist_id in enumerate(playlist_ids, start=1):
                    playlist = all_playlists.get(playlist_id)
                    if playlist is None:
                        continue

                    if not force:
                        stored = self.cache.get_plan(playlist_id)
                        if (
                            stored is not None
                            and stored.fingerprint == fingerprint
                            and stored.snapshot_id == (playlist.snapshot_id or "")
                        ):
                            if progress:
                                progress(f"[{position}/{len(playlist_ids)}] {playlist.name} (stored)")
                            try:
                                plans.append(plan_from_json(stored.payload))
                                if folder is not None:
                                    # Claim its target, so a same-named playlist
                                    # planned after it does not claim it too.
                                    reused = _target_playlist(library, folder.id, playlist, links, create=False)
                                    if reused is not None:
                                        links[playlist.id] = reused.id
                                continue
                            except Exception:  # noqa: BLE001
                                log.warning("stored plan unusable for %s", playlist_id)
                                self.cache.delete_plan(playlist_id)

                    if progress:
                        progress(f"[{position}/{len(playlist_ids)}] {playlist.name}")
                    try:
                        tracks = client.playlist_tracks(playlist_id)
                    except PlaylistAccessDenied as exc:
                        # One unreadable playlist must not abort the others.
                        log.warning("skipping %s: %s", playlist.name, exc)
                        plans.append(PlaylistPlan(playlist=playlist, error=str(exc)))
                        continue
                    except httpx.HTTPError as exc:
                        # An expired login fails every playlist alike: stop, so
                        # the app asks to log in instead of listing N errors.
                        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 401:
                            raise
                        log.warning("skipping %s: %s", playlist.name, exc, exc_info=True)
                        plans.append(
                            PlaylistPlan(playlist=playlist, error=_spotify_error_text(exc))
                        )
                        continue
                    existing: list[str] = []
                    if folder is not None:
                        target = _target_playlist(library, folder.id, playlist, links, create=False)
                        if target is not None:
                            # As apply does, so a same-named playlist later in
                            # this plan sees it taken and plans for "(2)".
                            links[playlist.id] = target.id
                            existing = library.playlist_content_ids(target.id)
                    computed = plan_playlist(
                        playlist, tracks, self.index, self.cache, existing,
                        config=self.match_config(),
                        allow_removals=self.allow_removals(),
                    )
                    self.cache.save_plan(
                        playlist_id,
                        snapshot_id=playlist.snapshot_id or "",
                        fingerprint=fingerprint,
                        payload=plan_to_json(computed),
                    )
                    plans.append(computed)
            return SyncPlan(playlists=plans)
        finally:
            client.close()

    # --- applying ----------------------------------------------------------

    def apply(self, plan: SyncPlan, progress=None) -> list[ApplyResult]:
        """Write an approved plan to rekordbox.

        The safety gate runs first and raises rather than proceeding: refusing
        to write is always recoverable, writing into a running rekordbox is not.
        """
        # A playlist Spotify would not hand over has no tracks in its plan.
        # Writing it would only leave an empty rekordbox playlist behind.
        playlists = [playlist_plan for playlist_plan in plan.playlists if not playlist_plan.error]
        if not playlists:
            return []

        # Energy, Dance and Mood for the matched tracks, from what is already
        # cached. Nothing is fetched here: an import must not turn into a
        # thousand-track lookup nobody asked for.
        tag_plan: list[dict[str, dict[str, int]]] = []
        if self.tag_features_on_sync():
            spotify_ids = [
                track_plan.track.id
                for playlist_plan in playlists
                for track_plan in playlist_plan.tracks
                if track_plan.band is Band.ACCEPT and track_plan.content_id
            ]
            cached = self.cache.get_features(spotify_ids)
            for playlist_plan in playlists:
                levels: dict[str, dict[str, int]] = {}
                for track_plan in playlist_plan.tracks:
                    if track_plan.band is not Band.ACCEPT or not track_plan.content_id:
                        continue
                    kinds = tag_levels(cached.get(track_plan.track.id))
                    if kinds:
                        levels[str(track_plan.content_id)] = kinds
                tag_plan.append(levels)
        else:
            tag_plan = [{} for _ in playlists]

        if progress:
            progress("Checking that rekordbox is closed")
        backup = ensure_safe_to_write(self.db_path, paths.backups_dir())
        if progress:
            progress(f"Backed up to {backup.name}")

        results: list[ApplyResult] = []
        links = self.cache.get_playlist_links()
        with RekordboxLibrary.open(self.db_path) as library:
            with library.transaction():
                folder = library.ensure_folder(SPOTIFY_FOLDER)
                for playlist_plan, levels in zip(playlists, tag_plan):
                    if progress:
                        progress(f"Writing {playlist_plan.playlist.name}")
                    target = _target_playlist(
                        library, folder.id, playlist_plan.playlist, links, create=True,
                    )
                    links[playlist_plan.playlist.id] = target.id
                    name = target.name
                    added = library.add_tracks(target.id, playlist_plan.to_add)
                    removed = library.remove_tracks(target.id, playlist_plan.to_remove)
                    tagged = library.set_feature_tags(levels) if levels else 0
                    coverage = playlist_plan.coverage
                    results.append(
                        ApplyResult(
                            playlist_id=playlist_plan.playlist.id,
                            playlist_name=name,
                            added=added,
                            removed=removed,
                            backup_path=str(backup),
                            matched=coverage.matched,
                            review=coverage.review,
                            missing=coverage.missing,
                            total=coverage.total,
                            tagged=tagged,
                        )
                    )

        # rekordbox reads its playlist tree from masterPlaylists6.xml as well as
        # from the database. Re-register anything missing, so an interrupted
        # earlier write cannot leave playlists that exist but never show up.
        try:
            with RekordboxLibrary.open(self.db_path) as library:
                repaired = library.register_missing_in_xml()
                if repaired:
                    log.info("re-registered %d playlist(s) in the rekordbox tree", repaired)
        except Exception:  # noqa: BLE001 - advisory; the write already succeeded
            log.warning("could not verify the rekordbox playlist tree", exc_info=True)

        # rekordbox is written and committed. Failing from here on would tell
        # the user nothing changed, so bookkeeping errors are logged instead.
        try:
            self._record_apply(playlists, links, results)
        except Exception:  # noqa: BLE001
            log.exception("sync was written to rekordbox, but recording it failed")
        return results

    def _record_apply(self, playlists, links: dict[str, str], results: list[ApplyResult]) -> None:
        """Bookkeeping after a committed Apply: links, stored plans, history."""
        # Remembered only now the write is committed: a rolled-back Apply must
        # not leave links to playlists that were never created.
        self.cache.link_playlists(
            {playlist_plan.playlist.id: links[playlist_plan.playlist.id] for playlist_plan in playlists}
        )

        # Applying changes the rekordbox library, so every stored plan is now
        # describing a state that no longer exists.
        self.cache.clear_plans()

        for playlist_plan, result in zip(playlists, results):
            self.cache.record_sync(
                playlist_plan.playlist.id,
                added=result.added,
                removed=result.removed,
                matched=playlist_plan.coverage.matched,
                total=playlist_plan.coverage.total,
                playlist_name=result.playlist_name,
                backup_path=result.backup_path,
            )

    def history(self, playlist_id: str | None = None, limit: int = 50) -> list:
        """Past syncs, newest first."""
        return self.cache.get_history(playlist_id=playlist_id, limit=limit)

    # --- backups -----------------------------------------------------------

    def list_backups(self) -> list[dict]:
        return _list_backups(paths.backups_dir())

    def create_backup(self) -> dict:
        """Take a backup right now, without writing anything.

        Lets someone capture a known-good state before experimenting, rather
        than relying on the copy a sync happens to make.
        """
        directory = paths.backups_dir()
        ensure_baseline_backup(self.db_path, directory)
        path = backup_database(self.db_path, directory)
        stat = path.stat()
        return {
            "name": path.name,
            "path": str(path),
            "size": stat.st_size,
            "isOriginal": False,
        }

    def restore_backup(self, backup_path: str) -> dict:
        """Put a backup back. Only files inside our own backup folder qualify.

        Restore overwrites the live rekordbox database, so accepting an
        arbitrary path would turn this into a way to clobber the library with
        any file on disk.
        """
        directory = paths.backups_dir().resolve()
        candidate = Path(backup_path).resolve()
        if candidate.parent != directory:
            raise ValueError("Only backups created by this app can be restored.")

        restored = _restore_backup(candidate, self.db_path, directory)
        # The library on disk is different now; anything derived from it is stale.
        self.cache.clear_plans()
        self._index = None
        self._track_count = 0
        # Backups hold the database only. Playlists the restore brought back
        # are missing from masterPlaylists6.xml, so rekordbox would not show
        # them; put them back in the tree.
        try:
            self.repair_playlist_tree()
        except Exception:  # noqa: BLE001 - advisory; the restore itself succeeded
            log.warning("could not repair the playlist tree after restore", exc_info=True)
        return {"restored": str(restored), "from": str(candidate)}

    # --- file checks -------------------------------------------------------

    def verify_files(self, content_ids: list[str]) -> dict[str, dict]:
        """Check that matched rekordbox rows point at files that still exist.

        rekordbox keeps the path it imported; if the file was moved or deleted
        outside the app, the row survives and the track will not play. A synced
        playlist made of those is exactly the failure this tool exists to avoid.
        """
        results: dict[str, dict] = {}
        for content_id in content_ids:
            track = self.index.get(content_id)
            path = (track.folder_path if track else "") or ""
            if not path:
                results[content_id] = {
                    "exists": False, "status": "unknown", "path": "", "size": 0, "volume": "",
                }
                continue

            candidate = Path(path)
            volume = self._volume_of(path)
            if volume and not Path(volume).exists():
                # The drive is not plugged in. Nothing is lost, so this must not
                # be reported the same way as a deleted file.
                results[content_id] = {
                    "exists": False, "status": "offline", "path": str(candidate),
                    "size": 0, "volume": volume,
                }
                continue

            try:
                stat = candidate.stat()
                results[content_id] = {
                    "exists": True, "status": "ok", "path": str(candidate),
                    "size": stat.st_size, "volume": volume,
                }
            except OSError:
                results[content_id] = {
                    "exists": False, "status": "missing", "path": str(candidate),
                    "size": 0, "volume": volume,
                }
        return results

    @staticmethod
    def _volume_of(path: str) -> str:
        """The mount point a path belongs to, or empty for the internal disk.

        macOS mounts external drives under /Volumes. Windows gives every drive
        its own letter, so the drive root is the volume — a drive that is not
        plugged in is simply a letter that no longer resolves.
        """
        if IS_WINDOWS:
            # ntpath rather than os.path: os.path is posixpath when this runs on
            # a Mac, and posixpath does not recognise drive letters at all.
            drive, _ = ntpath.splitdrive(path.replace("/", "\\"))
            if not drive:
                return ""
            # A UNC share ("\\\\nas\\music") is its own volume; a drive letter
            # needs the trailing separator to name the root.
            return drive if drive.startswith("\\\\") else f"{drive}\\"

        prefix = VOLUME_PREFIX.rstrip("/") + "/"
        if not path.startswith(prefix):
            return ""
        remainder = path[len(prefix):]
        name = remainder.split("/", 1)[0]
        return f"{prefix}{name}" if name else ""

    def library_health(self) -> dict:
        """How much of the collection would actually play right now.

        Separates "the drive is not plugged in" from "the file is gone", because
        the first is fixed by reconnecting a drive and the second is not. The
        per-volume breakdown names which drive to reconnect.
        """
        counts = {"ok": 0, "missing": 0, "offline": 0, "unknown": 0}
        offline_volumes: dict[str, int] = {}
        missing_volume_cache: dict[str, bool] = {}

        for track in self.index.tracks:
            path = track.folder_path or ""
            if not path:
                counts["unknown"] += 1
                continue

            volume = self._volume_of(path)
            if volume:
                mounted = missing_volume_cache.get(volume)
                if mounted is None:
                    mounted = Path(volume).exists()
                    missing_volume_cache[volume] = mounted
                if not mounted:
                    counts["offline"] += 1
                    offline_volumes[volume] = offline_volumes.get(volume, 0) + 1
                    continue

            counts["ok" if Path(path).exists() else "missing"] += 1

        return {
            **counts,
            "total": len(self.index.tracks),
            "volumes": [
                {"volume": volume, "count": count}
                for volume, count in sorted(
                    offline_volumes.items(), key=lambda item: -item[1]
                )
            ],
        }

    def repair_playlist_tree(self) -> dict:
        """Put database playlists back into rekordbox's playlist tree file."""
        with RekordboxLibrary.open(self.db_path) as library:
            return {"registered": library.register_missing_in_xml()}

    def rekordbox_playlists(self) -> list[dict]:
        """What is actually inside the rekordbox Spotify folder right now.

        Read straight from master.db rather than from our own records, so it
        shows what rekordbox will really open.
        """
        with RekordboxLibrary.open(self.db_path) as library:
            folder = library.find_playlist(SPOTIFY_FOLDER, parent_id="root", attribute=ATTR_FOLDER)
            if folder is None:
                return []
            playlists = [
                p for p in library.list_playlists() if str(p.parent_id) == str(folder.id)
            ]
            return [
                {
                    "id": p.id,
                    "name": p.name,
                    "trackCount": len(library.playlist_content_ids(p.id)),
                }
                for p in sorted(playlists, key=lambda p: p.name.lower())
            ]

    def rekordbox_tree(self) -> list[dict]:
        """Every playlist and folder in rekordbox, for showing its real tree."""
        with RekordboxLibrary.open(self.db_path) as library:
            return library.playlist_tree()

    def playlist_tree_status(self) -> dict:
        """Whether rekordbox can actually see everything in the database."""
        with RekordboxLibrary.open(self.db_path) as library:
            return {"missingFromTree": library.missing_from_xml()}

    # --- audio features ----------------------------------------------------

    def features_for(self, keys: list[str], progress=None) -> dict[str, dict]:
        """Features by Spotify ID or ISRC, from cache or ReccoBeats.

        Ids the provider has nothing for are cached as unavailable, so a
        re-scan only ever asks about ids it has not seen.
        """
        wanted = [k for k in dict.fromkeys(keys) if k]
        cached = self.cache.get_features(wanted)
        unknown = [k for k in wanted if k not in cached]
        if unknown:
            if progress:
                progress(f"Fetching audio features for {len(unknown)} tracks")
            client = ReccoBeatsClient()
            try:
                found = {k: f.as_dict() for k, f in client.audio_features(unknown).items()}
            finally:
                client.close()
            self.cache.save_features(found, missing=unknown)
            cached.update({k: found.get(k) for k in unknown})
        return {k: v for k, v in cached.items() if v}

    @staticmethod
    def _fingerprint(track) -> str:
        return f"{track.title}|{track.artist}|{round(track.length_seconds)}"

    def _expand_playlists(self, library: RekordboxLibrary, playlist_ids: list[str]) -> list[str]:
        """Content ids in these playlists; a folder stands for everything under it."""
        nodes = library.playlist_tree()
        children: dict[str, list[dict]] = {}
        for node in nodes:
            children.setdefault(node["parentId"], []).append(node)
        by_id = {node["id"]: node for node in nodes}

        content_ids: list[str] = []
        stack = [str(p) for p in playlist_ids]
        seen: set[str] = set()
        while stack:
            current = stack.pop(0)
            if current in seen:
                continue
            seen.add(current)
            node = by_id.get(current)
            if node and node["isFolder"]:
                stack.extend(child["id"] for child in children.get(current, []))
            else:
                content_ids.extend(library.playlist_content_ids(current))
        return list(dict.fromkeys(content_ids))

    def scan_energy(self, playlist_ids: list[str], progress=None) -> dict:
        """Work out an energy level for every track in some rekordbox playlists.

        Incremental by design: Spotify lookups and features are cached, so only
        tracks never seen before cost network calls.
        """
        with RekordboxLibrary.open(self.db_path) as library:
            content_ids = self._expand_playlists(library, playlist_ids)
            tagged = library.feature_tags()

        tracks = [t for t in (self.index.get(cid) for cid in content_ids) if t is not None]
        resolutions = self.cache.get_resolutions()

        keys: dict[str, tuple[str, str]] = {}
        to_search = []
        for track in tracks:
            if track.isrc:
                keys[track.id] = (track.isrc.upper(), "isrc")
                continue
            known = resolutions.get(track.id)
            if known and known[0] == self._fingerprint(track):
                keys[track.id] = (known[1], "spotify") if known[1] else ("", "")
                continue
            to_search.append(track)

        search_error = ""
        if to_search:
            try:
                client = self.spotify()
            except Exception as exc:  # noqa: BLE001 - scan still works for ISRC tracks
                client = None
                search_error = str(exc)
            if client is not None:
                try:
                    for position, track in enumerate(to_search, start=1):
                        if progress and (position == 1 or position % 10 == 0):
                            progress(f"Finding tracks on Spotify ({position}/{len(to_search)})")
                        try:
                            found = resolve_spotify_track(track, client.search_tracks)
                        except Exception as exc:  # noqa: BLE001
                            log.warning("spotify search failed for %s: %s", track.display, exc)
                            search_error = str(exc)
                            break
                        spotify_id = found.id if found else ""
                        self.cache.save_resolution(track.id, self._fingerprint(track), spotify_id)
                        keys[track.id] = (spotify_id, "spotify") if spotify_id else ("", "")
                finally:
                    client.close()

        features = self.features_for([key for key, _ in keys.values()], progress=progress)

        rows = []
        for track in tracks:
            key, source = keys.get(track.id, ("", ""))
            data = features.get(key) if key else None
            kinds = tag_levels(data)
            level = kinds.get("Energy")
            mik = comment_energy(track.comment)
            current = tagged.get(track.id, {})
            if track.id not in keys:
                status = "pending"
            elif not key:
                status = "unresolved"
            elif data is None:
                status = "no-data"
            elif all(current.get(kind) == value for kind, value in kinds.items()):
                status = "tagged"
            else:
                status = "ready"
            rows.append({
                "contentId": track.id,
                "display": track.display,
                "bpm": track.bpm,
                "key": track.key,
                "source": source,
                "spotifyId": key if source == "spotify" else "",
                "features": data,
                "energyLevel": level,
                "danceLevel": kinds.get("Dance"),
                "moodLevel": kinds.get("Mood"),
                "taggedEnergy": current.get("Energy"),
                "taggedLevels": current,
                "commentEnergy": mik,
                "status": status,
            })
        return {"tracks": rows, "searchError": search_error}

    def apply_energy(self, levels: dict[str, int], progress=None) -> dict:
        """Write "Energy N" My Tags, behind the same gate as a playlist sync."""
        if progress:
            progress("Checking that rekordbox is closed")
        backup = ensure_safe_to_write(self.db_path, paths.backups_dir())
        if progress:
            progress(f"Backed up to {backup.name}")
        with RekordboxLibrary.open(self.db_path) as library:
            with library.transaction():
                if progress:
                    progress(f"Tagging {len(levels)} tracks")
                # Each value is either an energy level or {"Energy": 7, "Dance": 6, "Mood": 3}.
                changed = library.set_feature_tags({
                    str(k): (v if isinstance(v, dict) else {"Energy": int(v)})
                    for k, v in levels.items()
                })
        return {"changed": changed, "backupPath": str(backup)}

    # --- review ------------------------------------------------------------

    def decide(
        self,
        spotify_id: str,
        content_id: str,
        accepted: bool,
        track_display: str = "",
        content_display: str = "",
        playlist_name: str = "",
    ) -> None:
        self.cache.remember_decision(
            spotify_id, content_id, accepted,
            track_display=track_display, content_display=content_display,
            playlist_name=playlist_name,
        )

    def list_decisions(self) -> list[dict]:
        """Every accept or reject, with names, so a decision can be found and undone.

        Decisions stored before names were recorded are named from the stored
        plans. The rekordbox library is not loaded for this: it is only used
        when already in memory.
        """
        track_names: dict[str, str] = {}
        playlist_names: dict[str, str] = {}
        file_names: dict[str, str] = {}
        for payload in self.cache.all_plan_payloads():
            playlist_name = (payload.get("playlist") or {}).get("name", "")
            for row in payload.get("tracks") or []:
                track = row.get("track") or {}
                spotify_id = track.get("id")
                if not spotify_id:
                    continue
                # Stored plans carry name and artists; only some carry "display".
                display = track.get("display") or " - ".join(
                    part for part in (", ".join(track.get("artists") or []), track.get("name", "")) if part
                )
                track_names.setdefault(spotify_id, display)
                if playlist_name:
                    playlist_names.setdefault(spotify_id, playlist_name)
                for candidate in row.get("candidates") or []:
                    if candidate.get("contentId"):
                        file_names.setdefault(str(candidate["contentId"]), candidate.get("display", ""))

        rows = []
        for decision in self.cache.list_decisions():
            content_display = decision.content_display or file_names.get(decision.content_id, "")
            if not content_display and self._index is not None and decision.content_id:
                local = self._index.get(decision.content_id)
                content_display = local.display if local else ""
            rows.append({
                "spotifyId": decision.spotify_id,
                "contentId": decision.content_id,
                "accepted": decision.accepted,
                "decidedAt": decision.decided_at,
                "trackDisplay": decision.track_display or track_names.get(decision.spotify_id, ""),
                "contentDisplay": content_display,
                "playlistName": decision.playlist_name or playlist_names.get(decision.spotify_id, ""),
            })
        return rows

    def forget_decisions(self, spotify_ids: list[str]) -> int:
        """Undo decisions, so those tracks are matched afresh on the next plan."""
        forgotten = 0
        for spotify_id in dict.fromkeys(spotify_ids):
            if self.cache.get_decision(spotify_id) is not None:
                self.cache.forget_decision(spotify_id)
                forgotten += 1
        return forgotten

    def decide_bulk(self, decisions: list[dict]) -> int:
        """Apply many review decisions at once.

        Bulk is the normal path, not a shortcut: reviewing hundreds of tracks
        one dialog at a time is not a workflow anybody finishes.
        """
        for decision in decisions:
            self.decide(
                decision["spotify_id"], decision.get("content_id", ""),
                bool(decision.get("accepted")),
                track_display=decision.get("track_display", "") or "",
                content_display=decision.get("content_display", "") or "",
                playlist_name=decision.get("playlist_name", "") or "",
            )
        return len(decisions)

    # --- export ------------------------------------------------------------

    def export_wantlist(
        self, plan: SyncPlan, path: Path | None = None, fmt: str | None = None
    ) -> Path:
        """Write the missing-tracks list.

        Two formats, because they serve different jobs: CSV for keeping track of
        what to buy, and plain ``Artist - Title`` lines for pasting straight
        into a search tool.
        """
        target = Path(path) if path else paths.exports_dir() / "wantlist.csv"
        if fmt is None:
            fmt = "txt" if target.suffix.lower() in (".txt", ".text") else "csv"
        if fmt not in ("csv", "txt"):
            raise ValueError(f"unsupported wantlist format: {fmt}")

        target.parent.mkdir(parents=True, exist_ok=True)

        if fmt == "txt":
            target.write_text(wantlist_text(plan.playlists) + "\n", encoding="utf-8")
            return target

        rows = wantlist_rows(plan.playlists, deduplicate=True)
        fields = ["playlist", "artist", "title", "album", "duration_seconds", "isrc", "url"]
        with open(target, "w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        return target

    def close(self) -> None:
        self.cache.close()
