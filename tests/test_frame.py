"""Facecam layout tests (border-found corner cams)."""
import unittest

import numpy as np

from storycut import frame


class CornerCamTests(unittest.TestCase):
    """29 Nov TMG test: streamer looking down at his phone, the face finder saw no face, so
    the boxed bottom-left cam has to be found from its borders."""

    def _frames(self, cam=True):
        rng = np.random.default_rng(3)
        fr = []
        for i in range(16):
            f = np.empty((270, 480, 3), np.uint8)
            f[:] = rng.integers(0, 255, 3)                                # game: changes every sample
            if cam:
                f[170:270, 0:110] = (40, 40, 40)
                f[170, 0:111] = 250                                       # top border
                f[170:270, 110] = 250                                     # side border
                f[200:250, 30:80] = (200 + (i % 3), 140, 110)             # skin, moves a bit
                f[205 + (i % 2):215, 40:70] = (150, 100, 90)
            fr.append(f)
        return np.stack(fr)

    def test_finds_bottom_left_box(self):
        box = frame.corner_cam(self._frames())
        self.assertIsNotNone(box)
        x, y, w, h = box
        self.assertEqual(0, x)
        self.assertLessEqual(abs(y - 171), 3)
        self.assertLessEqual(abs(w - 111), 3)

    def test_no_box_no_cam(self):
        self.assertIsNone(frame.corner_cam(self._frames(cam=False)))


if __name__ == "__main__":
    unittest.main()
