"""The web UI: pages for logging in, the station list, each station, and users."""

import reflex as rx

from .state import (
    SYMBOLS,
    AdminState,
    AuthState,
    FieldRow,
    HeardRow,
    PacketRow,
    ParamRow,
    PoliciesState,
    PolicyRow,
    PortRow,
    PortsState,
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
        rx.link("Ports", href="/ports"),
        rx.link("Policies", href="/policies"),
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
            rx.text("on " + s.ports, size="1", color_scheme="gray", trim="both"),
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
                port_picker(
                    StationsState.ports,
                    StationsState.new_ports,
                    StationsState.set_new_port,
                ),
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
            "Path",
            text_field(f, set_, "path"),
            "Policies can change it per packet",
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
        labeled(
            "Tags",
            text_field(f, set_, "tags", placeholder="user:you, net:tuesday"),
            "Added to everything it sends, for policies to match",
        ),
        check_field(
            f,
            set_,
            "transmit",
            "Transmit (off: receive only, nothing is sent, not even acks)",
        ),
        spacing="3",
        width="100%",
    )


def port_picker(ports, selected, toggle) -> rx.Component:
    """Checkboxes for the ports a station runs on."""
    return labeled(
        "Ports",
        rx.cond(
            ports.length() == 0,
            rx.text(
                "No ports yet. ",
                rx.link("Add a port", href="/ports"),
                " (a TNC or an APRS-IS login) first.",
                size="2",
            ),
            rx.flex(
                rx.foreach(
                    ports,
                    lambda p: rx.text(
                        rx.flex(
                            rx.checkbox(
                                checked=selected.contains(p.id),
                                on_change=lambda on: toggle(p.id, on),
                            ),
                            p.name,
                            rx.badge(p.state, color_scheme=p.color, variant="soft"),
                            spacing="2",
                            align="center",
                        ),
                        as_="label",
                        size="2",
                    ),
                ),
                spacing="4",
                wrap="wrap",
            ),
        ),
        "It sends on all of them and hears all of them. Change them any time; nothing reconnects.",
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
                "No stations yet. A station is a callsign with its own settings and "
                "triggers, running on one or more ports. Switch each on and off on "
                "its own.",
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
        rx.table.cell(rx.text(p.port, size="1", color_scheme="gray")),
        rx.table.cell(
            rx.vstack(
                rx.code(p.tnc2, size="1", word_break="break-all"),
                rx.cond(
                    p.detail != "",
                    rx.text(p.detail, size="1", color_scheme="amber"),
                ),
                rx.cond(
                    p.tags != "",
                    rx.text(p.tags, size="1", color_scheme="gray"),
                ),
                spacing="1",
            )
        ),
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


def completion_chips(field: str | rx.Var) -> rx.Component:
    """Template fields to finish an open ``{`` with, under the field being typed in."""
    S = StationState
    return rx.cond(
        S.complete_for == field,
        rx.flex(
            rx.foreach(
                S.completions,
                lambda f: rx.tooltip(
                    rx.button(
                        "{" + f.name + "}",
                        size="1",
                        variant="soft",
                        on_click=S.complete(f.name),
                    ),
                    content=f.description,
                ),
            ),
            spacing="1",
            wrap="wrap",
        ),
    )


def preview_line(value: rx.Var, error: rx.Var) -> rx.Component:
    return rx.cond(
        error != "",
        rx.text(error, size="1", color_scheme="red"),
        rx.cond(
            value != "",
            rx.text("→ ", rx.code(value, size="1"), size="1", color_scheme="gray"),
        ),
    )


def param_field(p: ParamRow) -> rx.Component:
    return rx.vstack(
        labeled(
            p.label + rx.cond(p.required, " *", ""),
            rx.input(
                value=p.value,
                type=rx.cond(p.secret, "password", "text"),
                on_change=lambda v: StationState.set_param(p.name, v),
                width="100%",
            ),
            p.help,
        ),
        completion_chips("param:" + p.name),
        preview_line(p.preview, p.preview_error),
        spacing="1",
        width="100%",
    )


def field_row(f: FieldRow) -> rx.Component:
    return rx.table.row(
        rx.table.cell(rx.code("{" + f.name + "}"), white_space="nowrap"),
        rx.table.cell(f.description),
        rx.table.cell(rx.text(f.available, size="1", color_scheme="gray")),
    )


def fields_reference() -> rx.Component:
    """Every template field, in a popover."""
    return rx.popover.root(
        rx.popover.trigger(
            rx.button(rx.icon("braces"), "Template fields", size="1", variant="ghost")
        ),
        rx.popover.content(
            rx.text(
                "Every action field and tag is a template: type { to pick a field. "
                "Add a format after a colon, like {lat:.4f}.",
                size="1",
                color_scheme="gray",
            ),
            rx.table.root(
                rx.table.body(rx.foreach(StationState.template_fields, field_row)),
                size="1",
            ),
            max_height="24em",
            overflow_y="auto",
            max_width="36em",
        ),
    )


def sample_packet() -> rx.Component:
    """The latest packet the trigger matches, as it's being edited."""
    S = StationState
    return rx.card(
        rx.vstack(
            rx.hstack(
                rx.text("Latest match", size="2", weight="medium"),
                rx.spacer(),
                rx.cond(
                    S.sample_at != "",
                    rx.text(
                        "on ",
                        S.sample_port,
                        ", ",
                        ago(S.sample_at),
                        size="1",
                        color_scheme="gray",
                    ),
                ),
                width="100%",
            ),
            rx.cond(
                S.sample_tnc2 != "",
                rx.vstack(
                    rx.code(S.sample_tnc2, size="1", word_break="break-all"),
                    rx.text(S.sample_tags, size="1", color_scheme="gray"),
                    spacing="1",
                ),
                rx.text(S.sample_note, size="1", color_scheme="gray"),
            ),
            spacing="2",
            width="100%",
        ),
        variant="surface",
        width="100%",
    )


def when_fields(f: rx.Var, set_) -> rx.Component:
    return rx.grid(
        labeled("Days", text_field(f, set_, "days", placeholder="every day")),
        labeled("From", text_field(f, set_, "start_time", placeholder="HH:MM")),
        labeled("Until", text_field(f, set_, "end_time", placeholder="HH:MM")),
        columns="3",
        spacing="3",
        width="100%",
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
        when_fields(f, set_),
        spacing="3",
        width="100%",
    )
    event = rx.vstack(
        labeled(
            "When it hears a packet tagged",
            text_field(f, set_, "match_tags", placeholder="type:message, to:me"),
            "Like policies: type:, src:, dest:, port:, station:, user:, to:me (a "
            "message for this station), and the port's tags. Globs work "
            "(src:KF7HVM-*); !tag means without it. Empty: any packet.",
        ),
        labeled(
            "Text matching (regex)",
            text_field(f, set_, "match_text", placeholder="^where (?P<who>\\S+)"),
            "Searched in the message, status or comment. Named groups become "
            "template fields.",
        ),
        when_fields(f, set_),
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
        sample_packet(),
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
                rx.hstack(
                    rx.text("Then", size="2", weight="medium"),
                    rx.spacer(),
                    fields_reference(),
                    width="100%",
                    align="center",
                ),
                labeled(
                    "",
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
                rx.cond(
                    S.preview_output != "",
                    rx.text(
                        rx.code(
                            S.preview_output,
                            size="1",
                            word_break="break-all",
                            color_scheme=rx.cond(
                                S.preview_output.startswith("would send"), "green", "red"
                            ),
                        ),
                        size="1",
                    ),
                ),
                rx.vstack(
                    labeled(
                        "Tags",
                        text_field(f, set_, "tags", placeholder="user:you, port:{port}"),
                        "Added to what it sends, for policies to match. port: tags "
                        "send only on those of the station's ports (port:{port}: the "
                        "one the packet came in on).",
                    ),
                    completion_chips("tags"),
                    preview_line(S.preview_tags, S.preview_tags_error),
                    spacing="1",
                    width="100%",
                ),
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
            max_width="44em",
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


def heard_row(h: HeardRow) -> rx.Component:
    return rx.table.row(
        rx.table.cell(rx.code(h.callsign)),
        rx.table.cell(
            rx.link(h.latitude + ", " + h.longitude, href=h.map_url, is_external=True)
        ),
        rx.table.cell(h.comment),
        rx.table.cell(rx.text(h.port, size="1", color_scheme="gray")),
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
                    rx.table.column_header_cell("Port"),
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
        port_picker(S.ports, S.station_ports, S.set_port),
        rx.hstack(
            rx.alert_dialog.root(
                rx.alert_dialog.trigger(
                    rx.button("Delete station", color_scheme="red", variant="soft")
                ),
                rx.alert_dialog.content(
                    rx.alert_dialog.title("Delete " + S.station.name + "?"),
                    rx.alert_dialog.description("Its triggers and logs are deleted too."),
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
            "Ports apply as soon as you tick them. Changing the callsign restarts "
            "the station's triggers; nothing reconnects.",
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
                    "on ",
                    s.ports,
                    " · path ",
                    s.path,
                    rx.cond(s.since, rx.fragment(" · ", s.state, " ", ago(s.since)), ""),
                    size="2",
                    color_scheme="gray",
                ),
                rx.cond(
                    s.tags != "",
                    rx.text("tags ", s.tags, size="1", color_scheme="gray"),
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
                rx.tabs.trigger("Heard", value="heard"),
                rx.tabs.trigger("Settings", value="settings"),
            ),
            rx.tabs.content(activity_tab(), value="activity", padding_top="1em"),
            rx.tabs.content(triggers_tab(), value="triggers", padding_top="1em"),
            rx.tabs.content(heard_tab(), value="heard", padding_top="1em"),
            rx.tabs.content(settings_tab(), value="settings", padding_top="1em"),
            value=S.tab,
            on_change=S.set_tab,
            width="100%",
        ),
        rx.moment(interval=POLL_MS, on_change=S.tick, display="none"),
    )


# -- ports --------------------------------------------------------------------


def port_card(p: PortRow) -> rx.Component:
    P = PortsState
    return rx.card(
        rx.vstack(
            rx.hstack(
                rx.heading(p.name, size="4"),
                rx.spacer(),
                rx.cond(
                    p.can_edit,
                    rx.switch(checked=p.enabled, on_change=lambda v: P.toggle(p.id, v)),
                ),
                width="100%",
                align="center",
            ),
            rx.code(p.url, size="1", word_break="break-all"),
            rx.hstack(
                rx.badge(p.state, color_scheme=p.color, variant="soft"),
                rx.cond(~p.transmit, rx.badge("receive only", color_scheme="gray")),
                rx.cond(p.shared, rx.badge("shared", color_scheme="iris")),
                rx.cond(p.login != "", rx.badge(p.login, variant="outline")),
                rx.badge("by " + p.owner, variant="outline", color_scheme="gray"),
                spacing="2",
                wrap="wrap",
            ),
            rx.cond(
                p.last_error != "",
                rx.text(p.last_error, size="1", color_scheme="red"),
            ),
            rx.cond(
                p.tags != "", rx.text("tags " + p.tags, size="1", color_scheme="gray")
            ),
            rx.hstack(
                rx.text("RX " + p.rx.to(str), size="2"),
                rx.text("TX " + p.tx.to(str), size="2"),
                rx.spacer(),
                rx.cond(
                    p.can_edit,
                    rx.hstack(
                        rx.icon_button(
                            "pencil", variant="soft", on_click=P.edit_port(p.id)
                        ),
                        rx.icon_button(
                            "trash-2",
                            variant="soft",
                            color_scheme="red",
                            on_click=P.delete(p.id),
                        ),
                        spacing="2",
                    ),
                ),
                width="100%",
                align="center",
            ),
            spacing="2",
            width="100%",
        ),
        width="100%",
    )


def port_dialog() -> rx.Component:
    P = PortsState
    f, set_ = P.port, P.set_field
    return rx.dialog.root(
        rx.dialog.content(
            rx.dialog.title(rx.cond(P.port_id, "Edit port", "New port")),
            rx.vstack(
                labeled("Name", text_field(f, set_, "name", placeholder="Dire Wolf")),
                labeled(
                    "Connection",
                    text_field(f, set_, "url"),
                    "kiss+tcp://host:8001, kiss+serial:///dev/ttyUSB0?baud=9600, "
                    "or aprsis://rotate.aprs2.net:14580",
                ),
                rx.grid(
                    labeled(
                        "APRS-IS login",
                        text_field(f, set_, "login", placeholder="N0CALL"),
                        "APRS-IS only",
                    ),
                    labeled(
                        "Passcode",
                        text_field(f, set_, "passcode", type="password"),
                        "-1 for receive only",
                    ),
                    columns="2",
                    spacing="3",
                    width="100%",
                ),
                labeled(
                    "APRS-IS filter",
                    text_field(f, set_, "aprsis_filter", placeholder="r/47.6/-122.3/50"),
                ),
                labeled(
                    "Tags",
                    text_field(f, set_, "tags", placeholder="user:you, rf"),
                    "Added to everything sent here, besides port:<name> and port:<url>",
                ),
                check_field(f, set_, "transmit", "Transmit (off: receive only)"),
                rx.cond(
                    AuthState.is_admin,
                    check_field(
                        f, set_, "shared", "Shared: every user's stations can use it"
                    ),
                ),
                rx.text(
                    "Changing the connection, login, passcode or filter reconnects; "
                    "the stations on it stay attached.",
                    size="1",
                    color_scheme="gray",
                ),
                rx.hstack(
                    rx.dialog.close(
                        rx.button("Cancel", variant="soft", color_scheme="gray")
                    ),
                    rx.button("Save", on_click=P.save),
                    justify="end",
                    width="100%",
                ),
                spacing="3",
                width="100%",
            ),
            max_width="36em",
        ),
        open=P.port_open,
        on_open_change=P.set_port_open,
    )


def ports_page() -> rx.Component:
    return page(
        rx.hstack(
            rx.heading("Ports", size="5"),
            rx.spacer(),
            rx.button(rx.icon("plus"), "New port", on_click=PortsState.new_port),
            width="100%",
        ),
        rx.text(
            "A port is one connection: a KISS TNC (Dire Wolf, a serial TNC) or an "
            "APRS-IS login. It stays connected while it's on, and any number of "
            "stations can run on it. Moving stations between ports never reconnects.",
            size="2",
            color_scheme="gray",
        ),
        rx.grid(
            rx.foreach(PortsState.ports, port_card),
            columns=rx.breakpoints(initial="1", sm="2", lg="3"),
            spacing="4",
            width="100%",
        ),
        port_dialog(),
        rx.moment(interval=POLL_MS, on_change=PortsState.load, display="none"),
    )


# -- policies -----------------------------------------------------------------


def policy_row(p: PolicyRow) -> rx.Component:
    Q = PoliciesState
    return rx.table.row(
        rx.table.cell(
            rx.switch(
                checked=p.enabled,
                disabled=~p.can_edit,
                on_change=lambda v: Q.toggle(p.id, v),
            )
        ),
        rx.table.cell(
            rx.vstack(
                rx.hstack(
                    rx.text(p.name, weight="medium"),
                    rx.cond(
                        p.is_global,
                        rx.badge("global", color_scheme="iris"),
                        rx.badge(p.owner, variant="outline"),
                    ),
                    spacing="2",
                    align="center",
                ),
                rx.cond(p.note != "", rx.text(p.note, size="1", color_scheme="gray")),
                spacing="1",
            )
        ),
        rx.table.cell(rx.text(p.summary, size="2")),
        rx.table.cell(
            rx.cond(
                p.can_edit,
                rx.hstack(
                    rx.icon_button(
                        "arrow-up", variant="ghost", on_click=Q.move(p.id, -1)
                    ),
                    rx.icon_button(
                        "arrow-down", variant="ghost", on_click=Q.move(p.id, 1)
                    ),
                    rx.icon_button(
                        "pencil", variant="soft", on_click=Q.edit_policy(p.id)
                    ),
                    rx.icon_button(
                        "trash-2",
                        variant="soft",
                        color_scheme="red",
                        on_click=Q.delete(p.id),
                    ),
                    spacing="2",
                ),
            )
        ),
    )


def policy_dialog() -> rx.Component:
    Q = PoliciesState
    f, set_ = Q.policy, Q.set_field
    return rx.dialog.root(
        rx.dialog.content(
            rx.dialog.title(
                rx.cond(Q.policy_id, "Edit policy", "New policy"),
                rx.cond(f["is_global"] == "true", " (global)", ""),
            ),
            rx.vstack(
                labeled("Name", text_field(f, set_, "name", placeholder="Quiet nights")),
                rx.heading("When", size="3"),
                labeled(
                    "Tags",
                    text_field(
                        f, set_, "match_tags", placeholder="type:status, station:Mobile"
                    ),
                    "All must match. Globs work (port:*serial*); !tag means it must "
                    "not be there. Empty matches every packet.",
                ),
                labeled(
                    "Regex",
                    text_field(f, set_, "match_regex", placeholder="WX|weather"),
                    "Searched in the packet as TNC2 text (SRC>DEST,PATH:info)",
                ),
                rx.grid(
                    labeled(
                        "Days",
                        text_field(f, set_, "days", placeholder="mon,tue,sat"),
                    ),
                    labeled(
                        "From", text_field(f, set_, "start_time", placeholder="22:00")
                    ),
                    labeled(
                        "Until", text_field(f, set_, "end_time", placeholder="06:00")
                    ),
                    columns="3",
                    spacing="3",
                    width="100%",
                ),
                rx.heading("Then", size="3"),
                rx.grid(
                    labeled(
                        "Add tags",
                        text_field(f, set_, "add_tags", placeholder="quiet"),
                        "Later policies can match these",
                    ),
                    labeled("Remove tags", text_field(f, set_, "remove_tags")),
                    columns="2",
                    spacing="3",
                    width="100%",
                ),
                check_field(f, set_, "change_path", "Change the path"),
                rx.cond(
                    f["change_path"] == "true",
                    labeled(
                        "Path",
                        text_field(f, set_, "set_path", placeholder="WIDE1-1,WIDE2-1"),
                        "Empty: no path (direct only)",
                    ),
                ),
                check_field(f, set_, "block", "Block: never send it"),
                rx.grid(
                    labeled(
                        "At most one every (seconds)",
                        text_field(f, set_, "min_interval_seconds"),
                        "0: no limit",
                    ),
                    labeled(
                        "Counted per",
                        text_field(f, set_, "throttle_by", placeholder="station"),
                        "A tag name such as station or port; empty: one shared limit",
                    ),
                    labeled(
                        "Over the limit",
                        rx.select(
                            ["drop", "defer"],
                            value=f["over_limit"],
                            on_change=lambda v: set_("over_limit", v),
                        ),
                        "defer sends it once the limit allows",
                    ),
                    columns="3",
                    spacing="3",
                    width="100%",
                ),
                labeled("Note", text_field(f, set_, "note")),
                check_field(f, set_, "enabled", "Enabled"),
                rx.hstack(
                    rx.dialog.close(
                        rx.button("Cancel", variant="soft", color_scheme="gray")
                    ),
                    rx.button("Save", on_click=Q.save),
                    justify="end",
                    width="100%",
                ),
                spacing="3",
                width="100%",
            ),
            max_width="44em",
        ),
        open=Q.policy_open,
        on_open_change=Q.set_policy_open,
    )


def policy_test() -> rx.Component:
    Q = PoliciesState
    return rx.card(
        rx.vstack(
            rx.heading("Try a packet", size="4"),
            rx.text(
                "Runs your policies and the global ones against a packet without "
                "sending it. user:" + AuthState.username + " is added for you.",
                size="2",
                color_scheme="gray",
            ),
            rx.hstack(
                rx.input(
                    value=Q.test_tnc2,
                    on_change=Q.set_test_tnc2,
                    placeholder="N0CALL>APRS:>status",
                    flex_grow="2",
                ),
                rx.input(
                    value=Q.test_tags,
                    on_change=Q.set_test_tags,
                    placeholder="type:status station:Mobile",
                    flex_grow="1",
                ),
                rx.button(rx.icon("flask-conical"), "Test", on_click=Q.run_test),
                width="100%",
                wrap="wrap",
            ),
            rx.cond(
                Q.test_result != "",
                rx.code_block(Q.test_result, language="log", width="100%"),
            ),
            spacing="3",
            width="100%",
        ),
        width="100%",
    )


def policies_page() -> rx.Component:
    Q = PoliciesState
    return page(
        rx.hstack(
            rx.heading("Policies", size="5"),
            rx.spacer(),
            rx.cond(
                AuthState.is_admin,
                rx.button(
                    rx.icon("globe"),
                    "New global policy",
                    variant="soft",
                    on_click=Q.new_policy(True),
                ),
            ),
            rx.button(rx.icon("plus"), "New policy", on_click=Q.new_policy(False)),
            width="100%",
        ),
        rx.text(
            "Every packet a station sends carries tags: type:, src:, dest:, "
            "station:, port:, user:, origin: and trigger:, plus the tags set on its "
            "station, port and trigger. Right before it goes out, your policies run "
            "in order, then the global ones. Each runs at most once per packet; when "
            "one changes the packet, the ones that haven't run get another look.",
            size="2",
            color_scheme="gray",
        ),
        rx.table.root(
            rx.table.header(
                rx.table.row(
                    rx.table.column_header_cell(""),
                    rx.table.column_header_cell("Policy"),
                    rx.table.column_header_cell("Does"),
                    rx.table.column_header_cell(""),
                )
            ),
            rx.table.body(rx.foreach(Q.policies, policy_row)),
            width="100%",
        ),
        policy_test(),
        policy_dialog(),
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
    ports_page,
    route="/ports",
    title="Ports · APRS Stations",
    on_load=[AuthState.require_login, PortsState.load],
)
app.add_page(
    policies_page,
    route="/policies",
    title="Policies · APRS Stations",
    on_load=[AuthState.require_login, PoliciesState.load],
)
app.add_page(
    account_page,
    route="/account",
    title="Account · APRS Stations",
    on_load=[AuthState.require_login, AdminState.load],
)
