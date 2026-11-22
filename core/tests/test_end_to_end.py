"""Full pipeline against a copy of a real rekordbox library.

Only the Spotify HTTP layer is faked. Matching, planning, the safety gate, the
transaction and the playlist writes are all the real implementations, and the
assertions read the database back to confirm what actually landed.
"""

import pytest

from rbsync.app import AppService
from rbsync.cache import Cache
from rbsync.models import SpotifyPlaylist, SpotifyTrack
from rbsync.rekordbox import SPOTIFY_FOLDER, RekordboxLibrary


class FakeSpotify:
    """Stands in for SpotifyClient with a fixed catalogue."""

    def __init__(self, playlists, tracks_by_playlist):
        self._playlists = playlists
        self._tracks = tracks_by_playlist
        self.closed = False

    def list_playlists(self):
        return list(self._playlists)

    def playlist_tracks(self, playlist_id):
        return list(self._tracks.get(playlist_id, []))

    def close(self):
        self.closed = True


@pytest.fixture
def library_tracks(db_copy):
    with RekordboxLibrary.open(db_copy) as library:
        tracks = [t for t in library.load_tracks() if t.title and t.artist and t.length_seconds > 60]
    assert len(tracks) >= 5, "fixture library is too small for an end-to-end run"
    return tracks[:5]


@pytest.fixture
def service(db_copy, tmp_path, monkeypatch, library_tracks, rekordbox_closed):
    monkeypatch.setenv("RBSYNC_HOME", str(tmp_path))
    # Rekordbox may legitimately be open on the developer's machine; the gate
    # itself has its own dedicated tests.
    monkeypatch.setattr("rbsync.app.ensure_safe_to_write",
                        lambda db, backups: _fake_backup(db, backups))

    svc = AppService(db_path=db_copy, cache=Cache(tmp_path / "cache.db"))

    owned = [
        SpotifyTrack(
            id=f"sp{index}",
            name=track.title,
            artists=[track.artist],
            album="",
            duration_ms=int(track.length_seconds * 1000),
            isrc="",
            url=f"https://open.spotify.com/track/sp{index}",
        )
        for index, track in enumerate(library_tracks)
    ]
    missing = SpotifyTrack(
        id="sp-missing",
        name="A Track Nobody Owns Zzzqx",
        artists=["Nonexistent Artist Zzzqx"],
        album="",
        duration_ms=222_000,
        isrc="",
        url="https://open.spotify.com/track/missing",
    )

    playlist = SpotifyPlaylist(id="pl-test", name="rbsync e2e", track_count=len(owned) + 1)
    fake = FakeSpotify([playlist], {"pl-test": owned + [missing]})
    monkeypatch.setattr(AppService, "spotify", lambda self: fake)

    yield svc, playlist, owned, missing
    svc.close()


def _fake_backup(db_path, backup_dir):
    from pathlib import Path
    import shutil

    Path(backup_dir).mkdir(parents=True, exist_ok=True)
    target = Path(backup_dir) / "master_test.db"
    shutil.copy2(db_path, target)
    return target


