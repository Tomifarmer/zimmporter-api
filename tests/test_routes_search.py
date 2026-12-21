class TestSearchRoute:
    def test_search_returns_results(self, test_client):
        resp = test_client.get("/search?q=aurora")
        assert resp.status_code == 200
        data = resp.json()
        assert "results" in data
        assert len(data["results"]) > 0

    def test_search_results_have_expected_fields(self, test_client):
        resp = test_client.get("/search?q=aurora")
        data = resp.json()
        album = next(r for r in data["results"] if r["resultType"] == "album")
        assert "browseId" in album
        assert "title" in album
        assert "artist" in album
        assert "thumbnail" in album

    def test_search_with_songs_filter(self, test_client):
        resp = test_client.get("/search?q=test&type=songs")
        assert resp.status_code == 200

    def test_search_passes_songs_filter_to_core(self, test_client, mocker):
        from zimmporter.core import Zimmporter

        spy = mocker.patch.object(Zimmporter, "search", return_value=[])
        test_client.get("/search?q=test&type=songs")
        assert spy.call_args.kwargs["filter"] == "songs"

    def test_search_with_playlists_filter(self, test_client):
        resp = test_client.get("/search?q=test&type=playlists")
        assert resp.status_code == 200

    def test_search_respects_limit(self, test_client, mocker):
        from zimmporter.core import Zimmporter

        mock_results = [
            {
                "resultType": "album",
                "browseId": f"id_{i}",
                "title": f"Album {i}",
                "year": "2024",
                "type": "Album",
                "artist": ["Artist"],
                "thumbnails": [{"url": "https://x.jpg", "width": 100, "height": 100}],
            }
            for i in range(5)
        ]
        mocker.patch.object(Zimmporter, "search", return_value=mock_results)

        resp = test_client.get("/search?q=test&limit=5")
        data = resp.json()
        assert len(data["results"]) == 5

    def test_search_empty_results(self, test_client, mocker):
        from zimmporter.core import Zimmporter

        mocker.patch.object(Zimmporter, "search", return_value=[])
        resp = test_client.get("/search?q=nonexistent")
        data = resp.json()
        assert data["results"] == []

    def test_search_missing_query_returns_422(self, test_client):
        resp = test_client.get("/search")
        assert resp.status_code == 422

    def test_search_limit_out_of_range_returns_422(self, test_client):
        resp = test_client.get("/search?q=test&limit=0")
        assert resp.status_code == 422
        resp = test_client.get("/search?q=test&limit=51")
        assert resp.status_code == 422

    def test_search_embeds_thumbnail_data_uri_when_proxy_enabled(self, test_client, mocker):
        import os

        from zimmporter.core import Zimmporter

        mocker.patch.dict(os.environ, {"API_PROXY_FETCH": "true"})
        mocker.patch(
            "api.routes.search._fetch_thumbnail_bytes",
            return_value=(b"fake_image_bytes", "image/jpeg"),
        )

        mock_results = [
            {
                "resultType": "album",
                "browseId": "MPREb_xxx",
                "title": "Test Album",
                "year": "2024",
                "type": "Album",
                "artist": ["Test Artist"],
                "thumbnail": "https://lh3.googleusercontent.com/abc123",
                "trackCount": 10,
            }
        ]
        mocker.patch.object(Zimmporter, "search", return_value=mock_results)

        resp = test_client.get("/search?q=test")
        assert resp.status_code == 200
        data = resp.json()
        thumb = data["results"][0]["thumbnail"]
        import base64

        assert thumb.startswith("data:image/jpeg;base64,")
        decoded = base64.b64decode(thumb.split(",", 1)[1])
        assert decoded == b"fake_image_bytes"

    def test_search_embeds_thumbnail_data_uri_for_youtube_url(self, test_client, mocker):
        import os

        from zimmporter.core import Zimmporter

        mocker.patch.dict(os.environ, {"API_PROXY_FETCH": "true"})
        mocker.patch(
            "api.routes.search._fetch_thumbnail_bytes",
            return_value=(b"small_image_data", "image/webp"),
        )
        mock_results = [
            {
                "resultType": "album",
                "browseId": "MPREb_xxx",
                "title": "Test Album",
                "year": "2024",
                "type": "Album",
                "artist": ["Test Artist"],
                "thumbnail": "https://yt3.googleusercontent.com/hash=w544-h544-l90-rj",
                "trackCount": 10,
            }
        ]
        mocker.patch.object(Zimmporter, "search", return_value=mock_results)

        resp = test_client.get("/search?q=test")
        assert resp.status_code == 200
        data = resp.json()
        thumb = data["results"][0]["thumbnail"]
        import base64

        assert thumb.startswith("data:image/webp;base64,")
        decoded = base64.b64decode(thumb.split(",", 1)[1])
        assert decoded == b"small_image_data"

    def test_search_does_not_rewrite_when_proxy_disabled(self, test_client, mocker):
        from zimmporter.core import Zimmporter

        original_url = "https://lh3.googleusercontent.com/abc123"
        mock_results = [
            {
                "resultType": "album",
                "browseId": "MPREb_xxx",
                "title": "Test Album",
                "year": "2024",
                "type": "Album",
                "artist": ["Test Artist"],
                "thumbnail": original_url,
                "trackCount": 10,
            }
        ]
        mocker.patch.object(Zimmporter, "search", return_value=mock_results)

        resp = test_client.get("/search?q=test")
        assert resp.status_code == 200
        data = resp.json()
        assert data["results"][0]["thumbnail"] == original_url

    def test_search_direct_album_id_returns_single_result(self, test_client, mocker):
        mock_yt = mocker.patch("zimmporter.core.YTMusic")
        mock_instance = mocker.MagicMock()
        mock_instance.get_album.return_value = {
            "title": "Route Album",
            "year": "2024",
            "type": "Album",
            "artists": [{"name": "Route Artist"}],
            "tracks": [{"title": "Track"}],
            "thumbnails": [{"url": "https://large.jpg", "width": 300, "height": 300}],
        }
        mock_yt.return_value = mock_instance

        resp = test_client.get("/search?q=MPREb_route123&type=songs")
        assert resp.status_code == 200
        data = resp.json()
        assert len(data["results"]) == 1
        result = data["results"][0]
        assert result["resultType"] == "album"
        assert result["browseId"] == "MPREb_route123"
        assert result["title"] == "Route Album"
        assert result["available"] is False
        mock_instance.search.assert_not_called()


