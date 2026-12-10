"""Additive migration for the CARE Wallet subsystem (D-032): make the "Wallet"
payment method real — a stored balance, a transaction ledger, customer-approved
payment requests, and notifications.

Part 1 (and Phase 5) had no wallet concept: 'WALLET' was only a label on an
AK_PAYMENT row. This adds four new tables, additively and idempotently (safe to
re-run) — no existing table or row is touched:

  AK_WALLET            one wallet per passenger; BALANCE_USD >= 0
  AK_WALLET_TXN        immutable ledger (TOPUP / CHARGE / REFUND), links to AK_PAYMENT
  AK_PAYMENT_REQUEST   a staff-initiated charge the passenger must approve in the portal
  AK_NOTIFICATION      per-account notifications (pending request, approved, declined, top-up)

FKs to AK_PAYMENT use ON DELETE SET NULL so voiding a payment never breaks the ledger.

Run from the care_backend directory so `config` (.env) loads:
    .venv/bin/python scripts/migrate_wallet.py
"""
from config import settings
from utilities import db


def _table_exists(table: str) -> bool:
    return db.query_one(
        """
        SELECT 1 FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
        """,
        (settings.DB_NAME, table),
    ) is not None


def _create(table: str, ddl: str) -> None:
    if _table_exists(table):
        print(f"  = {table} already present; skipping")
        return
    db.execute(ddl)
    print(f"  + {table} created")


