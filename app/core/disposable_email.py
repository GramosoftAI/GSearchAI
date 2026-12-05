"""Disposable and duplicate bot email detection, validation, and database cleanup."""

import logging
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from uuid import UUID

try:
    import disposable_email_domains
    _LIBRARY_BLOCKLIST: frozenset[str] = frozenset(
        d.strip().lower() for d in disposable_email_domains.blocklist if d and d.strip()
    )
except ImportError:  # pragma: no cover - defensive fallback if package not installed
    disposable_email_domains = None
    _LIBRARY_BLOCKLIST = frozenset()

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)
if disposable_email_domains is None:
    logger.warning(
        "disposable_email_domains package is not installed; falling back to EXTRA_DISPOSABLE_DOMAINS only."
    )

# Extra disposable / temporary / bot email domains explicitly blocked
EXTRA_DISPOSABLE_DOMAINS: frozenset[str] = frozenset(
    {
        "getcourier.dev",
        "fldubai.com",
        "datacircle.dev",
        "tempmail.com",
        "burnermail.io",
        "guerrillamailblock.com",
        "mytempemail.com",
        "fakeinbox.com",
        "mailpoof.com",
        "disposablemail.com",
        "10minutemail.net",
        "dropmail.me",
        "mailinator.com",
        "guerrillamail.com",
        "sharklasers.com",
        "yopmail.com",
        "trashmail.com",
        "temp-mail.org",
        "throwawaymail.com",
    }
)

# Combined blocklist from disposable_email_domains + EXTRA_DISPOSABLE_DOMAINS
DISPOSABLE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    _LIBRARY_BLOCKLIST | EXTRA_DISPOSABLE_DOMAINS
)

DISPOSABLE_EMAIL_ERROR_MESSAGE = (
    "Disposable or temporary email addresses are not allowed. "
    "Please use an authorized email address."
)


def normalize_email(email: Optional[str]) -> str:
    """Normalize an email address by stripping whitespace and lowercasing."""
    if not email:
        return ""
    return str(email).strip().lower()


def extract_email_domain(email: Optional[str]) -> str:
    """Extract the normalized domain part from an email address."""
    cleaned = normalize_email(email)
    if "@" not in cleaned:
        return ""
    local_part, domain = cleaned.rsplit("@", 1)
    if not local_part or not domain:
        return ""
    return domain.strip().rstrip(".")


def is_disposable_domain(domain: Optional[str]) -> bool:
    """
    Return True if the domain or any of its parent domains is in DISPOSABLE_EMAIL_DOMAINS.
    For example, 'sub.mailinator.com' matches 'mailinator.com'.
    """
    if not domain:
        return False
    clean_domain = str(domain).strip().lower().rstrip(".")
    if not clean_domain:
        return False

    parts = clean_domain.split(".")
    for idx in range(len(parts) - 1):
        candidate = ".".join(parts[idx:])
        if candidate in DISPOSABLE_EMAIL_DOMAINS:
            return True
    return clean_domain in DISPOSABLE_EMAIL_DOMAINS


def is_disposable_email(email: Optional[str]) -> bool:
    """Return True if the email address belongs to a disposable or bot domain."""
    domain = extract_email_domain(email)
    if not domain:
        return False
    return is_disposable_domain(domain)


def validate_authorized_email(email: Optional[str]) -> Tuple[bool, Optional[str]]:
    """
    Validate that an email is well-formed and NOT from a disposable/temporary domain.

    Returns:
        (True, None) if authorized, otherwise (False, error_message).
    """
    cleaned = normalize_email(email)
    if not cleaned or "@" not in cleaned:
        return False, "Invalid email address."

    domain = extract_email_domain(cleaned)
    if not domain or "." not in domain:
        return False, "Invalid email domain."

    if is_disposable_domain(domain):
        return False, DISPOSABLE_EMAIL_ERROR_MESSAGE

    return True, None


def is_extra_disposable_email_sql(email_column: Any):
    """
    Build a dialect-agnostic SQLAlchemy filter expression matching EXTRA_DISPOSABLE_DOMAINS
    (exact domain and subdomains).
    """
    email_clean = func.lower(func.coalesce(email_column, ""))
    clauses = []
    for domain in sorted(EXTRA_DISPOSABLE_DOMAINS):
        clauses.append(email_clean.like(f"%@{domain}"))
        clauses.append(email_clean.like(f"%@%.{domain}"))
    return or_(*clauses)


