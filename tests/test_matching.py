import unittest

from app.upstream import (
    build_addon_resource_url,
    choose_media_stream,
    extras_to_segment,
    normalize_media_name,
    score_stream,
)


def stream(**hints):
    return {
        "url": hints.pop("url", "https://cdn.example.com/files/The.Matrix.1999.1080p.mkv"),
        "filename": hints.pop("filename", ""),
        "video_size": hints.pop("video_size", None),
        "video_hash": hints.pop("video_hash", ""),
        "headers": {},
        "addon": "https://addon.example.com/manifest.json",
    }


class MatchingTests(unittest.TestCase):
    def test_hash_match_wins(self):
        streams = [
            stream(filename="Other.mkv", video_size=1_000, video_hash="aaaa"),
            stream(filename="The.Matrix.1999.1080p.mkv", video_size=2_000, video_hash="deadbeef"),
        ]
        chosen = choose_media_stream(streams, "unknown.mkv", None, "deadbeef")
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["video_hash"], "deadbeef")
        self.assertEqual(chosen["match_kind"], "hash")

    def test_filename_match(self):
        streams = [stream(filename="The.Matrix.1999.1080p.mkv", video_size=2_000_000_000)]
        chosen = choose_media_stream(streams, "The.Matrix.1999.1080p.mkv", 2_000_000_000, "")
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["match_kind"], "filename")

    def test_size_only_match(self):
        streams = [stream(filename="some.release.mkv", video_size=2_000_000_000)]
        chosen = choose_media_stream(streams, "different.name.mkv", 2_000_000_000, "")
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["match_kind"], "size")

    def test_no_signal_does_not_match(self):
        streams = [stream(filename="other.mkv", video_size=1_000)]
        self.assertIsNone(choose_media_stream(streams, "wanted.mkv", 2_000, "abc"))

    def test_unavailable_placeholder_is_rejected(self):
        streams = [stream(filename="Movie.mkv", url="https://cdn.example.com/file-unavailable.mp4")]
        self.assertIsNone(choose_media_stream(streams, "Movie.mkv", None, ""))

    def test_hls_is_penalized(self):
        hls = stream(filename="Movie.mkv", url="https://cdn.example.com/master.m3u8", video_hash="abc")
        regular = stream(filename="Movie.mkv", url="https://cdn.example.com/movie.mkv", video_hash="abc")
        chosen = choose_media_stream([hls, regular], "Movie.mkv", None, "abc")
        self.assertIn("movie.mkv", chosen["url"])

    def test_basename_normalization(self):
        self.assertEqual(
            normalize_media_name("https://cdn.example.com/a/The.Matrix.1999.mkv?token=x"),
            "the.matrix.1999.mkv",
        )


class UrlTests(unittest.TestCase):
    def test_extras_are_encoded_in_stremio_order(self):
        segment = extras_to_segment(
            {
                "filename": "John Wick [2023].mp4",
                "videoSize": "1632335363",
                "videoHash": "9d8c1e6c3d434f50",
            }
        )
        self.assertEqual(
            segment,
            "videoHash=9d8c1e6c3d434f50&videoSize=1632335363&filename=John%20Wick%20%5B2023%5D.mp4",
        )

    def test_resource_url_preserves_addon_query(self):
        url = build_addon_resource_url(
            "https://addon.example.com/manifest.json?key=val",
            "subtitles",
            "series",
            "tt123:1:2",
            {"videoHash": "abc"},
        )
        self.assertEqual(
            url,
            "https://addon.example.com/subtitles/series/tt123%3A1%3A2/videoHash=abc.json?key=val",
        )

    def test_resource_url_without_extras(self):
        self.assertEqual(
            build_addon_resource_url(
                "https://addon.example.com/manifest.json", "stream", "movie", "tt1"
            ),
            "https://addon.example.com/stream/movie/tt1.json",
        )


if __name__ == "__main__":
    unittest.main()