def main() -> None:
    print(f"Migrating schema `{settings.DB_NAME}` on {settings.DB_HOST} (D-032, wallet)")

    _create("AK_WALLET", """
        CREATE TABLE AK_WALLET (
            WALLET_ID    INT           NOT NULL AUTO_INCREMENT COMMENT 'Surrogate PK of a wallet',
            PASSENGER_ID INT           NOT NULL              COMMENT 'FK to the owning passenger (one wallet per passenger)',
            BALANCE_USD  DECIMAL(10,2) NOT NULL DEFAULT 0.00 COMMENT 'Current wallet balance in USD',
            CREATED_AT   DATETIME      NOT NULL              COMMENT 'When the wallet was opened',
            UPDATED_AT   DATETIME      NOT NULL              COMMENT 'Last balance change',
            CONSTRAINT AK_WALLET_PK PRIMARY KEY (WALLET_ID),
            CONSTRAINT AK_WALLET_PAX_UN UNIQUE (PASSENGER_ID),
            CONSTRAINT CK_WALLET_BAL CHECK (BALANCE_USD >= 0),
            CONSTRAINT FK_WALLET_PAX FOREIGN KEY (PASSENGER_ID) REFERENCES AK_PASSENGER (PASSENGER_ID)
        ) ENGINE=InnoDB COMMENT='CARE Wallet: one stored-value balance per passenger (D-032)'
    """)

    _create("AK_WALLET_TXN", """
        CREATE TABLE AK_WALLET_TXN (
            TXN_ID             INT           NOT NULL AUTO_INCREMENT COMMENT 'Surrogate PK of a wallet transaction',
            WALLET_ID          INT           NOT NULL              COMMENT 'FK to the wallet',
            TXN_TYPE           VARCHAR(10)   NOT NULL              COMMENT 'TOPUP, CHARGE or REFUND',
            AMOUNT_USD         DECIMAL(10,2) NOT NULL              COMMENT 'Transaction amount (always > 0; type gives direction)',
            BALANCE_AFTER_USD  DECIMAL(10,2) NOT NULL              COMMENT 'Wallet balance immediately after this transaction',
            RELATED_PAYMENT_ID INT               NULL              COMMENT 'FK to the AK_PAYMENT this txn settled (CHARGE/REFUND); NULL for TOPUP or if voided',
            NOTE               VARCHAR(200)      NULL              COMMENT 'Free-text note (e.g. top-up source, group paid)',
            CREATED_AT         DATETIME      NOT NULL              COMMENT 'When the transaction happened',
            CREATED_BY         INT               NULL              COMMENT 'Account that initiated it (staff top-up/charge); NULL for passenger self-serve',
            CONSTRAINT AK_WALLET_TXN_PK PRIMARY KEY (TXN_ID),
            CONSTRAINT CK_WTXN_TYPE CHECK (TXN_TYPE IN ('TOPUP','CHARGE','REFUND')),
            CONSTRAINT CK_WTXN_AMT CHECK (AMOUNT_USD > 0),
            CONSTRAINT CK_WTXN_BAL CHECK (BALANCE_AFTER_USD >= 0),
            CONSTRAINT FK_WTXN_WALLET FOREIGN KEY (WALLET_ID) REFERENCES AK_WALLET (WALLET_ID),
            CONSTRAINT FK_WTXN_PAYMENT FOREIGN KEY (RELATED_PAYMENT_ID) REFERENCES AK_PAYMENT (PAYMENT_ID) ON DELETE SET NULL,
            CONSTRAINT FK_WTXN_CREATEDBY FOREIGN KEY (CREATED_BY) REFERENCES AK_USER_ACCOUNT (ACCOUNT_ID)
        ) ENGINE=InnoDB COMMENT='Immutable wallet ledger; one row per balance change (D-032)'
    """)

    _create("AK_PAYMENT_REQUEST", """
        CREATE TABLE AK_PAYMENT_REQUEST (
            REQUEST_ID        INT           NOT NULL AUTO_INCREMENT COMMENT 'Surrogate PK of a wallet payment request',
            GROUP_ID          INT           NOT NULL              COMMENT 'FK to the group the payment is for',
            PASSENGER_ID      INT           NOT NULL              COMMENT 'FK to the wallet owner who must approve',
            AMOUNT_USD        DECIMAL(10,2) NOT NULL              COMMENT 'Requested amount (always > 0)',
            PAYMENT_TYPE      VARCHAR(10)   NOT NULL DEFAULT 'PAYMENT' COMMENT 'PAYMENT (charge) or REFUND (to wallet)',
            STATUS            VARCHAR(10)   NOT NULL DEFAULT 'PENDING'  COMMENT 'PENDING, APPROVED, DECLINED or CANCELLED',
            CREATED_AT        DATETIME      NOT NULL              COMMENT 'When staff raised the request',
            CREATED_BY        INT               NULL              COMMENT 'Staff account that raised it',
            RESOLVED_AT       DATETIME          NULL              COMMENT 'When the passenger approved/declined, or staff cancelled',
            RESULT_PAYMENT_ID INT               NULL              COMMENT 'FK to the AK_PAYMENT created on approval; NULL otherwise/if voided',
            CONSTRAINT AK_PAYMENT_REQUEST_PK PRIMARY KEY (REQUEST_ID),
            CONSTRAINT CK_PAYREQ_AMT CHECK (AMOUNT_USD > 0),
            CONSTRAINT CK_PAYREQ_TYPE CHECK (PAYMENT_TYPE IN ('PAYMENT','REFUND')),
            CONSTRAINT CK_PAYREQ_STATUS CHECK (STATUS IN ('PENDING','APPROVED','DECLINED','CANCELLED')),
            CONSTRAINT FK_PAYREQ_GROUP FOREIGN KEY (GROUP_ID) REFERENCES AK_GUEST_GROUP (GROUP_ID),
            CONSTRAINT FK_PAYREQ_PAX FOREIGN KEY (PASSENGER_ID) REFERENCES AK_PASSENGER (PASSENGER_ID),
            CONSTRAINT FK_PAYREQ_CREATEDBY FOREIGN KEY (CREATED_BY) REFERENCES AK_USER_ACCOUNT (ACCOUNT_ID),
            CONSTRAINT FK_PAYREQ_PAYMENT FOREIGN KEY (RESULT_PAYMENT_ID) REFERENCES AK_PAYMENT (PAYMENT_ID) ON DELETE SET NULL
        ) ENGINE=InnoDB COMMENT='Staff-initiated wallet charge awaiting the passenger''s approval (D-032)'
    """)

    _create("AK_NOTIFICATION", """
        CREATE TABLE AK_NOTIFICATION (
            NOTIFICATION_ID    INT          NOT NULL AUTO_INCREMENT COMMENT 'Surrogate PK of a notification',
            ACCOUNT_ID         INT          NOT NULL              COMMENT 'FK to the recipient login account (staff or passenger)',
            KIND               VARCHAR(30)  NOT NULL              COMMENT 'PAYMENT_REQUEST, PAYMENT_APPROVED, PAYMENT_DECLINED, WALLET_TOPUP, etc.',
            TITLE              VARCHAR(120) NOT NULL              COMMENT 'Short headline',
            BODY               VARCHAR(255)     NULL              COMMENT 'Longer text',
            RELATED_REQUEST_ID INT              NULL              COMMENT 'FK to the payment request this notifies about, if any',
            IS_READ            CHAR(1)      NOT NULL DEFAULT 'F'  COMMENT 'T once the recipient has read it',
            CREATED_AT         DATETIME     NOT NULL              COMMENT 'When the notification was raised',
            CONSTRAINT AK_NOTIFICATION_PK PRIMARY KEY (NOTIFICATION_ID),
            CONSTRAINT CK_NOTIF_READ CHECK (IS_READ IN ('T','F')),
            CONSTRAINT FK_NOTIF_ACCT FOREIGN KEY (ACCOUNT_ID) REFERENCES AK_USER_ACCOUNT (ACCOUNT_ID),
            CONSTRAINT FK_NOTIF_REQ FOREIGN KEY (RELATED_REQUEST_ID) REFERENCES AK_PAYMENT_REQUEST (REQUEST_ID) ON DELETE SET NULL
        ) ENGINE=InnoDB COMMENT='Per-account notifications; drives the portal bell and the staff request status (D-032)'
    """)

    total = db.query_one(
        "SELECT COUNT(*) AS c FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s",
        (settings.DB_NAME,),
    )["c"]
    print(f"Done. Schema now has {total} tables.")


if __name__ == "__main__":
    main()
