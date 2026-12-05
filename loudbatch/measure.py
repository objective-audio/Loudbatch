"""Integrated loudness measurement using ffmpeg, pyloudnorm, or Music Understanding."""

from __future__ import annotations

import json
import math
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Mapping, Optional

from .io_utils import (
    audio_duration_seconds,
    csv_filename,
    format_lufs,
    iter_audio_files,
    print_summary,
    probe_audio_stream,
    require_ffmpeg,
    run_ffmpeg,
    sample_rate_hz,
    validate_linear_pcm,
    write_csv,
)

METER_FFMPEG = "ffmpeg"
METER_PYLOUDNORM = "pyloudnorm"
METER_APPLE = "apple"
METERS = (METER_FFMPEG, METER_PYLOUDNORM, METER_APPLE)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_APPLE_SOURCE = _REPO_ROOT / "native" / "musicunderstanding-meter" / "main.swift"
_APPLE_BINARY = _REPO_ROOT / "workspace" / "bin" / "loudbatch-apple"

# pyloudnorm channel gains are [L, R, C, Ls, Rs]. Layouts outside this set
# (5.1 includes LFE in the 4th slot) would be weighted incorrectly.
_PYLOUDNORM_LAYOUTS = {
    3: {"3.0"},
    5: {"5.0", "5.0(side)"},
}

# ebur128 Integrated needs a 400ms gating block; pad shorter files for measure only.
EBUR128_MIN_DURATION = 0.4
EBUR128_PAD_WHOLE_DUR = 0.5


def ebur128_filter(path: Path) -> str:
    duration = audio_duration_seconds(path)
    if duration is not None and duration <= EBUR128_MIN_DURATION:
        return f"apad=whole_dur={EBUR128_PAD_WHOLE_DUR},ebur128=peak=true"
    return "ebur128=peak=true"


# Final summary lines look like:
#   I:         -23.0 LUFS
#   Peak:       -1.02 dBFS   (when peak=true; True Peak may appear as True peak)
_RE_INTEGRATED = re.compile(r"^\s*I:\s*([+-]?\d+(?:\.\d+)?)\s*LUFS", re.MULTILINE)
_RE_TRUE_PEAK = re.compile(
    r"^\s*(?:True peak|Peak):\s*([+-]?\d+(?:\.\d+)?)\s*dB(?:FS|TP)?",
    re.MULTILINE | re.IGNORECASE,
)


def parse_ebur128(stderr: str) -> Dict[str, Optional[float]]:
    """Parse Integrated / True Peak from ebur128 stderr summary."""
    # Prefer the last Summary block if present (ebur128 prints ongoing + final).
    summary = stderr
    marker = "Summary:"
    if marker in stderr:
        summary = stderr.rsplit(marker, 1)[-1]

    def _first(pattern: re.Pattern[str]) -> Optional[float]:
        matches = pattern.findall(summary)
        if not matches:
            return None
        return float(matches[-1])

    return {
        "integrated_lufs": _first(_RE_INTEGRATED),
        "true_peak_db": _first(_RE_TRUE_PEAK),
    }


def resolve_meter(meter: str) -> str:
    """Return a supported meter name and check that its runtime is available."""
    if meter not in METERS:
        names = " / ".join(METERS)
        raise SystemExit(f"不明なメーターです: {meter}（{names}）")
    if meter == METER_PYLOUDNORM:
        require_pyloudnorm()
    if meter == METER_APPLE:
        require_apple_meter()
    return meter


def macos_major() -> int:
    version = platform.mac_ver()[0]
    if not version:
        return 0
    try:
        return int(version.split(".", 1)[0])
    except ValueError:
        return 0


def require_apple_meter() -> Path:
    """Build the Music Understanding helper on macOS 27+ and return its path."""
    if sys.platform != "darwin" or macos_major() < 27:
        raise SystemExit("apple メーターは macOS 27 の Music Understanding が必要です。")
    return ensure_apple_binary()


