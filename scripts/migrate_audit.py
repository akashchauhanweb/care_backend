"""Additive migration: append-only AUDIT TRAIL (security hardening, bonus tier — D-044).

Adds one table and four triggers that together give CARE a tamper-evident record of
who did what to the money and the accounts:

  AK_AUDIT_LOG            append-only table; every row is one event, tagged SOURCE:
                            'APP'     written from the request handler (utilities/audit.py)
                            'TRIGGER' written by the four triggers below

  AK_TRG_PAYMENT_AUDIT_AI AFTER INSERT ON AK_PAYMENT   -> PAYMENT_INSERT  (a payment/refund)
  AK_TRG_PAYMENT_AUDIT_AD AFTER DELETE ON AK_PAYMENT   -> PAYMENT_DELETE  (a void)
  AK_TRG_ACCOUNT_AUDIT_AI AFTER INSERT ON AK_USER_ACCOUNT -> ACCOUNT_INSERT (new login)
  AK_TRG_ACCOUNT_AUDIT_AU AFTER UPDATE ON AK_USER_ACCOUNT -> ACCOUNT_UPDATE (password /
                            active / must-change / username / security-answer change)

Why both layers: the app layer names the business event and always knows the actor from
the JWT; the trigger layer fires even if a write bypasses the app, so nothing can touch
AK_PAYMENT or AK_USER_ACCOUNT without leaving a row. A trigger can't see the JWT, so it
reads the actor from two session variables the app sets first (utilities/audit.set_actor):
@ak_actor_id, @ak_actor_name. Unset -> NULL, which is the fail-safe, not the norm.

The four indexes support the admin Audit-log screen's filters (actor / action / target /
time) and keep it responsive as the log grows — a justified use of indexing (bonus tier).

RDS: triggers need log_bin_trust_function_creators = 1 (set once in the custom parameter
group); plain DDL otherwise. Idempotent: the table is created only if absent, each trigger
is DROP ... IF EXISTS then CREATE. Sent via PyMySQL, which runs each single-statement
CREATE TRIGGER as one statement, so no DELIMITER is needed here (the mirror in
AK_Project_Part1_mysql.sql uses DELIMITER $$ because the mysql CLI loads that file).

Run from the care_backend directory so config (.env) loads:
    PYTHONPATH=. python scripts/migrate_audit.py          # create table + triggers
    PYTHONPATH=. python scripts/migrate_audit.py --down   # drop triggers + table
"""
import sys

from config import settings
from utilities import db

TABLE = "AK_AUDIT_LOG"

CREATE_TABLE = """
CREATE TABLE AK_AUDIT_LOG (
    AUDIT_ID         INT          NOT NULL AUTO_INCREMENT COMMENT 'Surrogate PK of an audit entry',
    OCCURRED_AT      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT 'When the event happened',
    SOURCE           VARCHAR(10)  NOT NULL              COMMENT 'APP (handler) or TRIGGER (DB integrity trail)',
    ACTION           VARCHAR(40)  NOT NULL              COMMENT 'Event name, e.g. LOGIN_OK, PAYMENT_INSERT, WALLET_APPROVE',
    ACTOR_ACCOUNT_ID INT              NULL              COMMENT 'Account that acted; NULL for anonymous or system',
    ACTOR_USERNAME   VARCHAR(120)     NULL              COMMENT 'Username snapshot at the time (survives a later rename)',
    TARGET_TYPE      VARCHAR(20)      NULL              COMMENT 'Entity kind acted on: PAYMENT, ACCOUNT, WALLET, GROUP or SESSION',
    TARGET_ID        INT              NULL              COMMENT 'Id of the target entity, when it has one',
    DETAILS          VARCHAR(500)     NULL              COMMENT 'Human-readable context; never a secret',
    CONSTRAINT AK_AUDIT_LOG_PK PRIMARY KEY (AUDIT_ID),
    CONSTRAINT CK_AUDIT_SOURCE CHECK (SOURCE IN ('APP','TRIGGER')),
    CONSTRAINT FK_AUDIT_ACTOR FOREIGN KEY (ACTOR_ACCOUNT_ID)
        REFERENCES AK_USER_ACCOUNT (ACCOUNT_ID) ON DELETE SET NULL,
    INDEX IX_AUDIT_OCCURRED (OCCURRED_AT),
    INDEX IX_AUDIT_ACTION (ACTION),
    INDEX IX_AUDIT_ACTOR (ACTOR_ACCOUNT_ID),
    INDEX IX_AUDIT_TARGET (TARGET_TYPE, TARGET_ID)
) ENGINE=InnoDB COMMENT='Append-only audit trail; APP + TRIGGER capture layers (D-044)'
"""

PAYMENT_INSERT = """
CREATE TRIGGER AK_TRG_PAYMENT_AUDIT_AI
AFTER INSERT ON AK_PAYMENT
FOR EACH ROW
INSERT INTO AK_AUDIT_LOG (SOURCE, ACTION, ACTOR_ACCOUNT_ID, ACTOR_USERNAME, TARGET_TYPE, TARGET_ID, DETAILS)
VALUES ('TRIGGER', 'PAYMENT_INSERT', @ak_actor_id, @ak_actor_name, 'PAYMENT', NEW.PAYMENT_ID,
        CONCAT(NEW.PAYMENT_TYPE, ' $', NEW.AMOUNT_USD, ' ', NEW.PAYMENT_METHOD, ', group ', NEW.GROUP_ID))
"""

