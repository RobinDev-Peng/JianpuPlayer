import os
import sys
import tempfile
import unittest
import wave

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import jianpu  # noqa: E402

EXAMPLES = os.path.join(os.path.dirname(__file__), "..", "examples")


class ParseTest(unittest.TestCase):
    def test_pitches_in_c(self):
        s = jianpu.parse("1 2 3 4 5 6 7 1'")
        self.assertEqual([n.midi for n in s.notes], [60, 62, 64, 65, 67, 69, 71, 72])

    def test_key_and_octaves(self):
        s = jianpu.parse("调: D\n1 1' 1'' 5, 5,,")
        self.assertEqual([n.midi for n in s.notes], [62, 74, 86, 57, 45])
        self.assertEqual(jianpu.parse("1=bB\n1").notes[0].midi, 70)
        self.assertEqual(jianpu.parse("key: F#\n1").notes[0].midi, 66)

    def test_accidentals(self):
        s = jianpu.parse("#4 b7 #1'")
        self.assertEqual([n.midi for n in s.notes], [66, 70, 73])

    def test_durations(self):
        s = jianpu.parse("1 - - 2_ 3__ 4. 5_. 0 6__2__")
        self.assertEqual([n.beats for n in s.notes], [3, 0.5, 0.25, 1.5, 0.75, 1, 0.25, 0.25])
        self.assertIsNone(s.notes[5].midi)

    def test_headers(self):
        s = jianpu.parse("标题：测试\n速度: 140\n拍号: 3/4\n音色: Chip\n音量: 0.5\n1")
        self.assertEqual((s.title, s.bpm, s.beats_per_bar, s.timbre, s.volume),
                         ("测试", 140, 3, "chip", 0.5))

    def test_comments(self):
        s = jianpu.parse("# 注释行\n1 2 // 行尾注释\n#4")
        self.assertEqual(len(s.notes), 3)

    def test_bar_warning(self):
        s = jianpu.parse("4/4\n1 2 3 4 | 5 6 7 | 1 2 3 4 |")
        self.assertEqual(len(s.warnings), 1)
        self.assertIn("第 2 小节", s.warnings[0])

    def test_pickup_bar_not_warned(self):
        s = jianpu.parse("3/4\n5_. 5__ | 6 5 1' | 7 - - |")
        self.assertEqual(s.warnings, [])

    def test_key_override(self):
        s = jianpu.parse("调: C\n1", key_override="G")
        self.assertEqual(s.notes[0].midi, 67)

    def test_errors(self):
        for bad in ("1 8 2", "- 1", "调: H\n1", "速度: 快\n1", "foo: 1\n1", "", "1._"):
            with self.subTest(bad=bad), self.assertRaises(jianpu.JianpuError):
                jianpu.parse(bad)

    def test_error_reports_line(self):
        with self.assertRaisesRegex(jianpu.JianpuError, "第 2 行"):
            jianpu.parse("1 2\n3 x")

    def test_examples_parse_cleanly(self):
        for name in os.listdir(EXAMPLES):
            with self.subTest(name=name):
                with open(os.path.join(EXAMPLES, name), encoding="utf-8") as f:
                    s = jianpu.parse(f.read())
                self.assertEqual(s.warnings, [])