def ensure_apple_binary() -> Path:
    if _APPLE_BINARY.is_file():
        return _APPLE_BINARY
    swiftc = shutil.which("swiftc")
    if swiftc is None:
        raise SystemExit(
            "swiftc が見つかりません。Xcode を入れてから apple メーターを使ってください。"
        )
    if not _APPLE_SOURCE.is_file():
        raise SystemExit(f"ヘルパーのソースがありません: {_APPLE_SOURCE}")
    _APPLE_BINARY.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            swiftc,
            "-O",
            "-parse-as-library",
            "-framework",
            "MusicUnderstanding",
            "-framework",
            "AVFoundation",
            "-o",
            str(_APPLE_BINARY),
            str(_APPLE_SOURCE),
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not _APPLE_BINARY.is_file():
        detail = (result.stderr or result.stdout or f"exit {result.returncode}").strip()
        tail = detail[-500:] if detail else f"exit {result.returncode}"
        raise SystemExit(f"Music Understanding ヘルパーのビルドに失敗しました: {tail}")
    return _APPLE_BINARY


def require_pyloudnorm() -> None:
    try:
        import pyloudnorm  # noqa: F401
    except ImportError as exc:
        raise SystemExit(
            "pyloudnorm が見つかりません。`pip install -r requirements.txt` を実行してください。"
        ) from exc


def _empty_measure_row(path: Path) -> Dict[str, object]:
    return {
        "filename": csv_filename(path),
        "integrated_lufs": "",
        "true_peak_db": "",
        "status": "error",
        "error": "",
    }


def _run_ebur128(path: Path) -> subprocess.CompletedProcess[str]:
    return run_ffmpeg(
        [
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-af",
            ebur128_filter(path),
            "-f",
            "null",
            "-",
        ]
    )


def _true_peak_value(parsed: Mapping[str, Optional[float]]) -> object:
    true_peak = parsed["true_peak_db"]
    return "" if true_peak is None else true_peak


def _measure_ffmpeg(path: Path, row: Dict[str, object]) -> Dict[str, object]:
    try:
        result = _run_ebur128(path)
    except OSError as exc:
        row["error"] = str(exc)
        return row

    parsed = parse_ebur128(result.stderr or "")
    integrated = parsed["integrated_lufs"]
    if integrated is None:
        detail = (result.stderr or result.stdout or "").strip()
        tail = detail[-500:] if detail else f"exit {result.returncode}"
        row["error"] = f"ebur128 の結果を解析できませんでした: {tail}"
        return row

    row["integrated_lufs"] = format_lufs(integrated)
    row["true_peak_db"] = _true_peak_value(parsed)
    row["status"] = "ok"
    return row


def _channel_layout(stream: Mapping[str, object]) -> str:
    raw = stream.get("channel_layout")
    if raw in (None, "", "N/A"):
        return ""
    return str(raw).strip().lower()


def pyloudnorm_channel_error(channels: int, layout: str) -> Optional[str]:
    """Return an error when the file is outside pyloudnorm's L/R/C/Ls/Rs gains."""
    name = layout.strip().lower()
    if channels in (1, 2):
        return None
    allowed = _PYLOUDNORM_LAYOUTS.get(channels, set())
    if name in allowed:
        return None
    shown = name or "不明"
    return (
        "pyloudnorm はこのチャンネル構成に対応していません"
        f"（{shown}, {channels} ch）。"
        "対応は mono / stereo / 3.0 / 5.0 です。ffmpeg メーターを使ってください。"
    )


def _decode_float64(path: Path):
    """Decode linear PCM to float64 samples in the range used by pyloudnorm."""
    import numpy as np

    stream = probe_audio_stream(path)
    if not stream:
        raise ValueError("音声ストリームを取得できませんでした")
    rate = sample_rate_hz(stream)
    channels_raw = stream.get("channels")
    try:
        channels = int(channels_raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        channels = 0
    if rate is None or channels < 1:
        raise ValueError("サンプルレートまたはチャンネル数を取得できませんでした")

    layout_error = pyloudnorm_channel_error(channels, _channel_layout(stream))
    if layout_error:
        raise ValueError(layout_error)

    ffmpeg = require_ffmpeg()
    result = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-nostats",
            "-i",
            str(path),
            "-f",
            "f32le",
            "-acodec",
            "pcm_f32le",
            "pipe:1",
        ],
        capture_output=True,
    )
    if result.returncode != 0 or not result.stdout:
        detail = (result.stderr or b"").decode("utf-8", errors="replace").strip()
        tail = detail[-500:] if detail else f"exit {result.returncode}"
        raise ValueError(f"音声のデコードに失敗しました: {tail}")

    raw = np.frombuffer(result.stdout, dtype="<f4")
    if raw.size % channels != 0:
        raise ValueError("デコードしたサンプル数がチャンネル数と合いません")
    audio = raw.astype(np.float64, copy=False)
    if channels == 1:
        audio = audio.reshape(-1)
    else:
        audio = audio.reshape(-1, channels)
    if audio.shape[0] == 0:
        raise ValueError("音声サンプルを取得できませんでした")
    return audio, rate


