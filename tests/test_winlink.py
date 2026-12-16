"""Winlink: CMS login, LZHUF, the post office, and the RMS gateway.

The interop tests run wl2k-go's fbb package (the B2F code Pat uses) as the
client, built from tests/b2fclient; they're skipped where Go isn't installed.
"""

import asyncio
import os
import random
import shutil
import subprocess
from typing import cast

import pytest
from ax253 import Frame, FrameDecodeProtocol
from ax253.link import LinkConfig, LinkEndpoint

from base_aprs_client.winlink import (
    CmsServer,
    LoginError,
    RmsGateway,
    Store,
    Unreachable,
    cms,
    lzhuf,
    postoffice,
)

HERE = os.path.dirname(__file__)
PASSWORD = "secret"
GW = "N7DEM-11"
FAST = LinkConfig(t1=0.2, t2=0.01, t3=5, n2=5, n1=128)

# -- CMS login -------------------------------------------------------------


def test_challenge_response_byte_orders():
    # wl2k-go's fbb/secure_test.go vectors
    assert cms.challenge_response("23753528", "FOOBAR", "wl2k") == "72768415"
    assert cms.challenge_response("23753528", "FooBar", "wl2k") == "95074758"
    rmsgw = cms.challenge_response("23753528", "FOOBAR", "rmsgw")
    assert len(rmsgw) == 8 and rmsgw.isdigit() and rmsgw != "72768415"
    with pytest.raises(ValueError):
        cms.challenge_response("1", "x", "other")


def test_cms_server_parse():
    assert CmsServer.parse("cms.example.org") == CmsServer("cms.example.org", 8772)
    assert str(CmsServer.parse("127.0.0.1:1234")) == "127.0.0.1:1234"


class FakeCms:
    """Accepts a gateway login (one byte order), then echoes until "BYE"."""

    def __init__(self, variant: str = "wl2k"):
        self.variant = variant
        self.logins: list[str] = []
        self.refused = 0
        self.servers: list[asyncio.Server] = []

    async def start(self) -> str:
        server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.servers.append(server)
        return f"127.0.0.1:{server.sockets[0].getsockname()[1]}"

    def close(self) -> None:
        for server in self.servers:
            server.close()

    async def handle(self, reader, writer) -> None:
        writer.write(b"Callsign :\r")
        line = (await reader.readuntil(b"\r")).decode().split()
        challenge = f"{random.randrange(10**8):08d}"
        writer.write(f";SQ: {challenge}\r".encode())
        answer = (await reader.readuntil(b"\r")).decode().split()
        if answer[1] != cms.challenge_response(challenge, PASSWORD, self.variant):
            self.refused += 1
            writer.write(b"*** Secure login failed\r\n")
            await writer.drain()
            writer.close()
            return
        self.logins.append(" ".join(line))
        writer.write(b";;;;;;\r\n")
        writer.write(
            b"[WL2K-5.0-B2FWIHJM$]\r;PQ: 12345678\rCMS via " + line[1].encode() + b" >\r"
        )
        await writer.drain()
        buf = b""
        while data := await reader.read(4096):
            buf += data
            writer.write(keepalive_then(data))
            await writer.drain()
            if buf.endswith(b"BYE\r"):
                break
        writer.close()


def keepalive_then(data: bytes) -> bytes:
    """The CMS's keepalive in front of an echo, which the gateway drops."""
    return cms.KEEPALIVE + data


@pytest.fixture(autouse=True)
def _forget_login_variant(monkeypatch):
    monkeypatch.setattr(cms, "_working_variant", None)


async def test_login_tries_both_byte_orders():
    fake = FakeCms("rmsgw")
    addr = await fake.start()
    session = await cms.login([CmsServer.parse(addr)], "W7DG", GW, PASSWORD, 5)
    assert b"[WL2K-5.0-B2FWIHJM$]" in session.early
    assert fake.refused == 1 and fake.logins == [f"W7DG {GW}"]
    assert cms._working_variant == "rmsgw"
    session.write(b"hi\r")
    await session.drain()
    assert await session.read() == b"hi\r"
    session.close()
    fake.close()


