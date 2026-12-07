import unittest

from app.tokens import decode_payload, encode_payload


class TokenTests(unittest.TestCase):
    def test_roundtrip(self):
        payload = {
            "u": "https://subs.example.com/a.srt",
            "k": "abc123",
            "t": "movie",
            "i": "tt1",
            "f": "Movie.mkv",
            "s": 123,
            "h": "deadbeef",
            "l": "pob",
            "n": "OpenSubtitles v3",
            "b": "file.srt",
        }
        token = encode_payload(payload, "secret")
        self.assertEqual(decode_payload(token, "secret"), payload)

    def test_wrong_secret_is_rejected(self):
        token = encode_payload({"u": "https://x/y.srt", "k": "k"}, "secret")
        self.assertIsNone(decode_payload(token, "other"))

    def test_tampering_is_rejected(self):
        token = encode_payload({"u": "https://x/y.srt", "k": "k"}, "secret")
        body, _, sig = token.rpartition(".")
        self.assertIsNone(decode_payload(body + "x." + sig, "secret"))

    def test_garbage_is_rejected(self):
        self.assertIsNone(decode_payload("", "secret"))
        self.assertIsNone(decode_payload("no-dot", "secret"))
        self.assertIsNone(decode_payload("a.b", "secret"))


if __name__ == "__main__":
    unittest.main()
