"""Welcome service layer — pure welcome decisions, no discord objects.

The controller (extension) reads settings, resolves the channel/role and performs
the side effects; whether a member update should trigger a welcome is a pure
function of plain values.
"""

from __future__ import annotations

from core.models import WelcomeModeEnum


def should_welcome(
    mode: WelcomeModeEnum,
    *,
    before_pending: bool,
    after_pending: bool,
    before_role_ids: set[int],
    after_role_ids: set[int],
    monitor_rid: int | None,
    member_id: int,
    last_welcomed_id: int | None,
    joined: bool = False,
    before_unknown: bool = False,
) -> bool:
    """Decide whether a member update should trigger the welcome.

    - ``pending`` mode: the member passed the join gate (approval or
      screening) and this member wasn't just welcomed (the double-welcome
      race guard). That gate opens either when we first see the member
      already non-pending (a brand-new join, ``joined=True``, or an update
      with no cached prior state, ``before_unknown=True``) or when the
      pending flag clears.
    - ``role`` mode: the monitored role was gained. Uses set membership
      (deterministic); the original ``set.pop()`` check was order-dependent
      when several roles were gained at once.
    """
    if mode is WelcomeModeEnum.PENDING:
        if member_id == last_welcomed_id:
            return False
        if joined or before_unknown:
            return not after_pending
        return before_pending and not after_pending
    # ROLE is the only other value
    gained = after_role_ids - before_role_ids
    return (
        bool(gained) and monitor_rid is not None and monitor_rid in gained
    )