class TestSearchAvailability:
    def _add_available(self, artist, album, browse_id=None):
        from db.engine import get_session
        from db.models import AvailableAlbum

        with get_session() as session:
            session.add(AvailableAlbum(artist=artist, album=album, browse_id=browse_id))
            session.commit()

    def test_all_results_get_available_flag(self, test_client, mocker):
        from zimmporter.core import Zimmporter

        mock_results = [
            {
                "resultType": "album",
                "browseId": "MPREb_abc",
                "title": "Album One",
                "artist": ["Artist"],
                "thumbnail": "https://x.jpg",
            },
            {
                "resultType": "album",
                "browseId": "MPREb_def",
                "title": "Album Two",
                "artist": ["Artist"],
                "thumbnail": "https://x.jpg",
            },
        ]
        mocker.patch.object(Zimmporter, "search", return_value=mock_results)

        resp = test_client.get("/search?q=test")
        data = resp.json()
        assert all("available" in r for r in data["results"])
        assert all(r["available"] is False for r in data["results"])

    def test_matches_by_browse_id(self, test_client, mocker):
        from zimmporter.core import Zimmporter

        self._add_available("Test Artist", "Test Album", browse_id="MPREb_abc123")

        mock_results = [
            {
                "resultType": "album",
                "browseId": "MPREb_abc123",
                "title": "Test Album",
                "artist": ["Test Artist"],
                "thumbnail": "https://x.jpg",
            },
            {
                "resultType": "album",
                "browseId": "MPREb_zzz999",
                "title": "Other Album",
                "artist": ["Other Artist"],
                "thumbnail": "https://x.jpg",
            },
        ]
        mocker.patch.object(Zimmporter, "search", return_value=mock_results)

        resp = test_client.get("/search?q=test")
        data = resp.json()
        by_id = {r["browseId"]: r for r in data["results"]}
        assert by_id["MPREb_abc123"]["available"] is True
        assert by_id["MPREb_zzz999"]["available"] is False

    def test_matches_by_normalized_name(self, test_client, mocker):
        from zimmporter.core import Zimmporter

        self._add_available("Test Artist", "Test Album")

        mock_results = [
            {
                "resultType": "album",
                "browseId": "MPREb_new",
                "title": "  test  album ",
                "artist": ["TEST artist"],
                "thumbnail": "https://x.jpg",
            }
        ]
        mocker.patch.object(Zimmporter, "search", return_value=mock_results)

        resp = test_client.get("/search?q=test")
        data = resp.json()
        assert data["results"][0]["available"] is True

    def test_matches_playlist_by_title(self, test_client, mocker):
        from zimmporter.core import Zimmporter

        self._add_available("playlists", "Test Playlist")

        mock_results = [
            {
                "resultType": "featured_playlists",
                "browseId": "VLfeat_1",
                "title": "Test Playlist",
                "author": "YT Music",
                "thumbnail": "https://x.jpg",
            }
        ]
        mocker.patch.object(Zimmporter, "search", return_value=mock_results)

        resp = test_client.get("/search?q=test")
        data = resp.json()
        assert data["results"][0]["available"] is True

    def _add_song(self, artist, title):
        from db.engine import get_session
        from db.models import Job, Song

        with get_session() as session:
            job = Job(job_type="single", browse_id="vid_test", status="success", message="done")
            session.add(job)
            session.flush()
            session.add(Song(job_id=job.id, title=title, artist=artist, album="Singles", status="success"))
            session.commit()

    def test_matches_song_by_artist_and_title(self, test_client, mocker):
        from zimmporter.core import Zimmporter

        self._add_song("Song Artist", "Test Song")

        mock_results = [
            {
                "resultType": "song",
                "videoId": "vid_song_001",
                "title": "Test Song",
                "artist": ["Song Artist"],
                "album": "Test Album",
                "thumbnail": "https://x.jpg",
            },
            {
                "resultType": "song",
                "videoId": "vid_other",
                "title": "Other Song",
                "artist": ["Song Artist"],
                "thumbnail": "https://x.jpg",
            },
        ]
        mocker.patch.object(Zimmporter, "search", return_value=mock_results)

        resp = test_client.get("/search?q=test&type=songs")
        data = resp.json()
        by_id = {r["videoId"]: r for r in data["results"]}
        assert by_id["vid_song_001"]["available"] is True
        assert by_id["vid_other"]["available"] is False
