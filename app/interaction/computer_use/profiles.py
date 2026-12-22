"""Opt-in, single-origin browser state for an account already verified by the server."""

import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from playwright.async_api import Browser, Route

from app.contracts import Scope

from .transport import https


class ProfileStore:
    """A dedicated worker volume and key are required. Public preview jobs never use a profile."""

    def __init__(self, directory: Path, key: bytes, origin: str):
        if not https(origin) or origin != "https://" + str(urlsplit(origin).hostname):
            raise ValueError("expected one exact HTTPS origin")
        self.origin = origin
        self.directory = directory
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.cipher = AESGCM(key)

    async def restrict(self, route: Route):
        if route.request.url.startswith(self.origin + "/") and route.request.method in {
            "GET",
            "HEAD",
        }:
            await route.fallback()
        else:
            await route.abort()

    @asynccontextmanager
    async def context(self, browser: Browser, scope: Scope, **options):
        if scope.account_id is None:
            raise ValueError("an authenticated account is required")
        binding = (
            f"v1/{scope.user_id}/{scope.assistant_id}/{scope.account_id}/{self.origin}".encode()
        )
        path = self.directory / hashlib.sha256(binding).hexdigest()
        with path.with_suffix(".lock").open("ab") as lease:
            # The kernel releases this lock even on SIGKILL. Only complete state replaces the file.
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
            saved = None
            if path.exists():
                record = path.read_bytes()
                saved = json.loads(self.cipher.decrypt(record[:12], record[12:], binding))
            context = await browser.new_context(storage_state=saved, **options)
            try:
                await context.route("**/*", self.restrict)
                yield context
                state = await context.storage_state()
                state["origins"] = [v for v in state["origins"] if v["origin"] == self.origin]
                state["cookies"] = [
                    c
                    for c in state["cookies"]
                    if c["secure"] and c["domain"] == urlsplit(self.origin).hostname
                ]
                plaintext = json.dumps(state).encode()
                if len(plaintext) > 1024 * 1024:
                    raise ValueError("profile too large")
                nonce = os.urandom(12)
                record = nonce + self.cipher.encrypt(nonce, plaintext, binding)
                with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as tmp:
                    tmp.write(record)
                try:
                    os.replace(tmp.name, path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
            finally:
                await context.close()
