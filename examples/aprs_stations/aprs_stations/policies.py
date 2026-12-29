"""
Tag-based transmit policies, applied in a cascade right before a packet is sent.

Every outgoing packet carries tags: where it came from (``user:kf7hvm``,
``station:My Mobile``, ``trigger:Beacon``), what it is (``src:KF7HVM-5``,
``dest:N7DEM-5``, ``type:message``), where it's going (``port:Home TNC``,
``port:kiss+tcp://localhost:8001``), and the static tags of the station,
port and trigger it passed through.

Policies are tried in order: first the user policies of every user tagged
on the packet (a user's policies only see packets tagged ``user:<them>``),
then the global ones. A policy whose conditions match applies its effects:
add or remove tags, change the path, block the packet, or throttle it. Each
policy runs at most once per packet. When a policy changes the packet, the
scan starts again from the top, so a policy that didn't match before can
match now; one that already ran never runs again.

>>> import attrs
>>> from .models import Policy
>>> mobile = Policy(owner_id=1, name="mobile path", id=1,
...                 match_tags=["station:my mobile"], set_path="WIDE1-1")
>>> wx = Policy(owner_id=1, name="tag wx", id=2, match_regex=":_", add_tags=["kind:wx"])
>>> quiet = Policy(owner_id=None, name="no wx at night", id=3, match_tags=["kind:wx"],
...                block=True)
>>> engine = PolicyEngine()
>>> engine.set_policies([mobile, wx, quiet], {1: "kf7hvm"})
>>> packet = OutPacket(APRSFrame.from_str("KF7HVM-5>APRS,WIDE2-2:_10090556c220s004g005t077"),
...                    {"user:kf7hvm", "station:My Mobile"})
>>> result = engine.evaluate(packet)
>>> result.verdict, result.reason, packet.trace
(<Verdict.DROP: 'drop'>, 'blocked by no wx at night', ['mobile path', 'tag wx', 'no wx at night'])
>>> str(packet.frame)
'KF7HVM-5>APRS,WIDE1-1:_10090556c220s004g005t077'
"""

import datetime
import enum
import fnmatch
import math
import re
import time
from collections.abc import Callable, Iterable

import attrs
from aprs import APRSFrame

from base_aprs_client.common import path_split

from .models import OverLimit, Policy, Trigger

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def normalize_tags(tags: Iterable[str] | str) -> list[str]:
    """
    Tags from a list, or from text separated by commas or newlines.

    >>> normalize_tags("user:kf7hvm, net:tuesday\\n ,dest:N7DEM-5")
    ['user:kf7hvm', 'net:tuesday', 'dest:N7DEM-5']
    """
    if isinstance(tags, str):
        tags = re.split(r"[,\n]", tags)
    out: list[str] = []
    for tag in tags:
        tag = tag.strip()
        if tag and tag not in out:
            out.append(tag)
    return out


def tag_matches(pattern: str, tags: Iterable[str]) -> bool:
    """
    ``pattern`` (a glob, case-insensitive) matches one of ``tags``; with
    ``!`` in front, it matches when none does.

    >>> tags = {"src:KF7HVM-5", "type:status"}
    >>> tag_matches("src:kf7hvm-*", tags), tag_matches("!type:status", tags)
    (True, False)
    """
    negate = pattern.startswith("!")
    pattern = pattern.removeprefix("!").strip().lower()
    found = any(fnmatch.fnmatchcase(tag.lower(), pattern) for tag in tags)
    return found != negate


def in_schedule(policy: Policy | Trigger, now: datetime.datetime) -> bool:
    """
    Whether ``now`` (local time) is in a policy's (or trigger's) days and
    time window.

    >>> p = Policy(owner_id=None, name="quiet", days="sat,sun", start_time="22:00",
    ...            end_time="06:00")
    >>> sat_late = datetime.datetime(2026, 12, 5, 23, 30)
    >>> sat_noon = datetime.datetime(2026, 12, 5, 12, 0)
    >>> mon_late = datetime.datetime(2026, 12, 7, 23, 30)
    >>> [in_schedule(p, d) for d in (sat_late, sat_noon, mon_late)]
    [True, False, False]
    """
    days = [d.strip().lower()[:3] for d in policy.days.split(",") if d.strip()]
    start, end = _minutes(policy.start_time), _minutes(policy.end_time)
    minute = now.hour * 60 + now.minute
    day = now.weekday()
    if start is not None and end is not None and start > end:
        # the window crosses midnight: the early part belongs to the day before
        if minute < end:
            day = (day - 1) % 7
        elif minute < start:
            return False
    elif start is not None and minute < start:
        return False
    elif end is not None and minute >= end:
        return False
    return not days or DAYS[day] in days


