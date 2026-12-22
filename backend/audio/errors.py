"""
分析の失敗理由
status API で利用者に理由を返すため、失敗をいくつかに分類する（issue #33）
"""

# 失敗理由。status API の reason にそのまま入る
INVALID_FORMAT = "invalid_format"  # 音声として読み込めない（ffmpeg / torchaudio が失敗）
NO_VOICE = "no_voice"              # 歌声が検出できない（無音・伴奏だけなど）
TOO_FEW_NOTES = "too_few_notes"    # 声はあるが、ピッチの点を出せるほど音程を測れる部分が無い（issue #21）
TIMEOUT = "timeout"                # 時間制限（celery_app.py の task_soft_time_limit）を超えた
INTERNAL = "internal"              # 上のどれにも当たらない（サーバー側の不具合）


class AnalysisError(Exception):
    """理由が分かっている分析の失敗

    message はログ用。利用者に見せる文言は api/analysis.py で reason ごとに決める
    """

    def __init__(self, reason: str, message: str):
        # 引数を2つとも渡す。Celery は失敗したタスクの例外を pickle で作り直せるか試し、
        # args が __init__ の引数と合わないと UnpickleableExceptionWrapper に包み替えてしまう
        super().__init__(reason, message)
        self.reason = reason
        self.message = message

    def __str__(self) -> str:
        return f"{self.reason}: {self.message}"
