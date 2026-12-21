# Loudbatch

フォルダ内の音声ファイルについて、ITU-R BS.1770 の **Integrated ラウドネス（LUFS）** を計測して CSV に書き出す CLI と、CSV で指定した目標 LUFS へ正規化して別フォルダへ書き出す CLI です。基準フォルダとの長さ比較も、正規化せずに CSV へ書き出せます。計測は [ffmpeg](https://ffmpeg.org/) の `ebur128`（既定）、[pyloudnorm](https://github.com/csteinmetz1/pyloudnorm)、または macOS 27 の Music Understanding（`--meter apple`）を `--meter` で選びます。正規化は計測結果に基づく `volume` ゲインを使います。True Peak はどのメーターでも ffmpeg の `ebur128` です。

## 前提

- Python 3.9+
- ffmpeg（PATH 上で実行できること）

ffmpeg が入っているかは次で確認できます。

```bash
ffmpeg -version
```

見つからない場合は、macOS では Homebrew 経由で入れます。Homebrew 自体が未導入なら、[Homebrew 公式サイト](https://brew.sh/ja/)の手順に従ってインストールしてください。その後:

```bash
brew install ffmpeg
```

既定の `ffmpeg` メーターに外部 Python パッケージは不要です。`pyloudnorm` メーターを使うときは、リポジトリ直下で次を実行します。

```bash
pip install -r requirements.txt
```

`apple` メーターは macOS 27 と Xcode（`swiftc`）が必要です。初回だけ Music Understanding ヘルパーを `workspace/bin/loudbatch-apple` にビルドします。

## 使い方

リポジトリ直下で実行します。

### 計測 → CSV

```bash
python -m loudbatch measure /path/to/audio_dir -o /path/to/out_dir
python -m loudbatch measure /path/to/audio_dir -r -o /path/to/out_dir
python -m loudbatch measure /path/to/audio_dir -o /path/to/out_dir --meter pyloudnorm
python -m loudbatch measure /path/to/audio_dir -o /path/to/out_dir --meter apple
python -m loudbatch measure /path/to/audio_dir -o /path/to/out_dir \
  --column filename=ファイル名 --column integrated_lufs=LUFS
```

`--meter` は `ffmpeg`（既定）、`pyloudnorm`、`apple` です。`pyloudnorm` が測れるチャンネル構成は mono、stereo、3.0、5.0 です（並びは L, R, C, Ls, Rs）。5.1 のように LFE を含むファイルは `status=error` になるので、その場合は `ffmpeg` か `apple` を使います。`apple` はファイルをそのまま Music Understanding に渡し、0.4 秒以下でも無音は足しません。

`-o` に指定した別フォルダへ `loudbatch.csv` を書き出します（入力フォルダには書きません）。

`--column 内部名=CSV列名` でヘッダ名を置き換えられます（繰り返し可。未指定の列は下表のまま）。

CSV 列:

| 列 | 内容 |
| --- | --- |
| `filename` | 拡張子なしのファイル名 |
| `integrated_lufs` | Integrated ラウドネス（LUFS、小数点以下1桁） |
| `status` | `ok` / `error` |
| `error` | 失敗時のメッセージ |

0.4 秒以下のファイルは、計測時だけ末尾に無音を足して 0.5 秒にしてから Integrated を取ります（書き出す音声の長さは変えません）。

### 正規化（別フォルダへ書き出し）

`measure` で得た CSV を `--csv` に渡し、同じ（拡張子なしの）ファイル名の音声をその `integrated_lufs` に揃えます。CSV の値を編集して別の目標を指定することもできます。

```bash
python -m loudbatch normalize /path/to/audio_dir -o /path/to/out_dir --csv /path/to/loudbatch.csv --reference /path/to/reference_dir
python -m loudbatch normalize /path/to/audio_dir -o /path/to/out_dir --csv /path/to/loudbatch.csv --reference /path/to/reference_dir -r
python -m loudbatch normalize /path/to/audio_dir -o /path/to/out_dir --csv /path/to/loudbatch.csv --keep-root
python -m loudbatch normalize /path/to/audio_dir -o /path/to/out_dir --csv /path/to/loudbatch.csv --meter pyloudnorm
python -m loudbatch normalize /path/to/audio_dir -o /path/to/out_dir --csv /path/to/loudbatch.csv --meter apple
python -m loudbatch normalize /path/to/audio_dir -o /path/to/out_dir --csv /path/to/targets.csv \
  --column filename=ファイル名 --column integrated_lufs=目標LUFS
```

正規化時の入力計測にも、計測時と同じ `--meter` を指定します。メーターが違うと、同じファイルでも Integrated が小数第1位でずれることがあります。

| 引数 | デフォルト | 意味 |
| --- | --- | --- |
| `--csv` | （必須） | ファイルごとの目標 Integrated（LUFS）。`filename` と `integrated_lufs` 列が必要（`--column` で別名可） |
| `--reference` | なし | レベルの基準になる音声フォルダ。`reference_duration` の比較元。拡張子なしのファイル名で照合 |
| `-r` / `--recursive` | off | サブフォルダも対象 |
| `--keep-root` | off | 入力フォルダ名を `-o` の直下に残す（`out_dir/audio_dir/...`）。結果 CSV もその中 |
| `--column` | なし | CSV 列名の置き換え（繰り返し可）。入力 CSV の目標列は `integrated_lufs`、結果 CSV の実測列は `input_lufs`（別名はそれぞれ別指定） |
| `--meter` | `ffmpeg` | Integrated の計測方法。`ffmpeg`（ebur128）、`pyloudnorm`、`apple`（macOS 27 の Music Understanding）。`measure` でも同じ |

照合は拡張子なしのファイル名です（既存 CSV に `.wav` などが付いていても読み込めます）。CSV に目標が無いファイルは書き出さず `status=error` になります。元ファイルは変更しません。相対パス構造を保ったまま出力フォルダへ書き出します。`--keep-root` を付けると、その相対パスの前に入力フォルダ名が付きます。ピーク制限は行わないため、ブースト時は 0 dBFS を超えてクリップし得ます。

正規化結果は出力フォルダ（`--keep-root` ではその入力フォルダ名の直下）の `loudbatch_normalize.csv` に記録します。ゲイン適用後の予測ピークが 0 を超える場合も、基準ファイルと出力の長さが違う場合も、ファイルは書き出し、コンソールに警告を出し CSV のフラグで判別できます。

| 列 | 内容 |
| --- | --- |
| `filename` | 拡張子なしのファイル名 |
| `status` | `ok` / `error` |
| `error` | 失敗時のメッセージ |
| `input_lufs` | 入力の Integrated（LUFS、小数点以下1桁） |
| `target_lufs` | CSV から採用した目標 Integrated（LUFS、小数点以下1桁） |
| `gain_db` | 適用ゲイン（dB、小数点以下1桁・切り捨て） |
| `reference_duration` | レベルの基準ファイルの長さ（秒、小数点以下3桁）。`--reference` で指定したフォルダ。ゲインを掛けるファイルではない |
| `output_duration` | 正規化後の長さ（秒、小数点以下3桁）。書き出せなかった行、または `--reference` が無いときは空 |
| `duration_status` | 基準と出力の長さが違うと `diff`、判定できないと `unknown`（一致は空）。サンプルレートが同じときはフレーム数の一致、違うときは秒数の差が低い方の 1 サンプル以内なら一致。`--reference` が無いときは空 |
| `sample_peak_status` | サンプルピークが 0 dBFS 超なら `over`、計測不能なら `unknown`（未超過は空） |
| `true_peak_status` | True Peak が 0 dBTP 超なら `over`、計測不能なら `unknown`（未超過は空） |

### 長さの比較（正規化なし）

normalize の `--reference` と同じ照合で、入力フォルダと基準フォルダの長さだけを比べます。音声は書き出さず、`-o` の `loudbatch_duration.csv` に結果を書きます。比較する側の長さは `output_duration` です。

```bash
python -m loudbatch duration /path/to/audio_dir -o /path/to/out_dir --reference /path/to/reference_dir
python -m loudbatch duration /path/to/audio_dir -o /path/to/out_dir --reference /path/to/reference_dir -r \
  --column filename=ファイル名 --column duration_status=長さ
```

| 引数 | デフォルト | 意味 |
| --- | --- | --- |
| `--reference` | （必須） | 長さの基準になる音声フォルダ。`reference_duration` の比較元。拡張子なしのファイル名で照合 |
| `-o` / `--output` | （必須） | `loudbatch_duration.csv` を書き出すフォルダ（入力とは別） |
| `-r` / `--recursive` | off | 入力と基準のサブフォルダも対象 |
| `--column` | なし | 結果 CSV の列名置き換え（繰り返し可） |

| 列 | 内容 |
| --- | --- |
| `filename` | 拡張子なしのファイル名 |
| `status` | `ok` / `error` |
| `error` | 失敗時のメッセージ |
| `reference_duration` | 基準ファイルの長さ（秒、小数点以下3桁）。無い、または読めないときは空 |
| `output_duration` | 入力ファイルの長さ（秒、小数点以下3桁）。読めなかったときは空 |
| `duration_status` | 基準と入力の長さが違うと `diff`、判定できないと `unknown`（一致は空）。判定は normalize と同じ |

長さが違う、または比較できない場合も `status` は `ok` のまま、コンソールに警告を出します。リニア PCM でないファイルは `status=error` です。

## 対応拡張子

リニア PCM のみ: `.wav` `.aiff` `.aif`

`.flac` `.mp3` `.m4a` `.aac` `.ogg` `.opus` などの圧縮形式は発見時に `status=error` になります。WAV/AIFF でも非 PCM コーデックは同様にエラーです。

## テスト

リポジトリ直下で実行します。一時ファイルは `workspace/test/` に書き出します（gitignore 済み）。Push / Pull Request 時にも GitHub Actions で同じコマンドが走ります。

```bash
python -m unittest discover -s tests -v
```

## 補足

- 0.4 秒以下のファイルは、`ffmpeg` と `pyloudnorm` では計測時だけ末尾に無音を足して 0.5 秒にしてから Integrated を取ります。無音が混ざるため、ワンショット単体より静かめの値になります。`apple` はこの無音を足しません。正規化の書き出しは、どのメーターでも元の長さのままです。
- 正規化は選んだメーターで Integrated を計測し、CSV の目標との差を `volume` ゲインで適用します（ピーク制限なし。整数 PCM ではクリップし得ます）。True Peak の予測は `--meter` に関わらず ffmpeg の `ebur128` です。`apple` のピーク値は True Peak とは限らないため使いません。
- ゲイン適用後にサンプルピーク / True Peak が 0 を超える場合は警告のみ（書き出しは継続）。`loudbatch_normalize.csv` の `sample_peak_status` / `true_peak_status` で確認できます。ピークを測定できなかった場合は `unknown` になります。
- 長さの比較元は `--reference` の基準ファイルです。`reference_duration` はその長さ、`output_duration` は正規化後の長さです（どちらも秒、小数点以下3桁）。サンプルレートが同じときはフレーム数が一致するか、違うときは秒数の差が低い方の 1 サンプル以内かを見て、違う場合は `duration_status` が `diff`、判定できない場合は `unknown` です。違っていても書き出しは継続し、コンソールに警告します。`--reference` を付けないときはこの3列は空です。
- リニア PCM は、元のコーデック（ビット深度など）・サンプルレート・チャンネル数をできるだけ継承します。
