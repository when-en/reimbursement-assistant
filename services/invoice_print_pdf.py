"""Assemble a printable copy of the invoice pages selected for a batch."""
from contextlib import closing
from io import BytesIO

from PIL import Image, ImageOps
import pypdfium2 as pdfium

from core.models import ValidationError
from services.invoice_preview import PDFIUM


def image_pdf(path):
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source).convert("RGBA")
        white = Image.new("RGB", image.size, "white")
        white.paste(image, mask=image.getchannel("A"))
        # Keep the image pixels and fit the physical page within A4.
        dpi = max(72, white.width * 72 / 595, white.height * 72 / 842)
        stream = BytesIO()
        white.save(stream, format="PDF", resolution=dpi, quality=95, subsampling=0)
        return stream.getvalue()


def write_invoice_pdf(output, sources, storage):
    files = {}
    for _, name, invoice, stored, _ in sources:
        files.setdefault(stored, (name, []))[1].append((invoice.page_start, invoice.page_end))
    if not files:
        raise ValidationError("当前批次没有可合并的发票。")

    pages_written = 0
    with PDFIUM, pdfium.PdfDocument.new() as merged:
        for stored, (name, ranges) in files.items():
            path = storage.path(stored)
            try:
                data = path if path.suffix.lower() == ".pdf" else image_pdf(path)
                with pdfium.PdfDocument(data) as document:
                    if any(not 1 <= start <= end <= len(document) for start, end in ranges):
                        raise ValidationError(f"「{name}」的发票页码超出原件范围，请核对原件。")
                    indices = sorted({index for start, end in ranges for index in range(start - 1, end)})
                    merged.import_pages(document, indices)
                    pages_written += len(indices)
            except (OSError, ValueError, pdfium.PdfiumError, Image.DecompressionBombError):
                raise ValidationError(f"无法合并「{name}」，请检查发票原件能否打开。") from None
        try:
            merged.save(output)
        except (OSError, pdfium.PdfiumError):
            raise ValidationError("发票合并 PDF 保存失败。") from None
    try:
        with PDFIUM, pdfium.PdfDocument(output) as saved:
            if len(saved) != pages_written:
                raise ValidationError("发票合并 PDF 回读页数不一致。")
            for page in saved:
                with closing(page):
                    if min(page.get_size()) <= 0:
                        raise ValidationError("发票合并 PDF 存在无效页面。")
    except (OSError, pdfium.PdfiumError):
        raise ValidationError("无法重新打开合并后的发票 PDF。") from None
