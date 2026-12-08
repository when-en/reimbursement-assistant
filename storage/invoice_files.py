from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import re
from threading import Event
from uuid import uuid4

from core.models import StorageError, ValidationError


FORMATS = {"pdf", "jpg", "jpeg", "png"}
STORED_NAME = re.compile(r"[0-9a-f]{32}\.(?:pdf|jpg|jpeg|png)\Z")


class ImportStopped(Exception):
    pass


@dataclass(frozen=True)
class StagedFile:
    source_name: str
    extension: str
    digest: str
    size: int
    storage_name: str
    staging_path: Path


def matching_header(extension: str, header: bytes) -> bool:
    if extension == "pdf":
        return b"%PDF-" in header
    if extension == "png":
        return header.startswith(b"\x89PNG\r\n\x1a\n")
    return header.startswith(b"\xff\xd8\xff")


class InvoiceStorage:
    def __init__(self, directory: Path):
        self.directory = directory

    def path(self, storage_name: str) -> Path:
        if not STORED_NAME.fullmatch(storage_name):
            raise StorageError("保存的原件路径无效。")
        return self.directory / storage_name

    @contextmanager
    def stage(self, source: Path, stop: Event):
        extension = source.suffix.lower().lstrip(".")
        try:
            is_directory = source.is_dir()
        except OSError:
            raise ValidationError("无法访问此路径，请检查文件权限。") from None
        if is_directory:
            raise ValidationError("此项是子目录。文件夹导入只处理当前层文件。")
        if extension not in FORMATS:
            raise ValidationError("不支持此文件格式。请选择 PDF、JPG、JPEG 或 PNG。")
        storage_name = f"{uuid4().hex}.{extension}"
        staging = self.directory / f".{storage_name}.part"
        digest = sha256()
        size = 0
        try:
            if stop.is_set():
                raise ImportStopped()
            try:
                original = source.open("rb")
            except FileNotFoundError:
                raise ValidationError("找不到原始文件。") from None
            except OSError:
                raise ValidationError("无法读取原始文件，请检查权限或文件占用。") from None
            with original:
                before = os.fstat(original.fileno())
                header = original.read(1024)
                if not matching_header(extension, header):
                    raise ValidationError("文件内容与扩展名不符，或文件头已损坏。")
                original.seek(0)
                self.directory.mkdir(parents=True, exist_ok=True)
                with staging.open("xb") as stream:
                    while chunk := original.read(1024 * 1024):
                        if stop.is_set():
                            raise ImportStopped()
                        digest.update(chunk)
                        stream.write(chunk)
                        size += len(chunk)
                    stream.flush()
                    os.fsync(stream.fileno())
                after = os.fstat(original.fileno())
                if size != before.st_size or before.st_mtime_ns != after.st_mtime_ns:
                    raise ValidationError("原始文件在复制过程中发生变化，请重新导入。")
            yield StagedFile(source.name, extension, digest.hexdigest(), size, storage_name, staging)
        except OSError as exc:
            reason = "存储空间不足。" if exc.errno == 28 else "无法完成原件复制，请检查文件及本机数据目录权限。"
            raise StorageError(reason) from None
        finally:
            try:
                staging.unlink(missing_ok=True)
            except OSError:
                pass

    def publish(self, staged: StagedFile) -> Path:
        target = self.path(staged.storage_name)
        os.replace(staged.staging_path, target)
        return target


    @staticmethod
    def verify(path: Path, expected_digest: str, stop: Event) -> None:
        digest = sha256()
        try:
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    if stop.is_set():
                        raise ImportStopped()
                    digest.update(chunk)
        except OSError:
            raise ValidationError("无法读取本机保存的原件，请检查文件状态。") from None
        if digest.hexdigest() != expected_digest:
            raise ValidationError("保存的原件内容已变化。请移除该记录，再从可信原件重新导入。")

    def restore(self, staged: StagedFile, storage_name: str) -> None:
        os.replace(staged.staging_path, self.path(storage_name))

    def quarantine_unregistered(self, known: set[str]) -> None:
        try:
            if not self.directory.is_dir():
                return
            for path in self.directory.iterdir():
                if not STORED_NAME.fullmatch(path.name) or path.name in known or not path.is_file():
                    continue
                quarantine = self.directory / "orphaned"
                quarantine.mkdir(exist_ok=True)
                os.replace(path, quarantine / f"{uuid4().hex}-{path.name}")
        except OSError:
            raise StorageError("无法检查未完成的原件，请检查本机数据目录权限。") from None

    @staticmethod
    def discard(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
