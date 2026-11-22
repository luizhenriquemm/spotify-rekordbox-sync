import pytest

from rbsync.rekordbox import SPOTIFY_FOLDER, RekordboxLibrary


@pytest.fixture
def library(db_copy, rekordbox_closed):
    lib = RekordboxLibrary.open(db_copy)
    yield lib
    lib.close()


@pytest.fixture
def content_ids(library):
    tracks = [t for t in library.load_tracks() if t.title][:3]
    assert len(tracks) == 3, "fixture library needs at least three titled tracks"
    return [t.id for t in tracks]


class TestFolders:
    def test_creates_spotify_folder(self, library):
        folder = library.ensure_folder(SPOTIFY_FOLDER)
        library.commit()
        assert folder.id
        assert folder.name == SPOTIFY_FOLDER

    def test_ensure_folder_is_idempotent(self, library):
        first = library.ensure_folder(SPOTIFY_FOLDER)
        library.commit()
        second = library.ensure_folder(SPOTIFY_FOLDER)
        library.commit()
        assert first.id == second.id


class TestPlaylists:
    def test_creates_playlist_under_folder(self, library):
        folder = library.ensure_folder(SPOTIFY_FOLDER)
        playlist = library.ensure_playlist("Test Playlist", folder.id)
        library.commit()
        assert playlist.parent_id == folder.id

    def test_ensure_playlist_is_idempotent(self, library):
        folder = library.ensure_folder(SPOTIFY_FOLDER)
        first = library.ensure_playlist("Test Playlist", folder.id)
        library.commit()
        second = library.ensure_playlist("Test Playlist", folder.id)
        library.commit()
        assert first.id == second.id

    def test_playlist_is_visible_after_reopen(self, db_copy, rekordbox_closed):
        with RekordboxLibrary.open(db_copy) as lib:
            folder = lib.ensure_folder(SPOTIFY_FOLDER)
            lib.ensure_playlist("Persisted", folder.id)
            lib.commit()

        with RekordboxLibrary.open(db_copy) as lib:
            assert lib.find_playlist("Persisted") is not None


class TestTracks:
    def test_adds_tracks_in_order(self, library, content_ids):
        folder = library.ensure_folder(SPOTIFY_FOLDER)
        playlist = library.ensure_playlist("Ordered", folder.id)
        library.add_tracks(playlist.id, content_ids)
        library.commit()
        assert library.playlist_content_ids(playlist.id) == content_ids

    def test_does_not_duplicate_existing_tracks(self, library, content_ids):
        folder = library.ensure_folder(SPOTIFY_FOLDER)
        playlist = library.ensure_playlist("NoDupes", folder.id)
        library.add_tracks(playlist.id, content_ids)
        library.commit()
        added = library.add_tracks(playlist.id, content_ids)
        library.commit()
        assert added == 0
        assert library.playlist_content_ids(playlist.id) == content_ids

    def test_removes_only_named_tracks(self, library, content_ids):
        folder = library.ensure_folder(SPOTIFY_FOLDER)
        playlist = library.ensure_playlist("Removals", folder.id)
        library.add_tracks(playlist.id, content_ids)
        library.commit()

        library.remove_tracks(playlist.id, [content_ids[1]])
        library.commit()
        remaining = library.playlist_content_ids(playlist.id)
        assert content_ids[1] not in remaining
        assert content_ids[0] in remaining
        assert content_ids[2] in remaining

    def test_new_playlist_starts_empty(self, library):
        folder = library.ensure_folder(SPOTIFY_FOLDER)
        playlist = library.ensure_playlist("Empty", folder.id)
        library.commit()
        assert library.playlist_content_ids(playlist.id) == []


class TestTransaction:
    def test_rollback_discards_playlist(self, db_copy, rekordbox_closed):
        with RekordboxLibrary.open(db_copy) as lib:
            folder = lib.ensure_folder(SPOTIFY_FOLDER)
            lib.ensure_playlist("Doomed", folder.id)
            lib.rollback()

        with RekordboxLibrary.open(db_copy) as lib:
            assert lib.find_playlist("Doomed") is None

    def test_failure_inside_transaction_leaves_db_untouched(self, db_copy, rekordbox_closed):
        with pytest.raises(RuntimeError):
            with RekordboxLibrary.open(db_copy) as lib:
                with lib.transaction():
                    folder = lib.ensure_folder(SPOTIFY_FOLDER)
                    lib.ensure_playlist("Aborted", folder.id)
                    raise RuntimeError("boom")

        with RekordboxLibrary.open(db_copy) as lib:
            assert lib.find_playlist("Aborted") is None


