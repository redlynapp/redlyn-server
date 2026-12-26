"""Settings: a real off switch for the weekly NHTSA recall check.

- app_settings.auto_recall_checks: whether the `recall_check` job runs for the account. The
  column arrives with a server default of 0 (off), so a row made without it, by any code, starts
  off. Then every row that exists at upgrade time is set to 1: those accounts were being checked
  every week before the switch existed, and the upgrade mustn't quietly stop that. A new account
  signs up with it off (the model's default) and turns it on itself.
- Each existing row also moves to its account's next change number (users.sync_seq + 1, kept on
  both rows), so a phone that had already synced pulls the row again and sees the switch on. Its
  cached copy has no such field and reads as off; an incremental pull would never bring the row
  otherwise. Nothing else moves, and the field clock stays as it was, so an edit the person makes
  afterwards still wins.

One ADD COLUMN and three UPDATEs: no table rebuild, so the row and its foreign key are untouched.

Revision ID: 0021
Revises: 0020
Create Date: 2026-11-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("app_settings", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("auto_recall_checks", sa.Boolean(), server_default="0", nullable=False)
        )
    # Accounts from before the switch keep their weekly check; only rows made from now on start off.
    op.execute("UPDATE app_settings SET auto_recall_checks = 1")
    # And every phone hears of it: the row takes the account's next change number, so the next
    # pull from any cursor brings it again. (A settings row without its account can't exist, the
    # foreign key cascades; the guard only keeps a NULL out of a NOT NULL column.)
    op.execute(
        "UPDATE users SET sync_seq = sync_seq + 1 WHERE id IN (SELECT user_id FROM app_settings)"
    )
    op.execute(
        "UPDATE app_settings SET sync_seq = "
        "(SELECT sync_seq FROM users WHERE users.id = app_settings.user_id) "
        "WHERE user_id IN (SELECT id FROM users)"
    )


def downgrade() -> None:
    # The older code checks every account every week, as it did before the switch.
    with op.batch_alter_table("app_settings", schema=None) as batch_op:
        batch_op.drop_column("auto_recall_checks")
