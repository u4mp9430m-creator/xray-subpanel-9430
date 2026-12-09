[English](README.md) | [Русский](README.ru.md)

# xray-subpanel

Lightweight Python-stdlib web panel for filtering and merging Xray subscriptions (VLESS, VMess, Trojan, Shadowsocks, Hysteria, TUIC, and more). One process, zero external dependencies — no Flask, no Node, no database.

## Features

- **URL subscriptions** — add remote subscription URLs; auto-fetch and parse proxy configs. Subscriptions can be disabled (grayed out): their configs leave pings and the global subscription, and the scheduler stops refreshing them. Full source URLs can be copied with one click.
- **TCP / HTTP HEAD / both / Real ping** — check individual configs or a selected batch; configurable timeout and concurrency, manual and auto schedule. Real mode does TCP + TLS + `GET /generate_204` (3x-ui-style latency test, without VLESS proxy authentication).
- **Symbol filters with AND / OR** — include or exclude configs by substring match in their display name.
- **Manual tri-state overrides** — per-config `auto` / `on` / `off` with filter-priority: manual > symbol filter > ping (visual only) > global `/sub` > ad-hoc generator.
- **Global intermediate subscription** — the merged `/sub` endpoint is a filtered intermediate set, not a raw source.
- **Ad-hoc generator** — build one-off subscription links via query parameters from the UI or directly in the URL.
- **Low memory** — ~25 MB idle; no external libraries, no persistent connections.

## Quick Install

One-line installer (Debian/Ubuntu, root):

```sh
bash <(curl -Ls https://raw.githubusercontent.com/u4mp9430m-creator/xray-subpanel-9430/main/install.sh)
```

## Access

Binds `127.0.0.1:8686` by default. Use SSH port forwarding to reach the panel:

```sh
ssh -L 8686:127.0.0.1:8686 user@server -N
```

Then open `http://127.0.0.1:8686/` in your browser.

## Terminal control

After installation the `x-subpanel` CLI command is available. Run `x-subpanel` to open the interactive menu:

```
[1] stop — stop the panel service
[2] start — start it
[3] restart — restart it
[4] remove — delete the panel, its files and systemd unit (asks for DELETE confirmation)
[5] reinstall — download and run the installer again
[6] change panel port — set a new listen port and update state.json (requires restart with [3])
[0] exit
```

Non-interactive examples: `x-subpanel status`, `x-subpanel start`, `x-subpanel stop`, `x-subpanel restart`.

The command must run as root (it re-executes with sudo if needed).

## API

| Method | Endpoint | Description |
|--------|----------|-------------|
| `GET` | `/api` | Full application state (JSON) |
| `POST` | `/api` | Operations — JSON body `{"op": "...", ...}`. Response: `{"ok": true, ...}` or `{"ok": false, "error": "..."}` |

### Operations

| `op` | Key parameters | Description |
|------|---------------|-------------|
| `add_sub` | `name`, `url` | Add a remote subscription |
| `del_sub` | `id` | Remove a subscription |
| `fetch_sub` | `id` | Fetch a single subscription |
| `fetch_all` | — | Fetch all subscriptions |
| `set_manual` | `id`, `value` (`auto`/`on`/`off`) | Manual tri-state override |
| `set_excluded` | `id`, `value` (bool) | Exclude/include a config |
| `set_filters` | `symbol_logic`, `symbol`, `symbol_mode` | Update symbol filter settings |
| `set_settings` | `port`, `path`, `bind`, `token`, `ping_mode`, `timeout`, `concurrency` | Update settings (port/bind change needs restart) |
| `set_schedule` | `mode`, `interval_min`, `time`, `sub_mode`, `sub_interval_min`, `sub_time` | Configure ping & subscription auto-refresh schedule |
| `ping_start` | `mode` (`tcp`/`http`/`both`) | Run ping manually |
| `add_symbol` | `value`, `mode` (`contains`/`not_contains`) | Add a symbol filter rule |
| `del_symbol` | `id` | Remove a symbol filter rule |
| `exclude_failed` | — | Exclude all configs that failed ping |
| `restore_failed` | — | Restore configs excluded due to failed ping |
| `clear_logs` | — | Clear event logs |

### Merged Subscription Endpoint

| URL | Description |
|-----|-------------|
| `GET /sub` | Base64-encoded merged subscription (respects all filters) |
| `GET /sub?raw` | Raw plaintext proxy links |
| `GET /sub?symbol=Germany` | Ad-hoc: keep configs whose name contains "Germany" |
| `GET /sub?symbol=Germany&symbol=Poland&logic=or` | Keep configs matching **any** symbol |
| `GET /sub?symbol=Germany&symbol=Poland&logic=and` | Keep configs matching **all** symbols |
| `GET /sub?exclude=Germany` | Exclude configs whose name contains "Germany" |
| `GET /sub?ping=any&raw` | All configs regardless of ping status, raw output |
| `GET /sub?subscription=MySub` | Restrict to configs from a specific subscription |
| `GET /sub?token=SECRET` | Authenticated access (if token is set) |

#### Quoted-path alias form

The panel also accepts a quoted-path syntax as an alias (query parameters are canonical):

```
/sub/symbol="Germany"
/sub/symbol="Germany"OR"Poland"
/sub/symbol="Germany"AND"Poland"
/sub/symbol="Germany"subscription="MySub"
```

## Filter Priority

The effective inclusion order (highest to lowest):

1. **Manual override** (`on` / `off`) — user-set, immune to filters. Button ⟲ resets to `auto`.
2. **Symbol filters** — apply only to configs in `auto` state. Rules "remove containing" are exclusions and always veto; AND/OR applies only to rules "remove NOT containing" (inclusions).
3. **Ping** — visual coloring only; never changes checkboxes or excludes from the global subscription.
4. **Global `/sub`** — intermediate selected set; does not filter itself.
5. **Ad-hoc generator** — operates outside the panel, pulling from the global set with its own URL parameters.

Only configs selected by the user or filters are pinged (manually or on schedule).

## Notes

- `state.json` is created at runtime on first launch (permissions `0600`). It is gitignored.
- Changing `--bind` or `--port` at runtime requires a service restart.
- Recommended `concurrency` is 8–12 for typical VPS environments.
- The panel is designed for SSH port forwarding; it does not expose to public networks by default.

## License

MIT