PAYMENT_DELETE = """
CREATE TRIGGER AK_TRG_PAYMENT_AUDIT_AD
AFTER DELETE ON AK_PAYMENT
FOR EACH ROW
INSERT INTO AK_AUDIT_LOG (SOURCE, ACTION, ACTOR_ACCOUNT_ID, ACTOR_USERNAME, TARGET_TYPE, TARGET_ID, DETAILS)
VALUES ('TRIGGER', 'PAYMENT_DELETE', @ak_actor_id, @ak_actor_name, 'PAYMENT', OLD.PAYMENT_ID,
        CONCAT('voided ', OLD.PAYMENT_TYPE, ' $', OLD.AMOUNT_USD, ' ', OLD.PAYMENT_METHOD, ', group ', OLD.GROUP_ID))
"""

ACCOUNT_INSERT = """
CREATE TRIGGER AK_TRG_ACCOUNT_AUDIT_AI
AFTER INSERT ON AK_USER_ACCOUNT
FOR EACH ROW
INSERT INTO AK_AUDIT_LOG (SOURCE, ACTION, ACTOR_ACCOUNT_ID, ACTOR_USERNAME, TARGET_TYPE, TARGET_ID, DETAILS)
VALUES ('TRIGGER', 'ACCOUNT_INSERT', @ak_actor_id, @ak_actor_name, 'ACCOUNT', NEW.ACCOUNT_ID,
        CONCAT(NEW.ACCOUNT_TYPE, ' account ', NEW.USERNAME))
"""

# CONCAT_WS skips NULL parts, so DETAILS lists only the fields that actually changed.
ACCOUNT_UPDATE = """
CREATE TRIGGER AK_TRG_ACCOUNT_AUDIT_AU
AFTER UPDATE ON AK_USER_ACCOUNT
FOR EACH ROW
INSERT INTO AK_AUDIT_LOG (SOURCE, ACTION, ACTOR_ACCOUNT_ID, ACTOR_USERNAME, TARGET_TYPE, TARGET_ID, DETAILS)
VALUES ('TRIGGER', 'ACCOUNT_UPDATE', @ak_actor_id, @ak_actor_name, 'ACCOUNT', NEW.ACCOUNT_ID,
        CONCAT_WS(', ',
            IF(OLD.PASSWORD_HASH <> NEW.PASSWORD_HASH, 'password changed', NULL),
            IF(OLD.IS_ACTIVE <> NEW.IS_ACTIVE, CONCAT('active ', OLD.IS_ACTIVE, ' to ', NEW.IS_ACTIVE), NULL),
            IF(OLD.MUST_CHANGE_PASSWORD <> NEW.MUST_CHANGE_PASSWORD, CONCAT('must-change ', OLD.MUST_CHANGE_PASSWORD, ' to ', NEW.MUST_CHANGE_PASSWORD), NULL),
            IF(OLD.USERNAME <> NEW.USERNAME, CONCAT('username ', OLD.USERNAME, ' to ', NEW.USERNAME), NULL),
            IF(COALESCE(OLD.SECURITY_ANSWER_HASH,'') <> COALESCE(NEW.SECURITY_ANSWER_HASH,''), 'security answer set', NULL)
        ))
"""

TRIGGERS = [
    ("AK_TRG_PAYMENT_AUDIT_AI", PAYMENT_INSERT),
    ("AK_TRG_PAYMENT_AUDIT_AD", PAYMENT_DELETE),
    ("AK_TRG_ACCOUNT_AUDIT_AI", ACCOUNT_INSERT),
    ("AK_TRG_ACCOUNT_AUDIT_AU", ACCOUNT_UPDATE),
]


def _table_exists() -> bool:
    row = db.query_one(
        "SELECT 1 AS ok FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
        (settings.DB_NAME, TABLE),
    )
    return bool(row)


def up() -> None:
    print(f"Audit trail in `{settings.DB_NAME}` on {settings.DB_HOST}")
    if _table_exists():
        print(f"  = {TABLE} already present")
    else:
        db.execute(CREATE_TABLE.strip())
        print(f"  + {TABLE} created (4 indexes)")
    for name, ddl in TRIGGERS:
        db.execute(f"DROP TRIGGER IF EXISTS {name}")
        db.execute(ddl.strip())
        print(f"  + {name} created")
    print(f"Done ({len(TRIGGERS)} triggers).")


def down() -> None:
    print(f"Dropping audit trail from `{settings.DB_NAME}`")
    for name, _ in reversed(TRIGGERS):
        db.execute(f"DROP TRIGGER IF EXISTS {name}")
        print(f"  - {name} dropped")
    if _table_exists():
        db.execute(f"DROP TABLE {TABLE}")
        print(f"  - {TABLE} dropped")
    else:
        print(f"  = {TABLE} not present")
    print("Done.")


if __name__ == "__main__":
    (down if "--down" in sys.argv else up)()
