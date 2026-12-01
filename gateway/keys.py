"""Gateway keys: the API key each person's WeKnora model entry uses (1 Dec 2026).

Fix note. Problem: WeKnora's model entries used each person's own Windmill token as their
API key, so the pipeline had to make a Windmill token for everyone. A Windmill job can't
(POST /users/tokens/create answers 403 to a job's token), so anyone without an entry had to
make one by hand in WeKnora, and the tokens ran out after a year. Why it matters: WeKnora
was a set-up step everyone had to understand, and each entry held a token that could do
anything that person can do in Windmill. Solution: the gateway gives each person their own
key, which it alone can check and which does nothing but call the gateway as them:

    ntk_<windmill user>_<signature>

The signature is an HMAC of the user name with a secret the gateway makes once and keeps in
its data volume (keys/secret). A key never expires; making a new secret (delete the file and
restart the gateway) cancels every key, and the next build makes new ones.

Calls made with a key come from WeKnora, which has no Windmill token to read the person's
Blythe variables with. So when a key is handed out (POST /keys, called with the person's own
Windmill token by f/dhr/O2/check_setup and create_wiki at every build), the gateway reads
their Blythe variables (u/<them>/blythe_*) and keeps a copy, encrypted with a key made from
the same secret, readable only by the gateway's user. Every build refreshes it, so a changed
Blythe password reaches the gateway at the next build.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from pathlib import Path

PREFIX = "ntk_"
USER = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


class Keys:
    def __init__(self, folder: Path):
        self.folder = folder

    def _secret(self) -> bytes:
        path = self.folder / "secret"
        if not path.exists():
            self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32))
        return bytes.fromhex(path.read_text().strip())

    def _signature(self, user: str) -> str:
        return hmac.new(self._secret(), f"key:{user}".encode(), hashlib.sha256).hexdigest()[:40]

    def key(self, user: str) -> str:
        if not USER.match(user):
            raise ValueError(f"Not a Windmill user name: {user!r}")
        return f"{PREFIX}{user}_{self._signature(user)}"

    def user_of(self, key: str) -> str | None:
        """The person a key belongs to; None if it isn't a valid key."""
        if not key.startswith(PREFIX):
            return None
        user, _, signature = key[len(PREFIX) :].rpartition("_")
        if not user or not USER.match(user):
            return None
        return user if hmac.compare_digest(signature, self._signature(user)) else None

    # --- the copy of each person's Blythe variables ---------------------------------------

    def _fernet(self):
        from cryptography.fernet import Fernet

        derived = hmac.new(self._secret(), b"accounts", hashlib.sha256).digest()
        return Fernet(base64.urlsafe_b64encode(derived))

    def save_variables(self, user: str, values: dict[str, str]) -> None:
        folder = self.folder / "accounts"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        token = self._fernet().encrypt(json.dumps(values).encode())
        path, temporary = folder / f"{user}.enc", folder / f".{user}.enc.new"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(token)
        temporary.replace(path)

    def variables(self, user: str) -> dict[str, str] | None:
        path = self.folder / "accounts" / f"{user}.enc"
        if not path.exists():
            return None
        return json.loads(self._fernet().decrypt(path.read_bytes()))
