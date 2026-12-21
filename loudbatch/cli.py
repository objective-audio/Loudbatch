"""Command-line interface for loudness measure / normalize and duration compare."""

from __future__ import annotations

import argparse
from pathlib import Path

from . import __version__
from .duration import duration_directory
from .io_utils import (
    CSV_FIELDNAMES,
    DURATION_CSV_FIELDNAMES,
    NORMALIZE_COLUMN_KEYS,
    parse_column_map,
    require_ffmpeg,
)
from .measure import METER_FFMPEG, METERS, measure_directory
from .normalize import kept_root_output_dir, normalize_directory


def _meter_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--meter",
        choices=METERS,
        default=METER_FFMPEG,
        help=(
            "Integrated ラウドネスの計測方法（既定: ffmpeg の ebur128）。"
            "pyloudnorm は mono / stereo / 3.0 / 5.0。"
            "apple は macOS 27 の Music Understanding。"
            "True Peak は常に ffmpeg"
        ),
    )
    return parent


def _column_parent() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--column",
        action="append",
        default=[],
        metavar="INTERNAL=NAME",
        dest="columns",
        help="CSV の列名を置き換える（繰り返し可）。例: --column filename=ファイル名",
    )
    return parent


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="loudbatch",
        description="フォルダ内音声の Integrated ラウドネス計測、正規化、長さの比較",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)
    column_parent = _column_parent()
    meter_parent = _meter_parent()

    measure_p = sub.add_parser(
        "measure",
        parents=[column_parent, meter_parent],
        help="Integrated ラウドネスを計測して CSV に書き出す",
    )
    measure_p.add_argument("input_dir", type=Path, help="音声ファイルが入ったフォルダ")
    measure_p.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True,
        help="CSV を書き出す出力フォルダ（入力とは別フォルダ）",
    )
    measure_p.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="サブフォルダも再帰的に走査する",
    )

    normalize_p = sub.add_parser(
        "normalize",
        parents=[column_parent, meter_parent],
        help="CSV の目標 LUFS に正規化して別フォルダへ書き出す",
    )
    normalize_p.add_argument("input_dir", type=Path, help="音声ファイルが入ったフォルダ")
    normalize_p.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True,
        help="正規化後ファイルの出力フォルダ",
    )
    normalize_p.add_argument(
        "--csv",
        type=Path,
        required=True,
        help="ファイルごとの目標 LUFS が入った CSV（measure の出力）",
    )
    normalize_p.add_argument(
        "--reference",
        type=Path,
        help="レベルの基準になる音声フォルダ。長さの比較元（拡張子なしのファイル名で照合）",
    )
    normalize_p.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="サブフォルダも再帰的に走査する",
    )
    normalize_p.add_argument(
        "--keep-root",
        action="store_true",
        help="入力フォルダ名を出力先の直下に残す",
    )

    duration_p = sub.add_parser(
        "duration",
        parents=[column_parent],
        help="基準フォルダと長さを比較して CSV に書き出す",
    )
    duration_p.add_argument("input_dir", type=Path, help="比較する音声ファイルが入ったフォルダ")
    duration_p.add_argument(
        "-o",
        "--output",
        type=Path,
        required=True,
        help="CSV を書き出す出力フォルダ（入力とは別フォルダ）",
    )
    duration_p.add_argument(
        "--reference",
        type=Path,
        required=True,
        help="長さの基準になる音声フォルダ（拡張子なしのファイル名で照合）",
    )
    duration_p.add_argument(
        "-r",
        "--recursive",
        action="store_true",
        help="サブフォルダも再帰的に走査する",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    require_ffmpeg()

    if args.command == "measure":
        input_dir = args.input_dir.expanduser().resolve()
        output_dir = args.output.expanduser().resolve()
        if output_dir == input_dir:
            parser.error("出力フォルダは入力フォルダと別にしてください（元ファイルを保持します）")
        output_csv = output_dir / "loudbatch.csv"
        column_map = parse_column_map(args.columns, CSV_FIELDNAMES)
        measure_directory(
            input_dir,
            output_csv,
            recursive=args.recursive,
            column_map=column_map,
            meter=args.meter,
        )
        return 0

    if args.command == "normalize":
        input_dir = args.input_dir.expanduser().resolve()
        output_dir = args.output.expanduser().resolve()
        dest_dir = kept_root_output_dir(
            output_dir, input_dir, keep_root=args.keep_root
        )
        if output_dir == input_dir or dest_dir.resolve() == input_dir:
            parser.error("出力フォルダは入力フォルダと別にしてください（元ファイルを保持します）")
        csv_path = args.csv.expanduser().resolve()
        reference_dir = None
        if args.reference is not None:
            reference_dir = args.reference.expanduser().resolve()
            if reference_dir == dest_dir.resolve():
                parser.error("基準フォルダは出力フォルダと別にしてください")
        column_map = parse_column_map(args.columns, NORMALIZE_COLUMN_KEYS)
        normalize_directory(
            input_dir,
            output_dir,
            csv_path=csv_path,
            reference_dir=reference_dir,
            recursive=args.recursive,
            keep_root=args.keep_root,
            column_map=column_map,
            meter=args.meter,
        )
        return 0

    if args.command == "duration":
        input_dir = args.input_dir.expanduser().resolve()
        output_dir = args.output.expanduser().resolve()
        if output_dir == input_dir:
            parser.error("出力フォルダは入力フォルダと別にしてください（元ファイルを保持します）")
        reference_dir = args.reference.expanduser().resolve()
        if reference_dir == output_dir:
            parser.error("基準フォルダは出力フォルダと別にしてください")
        column_map = parse_column_map(args.columns, DURATION_CSV_FIELDNAMES)
        duration_directory(
            input_dir,
            output_dir,
            reference_dir=reference_dir,
            recursive=args.recursive,
            column_map=column_map,
        )
        return 0

    parser.error(f"不明なコマンド: {args.command}")
    return 2
