"""Deteksi video slide/diam: klasifikasi gerak + QC file sintetis."""
import os
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from video_qc import classify_motion, motion_qc  # noqa: E402


def test_classify_static_and_slideshow_are_slide():
    assert classify_motion([0.0] * 100)["slide"] is True
    diffs = [0.01] * 90 + [40.0] * 3 + [0.02] * 7
    assert classify_motion(diffs)["slide"] is True


def test_classify_slow_normal_video_is_not_slide():
    diffs = [0.3, 0.55, 0.8, 1.4, 0.05, 0.6, 2.0, 0.45] * 15
    out = classify_motion(diffs)
    assert out["slide"] is False, out
    assert classify_motion([])["slide"] is False


def _ffmpeg(args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args],
                   check=True, capture_output=True, timeout=120)


def test_motion_qc_synthetic_files():
    if not shutil.which("ffmpeg"):
        return
    with tempfile.TemporaryDirectory() as tmp:
        still = os.path.join(tmp, "still.mp4")
        _ffmpeg(["-f", "lavfi", "-i", "color=c=red:s=320x180:r=24:d=4",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", still])
        assert motion_qc(still)["slide"] is True

        moving = os.path.join(tmp, "moving.mp4")
        _ffmpeg(["-f", "lavfi", "-i", "testsrc2=s=320x180:r=24:d=4",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", moving])
        out = motion_qc(moving)
        assert out["slide"] is False, out
        assert out["median_mad"] > 0.5, out


if __name__ == "__main__":
    test_classify_static_and_slideshow_are_slide()
    test_classify_slow_normal_video_is_not_slide()
    test_motion_qc_synthetic_files()
    print("OK test_video_slide_qc")
