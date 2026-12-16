"""
A Winlink RMS gateway: AX.25 connections relayed to a Winlink CMS.

Each station that connects to the gateway callsign is logged in to the CMS
under its own callsign (Secure Gateway Login, see ``cms``), then bytes are
passed both ways untouched, as the Linux RMS Gateway does.

With a post office ``Store``, a station that connects while no CMS can be
reached gets a B2F session with the gateway itself instead of a hang-up
(see ``postoffice``): mail is kept on the gateway and handed to each
addressed callsign when that station connects. ``post_office="always"``
answers every connection that way, with no CMS at all.

Run one over Dire Wolf's KISS TCP port::

    gw = RmsGateway("N0CALL-10", password, grid="CN87")
    await gw.run_kiss("localhost", 8001)

or attach it to an ``ax253.link.LinkEndpoint`` you already have with
``gw.attach(endpoint)``. ``RmsGateway.serve`` is an
``asyncio.start_server``-style callback, so it also answers over TCP.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Iterable, Sequence
from typing import Literal

import kiss
from ax253.link import LinkConfig, LinkEndpoint

from . import cms, postoffice

log = logging.getLogger(__name__)

PostOfficeMode = Literal["off", "fallback", "always"]


class RmsGateway:
    """Answers connections to ``call`` and relays each to a CMS."""

    def __init__(
        self,
        call: str,
        password: str = "",
        *,
        cms_servers: Sequence[cms.CmsServer | str] = (cms.DEFAULT_SERVER,),
        store: postoffice.Store | None = None,
        post_office: PostOfficeMode = "fallback",
        grid: str = "",
        banner: Iterable[str] = (),
        login_timeout: float = 20.0,
        close_wait: float = 180.0,
    ) -> None:
        """
        :param call: the gateway's callsign with SSID, e.g. ``N0CALL-10``
        :param password: the gateway callsign's Winlink password
        :param cms_servers: CMS ``host[:port]`` to try, in order
        :param store: post office mail; without one there is no post office
        :param post_office: answer B2F locally when no CMS can be reached
            (``fallback``), for every connection (``always``), or never
            (``off``). Needs a ``store`` unless ``off``.
        :param grid: grid square shown in the greeting
        :param banner: extra lines for the greeting
        :param login_timeout: seconds for each CMS login step
        :param close_wait: seconds to let the last bytes be acknowledged
            before hanging up anyway
        """
        if post_office != "off" and store is None:
            if post_office == "always":
                raise ValueError("post_office='always' needs a store")
            post_office = "off"
        if post_office != "always" and not password:
            raise ValueError("a CMS login needs the gateway's password")
        self.call = call.upper()
        self.password = password
        self.servers = [
            s if isinstance(s, cms.CmsServer) else cms.CmsServer.parse(s)
            for s in cms_servers
        ]
        self.store = store
        self.post_office: PostOfficeMode = post_office
        self.grid = grid
        self.banner = list(banner)
        self.login_timeout = login_timeout
        self.close_wait = close_wait
        self.sessions = 0
        """Connections being served right now."""
        self.last_activity = time.monotonic()
        """``time.monotonic()`` of the last connection or relayed data."""

    def greeting(self) -> bytes:
        """What a station sees first, before the CMS's own prompt."""
        text = f"{self.call} - Winlink RMS gateway"
        if self.grid:
            text += f" ({self.grid})"
        return ("\r".join([text, *self.banner]) + "\r\r").encode("latin1", "replace")

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """One station's session: log it in to the CMS and relay both ways.

        The station's callsign is the writer's ``peername``, as
        ``ax253.link`` gives it.
        """
        user = str(writer.get_extra_info("peername")).removesuffix("-0")
        started = time.monotonic()
        self.sessions += 1
        self.last_activity = started
        log.info("%s connected", user)
        try:
            writer.write(self.greeting())
            if self.post_office == "always":
                await self._post_office(reader, writer, user)
                return
            try:
                session = await cms.login(
                    self.servers, user, self.call, self.password, self.login_timeout
                )
            except cms.Unreachable as e:
                log.error("%s: no CMS: %s", user, e)
                if self.post_office == "fallback":
                    writer.write(
                        b"The Winlink CMS can't be reached: this is the post office.\r"
                    )
                    await self._post_office(reader, writer, user)
                else:
                    writer.write(
                        b"*** Sorry, no connection to the Winlink CMS. Try later.\r"
                    )
                return
            except cms.LoginError as e:
                log.error("%s: no CMS login: %s", user, e)
                writer.write(
                    b"*** Sorry, the Winlink CMS refused the login. Try later.\r"
                )
                return
            log.info("%s logged in to CMS", user)
            await self._relay(reader, writer, session, user)
        finally:
            await self._hang_up(writer)
            self.sessions -= 1
            self.last_activity = time.monotonic()
            log.info("%s done after %.0f s", user, time.monotonic() - started)

    async def _relay(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        session: cms.CmsSession,
        user: str,
    ) -> None:
        cms_in = cms_out = 0

        async def cms_to_rf() -> None:
            nonlocal cms_in
            data = session.early
            while data:
                cms_in += len(data)
                writer.write(data)
                self.last_activity = time.monotonic()
                await writer.drain()  # waits while a window's worth is unacknowledged
                data = await session.read()
            log.info("%s: CMS closed the session", user)

        async def rf_to_cms() -> None:
            nonlocal cms_out
            while data := await reader.read(4096):
                cms_out += len(data)
                session.write(data)
                self.last_activity = time.monotonic()
                await session.drain()
            log.info("%s: radio link down", user)

        tasks = [asyncio.ensure_future(cms_to_rf()), asyncio.ensure_future(rf_to_cms())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in tasks:
                if t.done() and not t.cancelled() and t.exception() is not None:
                    log.warning("%s: relay ended: %r", user, t.exception())
            session.close()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            log.info("%s: %d bytes from CMS, %d to CMS", user, cms_in, cms_out)

    async def _post_office(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, user: str
    ) -> None:
        assert self.store is not None
        await postoffice.serve(reader, writer, self.store, self.call, user)

    async def _hang_up(self, writer: asyncio.StreamWriter) -> None:
        """Disconnect once everything written is acknowledged, or give up."""
        writer.close()
        try:
            await asyncio.wait_for(writer.wait_closed(), self.close_wait)
        except (TimeoutError, ConnectionError):
            writer.transport.abort()

    def attach(self, endpoint: LinkEndpoint) -> None:
        """Answer the connections that ``endpoint`` accepts."""
        endpoint.serve(self.serve)

    async def run_kiss(
        self,
        host: str,
        port: int,
        *,
        config: LinkConfig | None = None,
        retry: float = 5.0,
    ) -> None:
        """Answer calls over a KISS TCP port (Dire Wolf), reconnecting forever."""
        while True:
            try:
                transport, protocol = await kiss.create_tcp_connection(host, port)
            except OSError as e:
                log.warning("KISS %s:%d: %s; retrying in %.0f s", host, port, e, retry)
                await asyncio.sleep(retry)
                continue
            log.info("KISS connected to %s:%d", host, port)
            endpoint = LinkEndpoint(protocol, self.call, config=config)
            self.attach(endpoint)
            try:
                async for _frame in protocol.read():
                    pass  # not for the gateway (UI frames, other stations)
            finally:
                endpoint.close()
                transport.close()
            log.warning("KISS connection lost")
            await asyncio.sleep(retry)

    async def wait_idle(self, seconds: float, poll: float | None = None) -> None:
        """Return once nobody has been connected for ``seconds``."""
        if poll is None:
            poll = min(10.0, max(seconds / 10, 0.01))
        while self.sessions or time.monotonic() - self.last_activity < seconds:
            await asyncio.sleep(poll)
