"""
Regression tests for signal de-duplication.

detect_signal() used to set last_detected_signal itself, so the subsequent
is_new_signal() call compared a signal against itself, always returned False,
and trading_bot.py discarded every signal as a duplicate - the chart-monitoring
bot could never place a trade.
"""
import numpy as np
import pytest

from signal_detector import SignalDetector


@pytest.fixture
def detector():
    return SignalDetector(detection_method="IMAGE_RECOGNITION")


def sig(signal_type, position=(0, 0)):
    return {"signal_type": signal_type, "position": position, "confidence": 1.0}


def test_first_signal_is_new(detector):
    assert detector.is_new_signal(sig("BUY")) is True


def test_identical_repeat_is_not_new(detector):
    assert detector.is_new_signal(sig("BUY")) is True
    assert detector.is_new_signal(sig("BUY")) is False
    assert detector.is_new_signal(sig("BUY")) is False


def test_different_signal_type_is_new(detector):
    assert detector.is_new_signal(sig("BUY")) is True
    assert detector.is_new_signal(sig("SELL")) is True
    assert detector.is_new_signal(sig("EXIT")) is True


def test_same_type_different_position_is_new(detector):
    assert detector.is_new_signal(sig("BUY", (10, 10))) is True
    assert detector.is_new_signal(sig("BUY", (99, 99))) is True


def test_repeat_compares_against_last_accepted_not_last_seen(detector):
    """A rejected duplicate must not become the new baseline."""
    assert detector.is_new_signal(sig("BUY", (1, 1))) is True
    assert detector.is_new_signal(sig("BUY", (1, 1))) is False
    # still compared against the accepted BUY(1,1)
    assert detector.is_new_signal(sig("BUY", (1, 1))) is False
    assert detector.is_new_signal(sig("SELL", (1, 1))) is True


def test_detect_signal_does_not_consume_the_signal(detector, tmp_path, monkeypatch):
    """detect_signal() must leave the signal eligible for is_new_signal()."""
    img = tmp_path / "chart.png"
    import cv2

    cv2.imwrite(str(img), np.zeros((20, 20, 3), dtype=np.uint8))

    monkeypatch.setattr(
        SignalDetector, "_detect_custom_signals", lambda self, image: sig("BUY", (5, 5))
    )

    detected = detector.detect_signal(str(img))
    assert detected is not None
    assert detected["signal_type"] == "BUY"
    # The bug: detect_signal set last_detected_signal, so this returned False.
    assert detector.is_new_signal(detected) is True
