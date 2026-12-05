import AVFoundation
import Foundation
import MusicUnderstanding

@main
struct Main {
    static func main() async {
        let arguments = CommandLine.arguments
        guard arguments.count == 2 else {
            fputs("使い方: loudbatch-apple <audio-file>\n", stderr)
            exit(2)
        }

        let url = URL(fileURLWithPath: arguments[1])
        do {
            let asset = AVURLAsset(url: url)
            let session = try await MusicUnderstandingSession(asset: asset)
            let result = try await session.analyze(for: [.loudness])
            guard let loudness = result.loudness else {
                fputs("ラウドネス結果がありません\n", stderr)
                exit(1)
            }
            let integrated = loudness.integrated.value
            guard integrated.isFinite else {
                fputs("Integrated ラウドネスが無効です\n", stderr)
                exit(1)
            }
            let payload: [String: Double] = ["integrated_lufs": Double(integrated)]
            let data = try JSONSerialization.data(withJSONObject: payload)
            guard let text = String(data: data, encoding: .utf8) else {
                fputs("JSON の作成に失敗しました\n", stderr)
                exit(1)
            }
            print(text)
        } catch let error as MusicUnderstandingError {
            fputs(message(for: error) + "\n", stderr)
            exit(1)
        } catch {
            fputs(String(describing: error) + "\n", stderr)
            exit(1)
        }
    }

    static func message(for error: MusicUnderstandingError) -> String {
        switch error {
        case .sessionInProgress:
            return "解析がすでに実行中です"
        case .emptyAnalysisSet:
            return "解析種別が空です"
        case .invalidAsset:
            return "音声アセットを読み取れません"
        case .hasProtectedContent:
            return "保護されたコンテンツは計測できません"
        case .internalError:
            return "Music Understanding の内部エラーです"
        @unknown default:
            return "Music Understanding のエラーです"
        }
    }
}