async def test_refused_login_and_unreachable():
    fake = FakeCms()
    addr = await fake.start()
    with pytest.raises(LoginError):
        await cms.login([CmsServer.parse(addr)], "W7DG", GW, "wrong", 5)
    assert fake.refused == 2
    with pytest.raises(Unreachable):
        await cms.login([CmsServer.parse("127.0.0.1:1")], "W7DG", GW, "x", 2)
    # A dead server is skipped for the next one.
    session = await cms.login(
        [CmsServer.parse("127.0.0.1:1"), CmsServer.parse(addr)], "W7DG", GW, PASSWORD, 5
    )
    session.close()
    fake.close()


# -- LZHUF -----------------------------------------------------------------

# wl2k-go's lzhuf_test.go samples (B2 format, with the CRC).
SAMPLES = [
    (b"\n", bytes([0xE, 0x8F, 0x1, 0, 0, 0, 0xCB, 0x0])),
    (b"foo", bytes([0xB6, 0x47, 0x3, 0, 0, 0, 0xF9, 0x7E, 0xF1, 0x0])),
    (b"bar", bytes([0xC7, 0xEF, 0x03, 0, 0, 0, 0xF7, 0x7B, 0x7F, 0xC0])),
    (
        b"The quick brown fox jumps over the lazy dog\r\nThe quick brown fox jumps over the lazy dog",
        bytes.fromhex(
            "762558000000f07d3e3acfe80fd7dff7c2f77fbf607fab7f2ba04b7f6c0fcff3ff55602c3bba"
            "802303df8f68302d3f0aff3cce5bf22c"
        ),
    ),
]


@pytest.mark.parametrize(("plain", "packed"), SAMPLES)
def test_lzhuf_matches_wl2k_go(plain, packed):
    assert lzhuf.compress(plain) == packed
    assert lzhuf.decompress(packed) == plain


def test_lzhuf_round_trip_and_damage():
    text = b"".join(
        b"Line %d of a longer message, with repeats.\r\n" % i for i in range(300)
    )
    packed = lzhuf.compress(text)
    assert len(packed) < len(text) // 3
    assert lzhuf.decompress(packed) == text
    assert lzhuf.decompress(lzhuf.compress(b"")) == b""
    with pytest.raises(lzhuf.ChecksumError):
        lzhuf.decompress(packed[:-5] + b"xxxxx")
    noise = random.Random(3).randbytes(40000)  # long enough to rebuild the tree
    assert lzhuf.decompress(lzhuf.compress(noise)) == noise


# -- post office -----------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    with Store(str(tmp_path / "po.sqlite")) as s:
        yield s


def message(mid, sender, to, subject, body):
    body = body.encode()
    head = [f"Mid: {mid}", "Date: 2026/12/15 06:00", "Type: Private", f"From: {sender}"]
    head += [f"To: {a}" for a in to]
    head += [f"Subject: {subject}", f"Mbo: {sender}", f"Body: {len(body)}"]
    return ("\r\n".join(head) + "\r\n\r\n").encode() + body + b"\r\n"


def test_store_routes_by_account(store):
    raw = message(
        "AAA1", "W7DG", ["n7dem@winlink.org", "SMTP:x@example.com", "KF7HVM"], "hi", "x"
    )
    store.add(raw, via="W7DG")
    assert store.has("AAA1")
    assert [m.mid for m in store.pending(["N7DEM"])] == ["AAA1"]
    assert [m.mid for m in store.pending(["W7DG"])] == []
    assert store.pending([]) == []
    store.delivered("AAA1", ["N7DEM"])
    assert store.pending(["N7DEM"]) == []
    assert [m.mid for m in store.pending(["KF7HVM"])] == ["AAA1"]
    waiting = [row[5] for row in store.listing() if row[6] is None]
    assert waiting == ["KF7HVM", "SMTP:x@example.com"]
    with pytest.raises(ValueError):
        store.add(b"Subject: no mid\r\n\r\n", via="W7DG")
    assert store.expire(30, now=1e12) == 1
    assert store.listing() == []


def test_subjects_and_accounts():
    assert postoffice.decode_subject("=?utf-8?q?caf=C3=A9?=") == "café"
    assert postoffice.decode_subject("=?bogus?q?x?=") == "=?bogus?q?x?="
    assert postoffice.account("SMTP:w7dg@winlink.org") == "W7DG"
    assert postoffice.account("a@example.com") is None


def test_parse_answers():
    assert postoffice.parse_answers("+-=", 3) == [("+", 0), ("-", 0), ("=", 0)]
    assert postoffice.parse_answers("!120+", 2) == [("+", 120), ("+", 0)]
    with pytest.raises(postoffice.ProtocolError):
        postoffice.parse_answers("+", 2)
    with pytest.raises(postoffice.ProtocolError):
        postoffice.parse_answers("?", 1)


