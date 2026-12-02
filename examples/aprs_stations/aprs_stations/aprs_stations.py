"""The web UI: pages for logging in, the station list, each station, and users."""

import reflex as rx

from .state import (
    EVENT_TYPES,
    PACKET_TYPES,
    SYMBOLS,
    AdminState,
    AuthState,
    HeardRow,
    PacketRow,
    ParamRow,
    PolicyRow,
    RunRow,
    StationRow,
    StationsState,
    StationState,
    TokenRow,
    TriggerRow,
    UserRow,
)
from .web import API, API_URL

POLL_MS = 3000
# the API is served by the backend, which is on its own port while developing
API_DOCS = (API_URL or rx.config.get_config().api_url.rstrip("/")) + "/api/docs"


def ago(iso: rx.Var) -> rx.Component:
    return rx.cond(iso, rx.moment(iso, from_now=True), rx.text("never", as_="span"))


def local_time(iso: rx.Var, fmt: str = "MMM D HH:mm:ss") -> rx.Component:
    return rx.moment(iso, format=fmt, local=True)


def labeled(label: str, control: rx.Component, hint: str | rx.Var = "") -> rx.Component:
    return rx.vstack(
        rx.text(label, size="2", weight="medium"),
        control,
        rx.cond(hint != "", rx.text(hint, size="1", color_scheme="gray")),
        spacing="1",
        width="100%",
    )


def text_field(state_dict: rx.Var, setter, key: str, **props) -> rx.Component:
    return rx.input(
        value=state_dict[key],
        on_change=lambda value: setter(key, value),
        width="100%",
        **props,
    )


def check_field(state_dict: rx.Var, setter, key: str, label: str) -> rx.Component:
    return rx.text(
        rx.flex(
            rx.checkbox(
                checked=state_dict[key] == "true",
                on_change=lambda value: setter(key, value),
            ),
            label,
            spacing="2",
        ),
        as_="label",
        size="2",
    )


def state_badge(station: StationRow) -> rx.Component:
    return rx.badge(station.state, color_scheme=station.color, variant="soft")


def nav() -> rx.Component:
    return rx.hstack(
        rx.link(
            rx.hstack(rx.icon("radio-tower"), rx.heading("APRS Stations", size="6")),
            href="/",
            underline="none",
            color_scheme="gray",
            high_contrast=True,
        ),
        rx.spacer(),
        rx.link("Stations", href="/"),
        rx.link(
            rx.cond(AuthState.is_admin, "Users & account", "Account"), href="/account"
        ),
        rx.link("API", href=API_DOCS, is_external=True),
        rx.badge(AuthState.username, variant="outline"),
        rx.button("Log out", variant="ghost", on_click=AuthState.logout),
        rx.color_mode.button(),
        width="100%",
        align="center",
        spacing="4",
        wrap="wrap",
    )


def page(*children: rx.Component) -> rx.Component:
    return rx.container(
        rx.vstack(nav(), rx.divider(), *children, spacing="5", width="100%"),
        size="4",
        padding_y="1.5em",
    )


# -- login --------------------------------------------------------------------


def login_page() -> rx.Component:
    return rx.center(
        rx.card(
            rx.form(
                rx.vstack(
                    rx.hstack(
                        rx.icon("radio-tower"), rx.heading("APRS Stations", size="6")
                    ),
                    rx.cond(
                        AuthState.needs_admin,
                        rx.callout(
                            "No users yet. Choose a username and password for the "
                            "first account, which can add the others.",
                            icon="info",
                        ),
                    ),
                    labeled(
                        "Username",
                        rx.input(name="username", width="100%", auto_focus=True),
                    ),
                    labeled(
                        "Password",
                        rx.input(name="password", type="password", width="100%"),
                    ),
                    rx.button(
                        rx.cond(AuthState.needs_admin, "Create admin account", "Log in"),
                        type="submit",
                        width="100%",
                    ),
                    spacing="4",
                    width="100%",
                ),
                on_submit=AuthState.login,
            ),
            width="22em",
        ),
        height="80vh",
    )


# -- the station list ---------------------------------------------------------


