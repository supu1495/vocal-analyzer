"""
ピッチの点（PitchDetector.calculate_accuracy）のテスト（issue #21・#24）

ピッチの点は「1音の中心の高さが、一番近い半音からどれだけずれているか」で決まる。
ビブラートの揺れは、中心が合っていれば減点しない。

Demucs・Crepe は通さず、正解が分かっているピッチ列を作って直接渡す。
判定は点数の絶対値ではなく、順番で書く（2026-12-04 に決定。既存のカラオケ採点に寄せないため）。
"""

import copy

import numpy as np
import pytest

from audio.pitch import PitchDetector

# Crepe の既定のフレーム間隔（10ms）
FRAME_SECONDS = 0.01
# 合成した歌のフレーズの区切り。8音ごとに 100ms 声を止める
NOTES_PER_PHRASE = 8
PHRASE_GAP_FRAMES = 10
# 正確に歌っていても、Crepe の値はフレームごとに少し揺れる。その揺れの大きさ（標準偏差）
FRAME_NOISE_CENTS = 5.0
# 声があるフレーム・無いフレームの信頼度と周波数。無いフレームも Crepe は何かしらの周波数を返すので、それに似せる
VOICED_CONFIDENCE = 0.9
UNVOICED_CONFIDENCE = 0.05
UNVOICED_HZ = 100.0


def _melody(n_notes: int, seed: int) -> np.ndarray:
    """半音単位のメロディ（MIDI ノート番号）。1音ごとに -3〜+3 半音動き、C4〜C5 あたりに収める"""
    rng = np.random.default_rng(seed)
    steps = rng.integers(-3, 4, n_notes)
    return np.clip(60 + np.cumsum(steps), 55, 72)


def _random_offsets(n_notes: int, seed: int) -> np.ndarray:
    """デタラメな歌：1音ごとに、半音から -50〜+50cent の範囲でばらばらにずれる"""
    return np.random.default_rng(seed + 100).uniform(-50.0, 50.0, n_notes)


def _varied_offsets(n_notes: int, seed: int) -> np.ndarray:
    """1音ごとにズレ方が違う歌：1音ごとに、半音から平均 0・標準偏差 30cent でずれる"""
    return np.random.default_rng(seed + 200).normal(0.0, 30.0, n_notes)


def _sing(
    *,
    note_seconds: float = 0.5,
    n_notes: int = 40,
    offset_cents: float = 0.0,
    offsets_per_note: np.ndarray | None = None,
    vibrato: tuple[float, float] | None = None,
    drift_cents: float = 0.0,
    notes_per_phrase: int = NOTES_PER_PHRASE,
    gap_frames: int = PHRASE_GAP_FRAMES,
    seed: int = 0,
) -> dict:
    """合成した歌のピッチ列を、PitchDetector.detect と同じ形で返す

    Args:
        note_seconds: 1音の長さ
        n_notes: 音の数
        offset_cents: 全体のズレ（例：30 なら全部の音が 30cent 高い）
        offsets_per_note: 1音ごとのズレ（cent）
        vibrato: (速さ Hz, 深さ cent)。深さは中心から片側への振れ幅（±深さ）
        drift_cents: 1音の中で、中心が正しい高さからこの量まで直線的にずれていく
        notes_per_phrase: 何音ごとに声を止めるか
        gap_frames: 声を止めるフレーム数
        seed: 同じ seed なら、メロディ・揺れ・ビブラートの位相が同じになる
    """
    melody = _melody(n_notes, seed)
    rng = np.random.default_rng(seed + 300)
    frames_per_note = round(note_seconds / FRAME_SECONDS)
    note_times = np.arange(frames_per_note) * FRAME_SECONDS

    cents: list[float] = []
    for i, note in enumerate(melody):
        if i > 0 and i % notes_per_phrase == 0:
            cents.extend([np.nan] * gap_frames)

        note_cents = note * 100.0 + offset_cents + rng.normal(0.0, FRAME_NOISE_CENTS, frames_per_note)
        if offsets_per_note is not None:
            note_cents += offsets_per_note[i]
        if vibrato is not None:
            rate_hz, depth_cents = vibrato
            phase = rng.uniform(0.0, 2 * np.pi)
            note_cents += depth_cents * np.sin(2 * np.pi * rate_hz * note_times + phase)
        if drift_cents:
            note_cents += np.linspace(0.0, drift_cents, frames_per_note)
        cents.extend(note_cents)

    cents_array = np.array(cents)
    is_voiced = ~np.isnan(cents_array)
    # cent（MIDI ノート番号 × 100）→ Hz。A4（MIDI 69）= 440Hz
    frequencies = np.where(is_voiced, 440.0 * 2.0 ** ((cents_array - 6900.0) / 1200.0), UNVOICED_HZ)
    confidence = np.where(is_voiced, VOICED_CONFIDENCE, UNVOICED_CONFIDENCE)
    return {
        "times": (np.arange(len(cents_array)) * FRAME_SECONDS).tolist(),
        "frequencies": frequencies.tolist(),
        "confidence": confidence.tolist(),
    }


