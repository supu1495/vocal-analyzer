"""
ピッチ検出モジュール
Crepeを使用してボーカルトラックからピッチを検出する
"""

import numpy as np
import crepe
import librosa

# 信頼度がこれを超えるフレームを「声がある」とみなす
# analyzer.py・techniques.py にも同じ値が別々に書かれている。1か所にまとめるのは #87
_VOICED_CONFIDENCE_THRESHOLD = 0.5

# ここから下のフレーム数は、Crepe のフレーム間隔 10ms（既定の step_size）が前提。#72 で間隔を変えたら、合わせて直す

# ビブラートの揺れをならす2段の移動平均の長さ（フレーム数）
# 移動平均1回で消せるのは、窓の長さがちょうど1周期になる速さの揺れだけ（180ms なら 5.5Hz）。4.5Hz や 8Hz の揺れは約2割残る
# 150ms（6.7Hz の揺れを消す）と 220ms（4.5Hz の揺れを消す）を続けてかけ、4.5〜8Hz の揺れをまとめて小さくする
_SMOOTHING_WINDOW_FRAMES = (15, 22)

# a. ならした線が、50ms の間に 10cent しか動かないところを「1音の中心」として使う
_STEADY_SPAN_FRAMES = 5
_STEADY_TOLERANCE_CENTS = 10.0

# b. a で使えなかったところのうち、元の波形が 80ms の間 20cent の幅に収まるところも使う
# 移動平均の窓より短い音（1音150ms の速い歌など）は、ならすと前後の音と混ざって a では拾えないため
# a で使えたところには足さない。足すと、浅くて遅いビブラート（4.5Hz・30cent など）の頂上が平らな部分として入り、点が下がる
_PLATEAU_SPAN_FRAMES = 8
_PLATEAU_TOLERANCE_CENTS = 20.0

# 測れたフレームがこれより少ないときは点数を出さない（analyzer.py が too_few_notes で失敗にする）
# 要確認: 2秒（200フレーム）は仮の値。実際の録音でどれくらい残るかは #87 で見て決める
_MIN_MEASURED_FRAMES = 200

# 半音からのズレ 1cent につき引く点数。ズレの平均が 30cent → 40点、50cent（隣の半音との真ん中）→ 0点
_POINTS_PER_CENT = 2.0


def _voiced_segments(confidence: np.ndarray) -> list[tuple[int, int]]:
    """信頼度が基準を超えるフレームが続く区間を (開始, 終了) のリストで返す。終了のフレームは含まない

    例: [0.9, 0.9, 0.1, 0.9] → [(0, 2), (3, 4)]
    """
    # 両端に「声が無い」を足しておくと、声の始まりと終わりが必ず対になって見つかる
    is_voiced = np.concatenate(([False], confidence > _VOICED_CONFIDENCE_THRESHOLD, [False]))
    boundaries = np.flatnonzero(np.diff(is_voiced.astype(int)))
    starts, ends = boundaries[0::2], boundaries[1::2]
    return list(zip(starts.tolist(), ends.tolist()))


def _steady_frames(values: np.ndarray, span: int, tolerance_cents: float) -> np.ndarray:
    """長さ span の窓の中で、値の幅（最大 − 最小）が tolerance_cents 以下になる窓に入るフレームを True にする"""
    is_steady = np.zeros(len(values), dtype=bool)
    if len(values) < span:
        return is_steady

    windows = np.lib.stride_tricks.sliding_window_view(values, span)
    steady_window_starts = np.flatnonzero(np.ptp(windows, axis=1) <= tolerance_cents)
    for start in steady_window_starts:
        is_steady[start:start + span] = True
    return is_steady


def _smooth(cents: np.ndarray) -> tuple[np.ndarray, int]:
    """2段の移動平均をかける。区間の端からははみ出さない（窓が収まるところだけ計算する）

    Returns:
        (ならした値, 元の配列の何フレーム目から始まるか)。区間が短すぎると、ならした値は空になる
    """
    smoothed = cents
    start_frame = 0
    for window in _SMOOTHING_WINDOW_FRAMES:
        if len(smoothed) < window:
            return np.array([]), start_frame
        smoothed = np.convolve(smoothed, np.ones(window) / window, mode="valid")
        # 窓の真ん中のフレームの値として扱う
        start_frame += (window - 1) // 2
    return smoothed, start_frame


