"""
分析の失敗理由の分類のテスト（issue #33）

- audio/separator.py：読み込めないファイル → invalid_format
- audio/analyzer.py：声が無い → no_voice
- tasks.py：例外から理由を決めて Redis に記録する
"""

import logging
import pickle
import subprocess
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from celery.exceptions import SoftTimeLimitExceeded

from audio.analyzer import AudioAnalyzer
from audio.errors import INTERNAL, INVALID_FORMAT, NO_VOICE, TIMEOUT, AnalysisError
from audio.separator import _to_wav
from task_failures import get_failure_reason


# ── audio/errors.py ───────────────────────────────────────────────────────────

def test_analysis_error_survives_pickle():
    """Celery は失敗したタスクの例外を pickle で作り直せるか試す。作り直せないと UnpickleableExceptionWrapper に包まれる"""
    restored = pickle.loads(pickle.dumps(AnalysisError(NO_VOICE, "no voiced frames")))

    assert isinstance(restored, AnalysisError)
    assert restored.reason == NO_VOICE
    assert str(restored) == "no_voice: no voiced frames"


# ── audio/separator.py ────────────────────────────────────────────────────────

def test_to_wav_raises_invalid_format_when_ffmpeg_fails(tmp_path):
    audio_path = tmp_path / "broken.m4a"
    audio_path.write_bytes(b"not audio")

    with patch(
        "audio.separator.subprocess.run",
        side_effect=subprocess.CalledProcessError(1, "ffmpeg"),
    ):
        with pytest.raises(AnalysisError) as exc_info:
            _to_wav(str(audio_path))

    assert exc_info.value.reason == INVALID_FORMAT


def test_to_wav_raises_invalid_format_when_ffmpeg_times_out(tmp_path):
    """ffmpeg が固まったら打ち切り、時間切れ（timeout）ではなく読み込めない（invalid_format）として扱う"""
    audio_path = tmp_path / "broken.m4a"
    audio_path.write_bytes(b"not audio")

    with patch(
        "audio.separator.subprocess.run",
        side_effect=subprocess.TimeoutExpired("ffmpeg", 120),
    ) as mock_run:
        with pytest.raises(AnalysisError) as exc_info:
            _to_wav(str(audio_path))

    assert exc_info.value.reason == INVALID_FORMAT
    assert mock_run.call_args.kwargs["timeout"] == 120
    assert not (tmp_path / "broken.m4a.wav").exists()


# ── audio/analyzer.py ─────────────────────────────────────────────────────────

def _analyzer_with_pitch(confidence: list[float]) -> AudioAnalyzer:
    """Demucs のモデルを読み込まずに AudioAnalyzer を作り、ピッチ検出の結果だけ差し替える"""
    analyzer = object.__new__(AudioAnalyzer)
    analyzer.separator = MagicMock()
    analyzer.separator.separate.return_value = {
        "vocals": np.zeros((2, 100)),
        "sample_rate": 44100,
    }
    analyzer.pitch_detector = MagicMock()
    analyzer.pitch_detector.detect.return_value = {
        "times": [i * 0.01 for i in range(len(confidence))],
        "frequencies": [440.0] * len(confidence),
        "confidence": confidence,
    }
    analyzer.technique_detector = MagicMock()
    return analyzer


def test_analyze_raises_no_voice_when_no_confident_frames():
    analyzer = _analyzer_with_pitch([0.1, 0.2, 0.5])  # 0.5 ちょうどは「声がある」に入れない

    with pytest.raises(AnalysisError) as exc_info:
        analyzer.analyze("dummy.wav")

    assert exc_info.value.reason == NO_VOICE
    analyzer.technique_detector.detect_all.assert_not_called()  # 技法検出まで進まない


def test_analyze_raises_no_voice_when_pitch_is_empty():
    analyzer = _analyzer_with_pitch([])

    with pytest.raises(AnalysisError) as exc_info:
        analyzer.analyze("dummy.wav")

    assert exc_info.value.reason == NO_VOICE


def test_analyze_raises_too_few_notes_when_pitch_cannot_be_measured():
    """声はあるが、ピッチの点を出せるほど測れる部分が無いときは失敗にする（issue #21）"""
    from audio.errors import TOO_FEW_NOTES  # 修正後に足す失敗理由

    analyzer = _analyzer_with_pitch([0.9] * 50)
    analyzer.pitch_detector.calculate_accuracy.return_value = None

    with pytest.raises(AnalysisError) as exc_info:
        analyzer.analyze("dummy.wav")

    assert exc_info.value.reason == TOO_FEW_NOTES


# ── tasks.py ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "error, expected_reason",
    [
        (AnalysisError(NO_VOICE, "no voiced frames"), NO_VOICE),
        (AnalysisError(INVALID_FORMAT, "ffmpeg failed"), INVALID_FORMAT),
        (SoftTimeLimitExceeded(), TIMEOUT),
        (RuntimeError("unexpected"), INTERNAL),
    ],
)
def test_task_saves_failure_reason(fake_redis, tmp_path, error, expected_reason):
    from tasks import analyze_audio_task

    audio_path = tmp_path / "test.wav"
    audio_path.write_bytes(b"dummy")

    with patch("tasks._get_analyzer") as mock_get_analyzer, patch("tasks.SessionLocal"):
        mock_get_analyzer.return_value.analyze.side_effect = error
        # apply: worker を使わずにその場で実行する。task_id を渡すと self.request.id に入る
        result = analyze_audio_task.apply(
            args=(str(audio_path), "", "", 1), task_id="failed-task-id",
        )

    assert result.failed()
    assert get_failure_reason("failed-task-id") == expected_reason


def test_task_treats_timeout_while_loading_model_as_internal(fake_redis, tmp_path, caplog):
    """モデルの読み込み（ダウンロード）中の時間切れは、録音のせいではないので internal にする"""
    from tasks import analyze_audio_task

    audio_path = tmp_path / "test.wav"
    audio_path.write_bytes(b"dummy")

    # _audio_analyzer を None にして「初回の読み込み」を起こす
    with patch("tasks._audio_analyzer", None), \
            patch("tasks.AudioAnalyzer", side_effect=SoftTimeLimitExceeded()), \
            patch("tasks.SessionLocal"), \
            caplog.at_level(logging.INFO):
        result = analyze_audio_task.apply(
            args=(str(audio_path), "", "", 1), task_id="load-timeout-task-id",
        )

    assert result.failed()
    assert get_failure_reason("load-timeout-task-id") == INTERNAL
    assert "Stage failed: stage=load_model" in caplog.text
