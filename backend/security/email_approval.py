import re
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass


APPROVAL_PHRASE = "i approve this email"
APPROVAL_WINDOW_SECONDS = 300


@dataclass(frozen=True)
class EmailDraft:
    to_email: str
    subject: str
    message: str
    cc_email: str | None
    requested_at: float


@dataclass
class EmailApprovalState:
    owner_identity: str
    get_participant_identities: Callable[[], Collection[str]]
    pending_draft: EmailDraft | None = None
    approved_at: float | None = None

    def stage(
        self,
        to_email: str,
        subject: str,
        message: str,
        cc_email: str | None,
        *,
        now: float | None = None,
    ) -> EmailDraft:
        if not self._owner_is_only_participant():
            self.clear()
            raise PermissionError("Email drafting requires the authorized owner alone in the room.")

        draft = EmailDraft(
            to_email=to_email,
            subject=subject,
            message=message,
            cc_email=cc_email,
            requested_at=time.monotonic() if now is None else now,
        )
        self.pending_draft = draft
        self.approved_at = None
        return draft

    def record_transcript(
        self,
        transcript: str,
        *,
        is_final: bool,
        now: float | None = None,
    ) -> bool:
        draft = self.pending_draft
        if draft is None:
            return False

        moment = time.monotonic() if now is None else now
        if moment < draft.requested_at or moment - draft.requested_at > APPROVAL_WINDOW_SECONDS:
            self.clear()
            return False
        if not self._owner_is_only_participant():
            self.clear()
            return False
        if not is_final:
            if self.approved_at is not None:
                self.clear()
            return False

        normalized = " ".join(re.sub(r"[^a-z0-9]+", " ", transcript.casefold()).split())
        if normalized != APPROVAL_PHRASE:
            if self.approved_at is not None:
                self.clear()
            return False

        self.approved_at = moment
        return True

    def take_approved_draft(self, *, now: float | None = None) -> EmailDraft | None:
        draft = self.pending_draft
        moment = time.monotonic() if now is None else now
        if (
            draft is None
            or self.approved_at is None
            or moment < self.approved_at
            or moment - draft.requested_at > APPROVAL_WINDOW_SECONDS
            or not self._owner_is_only_participant()
        ):
            if draft is not None and (
                moment - draft.requested_at > APPROVAL_WINDOW_SECONDS
                or not self._owner_is_only_participant()
            ):
                self.clear()
            return None

        self.clear()
        return draft

    def clear(self) -> None:
        self.pending_draft = None
        self.approved_at = None

    def _owner_is_only_participant(self) -> bool:
        return bool(self.owner_identity) and set(self.get_participant_identities()) == {
            self.owner_identity
        }
