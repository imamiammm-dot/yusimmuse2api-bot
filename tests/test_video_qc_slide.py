"""Unit test deteksi slideshow diam & Ken Burns (zoom/pan) di video_qc.py."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import video_qc

# 1. Ken Burns slideshow (zoom/pan pelan: MAD ~0.9 tapi histogram 1s nyaris diam ~0.045)
kb = video_qc.classify_motion([0.9] * 200, [0.045] * 20)
assert kb["slide"] is True and kb["ken_burns"] is True, kb

# 2. Frozen slide (MAD nyaris 0)
fr = video_qc.classify_motion([0.02] * 200, [0.01] * 20)
assert fr["slide"] is True, fr

# 3. Video bergerak nyata (MAD >= 1.6 & histogram 1s >= 0.11)
ok = video_qc.classify_motion([1.85] * 200, [0.12] * 20)
assert ok["slide"] is False and ok["ken_burns"] is False, ok

# 4. Video animasi pelan tapi asli bergerak (histogram berubah nyata)
slow_real = video_qc.classify_motion([0.85] * 200, [0.11] * 20)
assert slow_real["slide"] is False and slow_real["ken_burns"] is False, slow_real

print("PASS: video_qc classify_motion (frozen, Ken Burns, & real motion)")
