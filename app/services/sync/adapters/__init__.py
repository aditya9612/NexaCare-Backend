"""Sync Adapters package for Offline-First operations.
All adapters operate in flush-only mode (never commit).
"""
from app.services.sync.adapters.base import BaseSyncAdapter, AdapterResult
from app.services.sync.adapters.patient_adapter import SyncPatientAdapter
from app.services.sync.adapters.triage_adapter import SyncTriageAdapter
from app.services.sync.adapters.vitals_adapter import SyncVitalsAdapter
from app.services.sync.adapters.clinical_note_adapter import SyncClinicalNoteAdapter
from app.services.sync.adapters.attachment_adapter import SyncAttachmentAdapter
from app.services.sync.adapters.attendance_adapter import SyncAttendanceAdapter
from app.services.sync.adapters.appointment_adapter import SyncAppointmentAdapter

__all__ = [
    "BaseSyncAdapter",
    "AdapterResult",
    "SyncPatientAdapter",
    "SyncTriageAdapter",
    "SyncVitalsAdapter",
    "SyncClinicalNoteAdapter",
    "SyncAttachmentAdapter",
    "SyncAttendanceAdapter",
    "SyncAppointmentAdapter",
]
