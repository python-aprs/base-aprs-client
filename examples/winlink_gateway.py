#!/usr/bin/env python3
"""
Run a Winlink RMS gateway on a Dire Wolf (or any KISS TCP) port.

Stations that connect to ``--call`` are logged in to the Winlink CMS under
their own callsigns, and their sessions are relayed both ways::

    $ WINLINK_GW_PASSWORD=... python winlink_gateway.py --call N0CALL-10 \\
        --kiss localhost:8001 --grid CN87

The password is the gateway callsign's Winlink password. When no CMS can be
reached, the gateway answers B2F itself as a post office (``--post-office
fallback``, the default): mail is kept in ``--store`` and handed to each
addressed station when it connects here. ``--post-office always`` needs no
CMS or password at all. List the post office's mail with ``--list``.

With ``--idle-exit``, it exits after that many minutes without a connection.
"""

import argparse
import asyncio
import datetime
import logging
import os
import sys

from ax253.link import LinkConfig

from base_aprs_client.winlink import RmsGateway, Store
from base_aprs_client.winlink.cms import DEFAULT_SERVER
from base_aprs_client.winlink.postoffice import decode_subject


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=(__doc__ or "").strip().splitlines()[0])
    p.add_argument("--call", help="gateway callsign with SSID, e.g. N0CALL-10")
    p.add_argument("--kiss", default="localhost:8001", help="KISS TCP host:port")
    p.add_argument(
        "--cms",
        action="append",
        help=f"CMS host[:port], repeat for fallbacks (default {DEFAULT_SERVER})",
    )
    p.add_argument("--grid", default="", help="grid square for the greeting")
    p.add_argument("--banner", help="file of extra lines for the greeting")
    p.add_argument(
        "--post-office",
        choices=["off", "fallback", "always"],
        default="fallback",
        help="answer B2F locally: when no CMS can be reached (default), always, or never",
    )
    p.add_argument("--store", default="postoffice.sqlite", help="post office mail file")
    p.add_argument("--keep-days", type=float, default=30, help="post office mail expiry")
    p.add_argument(
        "--list", action="store_true", help="list the post office's mail and exit"
    )
    p.add_argument("--waiting", action="store_true", help="with --list: undelivered only")
    p.add_argument("--paclen", type=int, default=128, help="bytes per I frame")
    p.add_argument("--window", type=int, default=4, help="I frames outstanding (1-7)")
    p.add_argument("--t1", type=float, default=6.0, help="base retry time, seconds")
    p.add_argument("--retries", type=int, default=10, help="tries before dropping a link")
    p.add_argument(
        "--idle-exit", type=float, default=0, help="exit after this many idle minutes"
    )
    p.add_argument("-v", "--verbose", action="count", default=0)
    args = p.parse_args(argv)
    if not args.list and not args.call:
        p.error("--call is required")
    if not 1 <= args.window <= 7:
        p.error("--window must be 1-7")
    return args


def when(t: float | None) -> str:
    if t is None:
        return "waiting"
    return datetime.datetime.fromtimestamp(t, datetime.UTC).strftime("%Y-%m-%d %H:%MZ")


def list_mail(store: Store, waiting: bool) -> None:
    for mid, received, via, sender, subject, address, delivered in store.listing():
        if waiting and delivered is not None:
            continue
        print(
            f"{mid:12}  {when(received)}  via {via:9}  {sender} -> {address}  "
            f"[{when(delivered)}]  {decode_subject(subject)}"
        )


def make_gateway(args: argparse.Namespace, password: str) -> RmsGateway:
    store = None
    if args.post_office != "off":
        store = Store(args.store)
        if n := store.expire(args.keep_days):
            logging.info("post office: expired %d messages", n)
    banner = []
    if args.banner:
        with open(args.banner) as f:
            banner = f.read().splitlines()
    return RmsGateway(
        args.call,
        password,
        cms_servers=args.cms or [DEFAULT_SERVER],
        store=store,
        post_office=args.post_office,
        grid=args.grid,
        banner=banner,
    )


async def run(gw: RmsGateway, args: argparse.Namespace) -> None:
    host, _, port = args.kiss.rpartition(":")
    config = LinkConfig(n1=args.paclen, k=args.window, t1=args.t1, n2=args.retries)
    kiss_task = asyncio.ensure_future(
        gw.run_kiss(host or "localhost", int(port), config=config)
    )
    if args.idle_exit > 0:
        await gw.wait_idle(args.idle_exit * 60)
        logging.info("no connections for %g min, exiting", args.idle_exit)
        kiss_task.cancel()
    await asyncio.gather(kiss_task, return_exceptions=args.idle_exit > 0)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.list:
        list_mail(Store(args.store), args.waiting)
        return 0
    logging.basicConfig(
        level=logging.DEBUG if args.verbose > 1 else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.verbose:
        logging.getLogger("ax253.link").setLevel(logging.DEBUG)
    password = os.environ.get("WINLINK_GW_PASSWORD", "")
    if not password and args.post_office != "always":
        print(
            "set WINLINK_GW_PASSWORD to the gateway's Winlink password", file=sys.stderr
        )
        return 2
    try:
        asyncio.run(run(make_gateway(args, password), args))
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
