"""Task 06b: the finished video is made with an ffmpeg that has no ``drawtext`` filter.

Some ffmpeg builds can't write text, so joining the advert with its end card failed. Now the card
is drawn as a picture (studio/lettering.py) and the export says so. Covered with a stand-in ffmpeg
(with and without drawtext), the real ffmpeg when it is installed, the lettering itself, and the
note reaching the finished video.
"""
import json
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import lettering, media
from studio.pipeline import Studio
from studio.projects import new_shot
from tests.test_clip_rounds import offline_data_dir, wait_until

FAKE_FFMPEG = '''
import json, sys
from pathlib import Path
HERE = Path(__file__).resolve().parent
args = sys.argv[1:]
if args == ["-hide_banner", "-filters"]:
    names = ["scale", "pad", "fps", "format", "setsar", "tpad", "trim", "setpts", "concat", "apad", "atrim", "color"]
    if (HERE / "with_drawtext").exists():
        names.append("drawtext")
    print("Filters:\\n  T.. = Timeline support")
    for n in names:
        print(f" TSC {n:<16} V->V       A filter.")
    sys.exit(0)
pngs = []
for i, a in enumerate(args):
    if a == "-i" and args[i + 1].endswith(".png"):
        data = Path(args[i + 1]).read_bytes()
        pngs.append({"path": args[i + 1], "head": data[:8].hex(), "size": len(data)})
with open(HERE / "calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": args, "pngs": pngs}) + "\\n")
Path(args[-1]).write_bytes(b"fake mp4")
'''


class StandInTests(unittest.TestCase):
    def setUp(self):
        media._FILTERS.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.ff = self.dir / "ffmpeg"
        self.ff.write_text(f"#!{sys.executable}\n" + FAKE_FFMPEG)
        self.ff.chmod(self.ff.stat().st_mode | stat.S_IXUSR)
        self.clip = self.dir / "a.mp4"
        self.clip.write_bytes(b"x")

    def tearDown(self):
        media._FILTERS.clear()
        self.tmp.cleanup()

    def export(self, end_card):
        notes = []
        with mock.patch.object(media, "which", lambda c: str(self.ff) if c == "ffmpeg" else None):
            out = media.export_ad([self.clip, self.clip], self.dir / "out.mp4", 1280, 720, end_card, None,
                                  shot_seconds=3.0, notes=notes)
        calls = [json.loads(x) for x in (self.dir / "calls.jsonl").read_text().splitlines()]
        return out, calls[-1], notes

    def test_without_drawtext_the_card_is_drawn_as_a_picture(self):
        self.assertFalse(media.has_filter(str(self.ff), "drawtext"))
        out, call, notes = self.export({"headline": "Fresh Coffee Daily", "cta": "Visit us today", "color": "#224466"})
        self.assertTrue(out.exists(), "the finished video is still made")
        graph = call["argv"][call["argv"].index("-filter_complex") + 1]
        self.assertNotIn("drawtext", graph)
        self.assertIn("concat=n=3", graph, "two clips and the end card")
        self.assertEqual(len(call["pngs"]), 1)
        self.assertEqual(call["pngs"][0]["head"], "89504e470d0a1a0a", "a real PNG was given to ffmpeg")
        i = call["argv"].index(call["pngs"][0]["path"])
        self.assertEqual(call["argv"][i - 7:i], ["-loop", "1", "-framerate", "24", "-t", "2.5", "-i"])
        self.assertFalse(Path(call["pngs"][0]["path"]).exists(), "the picture is removed afterwards")
        self.assertEqual(len(notes), 1)
        self.assertIn("no drawtext filter", notes[0])
        self.assertNotIn("left off", notes[0])

    def test_words_the_font_cant_draw_are_left_off_and_said(self):
        out, call, notes = self.export({"headline": "東京の朝", "cta": "Book now"})
        self.assertTrue(out.exists())
        self.assertIn("the headline had letters that font can't draw, so it was left off", notes[0])

    def test_with_drawtext_nothing_changes(self):
        (self.dir / "with_drawtext").write_text("")
        out, call, notes = self.export({"headline": "Hi", "cta": "Go"})
        graph = call["argv"][call["argv"].index("-filter_complex") + 1]
        self.assertIn("drawtext=", graph)
        self.assertEqual(call["pngs"], [])
        self.assertEqual(notes, [])

    def test_no_end_card_needs_no_drawtext(self):
        out, call, notes = self.export(None)
        self.assertEqual((call["pngs"], notes), ([], []))

    def test_an_ffmpeg_that_cant_be_asked_is_tried_as_before(self):
        self.assertTrue(media.has_filter(str(self.dir / "missing-ffmpeg"), "drawtext"))

    def test_a_filter_list_that_cant_be_read_is_unknown_and_drawtext_is_tried(self):
        # ffmpeg answered, but in a form nothing matched (a new layout, or an error): not "no drawtext".
        for answer in ("Filters:\n  drawtext   V->V   Draw text\n", "Unrecognized option 'filters'.\n"):
            media._FILTERS.clear()
            with mock.patch.object(media.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], 0, answer.encode(), b"")):
                self.assertTrue(media.has_filter(str(self.ff), "drawtext"), answer)
                self.assertTrue(media.has_filter(str(self.ff), "anything"), "unknown: nothing is ruled out")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg is not installed")