def filter_authorized_emails(emails: Iterable[str]) -> List[str]:
    """Return only authorized (non-disposable, non-empty) normalized emails, preserving order."""
    seen: Set[str] = set()
    authorized: List[str] = []
    for raw in emails:
        cleaned = normalize_email(raw)
        if not cleaned or cleaned in seen:
            continue
        if not is_disposable_email(cleaned):
            seen.add(cleaned)
            authorized.append(cleaned)
    return authorized


async def purge_disposable_and_duplicate_emails(
    db: AsyncSession,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Scan the database for:
      1. Users with disposable/bot email domains (DISPOSABLE_EMAIL_DOMAINS)
      2. Case-insensitive duplicate user email records (keeping the earliest created account)
      3. RegistrationOTP records belonging to disposable/bot email domains
      4. Orphaned tenants left behind after removing disposable/duplicate users

    If dry_run is False, removes them from the database in a single transaction.
    """
    from app.modules.auth.models import RegistrationOTP, Tenant, User

    # 1. Inspect all users
    user_rows = (
        await db.execute(
            select(User.id, User.email, User.tenant_id, User.created_at).order_by(
                User.created_at.asc()
            )
        )
    ).all()

    disposable_user_ids: List[UUID] = []
    disposable_emails: List[str] = []
    duplicate_user_ids: List[UUID] = []
    duplicate_emails: List[str] = []
    affected_tenant_ids: Set[UUID] = set()
    seen_normalized_emails: Set[str] = set()

    for user_id, email, tenant_id, _created_at in user_rows:
        norm = normalize_email(email)
        if is_disposable_email(norm):
            disposable_user_ids.append(user_id)
            disposable_emails.append(email)
            if tenant_id:
                affected_tenant_ids.add(tenant_id)
            continue

        if norm in seen_normalized_emails:
            duplicate_user_ids.append(user_id)
            duplicate_emails.append(email)
            if tenant_id:
                affected_tenant_ids.add(tenant_id)
        else:
            seen_normalized_emails.add(norm)

    # 2. Inspect RegistrationOTP records
    otp_rows = (
        await db.execute(select(RegistrationOTP.id, RegistrationOTP.email))
    ).all()
    disposable_otp_ids: List[UUID] = [
        otp_id for otp_id, otp_email in otp_rows if is_disposable_email(otp_email)
    ]

    user_ids_to_delete = disposable_user_ids + duplicate_user_ids
    removed_tenants_count = 0

    if not dry_run:
        if disposable_otp_ids:
            await db.execute(
                delete(RegistrationOTP).where(
                    RegistrationOTP.id.in_(disposable_otp_ids)
                )
            )

        if user_ids_to_delete:
            await db.execute(delete(User).where(User.id.in_(user_ids_to_delete)))

            # Clean up tenants that no longer have any remaining users
            if affected_tenant_ids:
                remaining_tenants_rows = (
                    await db.execute(
                        select(User.tenant_id)
                        .where(User.tenant_id.in_(affected_tenant_ids))
                        .distinct()
                    )
                ).all()
                remaining_tenant_ids = {row[0] for row in remaining_tenants_rows}
                orphaned_tenant_ids = list(affected_tenant_ids - remaining_tenant_ids)
                if orphaned_tenant_ids:
                    await db.execute(
                        delete(Tenant).where(Tenant.id.in_(orphaned_tenant_ids))
                    )
                    removed_tenants_count = len(orphaned_tenant_ids)

        await db.commit()

    summary = {
        "dry_run": dry_run,
        "disposable_users_count": len(disposable_user_ids),
        "duplicate_users_count": len(duplicate_user_ids),
        "removed_users_count": len(user_ids_to_delete),
        "removed_otps_count": len(disposable_otp_ids),
        "removed_tenants_count": removed_tenants_count,
        "disposable_emails": disposable_emails,
        "duplicate_emails": duplicate_emails,
    }

    if user_ids_to_delete or disposable_otp_ids:
        action = "Would remove" if dry_run else "Removed"
        logger.info(
            f"[DISPOSABLE_EMAIL_CLEANUP] {action} {len(disposable_user_ids)} disposable user(s), "
            f"{len(duplicate_user_ids)} duplicate user(s), {len(disposable_otp_ids)} OTP(s), "
            f"{removed_tenants_count} orphaned tenant(s)."
        )

    return summary
