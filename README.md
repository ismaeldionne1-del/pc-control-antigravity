# PC Control (Windows) — Antigravity Plugin

Fast, local **Windows 10/11** desktop control for **Google Antigravity** powered by a native Win32 MCP server (**24 tools**, **zero required dependencies**).

Includes **Turbo UI Automation**, **native multi-monitor refresh-rate inspection**, **master & per-app audio + media keys**, **instant window snapping**, **fast JPEG screenshots**, **Unicode/AZERTY keyboard with safe clipboard auto-paste**, a **Pixel-style Gemini glowing screen border overlay**, and a **corner `(0, 0)` emergency failsafe**.

---

## Requirements

- **OS**: Windows 10 or Windows 11 (64-bit)
- **Python**: Python 3.10+ available on `PATH` as `python`
- **Optional extras** (recommended for Turbo UIA, audio, and system metrics):
  ```powershell
  pip install -r requirements-optional.txt
  ```
  - `comtypes` — Windows UI Automation (`inspect_ui`, `ui_click`, `ui_wait_for`, `ui_select`, `ui_set_text`)
  - `pycaw` — Native master & per-app audio control (`audio_control`)
  - `psutil` — CPU, RAM, disks, and top processes (`get_screen_info`)

  > The core server (mouse, keyboard, screenshots, windows, monitors/Hz, clipboard, app launching, Gemini overlay) runs with **zero external packages**.

---

## Installation

Install directly from GitHub using the Antigravity CLI:

```bash
agy plugin install https://github.com/ismaeldionne1-del/pc-control-antigravity
```

Or from a local folder:

```bash
agy plugin install ./pc-control
```

By default, the plugin ships **disabled** (`"disabled": true` in `plugin.json`) for safety. Open **`pc-control`** in Antigravity's **Plugins** panel (`customization://pc-control`) to review and enable it.

---

## Safety & Built-in Guardrails

- **Emergency Failsafe (`PC_CONTROL_FAILSAFE=1`)**: Move your mouse cursor to the **top-left corner `(0, 0)`** (`x <= 5, y <= 5`) to immediately block mouse/keyboard/UIA actions (`FailsafeTriggeredError`) and hide the overlay.
- **Confirmation Rules (`rules/AGENTS.md`)**: Requires explicit user confirmation before destructive, financial, security/system, or external communication actions, and forbids reading/typing passwords, 2FA/OTP codes, or secrets.
- **Sanitized Audit Log**: Tool calls are logged to `server/pc_control_audit.log` without ever storing typed text (`keyboard_type`, `ui_set_text`) or clipboard contents (`get_clipboard`, `set_clipboard`).
- **Non-destructive Auto-Paste**: `keyboard_type` (`method="auto"`) safely pastes long/multi-line text via `Ctrl+V` while backing up and restoring text/empty clipboards (avoiding WinUI/Notepad drops) and falls back to chunked Unicode typing if non-text data (image/file) is in the clipboard.

---

## Visual Indicator — Gemini Glowing Screen Border (`PC_CONTROL_OVERLAY=1`)

When active, a **click-through, non-activating, screenshot-invisible** (`WDA_EXCLUDEFROMCAPTURE`) glowing Gemini border surrounds every connected monitor:
- **48 px velvety inner aura** with full outer monitor corner coverage and subtle inner corner rounding (`CORNER_RADIUS = 12`).
- **Smoothly animated 6-color Gemini palette** + specular white rim sheen + subtle breathing (~30 FPS active, **0% CPU when idle**).
- Automatically fades out ~3.5 s after activity and hides instantly on failsafe `(0, 0)`.
- Preview anytime: `python server/gemini_overlay.py --demo 4.0`
- Control manually via `overlay_control` (`status`, `show`, `hide`, `pulse`).

---

## 24 MCP Tools

