import json

import pytest

from rbsync.api import build_server
from rbsync.app import AppService
from rbsync.cache import Cache


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("RBSYNC_HOME", str(tmp_path))
    svc = AppService(db_path=tmp_path / "nonexistent.db", cache=Cache(tmp_path / "cache.db"))
    yield svc
    svc.close()


@pytest.fixture
def server(service):
    return build_server(service)


def call(server, method, params=None):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params:
        payload["params"] = params
    return json.loads(server.handle_line(json.dumps(payload)))


class TestSettings:
    def test_defaults_are_returned(self, server):
        result = call(server, "settings.get")["result"]
        assert result["autoAccept"] == 0.88
        assert result["reject"] == 0.62
        assert result["allowRemovals"] is False

    def test_settings_round_trip(self, server):
        call(server, "settings.set", {"autoAccept": 0.95, "allowRemovals": True})
        result = call(server, "settings.get")["result"]
        assert result["autoAccept"] == 0.95
        assert result["allowRemovals"] is True

    def test_client_id_is_persisted(self, server):
        call(server, "settings.set", {"clientId": "abc123"})
        assert call(server, "settings.get")["result"]["clientId"] == "abc123"


class TestStatus:
    def test_status_names_the_log_file(self, server, tmp_path):
        # The failure dialog offers "Show log", so the UI needs the path.
        assert call(server, "status")["result"]["log_path"] == str(tmp_path / "logs" / "core.log")


class TestSelection:
    def test_selection_defaults_to_empty(self, server):
        assert call(server, "status")["result"]["selected_playlists"] == []

    def test_selection_round_trips(self, server):
        call(server, "playlists.setSelected", {"playlistIds": ["a", "b"]})
        assert sorted(call(server, "status")["result"]["selected_playlists"]) == ["a", "b"]

    def test_selection_can_be_cleared(self, server):
        call(server, "playlists.setSelected", {"playlistIds": ["a"]})
        call(server, "playlists.setSelected", {"playlistIds": []})
        assert call(server, "status")["result"]["selected_playlists"] == []


class TestGuards:
    def test_plan_without_selection_is_an_error(self, server):
        response = call(server, "sync.plan")
        assert response["error"]["code"] == -32000
        assert "No playlists selected" in response["error"]["message"]

    def test_apply_without_plan_is_an_error(self, server):
        response = call(server, "sync.apply")
        assert "Nothing to apply" in response["error"]["message"]

    def test_export_without_plan_is_an_error(self, server):
        response = call(server, "wantlist.export")
        assert "Nothing to export" in response["error"]["message"]

    def test_wantlist_without_plan_is_empty_not_error(self, server):
        assert call(server, "wantlist.get")["result"]["rows"] == []

    def test_auth_complete_without_begin_is_an_error(self, server):
        response = call(server, "auth.complete", {"code": "x"})
        assert "no sign-in in progress" in response["error"]["message"]


class TestReview:
    def test_bulk_decisions_are_recorded(self, server, service):
        call(server, "review.decide", {"decisions": [
            {"spotify_id": "s1", "content_id": "rb1", "accepted": True},
            {"spotify_id": "s2", "content_id": "rb2", "accepted": False},
        ]})
        assert service.cache.get_decision("s1").accepted is True
        assert service.cache.get_decision("s2").accepted is False


class TestWantlistExportGuards:
    def test_unknown_format_is_rejected(self, server):
        response = call(server, "wantlist.export", {"format": "xml"})
        assert "unsupported wantlist format" in response["error"]["message"]


class TestHistoryApi:
    def test_history_is_empty_initially(self, server):
        assert call(server, "history.list")["result"]["entries"] == []

    def test_history_returns_recorded_syncs(self, server, service):
        service.cache.record_sync(
            "pl1", added=3, removed=1, matched=8, total=10,
            playlist_name="Bangers", backup_path="/tmp/b.db",
        )
        entry = call(server, "history.list")["result"]["entries"][0]
        assert entry["playlistName"] == "Bangers"
        assert entry["added"] == 3
        assert entry["coveragePercent"] == 80.0
        assert entry["backupPath"] == "/tmp/b.db"

    def test_history_filters_by_playlist(self, server, service):
        service.cache.record_sync("pl1", added=1, removed=0, matched=1, total=1)
        service.cache.record_sync("pl2", added=2, removed=0, matched=2, total=2)
        entries = call(server, "history.list", {"playlistId": "pl2"})["result"]["entries"]
        assert len(entries) == 1
        assert entries[0]["playlistId"] == "pl2"


