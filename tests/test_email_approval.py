from backend.security.email_approval import EmailApprovalState


def make_state(participants: set[str]) -> EmailApprovalState:
    return EmailApprovalState(
        owner_identity="owner-1",
        get_participant_identities=lambda: participants,
    )


def stage_email(state: EmailApprovalState, *, now: float = 100.0) -> None:
    state.stage(
        "recipient@example.com",
        "Subject",
        "Message body",
        None,
        now=now,
    )


def test_only_owner_alone_can_approve_and_send_staged_draft() -> None:
    participants = {"owner-1"}
    state = make_state(participants)
    stage_email(state)

    assert state.record_transcript(
        "I approve this email.",
        is_final=True,
        now=101.0,
    )
    draft = state.take_approved_draft(now=102.0)

    assert draft is not None
    assert draft.to_email == "recipient@example.com"
    assert state.take_approved_draft(now=103.0) is None


def test_other_participant_invalidates_pending_approval() -> None:
    participants = {"owner-1"}
    state = make_state(participants)
    stage_email(state)
    participants.add("guest-1")

    assert not state.record_transcript(
        "I approve this email",
        is_final=True,
        now=101.0,
    )
    assert state.take_approved_draft(now=102.0) is None


def test_approval_is_rejected_if_room_changes_before_send() -> None:
    participants = {"owner-1"}
    state = make_state(participants)
    stage_email(state)
    assert state.record_transcript(
        "I approve this email",
        is_final=True,
        now=101.0,
    )
    participants.add("guest-1")

    assert state.take_approved_draft(now=102.0) is None


def test_non_owner_and_non_exact_phrase_cannot_approve() -> None:
    participants = {"owner-1"}
    state = make_state(participants)
    stage_email(state)

    assert not state.record_transcript(
        "approve email",
        is_final=True,
        now=101.0,
    )
    participants.clear()
    participants.add("guest-1")
    assert not state.record_transcript(
        "I approve this email",
        is_final=True,
        now=102.0,
    )
    assert state.take_approved_draft(now=103.0) is None


def test_partial_or_expired_approval_is_rejected() -> None:
    participants = {"owner-1"}
    state = make_state(participants)
    stage_email(state)

    assert not state.record_transcript(
        "I approve this email to the recipient",
        is_final=True,
        now=101.0,
    )
    assert not state.record_transcript(
        "I approve this email",
        is_final=True,
        now=401.0,
    )
    assert state.take_approved_draft(now=402.0) is None


def test_new_owner_speech_revokes_unconsumed_approval() -> None:
    state = make_state({"owner-1"})
    stage_email(state)
    assert state.record_transcript(
        "I approve this email",
        is_final=True,
        now=101.0,
    )

    assert not state.record_transcript(
        "Wait, cancel that",
        is_final=True,
        now=102.0,
    )
    assert state.take_approved_draft(now=103.0) is None


def test_unconfigured_owner_cannot_stage_email() -> None:
    state = EmailApprovalState(
        owner_identity="",
        get_participant_identities=lambda: {"owner-1"},
    )

    try:
        stage_email(state)
    except PermissionError:
        pass
    else:
        raise AssertionError("Email staging must fail without an owner identity.")


def test_unauthorized_room_cannot_retain_an_older_draft() -> None:
    participants = {"owner-1"}
    state = make_state(participants)
    stage_email(state)
    participants.add("guest-1")

    try:
        stage_email(state, now=101.0)
    except PermissionError:
        pass
    else:
        raise AssertionError("Email staging must fail when another participant is present.")

    participants.remove("guest-1")
    assert not state.record_transcript(
        "I approve this email",
        is_final=True,
        now=102.0,
    )
