from contextlib import contextmanager
import errno
import os
import re
import secrets
import time

from werkzeug.security import check_password_hash, generate_password_hash

from app_config import LOCAL_MUTATION_LOCK


PASSWORD_METHOD = "scrypt:131072:8:1"
USERNAME_PATTERN = re.compile(r"[a-zA-Z0-9_-]{3,32}")


@contextmanager
def local_mutation_guard(data_dir, timeout=10):
    """Serialize password resets with admitted browser writes across processes."""
    if os.name == "nt":
        import msvcrt

        def lock(handle):
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        def lock(handle):
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    deadline = time.monotonic() + timeout
    with open(os.path.join(data_dir, LOCAL_MUTATION_LOCK), "a+b") as handle:
        while True:
            try:
                handle.seek(0)
                lock(handle)
                break
            except OSError as error:
                if error.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError("Local write in progress; retry shortly") from error
                time.sleep(0.05)
        # Closing the file also releases the lock after a process exit.
        yield


def normalize_username(username):
    if isinstance(username, str) and USERNAME_PATTERN.fullmatch(username.strip()):
        return username.strip().lower()
    return None


def valid_password(password):
    return isinstance(password, str) and 15 <= len(password) <= 128 and not any(
        0xD800 <= ord(char) <= 0xDFFF for char in password
    )


def hash_password(password):
    if not valid_password(password):
        raise ValueError("Password must contain 15 to 128 characters")
    return generate_password_hash(password, method=PASSWORD_METHOD)


def authenticate_local(database, username, password, clock):
    account, retry_after = database.reserve_local_login_attempt(clock())
    if account is None:
        return None, None, retry_after
    username = normalize_username(username)
    if not valid_password(password):
        return None, None, 0
    # Check the password even for a different username to avoid disclosing the account name.
    if not check_password_hash(account["password_hash"], password) or username != account["username"]:
        return None, None, 0
    login_id = secrets.token_urlsafe(32)
    if not database.start_local_login(login_id, account["id"], account["credential_version"], clock()):
        return None, None, 0
    return {"id": account["id"], "username": username}, login_id, 0