def _score(pitch_data: dict):
    return PitchDetector().calculate_accuracy(pitch_data, {})


def _random_score() -> float:
    """比べる相手：普通の長さの音で、音程がデタラメな歌"""
    return _score(_sing(offsets_per_note=_random_offsets(40, seed=0)))


# ── 正確な歌は、デタラメな歌より高い ────────────────────────────────────────────

def test_accurate_beats_random():
    assert _score(_sing()) > _random_score()


@pytest.mark.parametrize("depth_cents", [30.0, 60.0, 100.0])
@pytest.mark.parametrize("rate_hz", [4.5, 5.5, 6.5, 8.0])
def test_accurate_with_vibrato_beats_random(rate_hz, depth_cents):
    """中心が合っていれば、ビブラートの速さ・深さによらずデタラメより高い"""
    assert _score(_sing(vibrato=(rate_hz, depth_cents))) > _random_score()


def test_fast_accurate_song_beats_random():
    """1音 150ms の速い歌（移動平均の窓より短い音）でも、正確ならデタラメより高い"""
    assert _score(_sing(note_seconds=0.15, n_notes=120)) > _random_score()


def test_accurate_with_short_gaps_beats_random():
    """1音ごとに 10ms 声が途切れても（声の区間が細かく切れても）、正確ならデタラメより高い"""
    assert _score(_sing(notes_per_phrase=1, gap_frames=1)) > _random_score()


# ── ずれた歌は、正確な歌より低い ────────────────────────────────────────────────

@pytest.mark.parametrize("offset_cents", [30.0, 50.0])
def test_sharp_song_scores_below_accurate(offset_cents):
    """全体が高い歌は減点する（基準は A4=440Hz で固定。#27）"""
    assert _score(_sing(offset_cents=offset_cents)) < _score(_sing())


@pytest.mark.parametrize("drift_cents", [60.0, -60.0])
def test_drifting_vibrato_scores_below_centered_vibrato(drift_cents):
    """揺れながら中心ごと上がる・下がるビブラートは、中心が合っているビブラートより低い"""
    centered = _score(_sing(vibrato=(5.5, 60.0)))
    drifting = _score(_sing(vibrato=(5.5, 60.0), drift_cents=drift_cents))
    assert drifting < centered


def test_varied_song_scores_below_accurate():
    """1音ごとにズレ方が違う歌は、正確な歌より低い"""
    assert _score(_sing(offsets_per_note=_varied_offsets(40, seed=0))) < _score(_sing())


# ── 測れる音が少なすぎるとき ──────────────────────────────────────────────────

def test_returns_none_when_too_few_measurable_frames():
    """測れる部分が短すぎる（0.5秒の音が1つだけ）ときは、点数を出さない（analyzer.py が too_few_notes で失敗にする）"""
    assert _score(_sing(n_notes=1)) is None


def test_returns_none_when_no_frames():
    assert _score({"times": [], "frequencies": [], "confidence": []}) is None


def test_returns_score_when_enough_measurable_frames():
    score = _score(_sing())
    assert isinstance(score, float)
    assert 0.0 <= score <= 100.0


# ── 声の区間ごとに計算する ────────────────────────────────────────────────────

def test_voiced_segments_split_at_unconfident_frames():
    """信頼度 0.5 を超えるフレームが続くところを1つの区間にする。0.5 ちょうどは声が無い側に入れる"""
    from audio.pitch import _voiced_segments  # 修正後に足す関数

    confidence = np.array([0.9, 0.9, 0.1, 0.9, 0.5, 0.6, 0.6])

    assert _voiced_segments(confidence) == [(0, 2), (3, 4), (5, 7)]


# ── 技法検出に渡す波形は変えない ──────────────────────────────────────────────

def test_does_not_modify_pitch_data():
    """ならすのはピッチの点の計算の中だけ。技法検出は同じ pitch_data を元の波形のまま使う"""
    pitch_data = _sing(vibrato=(5.5, 60.0))
    original = copy.deepcopy(pitch_data)

    _score(pitch_data)

    assert pitch_data == original
