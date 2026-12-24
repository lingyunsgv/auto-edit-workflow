"""无需媒体文件、模型或网络的剪辑规则测试。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import edit


class Rules(unittest.TestCase):
    def setUp(self):
        self.item = dict(seconds=10, margin=.25, silence=[[1, 3], [5, 7]],
                         protect=[[5.5, 6]], remove=[[8, 9]])

    def test_silence_and_protection(self):
        self.assertEqual(edit.decide(self.item), [[0, 1.25], [2.75, 8], [9, 10]])

    def test_merge(self):
        self.assertEqual(edit.intervals([[3, 4], [1, 3.5], [4, 5]], 6), [[1, 5]])

    def test_protection_conflict(self):
        with self.assertRaises(ValueError):
            edit.decide(dict(self.item, remove=[[4, 7]]))

    def test_whole_file_removed(self):
        with self.assertRaises(ValueError):
            edit.decide(dict(self.item, remove=[[0, 10]], protect=[]))

    def test_invalid_range(self):
        for pair in [[1, 1], [-1, 1], [1, 12]]:
            with self.assertRaises(ValueError):
                edit.intervals([pair], 10)

    def test_frame_rate(self):
        graph, fps = edit.canvas(dict(size=[1280, 720], fps="30000/1001"))
        self.assertIn("30000/1001", graph)
        self.assertGreater(fps, 29)
        with self.assertRaises(ValueError):
            edit.canvas(dict(size=[721, 1280], fps=30))

    def test_captions(self):
        self.assertEqual(edit.timestamp(59.9999), "00:01:00,000")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.srt"
            path.write_text("1\n00:00:00,100 --> 00:00:01,500\n准备材料\n", encoding="utf-8")
            edit.check_srt(path, 2)
            with self.assertRaises(ValueError):
                edit.check_srt(path, 1)
            with path.open("a", encoding="utf-8") as f:
                f.write("\n2\n00:00:01,200 --> 00:00:02,000\n操作\n")
            with self.assertRaises(ValueError):
                edit.check_srt(path, 3)


if __name__ == "__main__":
    unittest.main()