def _note_center_cents(cents: np.ndarray) -> np.ndarray:
    """1つの声の区間から、1音の中心の高さとして使うフレームの値（cent）を取り出す"""
    centers = np.full(len(cents), np.nan)

    # a. ならした線が止まっているところ（ビブラートの揺れは、ならすと消える）
    smoothed, start_frame = _smooth(cents)
    is_steady = _steady_frames(smoothed, _STEADY_SPAN_FRAMES, _STEADY_TOLERANCE_CENTS)
    centers[start_frame:start_frame + len(smoothed)][is_steady] = smoothed[is_steady]

    # b. a で使えなかったところのうち、元の波形が平らなところ
    is_plateau = _steady_frames(cents, _PLATEAU_SPAN_FRAMES, _PLATEAU_TOLERANCE_CENTS)
    is_plateau &= np.isnan(centers)
    centers[is_plateau] = cents[is_plateau]

    return centers[~np.isnan(centers)]


class PitchDetector:
    """
    ピッチ検出クラス
    ボーカルトラックから時系列のピッチデータを抽出する
    """

    def __init__(self):
        # Crepeはインポート時に自動でモデルをロードする
        pass

    def detect(self, vocals: np.ndarray, sample_rate: int = 44100) -> dict:
        """
        ボーカルトラックからピッチを検出する

        Args:
            vocals: ボーカルの音声データ（numpy配列）
            sample_rate: サンプリングレート

        Returns:
            {
                "times": 時刻のリスト（秒）,
                "frequencies": 周波数のリスト（Hz）,
                "confidence": 信頼度のリスト（0-1）
            }
        """
        # 音源分離が失敗してボーカルデータがない場合は空を返す
        if vocals is None:
            return {"times": [], "frequencies": [], "confidence": []}

        # Crepeはモノラルのみ対応のため、ステレオの場合は左右の平均を取って変換
        if vocals.ndim == 2:
            vocals_as_mono = vocals.mean(axis=0)
        else:
            vocals_as_mono = vocals

        # Crepeでピッチ検出を実行
        # viterbi=True: 前後フレームを考慮してより滑らかなピッチを推定
        # verbose=0: 処理中のログを非表示
        times, frequencies, confidence, _ = crepe.predict(
            vocals_as_mono,
            sample_rate,
            viterbi=True,
            verbose=0,
        )

        # numpy配列はJSONに変換できないためリストに変換して返す
        return {
            "times": times.tolist(),
            "frequencies": frequencies.tolist(),
            "confidence": confidence.tolist(),
        }

    def calculate_accuracy(self, detected: dict, reference: dict) -> float | None:
        """
        音程の正確さのスコアを計算する（issue #21）

        1音の中心の高さが、一番近い半音（A4 = 440Hz 基準）からどれだけずれているかで測る。
        ビブラートの揺れは、中心が合っていれば減点しない。揺れながら中心ごとずれたら、ずれた分だけ減点する。
        技法の検出結果は使わず、全部のフレームに同じ計算をかける（特許7194016）。
        ならすのはこの中で作った配列だけで、detected は変えない（技法検出は元の波形をそのまま使う）。

        Args:
            detected: 検出したピッチデータ（PitchDetector.detect の返り値）
            reference: 原曲のピッチデータ（将来的に使用予定）

        Returns:
            ピッチ正確性スコア（0-100）。測れた部分が短すぎるときは None
        """
        frequencies = np.array(detected["frequencies"], dtype=float)
        confidence = np.array(detected["confidence"], dtype=float)

        # 声の区間ごとに計算する。途切れをまたいでならすと、前後の別の音が混ざるため
        measured_cents = [
            # 周波数（Hz）→ cent（MIDI ノート番号 × 100。例: 440Hz → 6900）
            _note_center_cents(librosa.hz_to_midi(frequencies[start:end]) * 100.0)
            for start, end in _voiced_segments(confidence)
        ]
        center_cents = np.concatenate(measured_cents) if measured_cents else np.array([])
        if len(center_cents) < _MIN_MEASURED_FRAMES:
            return None

        # 一番近い半音とのズレ（-50〜+50cent）の大きさの平均
        deviation_cents = center_cents - np.round(center_cents / 100.0) * 100.0
        mean_deviation_cents = float(np.mean(np.abs(deviation_cents)))

        return float(max(0.0, 100.0 - mean_deviation_cents * _POINTS_PER_CENT))