class Client:
    """A minimal B2F client: the station's side, in Python."""

    def __init__(self, reader, writer):
        self.r, self.w = reader, writer

    async def line(self):
        return (await self.r.readuntil(b"\r")).decode().strip("\r\n")

    def send(self, *lines):
        self.w.write("".join(x + "\r" for x in lines).encode())

    async def to_prompt(self):
        while not (await self.line()).endswith(">"):
            pass

    async def propose(self, msgs, code="FC"):
        lines = [
            f"{code} EM {mid} {len(raw)} {len(lzhuf.compress(raw))} 0"
            for mid, raw in msgs
        ]
        self.send(*lines, f"F> {postoffice.checksum(lines):02X}")
        answer = await self.line()
        for (mid, raw), a in zip(msgs, answer[3:], strict=True):
            if a == "+":
                z = lzhuf.compress(raw)
                title = mid.encode()
                block = bytes([1, len(title) + 3]) + title + b"\x000\x00"
                block += bytes([2, len(z)]) + z + bytes([4, -sum(z) & 0xFF])
                self.w.write(block)
        return answer

    async def take(self, answer="+"):
        """The gateway's turn: answer each of its proposals with ``answer``."""
        props = []
        while True:
            line = await self.line()
            if line.startswith("FC"):
                props.append(line.split())
            elif line in ("FF", "FQ"):
                return line, []
            elif line.startswith("F>"):
                break
        self.send("FS " + answer * len(props))
        got = []
        for p in props if answer == "+" else []:
            assert await self.r.readexactly(1) == b"\x01"
            await self.r.readexactly((await self.r.readexactly(1))[0])
            data = b""
            while (c := await self.r.readexactly(1)) == b"\x02":
                data += await self.r.readexactly((await self.r.readexactly(1))[0])
            assert c == b"\x04"
            await self.r.readexactly(1)
            assert len(data) == int(p[4])
            got.append(lzhuf.decompress(data))
        return "msgs", got


async def post_offices(store, users):
    """A post office per user on its own port (the call comes from AX.25 in use)."""
    servers = {}
    for user in users:

        async def handle(r, w, user=user):
            await postoffice.serve(r, w, store, GW, user)
            w.close()

        servers[user] = await asyncio.start_server(handle, "127.0.0.1", 0)
    return servers


async def connect(srv):
    r, w = await asyncio.open_connection("127.0.0.1", srv.sockets[0].getsockname()[1])
    c = Client(r, w)
    await c.to_prompt()
    return c


async def test_session_delivers_between_stations(store):
    servers = await post_offices(store, ["W7DG", "N7DEM", "KF7HVM"])

    c = await connect(servers["W7DG"])
    c.send("[Test-1.0-B2FHM$]", "; N7DEM-11 DE W7DG")
    raw = message("MSG1", "W7DG", ["N7DEM", "KF7HVM"], "Meet", "At the hall at 7.")
    assert await c.propose([("MSG1", raw)]) == "FS +"
    assert await c.take() == ("FF", [])
    c.send("FQ")
    c.w.close()

    c = await connect(servers["N7DEM"])
    c.send("[Test-1.0-B2FHM$]", "FF")
    assert await c.take() == ("msgs", [raw])
    c.send("FF")
    assert await c.line() == "FQ"
    c.w.close()
    # KF7HVM already has it: "-" marks it delivered without sending it.
    c = await connect(servers["KF7HVM"])
    c.send("[Test-1.0-B2FHM$]", "FF")
    assert await c.take("-") == ("msgs", [])
    c.send("FF")
    assert await c.line() == "FQ"
    c.w.close()
    await asyncio.sleep(0.1)
    assert store.pending(["N7DEM", "KF7HVM"]) == []
    # The same message again is turned away as already here, an
    # uncompressed one as not supported.
    c = await connect(servers["W7DG"])
    c.send("[Test-1.0-B2FHM$]")
    assert await c.propose([("MSG1", raw)]) == "FS -"
    assert await c.take() == ("FF", [])
    assert await c.propose([("MSG2", raw)], code="FA") == "FS ="
    c.w.close()
    for s in servers.values():
        s.close()


