"""Remove a never-submitted draft while preserving minimal audit and AI usage."""
from datetime import datetime, timedelta, timezone
from hashlib import file_digest
import re

from fastapi import HTTPException
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from . import approval_sla, finance, travel
from .invoice_vision import _PROJECT_LOCK, _attempts
from .models import (
    AuditLog, ChatMessageSource, ExtractionRun, Invoice, InvoiceApproval, InvoiceCorrection,
    InvoiceEmbedding, InvoiceFile, InvoiceFlag, InvoiceItem, InvoiceLookup, InvoiceMessage,
    Notification, ValidationResult,
)


def _preserve_vision_usage(db, runs, invoice, now):
    for run in runs:
        for entry in _attempts(run).values():
            reserved = datetime.fromisoformat(entry['reserved_at'])
            if entry['status'] == 'in_progress' and reserved > now - timedelta(minutes=1):
                raise HTTPException(409, 'Hóa đơn đang được Gemini xử lý. Hãy thử lại sau.')
            if reserved > now - timedelta(days=1):
                db.add(AuditLog(entity_type='vision_quota', action='vision.reserve.' + entry['model'],
                                created_at=reserved))
            if cooldown := entry.get('cooldown_until'):
                until = datetime.fromisoformat(cooldown)
                if until > now:
                    db.add(AuditLog(entity_type='vision_quota', action='vision.cooldown', created_at=until))
            if entry.get('origin') == 'upload':
                db.add(AuditLog(entity_type='vision_quota', action='vision.source.' + invoice.source_file.checksum_sha256,
                                actor_id=invoice.source_file.uploaded_by))


def delete_draft_invoice(db, invoice_id, user_id, root, *, was_submitted):
    root = root.resolve()
    quarantine = root / f'.deleted-invoice-{invoice_id}'
    try:
        invoice = db.scalar(select(Invoice).where(Invoice.id == invoice_id)
                            .with_for_update(nowait=True).execution_options(populate_existing=True))
    except DBAPIError as exc:
        if getattr(exc.orig, 'sqlstate', None) == '55P03':
            raise HTTPException(409, 'Hóa đơn đang được xử lý. Hãy thử lại sau.') from None
        raise
    if invoice is None and db.scalar(select(AuditLog.id).where(
            AuditLog.actor_id == user_id, AuditLog.entity_type == 'invoice',
            AuditLog.action == 'invoice.deleted', AuditLog.entity_id == invoice_id).limit(1)):
        return _purge(quarantine)
    if invoice is None or invoice.source_file.uploaded_by != user_id:
        raise HTTPException(404, 'Không tìm thấy hóa đơn thuộc quyền quản lý của bạn.')
    if invoice.approval_status != 'draft' or was_submitted():
        raise HTTPException(409, 'Chỉ được hủy hóa đơn nháp chưa từng gửi phê duyệt.')
    if (db.scalar(select(InvoiceApproval.id).where(InvoiceApproval.invoice_id == invoice_id).limit(1))
            or db.scalar(select(approval_sla.SLACycle.id).where(approval_sla.SLACycle.invoice_id == invoice_id).limit(1))):
        raise HTTPException(409, 'Hóa đơn đã có lịch sử phê duyệt.')
    if db.scalar(select(travel.TravelExpense.id).where(travel.TravelExpense.invoice_id == invoice_id).limit(1)):
        raise HTTPException(409, 'Hóa đơn đang liên kết với hồ sơ công tác.')

    file = invoice.source_file
    if (not re.fullmatch(r'[0-9a-f-]{36}\.(?:jpg|png|pdf|xml)', file.storage_key)
            or db.scalar(select(InvoiceFile.id).where(InvoiceFile.id != file.id,
                InvoiceFile.storage_key == file.storage_key).limit(1))):
        raise HTTPException(409, 'Không xác định được tệp riêng của hóa đơn để xóa an toàn.')
    source = root / file.storage_key
    if quarantine.is_file() and not quarantine.is_symlink() and not source.exists() and not source.is_symlink():
        with quarantine.open('rb') as stored:
            if file_digest(stored, 'sha256').hexdigest() != file.checksum_sha256:
                raise HTTPException(409, 'Không xác định được tệp cách ly của hóa đơn.')
        quarantine.rename(source)  # Recover a rename interrupted before commit.
    if (source.is_symlink() or source.resolve().parent != root
            or (source.exists() and not source.is_file()) or quarantine.exists() or quarantine.is_symlink()):
        raise HTTPException(409, 'Đường dẫn tệp hóa đơn không hợp lệ.')
    moved = False
    if db.get_bind().dialect.name == 'postgresql':
        db.execute(text('SELECT pg_advisory_xact_lock(:key)'), {'key': _PROJECT_LOCK})
    runs = db.scalars(select(ExtractionRun).where(ExtractionRun.invoice_id == invoice_id)).all()
    _preserve_vision_usage(db, runs, invoice, datetime.now(timezone.utc))
    try:
        for model in (ChatMessageSource, InvoiceMessage, InvoiceItem, ValidationResult, InvoiceCorrection,
                      InvoiceFlag, InvoiceEmbedding, InvoiceLookup, Notification, finance.ExpenseAssignment, ExtractionRun):
            db.execute(delete(model).where(model.invoice_id == invoice_id))
        db.execute(delete(finance.FinanceHistory).where(finance.FinanceHistory.entity_type == 'category',
                                                       finance.FinanceHistory.entity_id == invoice_id))
        db.execute(delete(Invoice).where(Invoice.id == invoice_id))
        db.execute(delete(InvoiceFile).where(InvoiceFile.id == file.id))
        db.add(AuditLog(actor_id=user_id, action='invoice.deleted', entity_type='invoice', entity_id=invoice_id))
        db.flush()
        if source.exists():
            source.rename(quarantine)
            moved = True
    except Exception:
        db.rollback()
        if moved:
            quarantine.rename(source)
        raise
    try:
        db.commit()
    except Exception:
        db.rollback()
        # A disconnected commit may already have succeeded. Restore only if
        # the database confirms the invoice still exists.
        if moved and db.scalar(select(Invoice.id).where(Invoice.id == invoice_id)) is not None:
            quarantine.rename(source)
        raise
    return _purge(quarantine) if moved else True


def _purge(quarantine):
    if quarantine.is_symlink():
        return False
    try:
        quarantine.unlink(missing_ok=True)
    except OSError:
        return False
    return True
