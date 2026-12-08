"""Read-only local rendering for the managed invoice copy."""
from contextlib import closing
from pathlib import Path
from threading import Lock

from PIL import Image, ImageOps
import pypdfium2 as pdfium

from core.models import ValidationError


PDFIUM = Lock()
MAX_EDGE = 4200


class InvoicePreviewFile:
    def __init__(self, path: Path):
        self.path = path
        self.is_pdf = path.suffix.lower() == ".pdf"
        try:
            if self.is_pdf:
                with PDFIUM, pdfium.PdfDocument(path) as document:
                    self.page_count = len(document)
            else:
                with Image.open(path) as image:
                    image.verify()
                self.page_count = 1
        except Exception:
            raise ValidationError("无法预览保存的原件，请检查文件是否可读或已加密。") from None
        if self.page_count < 1:
            raise ValidationError("原件没有可预览的页面。")

    def page_size(self, number: int, turns: int) -> tuple[float, float]:
        self._check_page(number)
        try:
            if self.is_pdf:
                with PDFIUM, pdfium.PdfDocument(self.path) as document, closing(document[number - 1]) as page:
                    width, height = page.get_size()
            else:
                with Image.open(self.path) as image:
                    width, height = image.size
                    orientation = image.getexif().get(274, 1)
                if orientation in (5, 6, 7, 8):
                    width, height = height, width
            return (height, width) if turns % 2 else (width, height)
        except Exception:
            raise ValidationError("无法读取原件页尺寸。") from None

    def _check_page(self, number: int) -> None:
        if not 1 <= number <= self.page_count:
            raise ValidationError("原件页码超出范围。")

    def render(self, number: int, scale: float, turns: int) -> Image.Image:
        width, height = self.page_size(number, turns)
        scale = min(scale, MAX_EDGE / max(width, height))
        try:
            if self.is_pdf:
                with PDFIUM, pdfium.PdfDocument(self.path) as document, closing(document[number - 1]) as page:
                    with closing(page.render(scale=scale, rotation=(turns % 4) * 90)) as bitmap:
                        return bitmap.to_pil().convert("RGB")
            with Image.open(self.path) as image:
                rotated = ImageOps.exif_transpose(image).rotate(-90 * turns, expand=True)
                return rotated.convert("RGB").resize(
                    (max(1, round(width * scale)), max(1, round(height * scale))), Image.Resampling.LANCZOS
                )
        except Exception:
            raise ValidationError("这一页预览失败，原件保持原样。") from None