def station_card(s: StationRow) -> rx.Component:
    return rx.card(
        rx.vstack(
            rx.hstack(
                rx.link(rx.heading(s.name, size="4"), href="/station/" + s.id.to(str)),
                rx.spacer(),
                rx.switch(
                    checked=s.enabled,
                    on_change=lambda value: StationsState.toggle(s.id, value),
                ),
                width="100%",
                align="center",
            ),
            rx.hstack(
                rx.code(s.callsign),
                state_badge(s),
                rx.cond(~s.transmit, rx.badge("receive only", color_scheme="gray")),
                spacing="2",
                wrap="wrap",
            ),
            rx.text(s.connection, size="1", color_scheme="gray", trim="both"),
            rx.cond(
                s.last_error != "",
                rx.text(s.last_error, size="1", color_scheme="red"),
            ),
            rx.hstack(
                rx.text("RX " + s.rx.to(str), size="2"),
                rx.text("TX " + s.tx.to(str), size="2"),
                rx.cond(s.held > 0, rx.text("held " + s.held.to(str), size="2")),
                rx.spacer(),
                rx.text(
                    rx.cond(s.last_rx, "heard ", ""),
                    ago(s.last_rx),
                    size="1",
                    color_scheme="gray",
                ),
                width="100%",
            ),
            spacing="2",
            width="100%",
        ),
        width="100%",
    )


def new_station_dialog() -> rx.Component:
    f, set_ = StationsState.new_station, StationsState.set_new
    return rx.dialog.root(
        rx.dialog.trigger(rx.button(rx.icon("plus"), "New station")),
        rx.dialog.content(
            rx.dialog.title("New station"),
            rx.vstack(
                station_fields(f, set_),
                rx.hstack(
                    rx.dialog.close(
                        rx.button("Cancel", variant="soft", color_scheme="gray")
                    ),
                    rx.button("Create", on_click=StationsState.create),
                    justify="end",
                    width="100%",
                ),
                spacing="3",
            ),
            max_width="40em",
        ),
        open=StationsState.new_open,
        on_open_change=StationsState.set_new_open,
    )


def station_fields(f: rx.Var, set_) -> rx.Component:
    return rx.vstack(
        rx.grid(
            labeled("Name", text_field(f, set_, "name", placeholder="Home digi")),
            labeled("Callsign", text_field(f, set_, "callsign", placeholder="N0CALL-10")),
            columns="2",
            spacing="3",
            width="100%",
        ),
        labeled(
            "Connection",
            text_field(f, set_, "connection"),
            "aprsis://host:14580, kiss+tcp://localhost:8001 (Dire Wolf) or kiss+serial:///dev/ttyUSB0?baud=9600",
        ),
        rx.grid(
            labeled(
                "APRS-IS passcode", text_field(f, set_, "passcode"), "-1 to only listen"
            ),
            labeled(
                "APRS-IS filter",
                text_field(
                    f, set_, "aprsis_filter", placeholder="r/47.6/-122.3/50 b/N0CALL-*"
                ),
            ),
            columns="2",
            spacing="3",
            width="100%",
        ),
        labeled(
            "Path",
            text_field(f, set_, "path"),
            "Policies can set another path per packet type",
        ),
        rx.grid(
            labeled("Latitude", text_field(f, set_, "latitude", placeholder="47.6062")),
            labeled(
                "Longitude", text_field(f, set_, "longitude", placeholder="-122.3321")
            ),
            labeled(
                "Symbol",
                rx.select.root(
                    rx.select.trigger(width="100%"),
                    rx.select.content(
                        *[
                            rx.select.item(f"{label} ({code})", value=code)
                            for code, label in SYMBOLS.items()
                        ]
                    ),
                    value=f["symbol"],
                    on_change=lambda value: set_("symbol", value),
                ),
            ),
            columns="3",
            spacing="3",
            width="100%",
        ),
        labeled("Beacon comment", text_field(f, set_, "comment", max_length=43)),
        check_field(
            f,
            set_,
            "transmit",
            "Transmit (off: receive only, nothing is sent, not even acks)",
        ),
        spacing="3",
        width="100%",
    )


def stations_page() -> rx.Component:
    return page(
        rx.hstack(
            rx.heading("Your stations", size="5"),
            rx.spacer(),
            new_station_dialog(),
            width="100%",
        ),
        rx.cond(
            StationsState.stations.length() == 0,
            rx.callout(
                "No stations yet. Add one for each callsign and connection you want "
                "to run; each has its own triggers and policies and can be switched "
                "on and off on its own.",
                icon="info",
                width="100%",
            ),
        ),
        rx.grid(
            rx.foreach(StationsState.stations, station_card),
            columns=rx.breakpoints(initial="1", sm="2", lg="3"),
            spacing="4",
            width="100%",
        ),
        rx.moment(interval=POLL_MS, on_change=StationsState.load, display="none"),
    )


