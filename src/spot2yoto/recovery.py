"""Reconcile prepared writes without ever replaying a remote mutation."""

from spot2yoto.manifest import matches_published_content, remote_fingerprint


def reconcile_card(db, yoto, account_id: str, card_id: str) -> bool:
    for write in db.unresolved(account_id, card_id):
        try:
            content = yoto.get_content(card_id)
            actual = remote_fingerprint(content)
            matches = actual == write["intended_hash"] or matches_published_content(
                write["intended"], content
            )
        except Exception:  # noqa: BLE001 - fail closed across provider boundaries
            return False
        if matches:
            db.confirm_write(write["id"], actual)
        else:
            db.mark_write(
                write["id"],
                "unconfirmed" if actual == write["before_hash"] else "conflict",
            )
            return False
    return True
