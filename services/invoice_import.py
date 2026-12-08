from dataclasses import replace
from pathlib import Path
from threading import Event

from core.invoices import Progress, Recognition
from core.models import AppError
from database.invoice_repository import InvoiceRepository
from services.recognition import recognize
from storage.invoice_files import ImportStopped, InvoiceStorage


def expand_paths(paths: list[Path]) -> list[Path]:
    expanded = []
    for path in paths:
        try:
            children = sorted(path.iterdir(), key=lambda child: child.name.casefold()) if path.is_dir() else []
        except OSError:
            children = []
        expanded.extend(children or [path])
    return expanded


class InvoiceImportService:
    def __init__(self, repository: InvoiceRepository, storage: InvoiceStorage):
        self.repository = repository
        self.storage = storage

    def execute(self, batch_id: int, inputs: list[Path] | list[int], *,
                retry: bool, stop: Event, progress) -> Progress:
        paths = inputs if retry else expand_paths(inputs)
        state = Progress(len(paths))
        progress(replace(state))
        self.repository.recover_orphans(self.storage)
        job_id = self.repository.start_job(batch_id, "retry" if retry else "import", len(paths))
        outcome = "finished"
        try:
            for value in paths:
                if stop.is_set():
                    raise ImportStopped()
                state.current_name = "保存的原件" if retry else value.name
                progress(replace(state))
                try:
                    attempt = self.repository.retry(batch_id, job_id, value) if retry else self._import(batch_id, job_id, value, stop)
                    state.current_name = attempt.input_name
                    progress(replace(state))
                    if attempt.status == "pending":
                        path = self.storage.path(attempt.storage_name)
                        try:
                            if attempt.expected_digest:
                                self.storage.verify(path, attempt.expected_digest, stop)
                            result = recognize(path, stop)
                        except ImportStopped:
                            raise
                        except AppError as error:
                            result = Recognition("failed", str(error))
                        except Exception:
                            result = Recognition("failed", "读取原件时出现异常，可重新识别。")
                        if stop.is_set():
                            raise ImportStopped()
                        self.repository.store_recognition(attempt, result)
                    invoices, recognized, partial, failed, suspected, confirmed, review = self.repository.attempt_counts(attempt)
                    state.invoices += invoices
                    state.recognized += recognized
                    state.partial += partial
                    state.failed += failed
                    state.suspected += suspected
                    state.confirmed += confirmed
                    state.review += review
                except AppError as error:
                    state.failed += 1
                    state.errors.append(f"{state.current_name}：{error}")
                state.processed_files += 1
                progress(replace(state, errors=list(state.errors)))
        except ImportStopped:
            outcome = "cancelled"
        except Exception:
            outcome = "failed"
            raise
        finally:
            self.repository.finish_job(job_id, outcome)
        return state

    def _import(self, batch_id: int, job_id: int, path: Path, stop: Event):
        try:
            with self.storage.stage(path, stop) as staged:
                attempt = self.repository.register(batch_id, job_id, staged, self.storage)
        except AppError as error:
            try:
                if path.is_dir() and next(path.iterdir(), None) is None:
                    return self.repository.reject(batch_id, job_id, path.name, "文件夹为空。")
            except OSError:
                return self.repository.reject(batch_id, job_id, path.name, "无法读取文件夹，请检查访问权限。")
            return self.repository.reject(batch_id, job_id, path.name, str(error))
        return attempt