# -- one station --------------------------------------------------------------


def run_row(r: RunRow) -> rx.Component:
    return rx.table.row(
        rx.table.cell(local_time(r.at), white_space="nowrap"),
        rx.table.cell(r.name),
        rx.table.cell(
            rx.cond(
                r.ok,
                rx.icon("check", color="green", size=16),
                rx.icon("x", color="red", size=16),
            )
        ),
        rx.table.cell(rx.text(r.detail, size="2", word_break="break-all")),
    )


DIRECTION_COLORS = {"rx": "blue", "tx": "green", "held": "amber"}


def packet_row(p: PacketRow) -> rx.Component:
    return rx.table.row(
        rx.table.cell(local_time(p.at, "HH:mm:ss"), white_space="nowrap"),
        rx.table.cell(
            rx.badge(
                p.direction,
                color_scheme=rx.match(
                    p.direction, ("tx", "green"), ("held", "amber"), "blue"
                ),
            )
        ),
        rx.table.cell(p.packet_type),
        rx.table.cell(rx.code(p.tnc2, size="1", word_break="break-all")),
    )


def send_box() -> rx.Component:
    S = StationState
    return rx.card(
        rx.hstack(
            rx.select(
                ["message", "status", "position", "bulletin"],
                value=S.send_kind,
                on_change=S.set_send_kind,
            ),
            rx.cond(
                S.send_kind == "message",
                rx.input(
                    placeholder="To",
                    value=S.send_to,
                    on_change=S.set_send_to,
                    width="9em",
                ),
            ),
            rx.input(
                placeholder=rx.cond(S.send_kind == "position", "Comment", "Text"),
                value=S.send_text,
                on_change=S.set_send_text,
                flex_grow="1",
            ),
            rx.button(rx.icon("send"), "Send", on_click=S.send),
            width="100%",
            wrap="wrap",
        ),
        width="100%",
    )


def activity_tab() -> rx.Component:
    S = StationState
    return rx.vstack(
        send_box(),
        rx.heading("Trigger runs", size="4"),
        rx.cond(
            S.runs.length() == 0,
            rx.text("Nothing has fired yet.", color_scheme="gray"),
            rx.table.root(
                rx.table.header(
                    rx.table.row(
                        rx.table.column_header_cell("When"),
                        rx.table.column_header_cell("Trigger"),
                        rx.table.column_header_cell(""),
                        rx.table.column_header_cell("Result"),
                    )
                ),
                rx.table.body(rx.foreach(S.runs, run_row)),
                width="100%",
                size="1",
            ),
        ),
        rx.hstack(
            rx.heading("Packets", size="4"),
            rx.spacer(),
            rx.segmented_control.root(
                rx.segmented_control.item("All", value="all"),
                rx.segmented_control.item("Heard", value="rx"),
                rx.segmented_control.item("Sent", value="tx"),
                rx.segmented_control.item("Held", value="held"),
                value=S.packet_filter,
                on_change=S.set_packet_filter,
            ),
            width="100%",
        ),
        rx.table.root(
            rx.table.body(rx.foreach(S.packets, packet_row)),
            width="100%",
            size="1",
        ),
        spacing="3",
        width="100%",
    )


def trigger_row(tr: TriggerRow) -> rx.Component:
    S = StationState
    return rx.table.row(
        rx.table.cell(
            rx.switch(checked=tr.enabled, on_change=lambda v: S.toggle_trigger(tr.id, v))
        ),
        rx.table.cell(rx.text(tr.name, weight="medium")),
        rx.table.cell(
            rx.badge(
                tr.kind, color_scheme=rx.cond(tr.kind == "schedule", "purple", "cyan")
            ),
            " ",
            tr.when,
        ),
        rx.table.cell(tr.action_label),
        rx.table.cell(
            tr.fire_count.to(str), " × ", rx.cond(tr.last_fired, ago(tr.last_fired), "")
        ),
        rx.table.cell(
            rx.hstack(
                rx.tooltip(
                    rx.icon_button("zap", variant="soft", on_click=S.fire_trigger(tr.id)),
                    content="Fire now",
                ),
                rx.icon_button("pencil", variant="soft", on_click=S.edit_trigger(tr.id)),
                rx.icon_button(
                    "trash-2",
                    variant="soft",
                    color_scheme="red",
                    on_click=S.delete_trigger(tr.id),
                ),
                spacing="2",
            )
        ),
    )


