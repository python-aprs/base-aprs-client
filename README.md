# base-aprs-client

Base layer for building APRS client applications in Python, on top of
[aprs3](https://github.com/python-aprs/aprs3),
[kiss3](https://github.com/python-aprs/kiss3) and
[ax253](https://github.com/python-aprs/ax253).

`AsyncClient` (asyncio) and `Client` (its synchronous wrapper) implement
the APRS station semantics that every application needs:

* sending messages, with acknowledgement and timed retries
* acknowledging incoming messages addressed to `mycall`, and delivering
  each one once even when the sender retries
* [reply-acks](http://www.aprs.org/aprs11/replyacks.txt), on by default
* splitting long messages on word boundaries, or truncating them
* sending status and position reports
* reconnecting with backoff when the connection drops, keeping
  unacknowledged messages
* with a `PacketStore`, logging every frame and sending queued frames when
  they are due, even across restarts

It works over APRS-IS, KISS-over-TCP (e.g. Dire Wolf) or a serial KISS TNC.

## Example

```python
import asyncio
from base_aprs_client import AsyncClient


async def main():
    async with AsyncClient.aprsis(
        "N0CALL-1",
        passcode="-1",  # use a real passcode to transmit
        filter="r/46.1/-122.9/50",
    ) as client:
        client.send_status("Hello from base-aprs-client")
        await client.send_message("N0CALL-2", "hi", ack=True)  # waits for the ack
        async for frame in client:
            print(frame)


asyncio.run(main())
```

The synchronous `Client` runs the same client on a background thread:

```python
from base_aprs_client import Client

with Client.kiss_tcp("N0CALL-1", "localhost", 8001) as client:
    ack = client.send_message("N0CALL-2", "hi", ack=True)
    print(ack.result(timeout=60))
    for frame in client.read(min_frames=1):
        print(frame)
```

`Client(mycall, sync_frame_io)` with an already started `aprs.TCP`,
`aprs.TCPKISS` or `aprs.SerialKISS` still works as before; its event loop
only runs inside the client's calls.

## Local testing without a radio

`APRSISSimulator` is a tiny APRS-IS-like relay: every line one client sends
is forwarded to all the others.

```python
from aprs import TCP
from base_aprs_client import APRSISSimulator, Client

with APRSISSimulator() as sim:
    with TCP(host=sim.host, port=sim.port) as t1, TCP(host=sim.host, port=sim.port) as t2:
        sim.wait_for_clients(2)
        alice = Client("N0CALL-1", t1)
        bob = Client("N0CALL-2", t2)
        alice.send_message(bob.mycall, "hi bob")
        print(bob.read(min_frames=1))
```

Run it standalone on port 14588 with `python -m base_aprs_client.simulator`.

## Examples

The [examples](examples) directory has two scripts that work over APRS-IS
(`--aprsis host:port`), a KISS TNC on TCP (`--tcp host:port`) or a serial
TNC (`--serial device`):

* `send_message.py` sends one message and waits for the ack, splitting long
  text into parts. It uses `Client`.
* `chat.py` is a terminal chat: each line you type goes to `--to`, and
  messages addressed to you are printed as they arrive. It uses
  `AsyncClient`.

Start `python -m base_aprs_client.simulator` and point two copies of
`chat.py` at `--aprsis localhost:14588` to try them without a radio.

## Winlink RMS gateway

`base_aprs_client.winlink` runs a Winlink RMS gateway over AX.25 connected
mode (`ax253.link`), usually on Dire Wolf's KISS port. Each station that
connects to the gateway callsign is logged in to the Winlink CMS under its
own callsign (Secure Gateway Login, as the Linux RMS Gateway does) and its
session is relayed both ways:

```python
from base_aprs_client.winlink import RmsGateway, Store

gw = RmsGateway(
    "N0CALL-10",
    password,  # the gateway callsign's Winlink password
    grid="CN87",
    store=Store("postoffice.sqlite"),
)
await gw.run_kiss("localhost", 8001)
```

With a `Store`, the gateway becomes a post office when no CMS can be
reached: it answers B2F itself, keeps every message it's sent, and hands
mail to each addressed callsign when that station connects (or asks for it
with `;FW`). `post_office="always"` does that for every connection, with no
CMS or password. Mail for email addresses and stations that never connect
stays in the store until it expires; it isn't forwarded to the CMS later.

The parts work on their own: `winlink.cms.login` gives a logged-in CMS
connection, `winlink.postoffice.serve` runs the CMS side of a B2F session
over any asyncio streams, and `winlink.lzhuf` is B2 compression, byte for
byte the same as wl2k-go's. [`examples/winlink_gateway.py`](examples/winlink_gateway.py)
is a command-line gateway:

```sh
WINLINK_GW_PASSWORD=... python examples/winlink_gateway.py \
    --call N0CALL-10 --kiss localhost:8001 --grid CN87
python examples/winlink_gateway.py --list --store postoffice.sqlite
```

The post office tests run wl2k-go's own client (the B2F code Pat uses)
against it when Go is installed.

## Packet log and send queue

`base_aprs_client.store.PacketStore` keeps a log of frames heard and sent,
and a queue of frames to transmit later. It uses SQLAlchemy 2.0 with an
async session, so it never blocks the event loop; SQLite through aiosqlite
is the default, and any async SQLAlchemy URL works. Install with
`pip install base-aprs-client[db]`.

Give it to a client to log everything it hears and sends, and to transmit
frames scheduled with `client.schedule(frame, delay=...)`:

```python
from aprs import InformationField
from base_aprs_client import AsyncClient
from base_aprs_client.store import PacketStore

async with PacketStore("sqlite+aiosqlite:///N0CALL.db") as store:
    async with AsyncClient.aprsis("N0CALL-1", passcode="12345", store=store) as client:
        await client.schedule(InformationField.from_bytes(b">QRT soon"), delay=600)
```

The store can also be used on its own:

```python
from base_aprs_client.store import PacketStore

async with PacketStore("sqlite+aiosqlite:///N0CALL.db") as store:
    await store.record_received(frame)
    await store.schedule(reply, delay=10)
    for record in await store.due():
        if await store.claim(record):  # False if another task already sent it
            transport.write(record.frame)
```

## Development

```
uv sync --all-extras
uv run pytest
```

CI runs the suite on every supported Python (3.11+). The KISS tests run a
serial TNC on a pseudo-terminal, and send through
[Dire Wolf](https://github.com/wb2osz/direwolf) when it is installed
(`apt install direwolf`); they are skipped otherwise. Lint and format with
`uv run ruff check` and `uv run ruff format`, type-check with `uv run ty check`.