class MultiTrackTest(unittest.TestCase):
    def test_interleaved_tracks(self):
        s = jianpu.parse("[上] 1 2 | 3 4 |\n[下 八度=-1 音色=organ 音量=0.5] 1 - | 5, - |\n[上] 5 5 |")
        self.assertEqual([t.name for t in s.tracks], ["上", "下"])
        up, low = s.tracks
        self.assertEqual([n.midi for n in up.notes], [60, 62, 64, 65, 67, 67])
        self.assertEqual([n.midi for n in low.notes], [48, 43])
        self.assertEqual((low.timbre, low.volume, low.octave), ("organ", 0.5, -1))
        self.assertEqual(s.track_timbre(up), "piano")

    def test_block_style_and_default_track(self):
        s = jianpu.parse("1 2 3\n[伴奏]\n1\n2 3")
        self.assertEqual([t.name for t in s.tracks], ["旋律", "伴奏"])
        self.assertEqual(len(s.tracks[1].notes), 3)
        self.assertEqual(s.tracks[1].notes[0].line, 3)

    def test_col_after_track_label(self):
        with self.assertRaisesRegex(jianpu.JianpuError, "第 8 列"):
            jianpu.parse("[右手] 1 x")
        self.assertEqual(jianpu.parse("[右手]  5").notes[0].col, 7)

    def test_length_mismatch_warns(self):
        s = jianpu.parse("[a] 1 2 3 4\n[b] 1 2")
        self.assertEqual(s.total_beats, 4)
        self.assertTrue(any("少 2 拍" in w for w in s.warnings))

    def test_bar_check_per_track(self):
        s = jianpu.parse("2/4\n[a] 1 2 | 3 4 |\n[b] 1 2 | 3 |")
        self.assertEqual(len([w for w in s.warnings if "小节" in w]), 1)
        self.assertIn("声部「b」", s.warnings[0])

    def test_track_errors(self):
        for bad in ("[] 1", "[x 颜色=红] 1", "[x 音量=大] 1", "[x 音色=guitar] 1", "[x 八度=5] 1", "[x]"):
            with self.subTest(bad=bad), self.assertRaises(jianpu.JianpuError):
                jianpu.parse(bad)

    def test_mute_solo_and_timbre_override(self):
        text = "[a 音色=organ] 1\n[b] 5"
        s = jianpu.build_score(text, mute=["a"])
        self.assertEqual([t.muted for t in s.tracks], [True, False])
        s = jianpu.build_score(text, solo=["a"])
        self.assertEqual([t.muted for t in s.tracks], [False, True])
        s = jianpu.build_score(text, timbre="sine")
        self.assertEqual({s.track_timbre(t) for t in s.tracks}, {"sine"})
        with self.assertRaisesRegex(jianpu.JianpuError, "没有名为"):
            jianpu.build_score(text, mute=["c"])

    def test_mix_aligns_and_mutes(self):
        text = "速度: 60\n[a] 1 -\n[b] 0 5"
        rate = 8000
        score = jianpu.build_score(text)
        both = jianpu.synthesize(score, rate)
        self.assertEqual(len(both), 2 * rate + int(jianpu.tail_seconds(score) * rate))
        first_half = both[100:rate - 400]
        self.assertTrue(any(first_half))
        only_b = jianpu.synthesize(jianpu.build_score(text, mute=["a"]), rate)
        self.assertFalse(any(only_b[:rate]))       # b 第一拍是休止
        self.assertTrue(any(only_b[rate:2 * rate]))
        self.assertLessEqual(max(map(abs, both)), 32767)