def _minutes(hhmm: str) -> int | None:
    if not hhmm.strip():
        return None
    hours, _, minutes = hhmm.strip().partition(":")
    return int(hours) * 60 + int(minutes or 0)


def check_policy(policy: Policy) -> None:
    """Raise ValueError if the policy's regex, days or times don't parse."""
    try:
        re.compile(policy.match_regex)
    except re.error as exc:
        raise ValueError(f"not a regular expression: {exc}") from exc
    check_schedule(policy)


def check_schedule(rule: Policy | Trigger) -> None:
    """Raise ValueError if the days or times don't parse."""
    for day in rule.days.split(","):
        if day.strip() and day.strip().lower()[:3] not in DAYS:
            raise ValueError(f"{day.strip()!r} is not a day (mon, tue, ...)")
    for value in (rule.start_time, rule.end_time):
        if value.strip() and not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", value.strip()):
            raise ValueError(f"{value!r} is not a time (HH:MM)")


@attrs.define(eq=False)
class OutPacket:
    """A packet on its way out of one port, and what the policies did to it."""

    frame: APRSFrame
    tags: set[str]
    station_id: int | None = None
    port_id: int | None = None
    ran: list[int] = attrs.field(factory=list)
    """Ids of the policies that have run on it, in order."""
    trace: list[str] = attrs.field(factory=list)
    """Names of the policies that have run on it, in order."""
    released: set[tuple[int, str]] = attrs.field(factory=set)
    """Throttles that already deferred it and then let it go."""
    marks: set[tuple[int, str]] = attrs.field(factory=set)
    """Throttles to mark as used once it's sent."""

    def tag(self, name: str) -> str:
        """The value of the first ``name:value`` tag, or ``name`` if none."""
        prefix = name.lower() + ":"
        values = sorted(
            t[len(prefix) :] for t in self.tags if t.lower().startswith(prefix)
        )
        return values[0] if values else ""


class Verdict(enum.StrEnum):
    SEND = "send"
    DROP = "drop"
    DEFER = "defer"


@attrs.define
class Result:
    verdict: Verdict
    reason: str = ""
    policy: Policy | None = None
    wait: float = 0.0
    """For DEFER, seconds until the throttle allows it."""
    throttle: tuple[int, str] | None = None


