from signal_detector import SignalDetector


def test_is_new_signal():
    sd = SignalDetector()
    sd.last_detected_signal = {'signal_type': 'BUY', 'position': {'x': 0, 'y': 0, 'width': 10, 'height': 10}}
    new_same = {'signal_type': 'BUY', 'position': {'x': 0, 'y': 0, 'width': 10, 'height': 10}}
    assert not sd.is_new_signal(new_same)

    new_diff = {'signal_type': 'SELL', 'position': {'x': 0, 'y': 0, 'width': 10, 'height': 10}}
    assert sd.is_new_signal(new_diff)