class RealFfmpegTests(unittest.TestCase):
    """The installed ffmpeg, with drawtext treated as missing (as on the Mac where it failed)."""

    def test_the_video_is_joined_and_the_card_has_the_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp, "clip.mp4")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=320x180:rate=24:duration=1",
                            "-pix_fmt", "yuv420p", str(clip)], check=True, timeout=120)
            out = Path(tmp, "out.mp4")
            notes = []
            media._FILTERS.clear()
            with mock.patch.object(media, "has_filter", lambda ff, name: name != "drawtext"):
                media.export_ad([clip], out, 640, 360, {"headline": "Made for mornings", "cta": "Shop now",
                                                        "color": "#101820"}, None, shot_seconds=1.0, notes=notes)
            self.assertTrue(out.exists() and out.stat().st_size > 1000)
            self.assertAlmostEqual(media.duration_seconds(out), 3.5, delta=0.3)
            raw = subprocess.run(["ffmpeg", "-v", "error", "-sseof", "-0.5", "-i", str(out), "-frames:v", "1",
                                  "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True,
                                 timeout=120).stdout
            white = sum(1 for i in range(0, len(raw) - 2, 3) if raw[i] > 220 and raw[i + 1] > 220 and raw[i + 2] > 220)
            self.assertGreater(white, 500, "the words are on the end card")
            self.assertTrue(notes)


class LetteringTests(unittest.TestCase):
    def test_what_the_font_can_draw(self):
        self.assertEqual(lettering.drawable("Café – “Now”  50% off!"), 'CAFE - "NOW" 50% OFF!')
        self.assertEqual(lettering.drawable("Crème brûlée…"), "CREME BRULEE...")
        self.assertIsNone(lettering.drawable("Tea 🍵"))
        self.assertIsNone(lettering.drawable("東京"))

    def test_the_card_is_a_png_of_the_video_size_with_the_words_inside(self):
        png, info = lettering.end_card_png(720, 1280, "#0a0a0a", "A very long headline that has to wrap onto "
                                                              "several lines to fit", "Tap to order")
        self.assertEqual(media.image_size(png), (720, 1280))
        self.assertEqual((info["headline"], info["cta"], info["left_off"]), (True, True, []))
        png, info = lettering.end_card_png(1280, 720, "bad colour", "", "Go 🚀")
        self.assertEqual(info["left_off"], ["cta"])
        self.assertEqual(media.image_size(png), (1280, 720))


class ShortenedTests(unittest.TestCase):
    """Words too long for the card even at the smallest size: cut at a word, with "...", and said."""

    def test_too_long_is_shortened_at_a_word_with_dots(self):
        long = " ".join(["COFFEE", "BEANS", "ROASTED"] * 20)
        s, lines, short = lettering._layout(long, 320, 4, 2)
        self.assertTrue(short)
        self.assertEqual(s, 2, "only after the smallest size")
        self.assertEqual(len(lines), 2)
        per_line = int(320 * 0.88) // ((lettering.COLS + 1) * 2)
        self.assertTrue(all(len(x) <= per_line for x in lines), lines)
        self.assertTrue(lines[-1].endswith("..."))
        words = set(long.split())
        for w in " ".join(lines)[:-3].split():
            self.assertIn(w, words, "whole words only")

    def test_one_word_longer_than_a_line_is_cut(self):
        s, lines, short = lettering._layout("A" * 200, 320, 4, 2)
        self.assertTrue(short and lines[-1].endswith("..."))
        self.assertEqual(len(lines), 2)

    def test_what_fits_is_not_shortened(self):
        self.assertFalse(lettering._layout("SHOP NOW", 1280, 6, 2)[2])

    def test_the_export_note_says_so(self):
        _, info = lettering.end_card_png(320, 180, "#102030", "Fresh " * 40, "Go")
        self.assertEqual(info["shortened"], ["headline"])
        with tempfile.TemporaryDirectory() as tmp:
            ff = Path(tmp, "ffmpeg")
            ff.write_text(f"#!{sys.executable}\n" + FAKE_FFMPEG)
            ff.chmod(0o755)
            clip = Path(tmp, "a.mp4")
            clip.write_bytes(b"x")
            notes = []
            media._FILTERS.clear()
            try:
                with mock.patch.object(media, "which", lambda c: str(ff) if c == "ffmpeg" else None):
                    media.export_ad([clip], Path(tmp, "out.mp4"), 320, 180, {"headline": "Fresh " * 40, "cta": "Go"},
                                    None, shot_seconds=1.0, notes=notes)
            finally:
                media._FILTERS.clear()
        self.assertIn('the headline was too long to fit the card, so it was shortened at a word and ends with "..."',
                      notes[0])


class ExportNoteTests(unittest.TestCase):
    def test_the_note_reaches_the_finished_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            offline_data_dir(tmp)
            s = Studio(tmp, start_worker=False)
            try:
                pid = s.projects.create({"brief": {"description": "A coffee advert", "video_type": "advert"}})["id"]
                s.projects.asset_path(pid, "clip.mp4").parent.mkdir(parents=True, exist_ok=True)
                s.projects.asset_path(pid, "clip.mp4").write_bytes(b"x")

                def pick(p):
                    if not p["shots"]:
                        p["shots"].append(new_shot(0, "A cup of coffee"))
                    p["shots"][0]["videos"].append({"id": "c1", "kind": "video", "status": "done", "file": "clip.mp4"})
                    p["shots"][0]["chosen_video_id"] = "c1"
                s.projects.mutate(pid, pick)

                def fake_export(clips, out, w, h, end_card=None, music=None, fps=24, shot_seconds=None, notes=None):
                    notes.append("This Mac's ffmpeg can't write text (it has no drawtext filter), so …")
                    out.write_bytes(b"mp4")
                    return out
                with mock.patch.object(media, "export_ad", fake_export), \
                        mock.patch.object(media, "which", lambda c: "/usr/bin/" + c), \
                        mock.patch.object(media, "duration_seconds", lambda p: 5.0):
                    s.export(pid, {"end_card": True, "headline": "Wake up"})
                    e = wait_until(lambda: (lambda x: x if x["status"] != "rendering" else None)(
                        s.projects.get(pid)["exports"][-1]))
                self.assertEqual(e["status"], "done", e)
                self.assertIn("no drawtext filter", e["note"])
            finally:
                s.stop()


if __name__ == "__main__":
    unittest.main()
