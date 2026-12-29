"""
A multi-user server for APRS stations.

Each user runs any number of stations, each on its own connection (APRS-IS
or a KISS TNC), switched on and off independently. A station has triggers
(every T do Y, or on receiving X do Z) and transmit policies (path, and
throttling per packet type).

- ``models``: the database (SQLAlchemy dataclass models on aiosqlite)
- ``runtime``: runs the enabled stations, their triggers and policies
- ``actions``: what a trigger can do when it fires
- ``api``: the REST API (FastAPI), which runs on its own
- ``aprs_stations``: the Reflex web UI, which mounts the API
"""