def param_field(p: ParamRow) -> rx.Component:
    return labeled(
        p.label + rx.cond(p.required, " *", ""),
        rx.input(
            value=p.value,
            type=rx.cond(p.secret, "password", "text"),
            on_change=lambda v: StationState.set_param(p.name, v),
            width="100%",
        ),
        p.help,
    )


def trigger_dialog() -> rx.Component:
    S = StationState
    f, set_ = S.trigger, S.set_trigger_field
    schedule = rx.vstack(
        rx.grid(
            labeled("Every (minutes)", text_field(f, set_, "interval_minutes")),
            rx.box(),
            columns="2",
            spacing="3",
            width="100%",
        ),
        check_field(f, set_, "fire_on_start", "Also fire when the station starts"),
        spacing="3",
        width="100%",
    )
    event = rx.vstack(
        rx.grid(
            labeled(
                "When it hears",
                rx.select(
                    EVENT_TYPES,
                    value=f["event_type"],
                    on_change=lambda v: set_("event_type", v),
                ),
                rx.cond(
                    f["event_type"] == "message", "Messages addressed to this station", ""
                ),
            ),
            labeled(
                "From",
                text_field(f, set_, "match_from", placeholder="anyone, or N0CALL-*"),
            ),
            columns="2",
            spacing="3",
            width="100%",
        ),
        labeled(
            "Text matching (regex)",
            text_field(f, set_, "match_text", placeholder="^where (?P<who>\\S+)"),
            "Searched in the message, status or comment. Named groups become template fields.",
        ),
        rx.grid(
            labeled(
                "Within (km)",
                text_field(f, set_, "within_km", placeholder="any distance"),
            ),
            labeled(
                "Cooldown (s)", text_field(f, set_, "cooldown_seconds"), "per sender"
            ),
            columns="2",
            spacing="3",
            width="100%",
        ),
        spacing="3",
        width="100%",
    )
    return rx.dialog.root(
        rx.dialog.content(
            rx.dialog.title(rx.cond(S.trigger_id, "Edit trigger", "New trigger")),
            rx.vstack(
                rx.grid(
                    labeled("Name", text_field(f, set_, "name")),
                    labeled(
                        "Kind",
                        rx.select(
                            ["schedule", "event"],
                            value=f["kind"],
                            on_change=lambda v: set_("kind", v),
                        ),
                    ),
                    columns="2",
                    spacing="3",
                    width="100%",
                ),
                rx.cond(f["kind"] == "schedule", schedule, event),
                rx.divider(),
                labeled(
                    "Then",
                    rx.select.root(
                        rx.select.trigger(width="100%"),
                        rx.select.content(
                            rx.foreach(
                                S.action_names,
                                lambda name: rx.select.item(
                                    S.action_labels[name], value=name
                                ),
                            )
                        ),
                        value=f["action"],
                        on_change=lambda v: set_("action", v),
                    ),
                    S.action_description,
                ),
                rx.foreach(S.params, param_field),
                check_field(f, set_, "enabled", "Enabled"),
                rx.hstack(
                    rx.dialog.close(
                        rx.button("Cancel", variant="soft", color_scheme="gray")
                    ),
                    rx.button("Save", on_click=S.save_trigger),
                    justify="end",
                    width="100%",
                ),
                spacing="3",
                width="100%",
            ),
            max_width="40em",
        ),
        open=S.trigger_open,
        on_open_change=S.set_trigger_open,
    )


def triggers_tab() -> rx.Component:
    S = StationState
    return rx.vstack(
        rx.hstack(
            rx.text(
                "Schedule triggers fire every so often; event triggers fire when the "
                "station hears a matching packet. Templates can use {call}, {name}, "
                "{time}, {date}, and for events {from}, {text}, {lat}, {lon}.",
                size="2",
                color_scheme="gray",
            ),
            rx.spacer(),
            rx.button(rx.icon("clock"), "Every…", on_click=S.new_trigger("schedule")),
            rx.button(rx.icon("ear"), "When I hear…", on_click=S.new_trigger("event")),
            width="100%",
            align="center",
        ),
        rx.table.root(
            rx.table.header(
                rx.table.row(
                    rx.table.column_header_cell(""),
                    rx.table.column_header_cell("Name"),
                    rx.table.column_header_cell("When"),
                    rx.table.column_header_cell("Then"),
                    rx.table.column_header_cell("Fired"),
                    rx.table.column_header_cell(""),
                )
            ),
            rx.table.body(rx.foreach(S.triggers, trigger_row)),
            width="100%",
        ),
        trigger_dialog(),
        spacing="3",
        width="100%",
    )