class TestFullSync:
    def test_plan_matches_owned_tracks_and_flags_the_missing_one(self, service):
        svc, playlist, owned, _ = service
        plan = svc.plan([playlist.id])
        coverage = plan.playlists[0].coverage
        assert coverage.total == len(owned) + 1
        assert coverage.matched >= 1
        assert coverage.missing >= 1

    def test_apply_creates_the_playlist_in_rekordbox(self, service, db_copy):
        svc, playlist, _, _ = service
        plan = svc.plan([playlist.id])
        svc.apply(plan)

        with RekordboxLibrary.open(db_copy) as library:
            folder = library.find_playlist(SPOTIFY_FOLDER, parent_id="root")
            assert folder is not None
            written = library.find_playlist(playlist.name, parent_id=folder.id)
            assert written is not None

    def test_applied_tracks_are_actually_in_the_playlist(self, service, db_copy):
        svc, playlist, _, _ = service
        plan = svc.plan([playlist.id])
        expected = list(plan.playlists[0].to_add)
        assert expected, "expected at least one track to add"
        svc.apply(plan)

        with RekordboxLibrary.open(db_copy) as library:
            folder = library.find_playlist(SPOTIFY_FOLDER, parent_id="root")
            written = library.find_playlist(playlist.name, parent_id=folder.id)
            assert library.playlist_content_ids(written.id) == expected

    def test_second_apply_is_idempotent(self, service, db_copy):
        svc, playlist, _, _ = service
        svc.apply(svc.plan([playlist.id]))

        with RekordboxLibrary.open(db_copy) as library:
            folder = library.find_playlist(SPOTIFY_FOLDER, parent_id="root")
            written = library.find_playlist(playlist.name, parent_id=folder.id)
            first = library.playlist_content_ids(written.id)

        second_plan = svc.plan([playlist.id])
        assert second_plan.playlists[0].to_add == []
        results = svc.apply(second_plan)
        assert results[0].added == 0

        with RekordboxLibrary.open(db_copy) as library:
            folder = library.find_playlist(SPOTIFY_FOLDER, parent_id="root")
            written = library.find_playlist(playlist.name, parent_id=folder.id)
            assert library.playlist_content_ids(written.id) == first

    def test_apply_records_history_with_backup(self, service):
        svc, playlist, _, _ = service
        svc.apply(svc.plan([playlist.id]))
        entry = svc.history()[0]
        assert entry.playlist_name == playlist.name
        assert entry.backup_path
        assert entry.total > 0

    def test_wantlist_contains_the_missing_track(self, service, tmp_path):
        svc, playlist, _, missing = service
        plan = svc.plan([playlist.id])
        target = svc.export_wantlist(plan, tmp_path / "want.txt", fmt="txt")
        assert missing.name in target.read_text()

    def test_a_rejected_decision_keeps_a_track_out(self, service):
        svc, playlist, owned, _ = service
        plan = svc.plan([playlist.id])
        first = next(t for t in plan.playlists[0].tracks if t.content_id)
        svc.decide(first.track.id, first.content_id, accepted=False)

        replanned = svc.plan([playlist.id])
        assert first.content_id not in replanned.playlists[0].to_add

    def test_backup_is_written_before_changes(self, service, tmp_path):
        svc, playlist, _, _ = service
        svc.apply(svc.plan([playlist.id]))
        backups = list((tmp_path / "backups").glob("*.db"))
        assert backups, "expected a backup file"
        assert backups[0].stat().st_size > 0


class TestFailedPlaylistIsNotWritten:
    def test_apply_skips_a_playlist_that_could_not_be_read(self, service, db_copy):
        from rbsync.sync import PlaylistPlan, SyncPlan

        svc, playlist, owned, missing = service
        good = svc.plan([playlist.id]).playlists[0]
        failed = PlaylistPlan(
            playlist=SpotifyPlaylist(id="pl-404", name="rbsync unreadable", track_count=30),
            error="Spotify does not share this playlist with apps (it answers 404).",
        )

        results = svc.apply(SyncPlan(playlists=[failed, good]))

        assert [r.playlist_name for r in results] == [playlist.name]
        with RekordboxLibrary.open(db_copy) as library:
            folder = library.find_playlist(SPOTIFY_FOLDER, parent_id="root")
            assert library.find_playlist("rbsync unreadable", parent_id=folder.id) is None
            assert library.find_playlist(playlist.name, parent_id=folder.id) is not None
        assert all(entry.playlist_id != "pl-404" for entry in svc.history())


def _spotify_with(monkeypatch, playlists, tracks):
    fake = FakeSpotify(playlists, tracks)
    monkeypatch.setattr(AppService, "spotify", lambda self: fake)
    return fake


def _folder_playlists(db_copy):
    with RekordboxLibrary.open(db_copy) as library:
        folder = library.find_playlist(SPOTIFY_FOLDER, parent_id="root")
        return {
            p.name: library.playlist_content_ids(p.id)
            for p in library.list_playlists()
            if str(p.parent_id) == str(folder.id)
        }


