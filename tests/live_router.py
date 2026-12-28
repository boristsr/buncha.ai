"""A buncha.ai in its own process, answering HTTPS on a port the kernel chose (#1212).

Two of these, pointed at each other, is the first time anything in this suite puts **two real routers on
one wire**. #1177 stage 1 has been tested only from one side of a mock: `tests/test_peering_handshake.py`
drives its dial through `httpx.MockTransport`, `tests/test_peering_catalog.py` invites a peer at an address
where nothing answers, and `tests/test_peer_catalog_door.py` checks the door and the pull against stubs in
the same process. Nothing there can see a TLS handshake, a trust store, a catalog arriving through the real
health cycle, or a federated request leaving this box on a real socket.

**Why a subprocess.** `config.get_settings()`, `db.get_session_factory()` and the engine are module
singletons, so a second router in the same interpreter would share the first one's settings and database.
Two boxes is the only shape a federation can be tested in.

**Why TLS, and why one throwaway CA.** `docs/peering.md` §5 makes a peer's address plain HTTPS, and the
dial verifies (`httpx.AsyncClient` with the default trust store). So plain HTTP is not a shortcut here — a
test that skipped TLS would be testing a request the shipped router cannot make. The certificate is
self-signed with `BasicConstraints(ca=True)` and a `127.0.0.1` subjectAltName, which makes it its own trust
anchor: the same file is passed to uvicorn as the server certificate, to the driver as `verify=`, and to
each router's environment as `SSL_CERT_FILE`, so both routers verify each other the way a real deployment
verifies a real CA. That is also the one part of a federation a mock transport structurally cannot
represent.

**What this does not do.** It does not clean up the data directories beyond the caller's `tmp_path`, and it
does not wait for the routers to shut down politely beyond a bounded SIGTERM: a child that will not stop is
killed, because a leaked router process holds a port and a database for the rest of the run.
"""
from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import ssl
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
CHILD = TESTS / "live_router_child.py"

#: How long a child gets to report the port it bound. A router's startup runs migrations, the identity
#: mint (#1177 §2) and the bootstrap admin, so this is generous on purpose: a slow box must not read as a
#: router that cannot boot.
BOOT_TIMEOUT_S = 90.0
POLL_S = 0.1


def make_tls(directory: Path) -> Path:
    """A self-signed certificate for `127.0.0.1` that is also its own trust anchor; returns its path.

    Marked `ca=True` so loading it as a verification store accepts it as the leaf's issuer — the leaf *is*
    the issuer, which is the standard way a throwaway CA stands in for a real one in a test. The SAN is an
    IP address rather than a name because every address here is `127.0.0.1`, and the hostname check that
    verifies it is one of the things this harness exists to exercise.
    """
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "buncha-live-federation-test")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "live-peer.pem"
    key_path = directory / "live-peer-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ))
    key_path.chmod(0o600)
    return cert_path


def ssl_context(cert: Path) -> ssl.SSLContext:
    """A client context that trusts exactly one certificate: the throwaway CA for this run.

    Passed to `httpx` as `verify=`, which is the form that does not raise its deprecation warning for a
    path, and which pins the trust store to the fixture rather than to the machine's CAs.
    """
    return ssl.create_default_context(cafile=str(cert))


def expect(response: httpx.Response, status: int) -> httpx.Response:
    """Fail with the router's own answer, not with a bare status code."""
    if response.status_code != status:
        raise RuntimeError(
            f"{response.request.method} {response.request.url} answered "
            f"{response.status_code}, expected {status}: {response.text[:400]}")
    return response


