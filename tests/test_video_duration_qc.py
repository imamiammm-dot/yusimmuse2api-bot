import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import video_qc


def test_duration_qc_thresholds(monkeypatch=None):
    orig = video_qc.probe_duration
    try:
        video_qc.probe_duration = lambda p: 10.0
        assert video_qc.duration_qc("x.mp4", 30)["too_short"] is True
        video_qc.probe_duration = lambda p: 20.0
        assert video_qc.duration_qc("x.mp4", 30)["too_short"] is True
        video_qc.probe_duration = lambda p: 30.0
        assert video_qc.duration_qc("x.mp4", 30)["too_short"] is False
        video_qc.probe_duration = lambda p: 9.0
        assert video_qc.duration_qc("x.mp4", 10)["too_short"] is False
        video_qc.probe_duration = lambda p: None
        assert video_qc.duration_qc("x.mp4", 30)["too_short"] is False
    finally:
        video_qc.probe_duration = orig


if __name__ == "__main__":
    test_duration_qc_thresholds()
    print("ok")