class TestCachedPlansApi:
    def test_no_stored_plans_is_empty_not_an_error(self, server):
        result = call(server, "plans.cached", {"playlistIds": ["nope"]})["result"]
        assert result["playlists"] == []
        assert result["stored"] == {}

    def test_wantlist_text_is_available_for_copying(self, server):
        result = call(server, "wantlist.get")["result"]
        assert "text" in result


class TestFileAndLibraryApi:
    def test_verify_with_no_ids_is_empty(self, server):
        assert call(server, "tracks.verify", {"contentIds": []})["result"]["files"] == {}

    def test_verify_reports_unknown_ids_as_absent(self, server, service):
        from rbsync.matcher import TrackIndex

        service._index = TrackIndex([])
        result = call(server, "tracks.verify", {"contentIds": ["nope"]})["result"]["files"]
        assert result["nope"]["exists"] is False

    def test_rekordbox_playlists_without_a_database_is_an_error_not_a_crash(self, server):
        response = call(server, "rekordbox.playlists")
        assert "error" in response
        assert response["error"]["code"] == -32000


class TestApplyResultCarriesCoverage:
    def test_result_fields_include_what_is_missing(self):
        from rbsync.app import ApplyResult

        result = ApplyResult(
            playlist_id="p", playlist_name="N", added=3, removed=0,
            backup_path="/tmp/b.db", matched=3, review=1, missing=2, total=6,
        )
        assert result.missing == 2
        assert result.total == 6

    def test_defaults_are_zero_for_older_callers(self):
        from rbsync.app import ApplyResult

        result = ApplyResult(
            playlist_id="p", playlist_name="N", added=0, removed=0, backup_path=""
        )
        assert (result.matched, result.review, result.missing, result.total) == (0, 0, 0, 0)


class TestDecisionsApi:
    def test_decide_stores_what_was_decided(self, server, service):
        call(server, "review.decide", {"decisions": [{
            "spotify_id": "s1", "content_id": "rb1", "accepted": False,
            "track_display": "Chicane - Saltwater", "content_display": "Chicane - Salt Water",
            "playlist_name": "Loos",
        }]})
        decision = service.cache.get_decision("s1")
        assert (decision.track_display, decision.content_display, decision.playlist_name) == (
            "Chicane - Saltwater", "Chicane - Salt Water", "Loos")

    def test_list_returns_decisions_with_names(self, server, service):
        service.cache.remember_decision("s1", "rb1", accepted=False, track_display="A - B",
                                        content_display="A - B (file)", playlist_name="P")
        rows = call(server, "decisions.list")["result"]["decisions"]
        assert rows == [{
            "spotifyId": "s1", "contentId": "rb1", "accepted": False,
            "decidedAt": rows[0]["decidedAt"], "trackDisplay": "A - B",
            "contentDisplay": "A - B (file)", "playlistName": "P",
        }]

    def test_old_decisions_are_named_from_stored_plans(self, server, service):
        # Decisions from before names were stored: recover them from plans,
        # without loading the rekordbox library.
        service.cache.remember_decision("s1", "rb1", accepted=False)
        service.cache.save_plan("pl1", snapshot_id="x", fingerprint="f", payload={
            "playlist": {"id": "pl1", "name": "Loos"},
            "tracks": [{"track": {"id": "s1", "display": "Chicane - Saltwater"},
                        "candidates": [{"contentId": "rb1", "display": "Chicane - Salt Water"}]}],
        })
        row = call(server, "decisions.list")["result"]["decisions"][0]
        assert row["trackDisplay"] == "Chicane - Saltwater"
        assert row["contentDisplay"] == "Chicane - Salt Water"
        assert row["playlistName"] == "Loos"

    def test_forget_undoes_decisions(self, server, service):
        service.cache.remember_decision("s1", "rb1", accepted=False)
        service.cache.remember_decision("s2", "rb2", accepted=True)
        result = call(server, "decisions.forget", {"spotifyIds": ["s1"]})["result"]
        assert result == {"forgotten": 1}
        assert service.cache.get_decision("s1") is None
        assert service.cache.get_decision("s2") is not None

    def test_old_decisions_are_named_from_plans_without_display(self, server, service):
        service.cache.remember_decision("s1", "rb1", accepted=False)
        service.cache.save_plan("pl1", snapshot_id="x", fingerprint="f", payload={
            "playlist": {"id": "pl1", "name": "job"},
            "tracks": [{"track": {"id": "s1", "name": "Salt Water - Original Edit", "artists": ["Chicane"]},
                        "candidates": []}],
        })
        row = call(server, "decisions.list")["result"]["decisions"][0]
        assert row["trackDisplay"] == "Chicane - Salt Water - Original Edit"
