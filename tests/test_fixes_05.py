"""Fixes from the review of pull request 9 (task 05, the whole-video build).

(a) Resuming after the theme was changed and approved again uses the new theme's models, version
    and shot list, including shots it added; finished shots are kept.
(b) When a shot's model is gone, the build still moves on to "needs_retry".
(c) In the export, music longer than the video is cut even when a clip's length can't be read.
(d) The end card is END_CARD_SECONDS long (no fixed 2.5 in the export).
(e) build_id is set only by the build, never read from a request; end_card takes only true or false.
"""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from studio import media, projects
from studio.projects import ProjectError
from tests.test_build import HAVE_FFMPEG, Base


class ResumeWithANewThemeTests(Base):
    def test_resume_takes_the_new_models_version_and_added_shots(self):
        s = self.studio
        pid = self.approved_theme()
        s.start_build(pid)
        self.idle(pid)
        # Let one shot finish under the first theme, then change the theme.
        for _ in range(50):
            p = s.projects.get(pid)
            if any(x["state"] == "done" and not x["kept"] for x in p["build"]["shots"]):
                break
            self.assertTrue(s.process_next())
            self.idle(pid)
        p = s.projects.get(pid)
        finished = {x["shot_id"]: x["video_id"] for x in p["build"]["shots"] if x["state"] == "done" and not x["kept"]}
        self.assertTrue(finished)
        shots = list(p["theme"]["shots"]) + [{"description": "A gull lands on the railing", "camera": "static"},
                                             {"description": "The lamp turns at dusk", "camera": "slow orbit"}]
        s.update_theme(pid, {"image_model": "realvis_xl", "video_model": "ltxv_2b", "shots": shots})
        s.process_next()       # a finished job ticks the build: it sees the theme isn't approved
        self.idle(pid)
        p = s.projects.get(pid)
        self.assertEqual((p["build"]["status"], p["build"]["pause_reason"]), ("paused", "theme"))
        p = s.approve_theme(pid)
        version = p["theme"]["approved"]["version"]
        self.assertEqual(len(p["shots"]), 6, "the theme added two shots")
        p = s.resume_build(pid)
        b = p["build"]
        self.assertEqual((b["image_model"], b["video_model"], b["theme_version"]), ("realvis_xl", "ltxv_2b", version))
        self.assertEqual(b["shot_count"], 6, "the added shots are part of the build")
        p = self.run_build(pid)
        b = p["build"]
        self.assertEqual(b["status"], "done", b["message"])
        self.assertEqual(len(self.export.calls[-1]["clips"]), 6)
        by_id = {sh["id"]: sh for sh in p["shots"]}
        for sid, vid in finished.items():
            self.assertEqual(by_id[sid]["chosen_video_id"], vid, "a finished shot is kept")
        for x in b["shots"]:
            if x["kept"] or x["shot_id"] in finished:
                continue
            sh = by_id[x["shot_id"]]
            img = next(c for c in sh["images"] if c["id"] == sh["chosen_image_id"])
            clip = next(c for c in sh["videos"] if c["id"] == sh["chosen_video_id"])
            self.assertEqual((img["model_id"], clip["model_id"]), ("realvis_xl", "ltxv_2b"),
                             f"shot {x['index'] + 1} uses the new theme's models")

    def test_an_answer_for_a_shot_restarted_since_is_dropped(self):
        s = self.studio
        pid = self.approved_theme()
        s.start_build(pid)
        self.idle(pid)
        s.pause_build(pid)

        def fn(p):
            st = next(x for x in p["build"]["shots"].values() if not x.get("kept"))
            st.update(state="image_prompts", gen=1)
            self.assertIsNone(s._build_live(p, p["build"]["id"], next(k for k, v in p["build"]["shots"].items()
                                                                      if v is st), "image_prompts", 0)[1])
        s.projects.mutate(pid, fn)


class MissingModelTests(Base):
    def test_a_missing_model_ends_in_needs_retry(self):
        s = self.studio
        pid = self.approved_theme()
        real_get = s.registry.get
        with mock.patch.object(s.registry, "get", lambda mid: None if mid == "juggernaut_xl" else real_get(mid)):
            s._build_models = lambda p: (real_get("juggernaut_xl"), real_get("ltxv_2b_distilled"))
            s.start_build(pid)
            p = self.run_build(pid)
        b = p["build"]
        self.assertEqual(b["status"], "needs_retry", b["message"])
        self.assertEqual(b["counts"]["failed"], 3)
        self.assertIn("no longer known", next(x for x in b["shots"] if x["state"] == "failed")["error"])