class LiveBox:
    """One child process answering HTTPS (or plain HTTP, for an engine) on a port it chose."""

    def __init__(self, name: str, proc: asyncio.subprocess.Process, port: int,
                 cert: Path | None, log_path: Path) -> None:
        self.name = name
        self.proc = proc
        self.port = port
        self.cert = cert
        self.log_path = log_path
        scheme = "https" if cert is not None else "http"
        self.base_url = f"{scheme}://127.0.0.1:{port}"
        self.client = httpx.AsyncClient(
            base_url=self.base_url,
            verify=ssl_context(cert) if cert is not None else True,
            timeout=30.0,
            follow_redirects=False,
        )

    async def bootstrap_token(self, *, username: str, password: str, label: str) -> str:
        """The documented headless bootstrap (`docs/admin-api.md`): CSRF login, then mint a token.

        The token is the only admin credential a child router can hand out, and minting it through the
        REST door is the point: a federation driven some other way (a row written straight into the
        database) would not exercise the same ownership rules the operator's own calls face.
        """
        page = expect(await self.client.get("/login"), 200).text
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page)
        if csrf is None:
            raise RuntimeError(f"{self.name}: the login page carried no CSRF token — {page[:200]}")
        signed_in = await self.client.post(
            "/login",
            data={"username": username, "password": password, "csrf_token": csrf.group(1)},
        )
        if signed_in.status_code not in (200, 303):
            raise RuntimeError(
                f"{self.name}: sign-in as {username!r} answered {signed_in.status_code}; the bootstrap "
                f"admin was not created, or the password did not match — {self.tail_log()}")
        minted = await self.client.post(
            "/admin/api/v1/tokens", json={"name": label, "expires_in_days": 1})
        token = expect(minted, 201).json()["token"]
        self.client.headers["Authorization"] = f"Bearer {token}"
        return token

    def tail_log(self, lines: int = 30) -> str:
        """The child's own output, for the failure message — a router that refuses a peer says why in its log.

        The refusals worth reading are in the router's structured log (`peer_catalog_refused`,
        `discovery_peer_catalog_refused`, `handshake_*`), not in the HTTP body the driver already has.
        """
        try:
            return "\n".join(self.log_path.read_text(encoding="utf-8",
                                                     errors="replace").splitlines()[-lines:])
        except OSError:
            return "(no log captured)"

    async def close(self) -> None:
        """Terminate, then kill. A leaked router holds a port and a database file for the rest of the run."""
        await self.client.aclose()
        if self.proc.returncode is not None:
            return
        self.proc.terminate()
        try:
            # uvicorn shuts down on SIGTERM; a bounded wait is enough, and a child that ignores it is
            # killed rather than left holding the port for the rest of the session.
            await asyncio.wait_for(self.proc.wait(), timeout=15.0)
        except TimeoutError:
            self.proc.kill()
            await self.proc.wait()


def _child_env(extra: dict[str, str]) -> dict[str, str]:
    """The child's environment: repo root and `tests/` importable, and whatever the caller adds.

    `PYTHONPATH` carries both because a child serving the router needs `buncha_ai` and the child's own
    `live_uvicorn`, while a child serving the echo engine needs the repo-root `scripts` package.
    """
    return {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO), str(TESTS)]), **extra}


def _read_if_exists(path: Path) -> str:
    """Sync on purpose: every caller wraps it in `asyncio.to_thread`, because a long test run must not
    block the loop on a file read."""
    return path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""


async def _await_port(proc: asyncio.subprocess.Process, port_file: Path, log_path: Path) -> int:
    """Read the port the child's uvicorn bound, and refuse to wait forever on a child that died.

    The child's own output is in the failure message because a router that will not boot says the reason
    there — a rejected bootstrap credential, an unreadable data directory, a lifespan that raised — and
    `SystemExit(3)` on its own names none of them. The loop is a poll because the fact being waited for is
    a file another process writes; nothing in this process can be signalled about it.
    """
    deadline = asyncio.get_running_loop().time() + BOOT_TIMEOUT_S
    # A poll, not an event: the fact being waited for is a file another process writes, and nothing in
    # this process can be signalled about it.
    while True:
        text = (await asyncio.to_thread(_read_if_exists, port_file)).strip()
        if text:
            return int(text)
        tail = "\n".join((await asyncio.to_thread(_read_if_exists, log_path)).splitlines()[-25:]) \
            or "(no output captured)"
        if proc.returncode is not None:
            raise RuntimeError(
                f"the live child exited with {proc.returncode} before it reported a port. "
                f"`SystemExit(3)` is uvicorn's startup failure; its own output says why:\n{tail}")
        if asyncio.get_running_loop().time() > deadline:
            proc.kill()
            raise RuntimeError(
                f"the live child had not bound a port within {BOOT_TIMEOUT_S:.0f}s:\n{tail}")
        await asyncio.sleep(POLL_S)


async def spawn(name: str, app_import: str, directory: Path, *, cert: Path | None = None,
                extra_env: dict[str, str] | None = None) -> LiveBox:
    """Start one app in a child process over TLS (or plain HTTP when no certificate is given)."""
    port_file = directory / f"{name}.port"
    log_path = directory / f"{name}.log"
    await asyncio.to_thread(port_file.write_text, "", encoding="utf-8")
    command = [sys.executable, str(CHILD), "--app", app_import, "--port-file", str(port_file)]
    if cert is not None:
        command += ["--certfile", str(cert), "--keyfile", str(cert.with_name(cert.stem + "-key.pem"))]
    log_handle = await asyncio.to_thread(log_path.open, "w", encoding="utf-8")
    proc = await asyncio.create_subprocess_exec(
        *command, cwd=REPO, env=_child_env(extra_env or {}),
        stdout=log_handle, stderr=asyncio.subprocess.STDOUT)
    try:
        port = await _await_port(proc, port_file, log_path)
    except Exception:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        raise
    finally:
        # The child holds its own duplicate of this fd from the moment it started, so closing ours does
        # not cut off its logging — and leaving it open would keep the file object alive per box.
        log_handle.close()
    return LiveBox(name, proc, port, cert, log_path)
