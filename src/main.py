"""Launch the GijirokuStudio desktop app, local server, or command-line tools."""
import os
import sys


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="GijirokuStudio v2")
    parser.add_argument("--post-process", metavar="FOLDER",
        help="指定フォルダの音声を高精度文字起こしし、スクリーンショットと統合したMarkdownを出力")
    parser.add_argument("--batch-process", metavar="PARENT",
        help="親フォルダ内の記録から後処理をしていないものを検知し、まとめて議事録を生成")
    parser.add_argument("--batch-skip-realtime", action="store_true",
        help="--batch-process で、リアルタイム議事録がある記録を対象から外す")
    parser.add_argument("--postprocess-backend",
        choices=("fast_ja_en", "haas_ja", "whisper", "reuse_transcript"),
        help="後処理の文字起こし方式（未指定なら設定画面の選択を使用）")
    parser.add_argument("--import-video", metavar="VIDEO",
        help="動画から音声を抽出し、文字起こしと議事録を生成")
    parser.add_argument("--video-snapshots", action="store_true",
        help="動画入力時に画面変化を画像として保存し、議事録に表示")
    parser.add_argument("--server", action="store_true",
        help="同じPCから接続できるサーバーを起動")
    parser.add_argument("--server-data", metavar="FOLDER",
        help="サーバーの受信データと議事録の保存先")
    parser.add_argument("--server-reports", metavar="FOLDER",
        help="完成した議事録の保存先（既定は --server-data 配下の results）")
    parser.add_argument("--port", type=int, default=8443,
        help="サーバーの待受ポート（既定: 8443）")
    parser.add_argument("--server-public-host", action="append", default=[], metavar="HOST",
        help="リバースプロキシ経由で許可する公開Hostヘッダ（複数指定可。指定時はSecure Cookie有効）")
    parser.add_argument("--server-secure-cookie", action="store_true",
        help="閲覧用CookieにSecure属性を付与する")
    parser.add_argument("--server-ocr", action="store_true",
        help="サーバー後処理でスライドOCRを有効にする")
    parser.add_argument("--server-summary", action="store_true",
        help="サーバー後処理でsettings.jsonのAI要約設定を使用する")
    args = parser.parse_args()

    if (args.server_reports or args.server_public_host or args.server_secure_cookie
            or args.server_ocr or args.server_summary) and not args.server:
        parser.error("--server-* オプションは --server と同時に指定してください")

    if args.batch_skip_realtime and not args.batch_process:
        parser.error("--batch-skip-realtime は --batch-process と同時に指定してください")
    if args.batch_process and (args.server or args.import_video or args.post_process):
        parser.error("--batch-process は他の処理と同時に指定できません")

    from gijiroku.network import apply_saved_network_settings
    apply_saved_network_settings()

    if args.server:
        if args.import_video or args.post_process or args.video_snapshots:
            parser.error("--server は動画取込やローカル後処理と同時に指定できません")
        if not args.server_data:
            parser.error("--server-data でサーバーの保存先を指定してください")
        if not 1 <= args.port <= 65535:
            parser.error("--port は1〜65535で指定してください")
        upload_token = os.environ.get("GJI_UPLOAD_TOKEN", "")
        view_token = os.environ.get("GJI_VIEW_TOKEN", "")
        if min(len(upload_token), len(view_token)) < 32 or upload_token == view_token:
            parser.error("GJI_UPLOAD_TOKEN と GJI_VIEW_TOKEN に別々の32文字以上の値が必要です")
        from gijiroku.server import serve

        try:
            serve(args.server_data, args.port, upload_token, view_token,
                  backend=args.postprocess_backend, reports_dir=args.server_reports,
                  public_hosts=args.server_public_host,
                  secure_cookies=args.server_secure_cookie,
                  allow_ocr=args.server_ocr, allow_summary=args.server_summary)
        except KeyboardInterrupt:
            pass
        except (OSError, ValueError, RuntimeError) as exc:
            parser.exit(1, f"[サーバー起動エラー] {exc}\n")
    elif args.import_video:
        from gijiroku.postprocess.pipeline import post_process_folder
        from gijiroku.postprocess.video import import_video_file

        try:
            imported_folder = import_video_file(
                args.import_video, capture_scenes=args.video_snapshots)
            post_process_folder(imported_folder, backend=args.postprocess_backend)
            print(f"  - 保存先: {imported_folder}")
        except Exception as e:
            print(f"[ERROR] {e}")
            sys.exit(1)
    elif args.batch_process:
        from gijiroku.postprocess.batch import process_batch, scan_recordings, select_unprocessed

        try:
            rows = scan_recordings(args.batch_process)
        except OSError as e:
            print(f"[ERROR] {e}")
            sys.exit(1)
        targets = select_unprocessed(rows, include_realtime=not args.batch_skip_realtime)
        print(f"記録 {len(rows)}件 / 未処理 {len(targets)}件")
        result = process_batch([row["path"] for row in targets],
                               backend=args.postprocess_backend)
        print(f"一括処理完了: 成功 {len(result['done'])}件 / 失敗 {len(result['failed'])}件")
        for folder, message in result["failed"]:
            print(f"  - {folder}: {message}")
        if result["failed"]:
            sys.exit(1)
    elif args.post_process:
        from gijiroku.postprocess.pipeline import post_process_folder

        try:
            post_process_folder(args.post_process, backend=args.postprocess_backend)
        except Exception as e:
            print(f"[ERROR] {e}")
            sys.exit(1)
    else:
        import tkinter as tk
        from gijiroku.gui import MeetingRecorderGUI

        root = tk.Tk()
        app = MeetingRecorderGUI(root)

        root.protocol("WM_DELETE_WINDOW", app.close)
        root.mainloop()