class ExportFixTests(unittest.TestCase):
    def cmds(self, end_card=None, lengths=None):
        seen = []

        def run(cmd, **kw):
            seen.append(cmd)
            if "-i" in cmd and cmd[-1].endswith(".mp4") is False:
                pass
            return subprocess.CompletedProcess(cmd, 0, b"", b"  Duration: 00:00:06.50, start: 0.0\n")
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp, "a.gif")
            clip.write_bytes(b"x")
            song = Path(tmp, "m.mp3")
            song.write_bytes(b"x")
            with mock.patch.object(media, "which", lambda c: "/usr/bin/" + c), \
                    mock.patch.object(media.subprocess, "run", run), \
                    mock.patch.object(media, "duration_seconds", lambda path: (lengths or {}).get(path.suffix)):
                media.export_ad([clip, clip], Path(tmp, "o.mp4"), 1280, 720, end_card, song)
        return seen

    def test_unknown_clip_length_still_cuts_long_music(self):
        cmds = self.cmds(lengths={})          # nothing can be read by ffprobe
        joins = [c for c in cmds if "-filter_complex" in c]
        self.assertEqual(len(joins), 2, "the video is joined first, then the music is fitted to it")
        first, second = joins
        self.assertNotIn("[outa]", first)
        graph = second[second.index("-filter_complex") + 1]
        self.assertIn("apad=whole_dur=6.500,atrim=duration=6.500[outa]", graph)
        self.assertEqual(second[second.index("-t") + 1], "6.500", "music longer than the video is cut")
        self.assertTrue(second[-1].endswith("o.mp4"))

    def test_the_joined_file_length_from_ffprobe_is_used_first(self):
        cmds = self.cmds(lengths={".mp4": 7.25})
        second = [c for c in cmds if "-filter_complex" in c][-1]
        self.assertEqual(second[second.index("-t") + 1], "7.250")

    def test_end_card_uses_the_constant(self):
        with mock.patch.object(media, "END_CARD_SECONDS", 4.0):
            cmds = self.cmds(end_card={"headline": "Hi"}, lengths={".gif": 3.0})
        cmd = next(c for c in cmds if "-filter_complex" in c)   # (the first asks ffmpeg for its filters)
        lavfi = cmd.index("lavfi")
        self.assertEqual(cmd[lavfi + 2], "4", "the end card's length comes from END_CARD_SECONDS")
        self.assertEqual(cmd[cmd.index("-t", lavfi + 3) + 1], "10.000", "3 + 3 + the 4 s end card")
        self.assertEqual(media.END_CARD_SECONDS, projects.END_CARD_SECONDS)

    @unittest.skipUnless(HAVE_FFMPEG, "ffmpeg is not installed")
    def test_real_export_cuts_long_music_when_clip_lengths_are_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            clips = []
            for i in range(2):
                c = Path(tmp, f"c{i}.gif")
                c.write_bytes(media.placeholder_gif(160, 90, i))
                clips.append(c)
            song = Path(tmp, "long.m4a")
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
                            "-c:a", "aac", str(song)], check=True, timeout=60)
            out = Path(tmp, "o.mp4")
            real = media.duration_seconds
            with mock.patch.object(media, "duration_seconds",
                                   lambda path: None if path.suffix == ".gif" else real(path)):
                media.export_ad(clips, out, 320, 180, None, song)
            self.assertLess(real(out), 8.0, "the 20 s song is cut to the video")
            self.assertEqual(sorted(x.name for x in Path(tmp).iterdir()), ["c0.gif", "c1.gif", "long.m4a", "o.mp4"],
                             "the temporary video-only file is removed")


class RequestFieldTests(Base):
    def test_build_id_in_an_export_request_is_ignored(self):
        s = self.studio
        pid = self.approved_theme()
        s.start_build(pid)
        p = self.run_build(pid)
        bid = p["build"]["id"]
        p = s.export(pid, {"build_id": bid})
        self.assertIsNone(p["exports"][-1]["build_id"], "only the build sets build_id")

    def test_end_card_must_be_true_or_false(self):
        s = self.studio
        pid = self.approved_theme()
        for bad in ("false", "yes", 1, 0, None, []):
            with self.assertRaises(ProjectError, msg=repr(bad)):
                s.build_plan(pid, {"end_card": bad})
            with self.assertRaises(ProjectError, msg=repr(bad)):
                s.start_build(pid, {"end_card": bad})
            with self.assertRaises(ProjectError, msg=repr(bad)):
                s.export(pid, {"end_card": bad})
        self.assertIs(s.build_plan(pid, {"end_card": True})["end_card"], True)
        self.assertIs(s.build_plan(pid, {"end_card": False})["end_card"], False)
        self.assertIsNone(s.projects.get(pid).get("build"), "nothing was started by a refused request")


if __name__ == "__main__":
    unittest.main()