class TestDeletedTracks:
    """A plan made earlier can name a track deleted from rekordbox since.

    pyrekordbox's add_to_playlist dereferences the looked-up row and fails with
    "'NoneType' object has no attribute 'ID'", which aborted the whole sync.
    No commit here, so these run even while rekordbox is open.
    """

    @pytest.fixture
    def uncommitted(self, db_copy):
        lib = RekordboxLibrary.open(db_copy)
        yield lib
        lib.rollback()
        lib.close()

    def test_unknown_content_id_is_skipped_not_fatal(self, uncommitted):
        real = [t.id for t in uncommitted.load_tracks() if t.title][:2]
        folder = uncommitted.ensure_folder(SPOTIFY_FOLDER)
        playlist = uncommitted.ensure_playlist("Stale plan", folder.id)

        added = uncommitted.add_tracks(playlist.id, [real[0], "999999999999", real[1]])

        assert added == 2
        assert uncommitted.playlist_content_ids(playlist.id) == real


class TestRemovalIsTransactional:
    """pyrekordbox's remove_from_playlist commits halfway through itself.

    Used inside an Apply, that made everything written before a removal stick
    even when a later step failed and the rest was rolled back.
    """

    def test_failure_after_a_removal_rolls_everything_back(self, db_copy, rekordbox_closed):
        lib = RekordboxLibrary.open(db_copy)
        ids = [t.id for t in lib.load_tracks() if t.title][:3]
        folder = lib.ensure_folder(SPOTIFY_FOLDER)
        playlist = lib.ensure_playlist("Keep", folder.id)
        lib.add_tracks(playlist.id, ids)
        lib.commit()

        with pytest.raises(RuntimeError):
            with lib.transaction():
                lib.ensure_playlist("Written before the failure", folder.id)
                lib.remove_tracks(playlist.id, [ids[1]])
                raise RuntimeError("a later playlist failed")
        lib.close()

        reopened = RekordboxLibrary.open(db_copy)
        try:
            assert reopened.find_playlist("Written before the failure", parent_id=folder.id) is None
            assert reopened.playlist_content_ids(playlist.id) == ids
        finally:
            reopened.close()

    def test_track_numbers_stay_contiguous_after_removal(self, library, content_ids):
        folder = library.ensure_folder(SPOTIFY_FOLDER)
        playlist = library.ensure_playlist("Renumber", folder.id)
        library.add_tracks(playlist.id, content_ids)
        library.commit()

        assert library.remove_tracks(playlist.id, [content_ids[0]]) == 1
        library.commit()

        songs = library._db.get_playlist_songs(PlaylistID=str(playlist.id)).all()
        ordered = sorted(songs, key=lambda s: s.TrackNo)
        assert [s.TrackNo for s in ordered] == [1, 2]
        assert [str(s.ContentID) for s in ordered] == content_ids[1:]


class TestNameClashes:
    """A folder and a playlist can share a name in rekordbox.

    Matching on name alone picked the wrong kind, and pyrekordbox then refused
    the write ("Parent does not exist or is not a folder" / "Playlist must be a
    normal playlist"), failing every sync from then on. No commit needed.
    """

    @pytest.fixture
    def uncommitted(self, db_copy):
        lib = RekordboxLibrary.open(db_copy)
        yield lib
        lib.rollback()
        lib.close()

    def test_plain_playlist_named_spotify_is_not_taken_for_the_folder(self, uncommitted):
        for existing in uncommitted._db.get_playlist(Name=SPOTIFY_FOLDER).all():
            existing.Name = "renamed for this test"
        decoy = uncommitted._db.create_playlist(SPOTIFY_FOLDER)
        folder = uncommitted.ensure_folder(SPOTIFY_FOLDER)
        assert folder.id != str(decoy.ID)
        # And it is usable as a parent.
        uncommitted.ensure_playlist("Works", folder.id)

    def test_folder_with_a_playlist_name_is_not_written_to(self, uncommitted):
        ids = [t.id for t in uncommitted.load_tracks() if t.title][:1]
        folder = uncommitted.ensure_folder(SPOTIFY_FOLDER)
        decoy = uncommitted._db.create_playlist_folder("Techno", parent=folder.id)
        playlist = uncommitted.ensure_playlist("Techno", folder.id)
        assert playlist.id != str(decoy.ID)
        assert uncommitted.add_tracks(playlist.id, ids) == 1


class TestTagsForDeletedTracks:
    def test_no_tag_rows_for_a_track_that_no_longer_exists(self, db_copy):
        lib = RekordboxLibrary.open(db_copy)
        try:
            real = [t.id for t in lib.load_tracks() if t.title][0]
            changed = lib.set_feature_tags({
                "999999999999": {"Energy": 5},
                real: {"Energy": 5},
            })
            assert changed == 1
            orphans = lib._db.get_my_tag_songs(ContentID="999999999999").all()
            assert orphans == []
        finally:
            lib.rollback()
            lib.close()
