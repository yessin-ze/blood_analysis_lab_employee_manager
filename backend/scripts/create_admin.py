from __future__ import annotations

import getpass
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import select
from app.core.security import MIN_PASSWORD_LEN, hash_password
from app.db.session import SessionLocal
from app.models.auth import AdminUser


def main() -> None:
    username = input("Admin username (e.g. secretary): ").strip().lower()
    if not username:
        sys.exit("Username cannot be empty.")

    pw1 = getpass.getpass(f"Password (at least {MIN_PASSWORD_LEN} chars): ")
    if len(pw1) < MIN_PASSWORD_LEN:
        sys.exit(f"Password must be at least {MIN_PASSWORD_LEN} characters.")
    pw2 = getpass.getpass("Confirm password: ")
    if pw1 != pw2:
        sys.exit("Passwords do not match.")

    with SessionLocal() as db:
        existing = db.scalar(select(AdminUser).where(AdminUser.username == username))
        if existing:
            existing.password_hash = hash_password(pw1)
            existing.is_active = True
            print(f"Updated password for existing admin '{username}'.")
        else:
            db.add(AdminUser(username=username, password_hash=hash_password(pw1)))
            print(f"Created admin user '{username}'.")
        db.commit()


if __name__ == "__main__":
    main()