class PolicyEngine:
    """
    Evaluates packets against the policies. Remembers when each throttle
    last let a packet through (``marks``, by monotonic clock).
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self.policies: list[Policy] = []
        self.usernames: dict[int, str] = {}
        self.marks: dict[tuple[int, str], float] = {}
        self.backlog: set[tuple[int, str]] = set()
        """Throttles with packets waiting: new packets queue behind them."""

    def set_policies(self, policies: list[Policy], usernames: dict[int, str]) -> None:
        self.policies = sorted(policies, key=lambda p: (p.position, p.id or 0))
        self.usernames = usernames
        live = {p.id for p in policies}
        self.marks = {k: v for k, v in self.marks.items() if k[0] in live}

    def candidates(self, packet: OutPacket) -> list[Policy]:
        """The policies that may see ``packet``: its users' policies, then global ones."""
        users = {
            t.lower().removeprefix("user:")
            for t in packet.tags
            if t.lower().startswith("user:")
        }
        mine = [
            p
            for p in self.policies
            if p.owner_id is not None
            and self.usernames.get(p.owner_id, "").lower() in users
        ]
        everyone = [p for p in self.policies if p.owner_id is None]
        return mine + everyone

    def matches(self, policy: Policy, packet: OutPacket, now: datetime.datetime) -> bool:
        if not all(tag_matches(pattern, packet.tags) for pattern in policy.match_tags):
            return False
        if policy.match_regex:
            try:
                if not re.search(policy.match_regex, str(packet.frame), re.IGNORECASE):
                    return False
            except re.error:
                return False
        return in_schedule(policy, now)

    def throttle_key(self, policy: Policy, packet: OutPacket) -> str:
        return packet.tag(policy.throttle_by) if policy.throttle_by else ""

    def evaluate(self, packet: OutPacket, now: datetime.datetime | None = None) -> Result:
        """Run the policies on ``packet`` (changing it) until none is left to run."""
        now = now or datetime.datetime.now()
        while True:
            for policy in self.candidates(packet):
                if not policy.enabled or policy.id in packet.ran:
                    continue
                if not self.matches(policy, packet, now):
                    continue
                packet.ran.append(policy.id)
                packet.trace.append(policy.name)
                if policy.block:
                    return Result(Verdict.DROP, f"blocked by {policy.name}", policy)
                if policy.min_interval_seconds > 0:
                    result = self._throttle(policy, packet)
                    if result is not None:
                        return result
                if self._apply(policy, packet):
                    break  # changed: start over, other policies may match now
            else:
                return Result(Verdict.SEND)

    def _throttle(self, policy: Policy, packet: OutPacket) -> Result | None:
        key = (policy.id, self.throttle_key(policy, packet))
        if key in packet.released:
            packet.marks.add(key)
            return None
        last = self.marks.get(key, -math.inf)
        wait = last + policy.min_interval_seconds - self.clock()
        if wait <= 0 and key not in self.backlog:
            packet.marks.add(key)
            return None
        limit = f"1 per {policy.min_interval_seconds:g}s"
        if key[1]:
            limit += f" per {policy.throttle_by} {key[1]}"
        if policy.over_limit == OverLimit.DEFER:
            return Result(
                Verdict.DEFER,
                f"deferred by {policy.name} ({limit})",
                policy,
                max(wait, 0.0),
                key,
            )
        return Result(Verdict.DROP, f"dropped by {policy.name} ({limit})", policy)

    def _apply(self, policy: Policy, packet: OutPacket) -> bool:
        """Apply the policy's changes; True if the packet changed."""
        before = (frozenset(packet.tags), str(packet.frame))
        for pattern in policy.remove_tags:
            packet.tags = {t for t in packet.tags if not tag_matches(pattern, [t])}
        packet.tags |= set(policy.add_tags)
        if policy.set_path is not None:
            path = path_split(policy.set_path) if policy.set_path.strip() else []
            packet.frame = APRSFrame.ui(
                destination=packet.frame.destination,
                source=packet.frame.source,
                path=path,
                info=packet.frame.info,
            )
        return (frozenset(packet.tags), str(packet.frame)) != before

    def commit(self, packet: OutPacket) -> list[tuple[int, str]]:
        """``packet`` was sent: its throttles start their intervals now."""
        now = self.clock()
        for key in packet.marks:
            self.marks[key] = now
        return list(packet.marks)


def describe(policy: Policy) -> str:
    """
    A policy in words.

    >>> describe(Policy(owner_id=1, name="x", match_tags=["type:status"],
    ...                 min_interval_seconds=600, set_path="WIDE1-2"))
    'when type:status: path WIDE1-2, 1 per 600s (drop)'
    """
    when: list[str] = list(policy.match_tags)
    if policy.match_regex:
        when.append(f"/{policy.match_regex}/")
    if policy.days:
        when.append(policy.days)
    if policy.start_time or policy.end_time:
        when.append(f"{policy.start_time or '00:00'}-{policy.end_time or '24:00'}")
    then: list[str] = []
    if policy.block:
        then.append("block")
    if policy.add_tags:
        then.append("tag " + " ".join(policy.add_tags))
    if policy.remove_tags:
        then.append("untag " + " ".join(policy.remove_tags))
    if policy.set_path is not None:
        then.append(f"path {policy.set_path or '(none)'}")
    if policy.min_interval_seconds:
        per = f" per {policy.throttle_by}" if policy.throttle_by else ""
        then.append(
            f"1 per {policy.min_interval_seconds:g}s{per} ({policy.over_limit.value})"
        )
    return f"when {' and '.join(when) or 'always'}: {', '.join(then) or 'nothing'}"
