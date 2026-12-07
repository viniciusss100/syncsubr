import unittest

from app.subtitles import (
    SubtitleError,
    clean_for_alignment,
    cue_count,
    language_priority,
    normalize_language,
    normalize_to_srt,
    shift_srt,
)


class SubtitleTests(unittest.TestCase):
    def test_converts_webvtt_with_bom_and_short_timestamps(self):
        vtt = (
            "\ufeffWEBVTT\n\ncue-a\n00:05.200 --> 00:07.329 align:start\nHello there!\n\n"
            "cue-b\n00:01:10.100 --> 00:01:12.000\nAnother line.\n"
        )
        self.assertEqual(
            normalize_to_srt(vtt),
            "1\n00:00:05,200 --> 00:00:07,329\nHello there!\n\n"
            "2\n00:01:10,100 --> 00:01:12,000\nAnother line.\n\n",
        )

    def test_rejects_html(self):
        with self.assertRaises(SubtitleError):
            normalize_to_srt("<html>blocked</html>")

    def test_converts_ass(self):
        ass = """[Script Info]
ScriptType: v4.00+

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,20,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:02.00,0:00:03.50,Default,,0,0,0,,Hello ASS
"""
        srt = normalize_to_srt(ass)
        self.assertIn("00:00:02,000 --> 00:00:03,500", srt)
        self.assertIn("Hello ASS", srt)

    def test_shift_is_uniform_and_clamps_negative(self):
        srt = (
            "1\n00:00:01,000 --> 00:00:02,500\nHello there\n\n"
            "2\n00:00:03,000 --> 00:00:04,000\nSecond line\n\n"
        )
        shifted = shift_srt(srt, -1500)
        self.assertIn("00:00:00,000 --> 00:00:01,000", shifted)
        self.assertIn("00:00:01,500 --> 00:00:02,500", shifted)
        self.assertEqual(cue_count(shifted), 2)

    def test_shift_positive(self):
        srt = "1\n00:00:01,000 --> 00:00:02,000\nHi\n\n"
        shifted = shift_srt(srt, 2000)
        self.assertIn("00:00:03,000 --> 00:00:04,000", shifted)

    def test_clean_strips_noise_but_keeps_dialogue(self):
        srt = "\n\n".join(
            [
                "1\n00:00:01,000 --> 00:00:03,000\nSynced and corrected by Example",
                "2\n00:00:05,000 --> 00:00:07,000\n[dramatic music]",
                "3\n00:00:09,000 --> 00:00:11,000\nGood morning.",
                "4\n00:00:12,000 --> 00:00:14,000\nHow are you doing today?",
                "5\n00:00:15,000 --> 00:00:17,000\nPretty good, thanks.",
                "6\n00:00:18,000 --> 00:00:20,000\nLet us get started.",
                "7\n00:00:21,000 --> 00:00:23,000\nSounds like a plan.",
            ]
        ) + "\n\n"
        cleaned = clean_for_alignment(srt)
        self.assertNotIn("Synced and corrected", cleaned)
        self.assertNotIn("[dramatic music]", cleaned)
        self.assertIn("Good morning.", cleaned)
        self.assertIn("Sounds like a plan.", cleaned)

    def test_clean_falls_back_when_most_cues_are_noise(self):
        srt = "\n\n".join(
            [
                "1\n00:00:01,000 --> 00:00:02,000\n[sighs]",
                "2\n00:00:03,000 --> 00:00:04,000\n[music]",
                "3\n00:00:05,000 --> 00:00:06,000\n(applause)",
                "4\n00:00:07,000 --> 00:00:08,000\n[wind blowing]",
                "5\n00:00:09,000 --> 00:00:10,000\nHello.",
            ]
        ) + "\n\n"
        self.assertEqual(clean_for_alignment(srt), srt)

    def test_language_aliases_and_priority(self):
        self.assertEqual(normalize_language("pob"), "pt-br")
        self.assertEqual(normalize_language("POR"), "pt")
        preferred = ["pt-BR", "en"]
        self.assertEqual(language_priority("pob", preferred), 0)
        self.assertEqual(language_priority("eng", preferred), 1)
        self.assertGreater(language_priority("deu", preferred), 1)


if __name__ == "__main__":
    unittest.main()
