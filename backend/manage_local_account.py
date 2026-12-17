import argparse
from getpass import GetPassWarning, getpass
import os
import sys
import uuid
import warnings


def _new_password(hash_password):
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        password = getpass("New password (15-128 characters): ")
        if password != getpass("Confirm password: "):
            raise ValueError("Passwords do not match")
    return hash_password(password)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Manage the single local ClassMood AI account")
    parser.add_argument("command", choices=("create", "reset-password"))
    command = parser.parse_args(argv).command
    if os.environ.get("CLASSMOOD_AUTH_MODE", "").strip().lower() != "local":
        print("Set CLASSMOOD_AUTH_MODE=local in the shell first.", file=sys.stderr)
        return 1

    from app_config import CONFIG
    from local_auth import hash_password, local_mutation_guard, normalize_username
    from session_database import SessionDatabase

    try:
        database = SessionDatabase(CONFIG.session_database_file)
        database.initialize_local_accounts()
        exists = database.has_local_account()
        if command == "create":
            if exists:
                raise ValueError("A local account already exists. Use reset-password to change its password.")
            username = normalize_username(input("Username: "))
            if username is None:
                raise ValueError("Username must be 3-32 letters, digits, underscores or hyphens")
            if not database.create_local_account(str(uuid.uuid4()), username, _new_password(hash_password)):
                raise ValueError("A local account already exists")
            print("Local account created.")
        else:
            if not exists:
                raise ValueError("No local account. Use create first.")
            new_hash = _new_password(hash_password)
            with local_mutation_guard(CONFIG.data_dir):
                if not database.reset_local_password(new_hash):
                    raise ValueError("No local account. Use create first.")
            print("Password reset. Previous login sessions were revoked.")
    except (ValueError, TimeoutError, EOFError, GetPassWarning, KeyboardInterrupt) as error:
        print(str(error) if isinstance(error, (ValueError, TimeoutError)) else "A private interactive terminal is required.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