def policy_row(p: PolicyRow) -> rx.Component:
    S = StationState
    return rx.table.row(
        rx.table.cell(
            rx.switch(checked=p.enabled, on_change=lambda v: S.toggle_policy(p.id, v))
        ),
        rx.table.cell(rx.badge(p.packet_type)),
        rx.table.cell(rx.cond(p.path, rx.code(p.path), "")),
        rx.table.cell(p.limit),
        rx.table.cell(p.note),
        rx.table.cell(
            rx.hstack(
                rx.icon_button("pencil", variant="soft", on_click=S.edit_policy(p.id)),
                rx.icon_button(
                    "trash-2",
                    variant="soft",
                    color_scheme="red",
                    on_click=S.delete_policy(p.id),
                ),
                spacing="2",
            )
        ),
    )


def policy_dialog() -> rx.Component:
    S = StationState
    f, set_ = S.policy, S.set_policy_field
    return rx.dialog.root(
        rx.dialog.content(
            rx.dialog.title(rx.cond(S.policy_id, "Edit policy", "New policy")),
            rx.vstack(
                labeled(
                    "Packet type",
                    rx.select(
                        PACKET_TYPES,
                        value=f["packet_type"],
                        on_change=lambda v: set_("packet_type", v),
                    ),
                    "'any' covers every type except acks",
                ),
                labeled(
                    "Path",
                    text_field(f, set_, "path", placeholder="WIDE1-2"),
                    "Empty: the station's path",
                ),
                rx.grid(
                    labeled(
                        "At most one every (seconds)",
                        text_field(f, set_, "min_interval_seconds"),
                        "0: no limit",
                    ),
                    labeled(
                        "Over the limit",
                        rx.select(
                            ["drop", "defer"],
                            value=f["over_limit"],
                            on_change=lambda v: set_("over_limit", v),
                        ),
                        "defer holds packets and sends them later",
                    ),
                    columns="2",
                    spacing="3",
                    width="100%",
                ),
                labeled("Note", text_field(f, set_, "note")),
                check_field(f, set_, "enabled", "Enabled"),
                rx.hstack(
                    rx.dialog.close(
                        rx.button("Cancel", variant="soft", color_scheme="gray")
                    ),
                    rx.button("Save", on_click=S.save_policy),
                    justify="end",
                    width="100%",
                ),
                spacing="3",
                width="100%",
            ),
            max_width="32em",
        ),
        open=S.policy_open,
        on_open_change=S.set_policy_open,
    )


def policies_tab() -> rx.Component:
    S = StationState
    return rx.vstack(
        rx.hstack(
            rx.text(
                "Policies apply to everything the station sends, acks and retries "
                "included: a path per packet type, and a limit on how often.",
                size="2",
                color_scheme="gray",
            ),
            rx.spacer(),
            rx.button(rx.icon("plus"), "New policy", on_click=S.new_policy),
            width="100%",
            align="center",
        ),
        rx.table.root(
            rx.table.header(
                rx.table.row(
                    rx.table.column_header_cell(""),
                    rx.table.column_header_cell("Type"),
                    rx.table.column_header_cell("Path"),
                    rx.table.column_header_cell("Limit"),
                    rx.table.column_header_cell("Note"),
                    rx.table.column_header_cell(""),
                )
            ),
            rx.table.body(rx.foreach(S.policies, policy_row)),
            width="100%",
        ),
        policy_dialog(),
        spacing="3",
        width="100%",
    )


def heard_row(h: HeardRow) -> rx.Component:
    return rx.table.row(
        rx.table.cell(rx.code(h.callsign)),
        rx.table.cell(
            rx.link(h.latitude + ", " + h.longitude, href=h.map_url, is_external=True)
        ),
        rx.table.cell(h.comment),
        rx.table.cell(ago(h.heard_at)),
    )