| Category | Tool | Description |
| --- | --- | --- |
| Observation | `get_screen_info` | Primary/virtual dims, cursor, **all monitors + exact `refresh_rate_hz`**, optional `include_processes=true` (top 8 processes & disks) |
| Observation | `take_screenshot` | Fast native GDI+ JPEG (`COLORONCOLOR`, `896px`, `q65`) or lossless PNG; `primary`, `all`, `window`, `region` |
| Observation | `list_windows` | Visible top-level windows with titles, process info, bounds, and state flags |
| UI Automation | `inspect_ui` | Compact inline accessibility tree (`include_rect=false` by default) |
| UI Automation | `ui_click` | Fast C++ `FindFirstBuildCache` lookup + click with `wait_timeout` polling (`60 ms`) |
| UI Automation | `ui_wait_for` | Reactive polling (`poll_ms=50`) instead of blind sleeps |
| UI Automation | `ui_select` | Atomic dropdown/ComboBox open + option selection |
| UI Automation | `ui_set_text` | Atomic field focus + optional `Ctrl+A` clear + text entry + optional `Enter` submit |
| Batching | `batch_actions` | Chain up to 20 actions in 1 round-trip with optional `ui_after` or `screenshot_after` |
| Audio | `audio_control` | Master & **per-app** volume/mute (`app="..."`, `list_apps`) + instant media keys (`play_pause`, `next_track`, `prev_track`, `stop_media`) |
| Windows | `focus_window` | Restore and focus window (returns updated `rect`) |
| Windows | `window_action` | `minimize`, `maximize`, `restore`, `close`, `move_resize`, **`snap_left`/`right`/`top_left`/`top_right`/`bottom_left`/`bottom_right`**, **`center`**, **`move_to_monitor`** |
| Mouse | `mouse_move` | Move cursor (`screen` or `normalized` `0..1000`) |
| Mouse | `mouse_click` | Left/right/middle click or double-click |
| Mouse | `mouse_drag` | Smooth drag with failsafe checks |
| Mouse | `mouse_scroll` | Vertical/horizontal wheel scroll |
| Keyboard | `keyboard_type` | Layout-independent Unicode/AZERTY typing + safe `auto` paste for long/multi-line text |
| Keyboard | `keyboard_press` | Single key press/repeat |
| Keyboard | `keyboard_hotkey` | Key combinations (1–6 keys) |
| Clipboard | `get_clipboard` | Read Unicode clipboard text safely |
| Clipboard | `set_clipboard` | Write Unicode clipboard text safely |
| Apps | `launch_app` | Smart launcher: **`focus_if_open=true`**, FR/EN aliases, Start Menu `.lnk`, UWP apps, URIs (`ms-settings:`, `steam://`) — never uses `shell=True` |
| Overlay | `overlay_control` | Control the Gemini glowing border (`status`, `show`, `hide`, `pulse`) |
| Timing | `wait` | Short pause (`0.05–30.0 s`) |

---

## Hybrid Fast-Model Delegation

By default (`rules/AGENTS.md`), simple 1–2 call actions execute directly to avoid subagent startup overhead, while multi-step PC workflows (3+ steps/screens) running on heavier models delegate to a `PC Control Operator` subagent using `Gemini Helium (Low)` (fallback: `flash`). All safety rules remain strictly enforced.

---

## Configuration (`mcp_config.json`)

| Environment Variable | Default | Purpose |
| --- | --- | --- |
| `PC_CONTROL_FAILSAFE` | `"1"` | Enable top-left `(0, 0)` emergency stop (`"0"` disables) |
| `PC_CONTROL_OVERLAY` | `"1"` | Enable animated Gemini border overlay (`"0"` disables) |
| `PYTHONIOENCODING` | `"utf-8"` | Ensure clean UTF-8 JSON-RPC stdio transport |

---

## Résumé en français

**PC Control (Windows)** est un plugin Antigravity de contrôle local Windows 10/11 (**24 outils MCP**, cœur zéro dépendance). Il combine **UI Automation rapide**, **lecture native des écrans et taux de rafraîchissement (Hz)**, **audio système/par application + touches média**, **disposition de fenêtres multi-écrans**, **captures JPEG ultra-rapides**, **frappe Unicode/AZERTY avec collage sécurisé (`auto`)**, **aura lumineuse Gemini façon Google Pixel** (clics traversants, invisible aux captures) et **arrêt d'urgence `(0, 0)`**.

- Installer depuis GitHub : `agy plugin install https://github.com/ismaeldionne1-del/pc-control-antigravity`
- Extras recommandés (UIA, audio, métriques) : `pip install -r requirements-optional.txt`
- Activer / désactiver : panneau **Plugins** d'Antigravity (`pc-control` est livré désactivé par sécurité).

---

## License

MIT — see [LICENSE](LICENSE).