class BlockTest(unittest.TestCase):
    def test_two_voices_fit_two_lanes(self):
        lay = jianpu.block_layout(jianpu.parse("[a] 1_ 2_ 3 0\n[b] 5 - "))
        self.assertEqual(lay.length_cells, 6)
        self.assertEqual(len(lay.blocks), 4)          # 休止不放方块
        self.assertEqual(lay.problems, [])
        self.assertEqual({b.lane for b in lay.blocks if b.track == 1}, {1})

    def test_sixteenths_zigzag_and_conflict(self):
        ok = jianpu.block_layout(jianpu.parse("1__2__3__4__"))
        self.assertEqual([b.lane for b in ok.blocks], [0, 1, 0, 1])
        self.assertEqual([b.start for b in ok.blocks], [0, 1, 2, 3])
        bad = jianpu.block_layout(jianpu.parse("[a] 1__2__3__4__\n[b] 5"))
        self.assertEqual(len(bad.problems), 1)
        self.assertIn("路宽只有 2", bad.problems[0].problem)
        self.assertEqual(jianpu.block_layout(jianpu.parse("[a] 1__2__\n[b] 5"), lanes=3).problems, [])

    def test_counts_by_pitch(self):
        sc = jianpu.parse("[a] 1_ 1'_ 1__1__ 0 5\n[b 八度=-1] 1' 1' 0 0")
        counts = jianpu.block_counts(sc, jianpu.block_layout(sc, merge=False))
        self.assertEqual([(c["label"], c["pitch"], c["count"]) for c in counts],
                         [("1", "C4", 5), ("5", "G4", 1), ("1'", "C5", 1)])
        merged = jianpu.block_counts(sc, jianpu.block_layout(sc))   # 两处同格同音的 C4 合并
        self.assertEqual(merged[0]["count"], 3)

    def test_merge_unison(self):
        sc = jianpu.parse("[a] 1 3__2__ 5\n[b] 1 3 5,")
        lay = jianpu.block_layout(sc)
        self.assertEqual(lay.merged, 2)                 # 1 和 3 同格同音（时值不同也算）；5 和 5, 不同音
        self.assertEqual(len(lay.blocks), 5)
        self.assertEqual(lay.blocks[0].also, [(1, 0)])
        raw = jianpu.block_layout(sc, merge=False)
        self.assertEqual((raw.merged, len(raw.blocks)), (0, 7))
        # 合并后原本放不下的也可能放得下
        sc2 = jianpu.parse("[a] 1__2__\n[b] 1")
        self.assertEqual(len(jianpu.block_layout(sc2, merge=False).problems), 1)
        self.assertEqual(jianpu.block_layout(sc2).problems, [])

    def test_off_grid(self):
        lay = jianpu.block_layout(jianpu.parse("1___ 2"))
        self.assertIn("不在半格上", lay.problems[0].problem)

    def test_cli_blocks(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "a.txt")
            with open(src, "w", encoding="utf-8") as f:
                f.write("[a] 1__2__\n[b] 5")
            self.assertEqual(jianpu.main([src, "--blocks"]), 1)
            self.assertEqual(jianpu.main([src, "--blocks", "--lanes", "3"]), 0)


