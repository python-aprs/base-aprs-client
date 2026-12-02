"""
Run the API (and the stations) without the web UI, or add a user.

    uv run python -m aprs_stations serve --port 8000
    uv run python -m aprs_stations adduser alice --admin
"""

import argparse
import asyncio
import getpass
import os
import sys

from sqlalchemy import select

from .auth import hash_password
from .models import Database, User


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="aprs_stations", description=__doc__.split("\n")[1]
    )
    parser.add_argument(
        "--db",
        default=os.environ.get(
            "APRS_STATIONS_DB", "sqlite+aiosqlite:///aprs_stations.db"
        ),
        help="database URL (default: $APRS_STATIONS_DB or ./aprs_stations.db)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the REST API and the stations")
    serve.add_argument("--host", default="0.0.0.0")
    serve.add_argument("--port", type=int, default=8000)
    add = commands.add_parser("adduser", help="add a user, or reset their password")
    add.add_argument("username")
    add.add_argument("--admin", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "serve":
        import uvicorn

        from .api import create_app

        print(f"API docs: http://{args.host}:{args.port}/api/docs", file=sys.stderr)
        uvicorn.run(create_app(args.db), host=args.host, port=args.port, workers=1)
        return 0
    password = os.environ.get("APRS_STATIONS_PASSWORD") or getpass.getpass()
    asyncio.run(_adduser(args.db, args.username, password, args.admin))
    print(f"{args.username} saved", file=sys.stderr)
    return 0


async def _adduser(url: str, username: str, password: str, admin: bool) -> None:
    db = Database(url)
    await db.create_all()
    async with db.session() as session:
        user = await session.scalar(select(User).where(User.username == username))
        if user is None:
            session.add(User(username, hash_password(password), is_admin=admin))
        else:
            user.password_hash = hash_password(password)
            user.is_admin = user.is_admin or admin
        await session.commit()
    await db.dispose()


if __name__ == "__main__":
    sys.exit(main())
