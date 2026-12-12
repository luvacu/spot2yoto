"""Reconcile prepared writes without ever replaying a remote mutation."""

from spot2yoto.manifest import remote_fingerprint


def reconcile_card(db, yoto, account_id: str, card_id: str) -> bool:
    for write in db.unresolved(account_id, card_id):
        try:
            actual = remote_fingerprint(yoto.get_content(card_id))
        except Exception:  # noqa: BLE001 - fail closed across provider boundaries
            return False
        if actual == write["intended_hash"]:
            db.confirm_write(write["id"])
        else:
            db.mark_write(
                write["id"],
                "unconfirmed" if actual == write["before_hash"] else "conflict",
            )
            return False
    return True