def heard_tab() -> rx.Component:
    return rx.vstack(
        rx.text(
            "The last position heard from each station and object. Triggers can "
            "look these up (the Twilio action texts one).",
            size="2",
            color_scheme="gray",
        ),
        rx.table.root(
            rx.table.header(
                rx.table.row(
                    rx.table.column_header_cell("Callsign"),
                    rx.table.column_header_cell("Position"),
                    rx.table.column_header_cell("Comment"),
                    rx.table.column_header_cell("Heard"),
                )
            ),
            rx.table.body(rx.foreach(StationState.heard, heard_row)),
            width="100%",
        ),
        width="100%",
    )


def settings_tab() -> rx.Component:
    S = StationState
    return rx.vstack(
        station_fields(S.settings, S.set_setting),
        rx.hstack(
            rx.alert_dialog.root(
                rx.alert_dialog.trigger(
                    rx.button("Delete station", color_scheme="red", variant="soft")
                ),
                rx.alert_dialog.content(
                    rx.alert_dialog.title("Delete " + S.station.name + "?"),
                    rx.alert_dialog.description(
                        "Its triggers, policies and logs are deleted too."
                    ),
                    rx.hstack(
                        rx.alert_dialog.cancel(
                            rx.button("Cancel", variant="soft", color_scheme="gray")
                        ),
                        rx.alert_dialog.action(
                            rx.button(
                                "Delete", color_scheme="red", on_click=S.delete_station
                            )
                        ),
                        justify="end",
                        spacing="3",
                    ),
                ),
            ),
            rx.spacer(),
            rx.button("Save", on_click=S.save_settings),
            width="100%",
        ),
        rx.text(
            "Changing the callsign, connection, passcode or filter reconnects the "
            "station; anything else applies while it runs.",
            size="1",
            color_scheme="gray",
        ),
        spacing="4",
        width="100%",
        max_width="44em",
    )


def station_page() -> rx.Component:
    S = StationState
    s = S.station
    return page(
        rx.hstack(
            rx.vstack(
                rx.hstack(
                    rx.heading(s.name, size="6"),
                    rx.code(s.callsign, size="4"),
                    state_badge(s),
                    rx.cond(~s.transmit, rx.badge("receive only", color_scheme="gray")),
                    align="center",
                    wrap="wrap",
                ),
                rx.text(
                    s.connection,
                    " · path ",
                    s.path,
                    rx.cond(s.since, rx.fragment(" · ", s.state, " ", ago(s.since)), ""),
                    size="2",
                    color_scheme="gray",
                ),
                rx.cond(
                    s.last_error != "",
                    rx.text(s.last_error, size="2", color_scheme="red"),
                ),
                spacing="1",
            ),
            rx.spacer(),
            rx.vstack(
                rx.hstack(
                    rx.text("On the air", size="2"),
                    rx.switch(checked=s.enabled, on_change=S.toggle, size="3"),
                    align="center",
                ),
                rx.text(
                    "RX ",
                    s.rx.to(str),
                    " · TX ",
                    s.tx.to(str),
                    " · held ",
                    s.held.to(str),
                    rx.cond(s.deferred > 0, " · waiting " + s.deferred.to(str), ""),
                    size="2",
                ),
                align="end",
            ),
            width="100%",
        ),
        rx.tabs.root(
            rx.tabs.list(
                rx.tabs.trigger("Activity", value="activity"),
                rx.tabs.trigger("Triggers", value="triggers"),
                rx.tabs.trigger("Policies", value="policies"),
                rx.tabs.trigger("Heard", value="heard"),
                rx.tabs.trigger("Settings", value="settings"),
            ),
            rx.tabs.content(activity_tab(), value="activity", padding_top="1em"),
            rx.tabs.content(triggers_tab(), value="triggers", padding_top="1em"),
            rx.tabs.content(policies_tab(), value="policies", padding_top="1em"),
            rx.tabs.content(heard_tab(), value="heard", padding_top="1em"),
            rx.tabs.content(settings_tab(), value="settings", padding_top="1em"),
            value=S.tab,
            on_change=S.set_tab,
            width="100%",
        ),
        rx.moment(interval=POLL_MS, on_change=S.tick, display="none"),
    )


# -- users and account --------------------------------------------------------