@pytest.mark.parametrize(
    ("sid", "turn", "error"),
    [
        ("[Old-1.0-FHM$]", [], "needs B2F"),
        ("[Test-1.0-B2FHM$]", ["FC EM X 1"], "bad proposal"),
        ("[Test-1.0-B2FHM$]", ["FC EM X 1 1 0", "F> 00"], "checksum"),
        ("[Test-1.0-B2FHM$]", ["FX"], "unexpected"),
    ],
)
async def test_session_protocol_errors(store, sid, turn, error):
    servers = await post_offices(store, ["W7DG"])
    c = await connect(servers["W7DG"])
    c.send(sid, *(turn or ["FF"]))
    assert error in await c.line()
    c.w.close()
    servers["W7DG"].close()


@pytest.fixture(scope="module")
def b2fclient(tmp_path_factory):
    if not shutil.which("go"):
        pytest.skip("needs Go to build the wl2k-go test client")
    out = tmp_path_factory.mktemp("bin") / "b2fclient"
    subprocess.run(
        ["go", "build", "-o", str(out), "."], cwd=f"{HERE}/b2fclient", check=True
    )
    return str(out)


async def run_b2fclient(exe, call, addr, mbox, *args):
    proc = await asyncio.create_subprocess_exec(
        exe, "-call", call, "-target", GW, "-addr", addr, "-mbox", mbox, *args,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )  # fmt: skip
    out, err = await asyncio.wait_for(proc.communicate(), 30)
    assert proc.returncode == 0, err.decode()
    return out.decode()


class PeerWriter:
    """A TCP writer whose peername is a callsign, as ax253.link gives it."""

    def __init__(self, w, call):
        self.w, self.call = w, call

    def __getattr__(self, name):
        return getattr(self.w, name)

    def get_extra_info(self, name, default=None):
        return self.call if name == "peername" else self.w.get_extra_info(name, default)


@pytest.mark.timeout(120)
async def test_wl2k_go_client_through_the_gateway(tmp_path, store, b2fclient):
    """RmsGateway.serve with the CMS down: wl2k-go stations swap mail."""
    gw = RmsGateway(GW, PASSWORD, cms_servers=["127.0.0.1:1"], store=store)
    ports = {}
    servers = []
    for call in ("W7DG", "N7DEM", "KF7HVM"):

        async def handle(r, w, call=call):
            await gw.serve(r, cast(asyncio.StreamWriter, PeerWriter(w, call)))

        srv = await asyncio.start_server(handle, "127.0.0.1", 0)
        servers.append(srv)
        ports[call] = f"127.0.0.1:{srv.sockets[0].getsockname()[1]}"
    out = await run_b2fclient(
        b2fclient, "W7DG", ports["W7DG"], str(tmp_path / "w7dg"),
        "-to", "N7DEM,SMTP:someone@example.com", "-subject", "Post office test",
    )  # fmt: skip
    assert "SENT 1 RECEIVED 0" in out
    out = await run_b2fclient(
        b2fclient, "KF7HVM", ports["KF7HVM"], str(tmp_path / "kf7hvm")
    )
    assert "RECEIVED 0" in out
    out = await run_b2fclient(b2fclient, "N7DEM", ports["N7DEM"], str(tmp_path / "n7dem"))
    assert "INBOX W7DG | Post office test | Hello from the test." in out
    out = await run_b2fclient(
        b2fclient, "N7DEM", ports["N7DEM"], str(tmp_path / "n7dem2")
    )
    assert "RECEIVED 0" in out
    # ;FW: KF7HVM asks for N7DEM's mail too (a second account on one radio).
    store.add(message("MSG2", "W7DG", ["N7DEM"], "Second", "Again."), via="W7DG")
    out = await run_b2fclient(
        b2fclient, "KF7HVM", ports["KF7HVM"], str(tmp_path / "kf7hvm2"), "-fw", "N7DEM"
    )
    assert "INBOX W7DG | Second | Again." in out
    for srv in servers:
        srv.close()
        await srv.wait_closed()


# -- the gateway over AX.25 ------------------------------------------------


class Radio:
    """Two frame protocols joined by a perfect channel (AX.25 bytes and back)."""

    def __init__(self) -> None:
        self.a: FrameDecodeProtocol[Frame] = FrameDecodeProtocol()
        self.b: FrameDecodeProtocol[Frame] = FrameDecodeProtocol()

    def sender(self, to):
        def write(frame: Frame) -> None:
            raw = bytes(frame)
            asyncio.get_running_loop().call_later(
                0.001, to._queue_frame, Frame.from_bytes(raw)
            )

        return write

    def endpoints(self, station: str, gateway: str):
        return (
            LinkEndpoint(self.a, station, config=FAST, write=self.sender(self.b)),
            LinkEndpoint(self.b, gateway, config=FAST, write=self.sender(self.a)),
        )