class SynthTest(unittest.TestCase):
    def test_wav_length_and_range(self):
        for timbre in jianpu.TIMBRES:
            with self.subTest(timbre=timbre):
                s = jianpu.parse(f"速度: 120\n音色: {timbre}\n1 0 5' -")
                samples = jianpu.synthesize(s, sample_rate=8000)
                # 4 拍 × 0.5 秒 + 余音和混响的尾巴
                self.assertEqual(len(samples), int(2 * 8000) + int(jianpu.tail_seconds(s) * 8000))
                self.assertTrue(max(abs(x) for x in samples) <= 32767)
                self.assertTrue(any(samples))

    def test_timbre_names_and_reverb(self):
        s = jianpu.parse("音色: 弦乐\n混响: 0\n[v 音色=小提琴] 1\n[p 音色=Pizz] 1")
        self.assertEqual((s.timbre, s.reverb), ("strings", 0.0))
        self.assertEqual([t.timbre for t in s.tracks], ["violin", "pizz"])
        self.assertEqual(jianpu.tail_seconds(s), 0.35)
        self.assertEqual(jianpu.build_score("1", reverb=0.5, timbre="拨弦").timbre, "pizz")
        for bad in ("混响: 2\n1", "音色: guitar\n1"):
            with self.subTest(bad=bad), self.assertRaises(jianpu.JianpuError):
                jianpu.parse(bad)

    def test_dynamics_and_articulation(self):
        s = jianpu.parse("{p} 1 2 {<} 3 3 3 3 {f} 5^ 6! | {ff} 1")
        v = [n.vel for n in s.notes]
        self.assertEqual(v[:2], [0.55, 0.55])
        self.assertEqual(v[2], 0.55)                  # 渐强从 p 开始
        self.assertTrue(v[2] < v[3] < v[4] < v[5] < 1.3)
        self.assertEqual(v[6:], [1.3, 1.3, 1.6])
        self.assertTrue(s.notes[6].accent and s.notes[7].staccato)
        self.assertEqual(s.notes[6].beats, 1.0)       # 记号不影响时值
        self.assertEqual((s.notes[0].mark, s.notes[2].mark, s.notes[6].mark), ("p", "<", "f"))
        open_end = jianpu.parse("1 {>} 2 3")           # 没写终点：减一级
        self.assertAlmostEqual(open_end.notes[2].vel, 1 + (1 / 1.3 - 1) / 2)
        with self.assertRaises(jianpu.JianpuError):
            jianpu.parse("{loud} 1")

    def test_pan(self):
        s = jianpu.parse("[a 声像=-0.5] 1\n[b pan=1] 1")
        self.assertEqual([t.pan for t in s.tracks], [-0.5, 1.0])
        with self.assertRaises(jianpu.JianpuError):
            jianpu.parse("[a 声像=2] 1")

    def test_pan_marks_and_glide(self):
        s = jianpu.parse("[a 声像=0.2] 1 {声像=-0.5} 2 {声像~} 3 3 3 3 {pan=0.5} 5 |")
        p = [n.pan for n in s.notes]
        self.assertEqual(p[:2], [None, -0.5])         # 第一个音用声部的声像
        self.assertEqual(p[2], -0.5)                   # 滑动从当前位置开始
        self.assertTrue(p[2] < p[3] < p[4] < p[5] < 0.5)
        self.assertEqual(p[6], 0.5)
        self.assertEqual(s.notes[1].mark, "↔-0.5")
        for bad in ("{声像=3} 1", "{声像} 1"):
            with self.subTest(bad=bad), self.assertRaises(jianpu.JianpuError):
                jianpu.parse(bad)
        sr = 8000                                       # 同一声部换位置后，声音跟着换边
        st = jianpu.synthesize(jianpu.parse("速度: 120\n{声像=-1} 1 {声像=1} 1"), sr, stereo=True)
        l, r = st[0::2], st[1::2]
        self.assertGreater(max(map(abs, l[:3000])), 4 * max(map(abs, r[:3000])))
        self.assertGreater(max(map(abs, r[4500:7000])), 4 * max(map(abs, l[4500:7000])))

    def test_stereo_pan_and_loop(self):
        sr = 8000
        s = jianpu.parse("速度: 120\n[l 声像=-1] 1 0\n[r 声像=1] 0 5")
        st = jianpu.synthesize(s, sr, stereo=True)
        left, right = st[0::2], st[1::2]
        half = sr // 2
        self.assertGreater(max(map(abs, left[:half])), 1000)    # 第一拍只在左边
        self.assertLess(max(map(abs, right[:half - 50])), max(map(abs, left[:half])) * 0.25)
        self.assertGreater(max(map(abs, right[half + 400:sr])), 1000)  # 第二拍主要在右边
        # 循环版：长度正好两拍，结尾的余音叠回开头
        lp = jianpu.synthesize(s, sr, stereo=True, loop=True)
        self.assertEqual(len(lp), 2 * sr)
        self.assertGreater(max(map(abs, lp[1:400:2])), max(map(abs, st[1:400:2])))  # 右声道开头有上一圈的尾巴
        data = jianpu.wav_bytes(s, sr, loop=True)
        import io, wave
        with wave.open(io.BytesIO(data)) as w:
            self.assertEqual((w.getnchannels(), w.getnframes()), (2, sr))

    def test_note_pitch_and_tail(self):
        sr = 8000
        for timbre in jianpu.TIMBRES:
            with self.subTest(timbre=timbre):
                buf = jianpu.render_note(69, sr // 2, timbre, sr)
                self.assertGreater(len(buf), sr // 2)          # 带一点余音
                seg = buf[sr // 8: sr // 8 + 1200]
                lag = max(range(10, 30), key=lambda L: sum(seg[i] * seg[i + L] for i in range(1000)))
                self.assertAlmostEqual(sr / lag, 440, delta=25)  # A4
                self.assertLess(max(map(abs, buf)), 1.2)

    def test_cli_export(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "a.txt")
            out = os.path.join(d, "a.wav")
            with open(src, "w", encoding="utf-8") as f:
                f.write("1 2 3")
            self.assertEqual(jianpu.main([src, "-o", out]), 0)
            with wave.open(out) as w:
                self.assertEqual(w.getframerate(), jianpu.SAMPLE_RATE)
                self.assertGreater(w.getnframes(), 3 * 0.6 * jianpu.SAMPLE_RATE)


if __name__ == "__main__":
    unittest.main()