def user_row(u: UserRow) -> rx.Component:
    return rx.table.row(
        rx.table.cell(u.username),
        rx.table.cell(u.callsign),
        rx.table.cell(
            rx.switch(
                checked=u.is_admin, on_change=lambda v: AdminState.set_admin(u.id, v)
            )
        ),
        rx.table.cell(
            rx.cond(
                u.username != AuthState.username,
                rx.icon_button(
                    "trash-2",
                    variant="soft",
                    color_scheme="red",
                    on_click=AdminState.delete_user(u.id),
                ),
            )
        ),
    )


def token_row(x: TokenRow) -> rx.Component:
    return rx.table.row(
        rx.table.cell(x.name),
        rx.table.cell(local_time(x.created, "YYYY-MM-DD HH:mm")),
        rx.table.cell(ago(x.last_used)),
        rx.table.cell(
            rx.icon_button(
                "trash-2",
                variant="soft",
                color_scheme="red",
                on_click=AdminState.delete_token(x.id),
            )
        ),
    )


def account_page() -> rx.Component:
    A = AdminState
    users = rx.card(
        rx.vstack(
            rx.heading("Users", size="4"),
            rx.text(
                "Each user manages their own stations. Admins manage users, and can "
                "open anyone's station.",
                size="2",
                color_scheme="gray",
            ),
            rx.table.root(
                rx.table.header(
                    rx.table.row(
                        rx.table.column_header_cell("Username"),
                        rx.table.column_header_cell("Callsign"),
                        rx.table.column_header_cell("Admin"),
                        rx.table.column_header_cell(""),
                    )
                ),
                rx.table.body(rx.foreach(A.users, user_row)),
                width="100%",
            ),
            rx.form(
                rx.hstack(
                    rx.input(name="username", placeholder="Username"),
                    rx.input(name="password", placeholder="Password", type="password"),
                    rx.input(name="callsign", placeholder="Callsign"),
                    rx.text(
                        rx.flex(rx.checkbox(name="is_admin"), "Admin", spacing="2"),
                        as_="label",
                        size="2",
                    ),
                    rx.button("Add user", type="submit"),
                    align="center",
                    wrap="wrap",
                ),
                on_submit=A.add_user,
                reset_on_submit=True,
            ),
            spacing="3",
            width="100%",
        ),
        width="100%",
    )
    tokens = rx.card(
        rx.vstack(
            rx.heading("API tokens", size="4"),
            rx.text(
                "For scripts: curl -H 'Authorization: Bearer TOKEN' "
                "http://this-server/api/stations. Browse the API at /api/docs.",
                size="2",
                color_scheme="gray",
            ),
            rx.cond(
                A.new_token != "",
                rx.callout.root(
                    rx.callout.icon(rx.icon("key")),
                    rx.callout.text(
                        "Copy this token now; it isn't shown again: ",
                        rx.code(A.new_token),
                    ),
                    color_scheme="green",
                ),
            ),
            rx.table.root(rx.table.body(rx.foreach(A.tokens, token_row)), width="100%"),
            rx.form(
                rx.hstack(
                    rx.input(name="name", placeholder="Token name"),
                    rx.button("Create token", type="submit"),
                ),
                on_submit=A.create_token,
                reset_on_submit=True,
            ),
            spacing="3",
            width="100%",
        ),
        width="100%",
    )
    password = rx.card(
        rx.form(
            rx.hstack(
                rx.heading("Password", size="4"),
                rx.input(name="password", type="password", placeholder="New password"),
                rx.button("Change", type="submit"),
                align="center",
            ),
            on_submit=A.change_password,
            reset_on_submit=True,
        ),
        width="100%",
    )
    return page(rx.cond(AuthState.is_admin, users), tokens, password)


app = rx.App(
    # the API (and the stations) run in the Reflex backend unless
    # APRS_STATIONS_API_URL points the UI at an API served elsewhere
    api_transformer=API,
    toaster=rx.toast.provider(position="bottom-right"),
)
app.add_page(
    login_page,
    route="/login",
    title="Log in · APRS Stations",
    on_load=AuthState.load_login,
)
app.add_page(
    stations_page,
    route="/",
    title="APRS Stations",
    on_load=[AuthState.require_login, StationsState.load],
)
app.add_page(
    station_page,
    route="/station/[sid]",
    title="Station · APRS Stations",
    on_load=[AuthState.require_login, StationState.load],
)
app.add_page(
    account_page,
    route="/account",
    title="Account · APRS Stations",
    on_load=[AuthState.require_login, AdminState.load],
)