async def read_until_prompt(reader) -> bytes:
    data = b""
    while not data.rstrip().endswith(b">"):
        chunk = await reader.read(4096)
        assert chunk, data
        data += chunk
    return data


async def test_gateway_relays_a_station_to_the_cms():
    fake = FakeCms()
    addr = await fake.start()
    gw = RmsGateway(
        GW, PASSWORD, cms_servers=[addr], grid="CN87", banner=["Hi"], close_wait=5
    )
    station, endpoint = Radio().endpoints("W7DG", GW)
    gw.attach(endpoint)
    reader, writer = await station.connect(GW)
    banner = await read_until_prompt(reader)
    assert banner.startswith(f"{GW} - Winlink RMS gateway (CN87)\rHi\r\r".encode())
    assert b"[WL2K-5.0-B2FWIHJM$]" in banner and b";;;;;;" not in banner
    assert fake.logins == [f"W7DG {GW}"] and fake.refused == 0
    assert gw.sessions == 1
    payload = bytes(random.Random(7).choice(b"ABCDEF \r") for _ in range(1500)) + b"BYE\r"
    writer.write(payload)
    echoed = b""
    while chunk := await reader.read(4096):
        echoed += chunk
    assert echoed == payload  # then the CMS hung up, and so did the gateway
    await asyncio.wait_for(gw.wait_idle(0, poll=0.01), 5)
    assert gw.sessions == 0
    fake.close()


@pytest.mark.parametrize(
    ("password", "use_store", "expected"),
    [
        ("wrong", False, b"refused the login"),
        (PASSWORD, False, b"no connection to the Winlink CMS"),
        (PASSWORD, True, b"this is the post office"),
    ],
)
async def test_gateway_without_a_cms(store, password, use_store, expected):
    fake = FakeCms()
    addr = await fake.start() if password == "wrong" else "127.0.0.1:1"
    gw = RmsGateway(
        GW,
        password,
        cms_servers=[addr],
        store=store if use_store else None,
        close_wait=5,
    )
    station, endpoint = Radio().endpoints("W7DG-0", GW)
    gw.attach(endpoint)
    reader, writer = await station.connect(GW)
    if use_store:
        greeting = await read_until_prompt(reader)
        assert expected in greeting and b"[WL2K-5.0-B2FHM$]" in greeting
        c = Client(reader, writer)
        c.send("[Test-1.0-B2FHM$]", "FF")
        assert await c.take() == ("FQ", [])
    else:
        greeting = await reader.read()
        assert expected in greeting
    await asyncio.wait_for(gw.wait_idle(0, poll=0.01), 5)
    fake.close()


async def test_gateway_post_office_always(store):
    with pytest.raises(ValueError):
        RmsGateway(GW, post_office="always")
    with pytest.raises(ValueError):
        RmsGateway(GW)  # a CMS login needs the password
    gw = RmsGateway(GW, store=store, post_office="always", close_wait=5)
    assert RmsGateway(GW, PASSWORD).post_office == "off"  # no store, no post office
    station, endpoint = Radio().endpoints("W7DG", GW)
    gw.attach(endpoint)
    reader, writer = await station.connect(GW)
    greeting = await read_until_prompt(reader)
    assert greeting.endswith(f"{GW} post office >\r".encode())
    assert b"Winlink CMS" not in greeting
    writer.close()
    await asyncio.wait_for(gw.wait_idle(0), 5)


async def test_run_kiss_reconnects():
    """run_kiss retries until the KISS port answers, then serves on it."""
    connected = asyncio.Event()

    async def tnc(reader, writer):
        connected.set()
        writer.close()  # the TNC goes away again

    port = _free_port()
    gw = RmsGateway(GW, PASSWORD)
    task = asyncio.ensure_future(gw.run_kiss("127.0.0.1", port, retry=0.05))
    await asyncio.sleep(0.1)  # nothing listening yet: it keeps retrying
    server = await asyncio.start_server(tnc, "127.0.0.1", port)
    await asyncio.wait_for(connected.wait(), 5)
    await asyncio.sleep(0.1)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    server.close()


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
