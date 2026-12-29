import reflex as rx

config = rx.Config(
    app_name="aprs_stations",
    plugins=[
        rx.plugins.RadixThemesPlugin(theme=rx.theme(accent_color="teal")),
        rx.plugins.SitemapPlugin(),
    ],
)