class TestPlaylistIdentity:
    """rekordbox playlists follow the Spotify playlist id, not its name."""

    def test_two_spotify_playlists_with_one_name_stay_apart(self, service, db_copy, monkeypatch):
        svc, _, owned, _ = service
        a = SpotifyPlaylist(id="pl-a", name="rbsync twin", track_count=2)
        b = SpotifyPlaylist(id="pl-b", name="rbsync twin", track_count=2)
        _spotify_with(monkeypatch, [a, b], {"pl-a": owned[:2], "pl-b": owned[2:4]})

        svc.apply(svc.plan(["pl-a", "pl-b"]))
        svc.apply(svc.plan(["pl-a", "pl-b"]))  # a second run must not merge them either

        landed = _folder_playlists(db_copy)
        assert len(landed["rbsync twin"]) == 2
        assert len(landed["rbsync twin (2)"]) == 2
        assert set(landed["rbsync twin"]).isdisjoint(landed["rbsync twin (2)"])

    def test_renamed_spotify_playlist_keeps_its_rekordbox_playlist(self, service, db_copy, monkeypatch):
        svc, _, owned, _ = service
        before = SpotifyPlaylist(id="pl-r", name="rbsync old name", track_count=2)
        _spotify_with(monkeypatch, [before], {"pl-r": owned[:2]})
        svc.apply(svc.plan(["pl-r"]))

        after = SpotifyPlaylist(id="pl-r", name="rbsync new name", track_count=3)
        _spotify_with(monkeypatch, [after], {"pl-r": owned[:3]})
        plan = svc.plan(["pl-r"], force=True)
        assert len(plan.playlists[0].to_add) == 1  # the two already there are seen
        svc.apply(plan)

        landed = _folder_playlists(db_copy)
        assert "rbsync new name" not in landed
        assert len(landed["rbsync old name"]) == 3

    def test_playlist_synced_before_links_existed_is_adopted(self, service, db_copy, monkeypatch):
        svc, playlist, owned, _ = service
        with RekordboxLibrary.open(db_copy) as library:
            with library.transaction():
                folder = library.ensure_folder(SPOTIFY_FOLDER)
                old = library.ensure_playlist(playlist.name, folder.id)
                library.add_tracks(old.id, [svc.index.search(owned[0])[0].track.id])

        svc.apply(svc.plan([playlist.id]))

        landed = _folder_playlists(db_copy)
        assert f"{playlist.name} (2)" not in landed
        assert svc.cache.get_playlist_links()[playlist.id] == old.id

    def test_rolled_back_apply_records_no_link(self, service, monkeypatch):
        svc, playlist, _, _ = service
        plan = svc.plan([playlist.id])
        monkeypatch.setattr(RekordboxLibrary, "add_tracks",
                            lambda self, *a: (_ for _ in ()).throw(RuntimeError("boom")))
        with pytest.raises(RuntimeError):
            svc.apply(plan)
        assert svc.cache.get_playlist_links() == {}


class TestAfterCommit:
    def test_bookkeeping_failure_after_commit_does_not_report_a_failed_sync(
        self, service, db_copy, monkeypatch,
    ):
        # rekordbox is already written at that point; calling it a failure
        # would tell the user nothing changed when it did.
        svc, playlist, _, _ = service
        plan = svc.plan([playlist.id])
        monkeypatch.setattr(svc.cache, "record_sync",
                            lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
        results = svc.apply(plan)
        assert results and results[0].added > 0
        assert playlist.name in _folder_playlists(db_copy)


class TestPlaylistIdentityEdges:
    def test_twins_onto_a_playlist_0_4_0_merged_plan_like_they_apply(
        self, service, db_copy, monkeypatch,
    ):
        # 0.4.0 merged same-named playlists into one; links start empty.
        svc, _, owned, _ = service
        ids = [svc.index.search(t)[0].track.id for t in owned[:4]]
        with RekordboxLibrary.open(db_copy) as library:
            with library.transaction():
                folder = library.ensure_folder(SPOTIFY_FOLDER)
                merged = library.ensure_playlist("rbsync twin", folder.id)
                library.add_tracks(merged.id, ids)
        a = SpotifyPlaylist(id="pl-a", name="rbsync twin", track_count=2)
        b = SpotifyPlaylist(id="pl-b", name="rbsync twin", track_count=2)
        _spotify_with(monkeypatch, [a, b], {"pl-a": owned[:2], "pl-b": owned[2:4]})

        plan = svc.plan(["pl-a", "pl-b"])
        assert len(plan.playlists[1].to_add) == 2  # "(2)" starts empty
        svc.apply(plan)

        landed = _folder_playlists(db_copy)
        assert landed["rbsync twin (2)"] == ids[2:4]

    def test_playlist_moved_out_of_the_spotify_folder_is_left_alone(
        self, service, db_copy, monkeypatch,
    ):
        svc, playlist, _, _ = service
        svc.apply(svc.plan([playlist.id]))
        moved_id = svc.cache.get_playlist_links()[playlist.id]
        with RekordboxLibrary.open(db_copy) as library:
            with library.transaction():
                library._db.get_playlist(ID=moved_id).ParentID = "root"
                before = library.playlist_content_ids(moved_id)

        svc.apply(svc.plan([playlist.id], force=True))

        with RekordboxLibrary.open(db_copy) as library:
            assert library.playlist_content_ids(moved_id) == before
        assert playlist.name in _folder_playlists(db_copy)
        assert svc.cache.get_playlist_links()[playlist.id] != moved_id