def _pad_short_audio(audio, rate: int):
    """Match ebur128: files of 0.4 s or shorter are padded with silence to 0.5 s."""
    import numpy as np

    if audio.shape[0] > EBUR128_MIN_DURATION * rate:
        return audio
    target = int(round(EBUR128_PAD_WHOLE_DUR * rate))
    pad = target - int(audio.shape[0])
    if pad <= 0:
        return audio
    if audio.ndim == 1:
        return np.pad(audio, (0, pad))
    return np.pad(audio, ((0, pad), (0, 0)))


def _measure_pyloudnorm(path: Path, row: Dict[str, object]) -> Dict[str, object]:
    try:
        import pyloudnorm as pyln
    except ImportError:
        row["error"] = (
            "pyloudnorm が見つかりません。`pip install -r requirements.txt` を実行してください。"
        )
        return row

    try:
        audio, rate = _decode_float64(path)
        audio = _pad_short_audio(audio, rate)
        integrated = float(pyln.Meter(rate).integrated_loudness(audio))
    except OSError as exc:
        row["error"] = str(exc)
        return row
    except ValueError as exc:
        row["error"] = str(exc)
        return row

    # Silence falls through the absolute gate and comes back as -inf / NaN.
    # ebur128 reports that floor as -70.0 LUFS.
    if not math.isfinite(integrated):
        integrated = -70.0

    row["integrated_lufs"] = format_lufs(integrated)
    return _attach_ffmpeg_true_peak(path, row)


def _attach_ffmpeg_true_peak(path: Path, row: Dict[str, object]) -> Dict[str, object]:
    try:
        peak_result = _run_ebur128(path)
    except OSError as exc:
        row["error"] = str(exc)
        return row
    parsed = parse_ebur128(peak_result.stderr or "")
    row["true_peak_db"] = _true_peak_value(parsed)
    row["status"] = "ok"
    return row


def _measure_apple(path: Path, row: Dict[str, object]) -> Dict[str, object]:
    binary = ensure_apple_binary()
    try:
        result = subprocess.run(
            [str(binary), str(path)],
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        row["error"] = str(exc)
        return row
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        row["error"] = detail[-500:] if detail else f"exit {result.returncode}"
        return row
    try:
        payload = json.loads(result.stdout)
        integrated = float(payload["integrated_lufs"])
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        detail = (result.stdout or "").strip()
        tail = detail[-500:] if detail else "空の出力"
        row["error"] = f"Music Understanding の結果を解析できませんでした: {tail}"
        return row
    if not math.isfinite(integrated):
        integrated = -70.0
    row["integrated_lufs"] = format_lufs(integrated)
    return _attach_ffmpeg_true_peak(path, row)


def measure_file(path: Path, meter: str = METER_FFMPEG) -> Dict[str, object]:
    meter = resolve_meter(meter)
    row = _empty_measure_row(path)
    pcm_error = validate_linear_pcm(path)
    if pcm_error:
        row["error"] = pcm_error
        return row
    if meter == METER_PYLOUDNORM:
        return _measure_pyloudnorm(path, row)
    if meter == METER_APPLE:
        return _measure_apple(path, row)
    return _measure_ffmpeg(path, row)


def measure_directory(
    input_dir: Path,
    output_csv: Path,
    *,
    recursive: bool = False,
    column_map: Optional[Mapping[str, str]] = None,
    meter: str = METER_FFMPEG,
) -> List[Dict[str, object]]:
    meter = resolve_meter(meter)
    files = iter_audio_files(input_dir, recursive=recursive)
    if not files:
        print(f"音声ファイルが見つかりません: {input_dir}")
        write_csv(output_csv, [], column_map=column_map)
        print_summary("measure", 0, 0)
        return []

    print(f"メーター: {meter}")
    rows: List[Dict[str, object]] = []
    ok = 0
    failed = 0
    for path in files:
        print(f"計測中: {path.name}")
        row = measure_file(path, meter=meter)
        rows.append(row)
        if row["status"] == "ok":
            ok += 1
            print(f"  I={row['integrated_lufs']} LUFS")
        else:
            failed += 1
            print(f"  失敗: {row['error']}")

    write_csv(output_csv, rows, column_map=column_map)
    print(f"CSV 書き出し: {output_csv}")
    print_summary("measure", ok, failed)
    return rows
