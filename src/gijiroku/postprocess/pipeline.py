"""Orchestrate transcription, OCR, summary, and report export."""
import os
import traceback
from .common import _Reporter, PostProcessCancelled
from .data import collect_meeting_data, attach_translations
from ..paths import report_filename
from ..settings import load_app_settings
from .transcribe import transcribe_meeting
from .ocr import ocr_images
from .summary import summarize_meeting
from .render import render_markdown, render_html, render_docx


def export_meeting_reports(data, folder, *, report=None, fixed_report_name=False,
                           include_docx=True):
    """Render Markdown / HTML / (optionally) DOCX reports into folder."""
    attach_translations(data)
    meeting_name = "" if fixed_report_name else data.get("meeting_name", "")
    md_path = os.path.join(folder, report_filename(meeting_name, "md"))
    render_markdown(data, md_path)

    html_path = None
    cfg = load_app_settings()
    if cfg.get("export_html", True):
        try:
            candidate = os.path.join(folder, report_filename(meeting_name, "html"))
            _, size_mb = render_html(
                data, candidate,
                embed_audio=bool(cfg.get("html_embed_audio", False)),
                embed_images=bool(cfg.get("html_embed_images", True)))
            html_path = candidate
            if report is not None:
                report(0.98, f"HTML を出力しました: {os.path.basename(html_path)} ({size_mb:.1f}MB)")
        except Exception as e:
            if report is not None:
                report(None, f"[HTML出力エラー] {e}")
            traceback.print_exc()

    docx_path = None
    if include_docx and cfg.get("export_docx", False):
        try:
            candidate = os.path.join(folder, report_filename(meeting_name, "docx"))
            render_docx(data, candidate)
            docx_path = candidate
            if report is not None:
                report(0.99, f"DOCX を出力しました: {os.path.basename(docx_path)}")
        except Exception as e:
            if report is not None:
                report(None, f"[DOCX出力エラー] {e}")

    return {"md": md_path, "html": html_path, "docx": docx_path}


def post_process_folder(folder, progress=None, cancel=None, backend=None,
                        *, fixed_report_name=False):
    """Transcribe a meeting folder and generate the report files.

    progress: optional callable(fraction | None, message) for UI feedback.
              Post-processing a one-hour meeting takes tens of minutes on CPU,
              so every phase reports where it is.
    cancel:   optional callable() -> bool, polled at each checkpoint. When it
              returns True, PostProcessCancelled is raised.
    """
    report = _Reporter(progress, cancel)
    report(0.0, f"後処理開始: {os.path.basename(folder)}")
    data = collect_meeting_data(folder)
    report(0.02, f"音声: {data['audio_name']} / 画像: {len(data['images'])}枚")

    selected_backend = backend or load_app_settings().get("postprocess_backend", "whisper")
    report(None, f"後処理ASR: {selected_backend}")
    transcribe_meeting(data, report, span=(0.05, 0.80), backend=selected_backend)

    report(0.82, "スライドOCR")
    try:
        ocr_images(data, report)
    except PostProcessCancelled:
        raise
    except Exception as e:
        report(None, f"[OCRエラー] {e}")

    report(0.88, "要約フェーズ")
    summarize_meeting(data, report)
    report(0.95, "議事録を出力中")

    outputs = export_meeting_reports(
        data, folder, report=report, fixed_report_name=fixed_report_name)
    md_path = outputs["md"]

    report(1.0, f"議事録を出力しました: {os.path.basename(md_path)}")
    print(f"  - 発言 {len(data['lines'])}行 / 画像 {len(data['images'])}枚")
    return md_path
