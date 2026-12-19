---
name: pc-control
description: Contrôler le bureau Windows local via les 24 outils MCP pc-control-server (architecture Turbo UIA, overlay Gemini lumineux, audio système natif, captures d'écran rapides, souris, clavier Unicode/AZERTY, gestion des fenêtres, presse-papiers et lancement d'applications). Utiliser lorsque l'utilisateur demande d'observer l'écran, de régler le volume, d'interagir avec des applications Windows graphiques, de gérer des fenêtres ou d'automatiser une tâche locale sur le PC.
---

# PC Control (Windows)

Utilise les **24 outils MCP** de `pc-control-server` (architecture **Turbo UIA**) pour observer et contrôler le bureau Windows en un minimum de tours LLM, de façon rapide, fiable et sûre.

## Outils disponibles (24 outils)

- **Audio système, par app & média (< 1–15 ms, zéro UI)** : `audio_control` (`get`, `set`, `mute`, `unmute`, `toggle_mute`, `step`, `list_apps`, `app=...`, `play_pause`, `next_track`, `prev_track`, `stop_media`)
- **UI Automation Turbo (priorité 1 — zéro capture d'écran)** : `inspect_ui`, `ui_click`, `ui_wait_for`, `ui_select`, `ui_set_text`
- **Séquences rapides (1 tour)** : `batch_actions` (enchaîne plusieurs actions + `ui_after: true` ou `screenshot_after: true` en un seul appel MCP)
- **Observation & fallback visuel** : `get_screen_info` (écrans + Hz, CPU, RAM, disques, `include_processes=true`), `list_windows`, `take_screenshot` (`mode="window"`, JPEG rapide `COLORONCOLOR`)
- **Souris** : `mouse_move`, `mouse_click`, `mouse_drag`, `mouse_scroll`
- **Clavier** : `keyboard_type` (`method="auto"` par défaut), `keyboard_press`, `keyboard_hotkey`
- **Fenêtres** : `focus_window` (retourne aussi `rect`), `window_action` (gestion + snap gauche/droite/quarts, `center`, `move_to_monitor`)
- **Presse-papiers, apps, overlay & timing** : `get_clipboard`, `set_clipboard`, `launch_app` (`focus_if_open=true`, alias FR/EN, menu Démarrer `.lnk`, UWP), `overlay_control` (`status`, `show`, `hide`, `pulse`), `wait`

## Raccourcis 1-tour (Plus rapide que l'humain)

Préfère **systématiquement** ces appels natifs instantanés plutôt que d'ouvrir une interface graphique :

| Besoin | Appel natif instantané | Latence / Règle |
| --- | --- | --- |
| Résolution, **taux de rafraîchissement (Hz) de tous les écrans**, CPU, RAM, disques, top processus | `get_screen_info(include_processes=true)` | `~0,5–5 ms` — **ne JAMAIS ouvrir Paramètres juste pour lire les Hz !** |
| Volume global, **volume/mute d'une app précise** (`app="discord"\|"chrome"\|"spotify"`), sessions (`action="list_apps"`), **contrôles média** (`play_pause`, `next_track`, `prev_track`, `stop_media`) | `audio_control` | `< 1–15 ms` — zéro UI, jamais le mélangeur Windows |
| Disposition de fenêtres (**gauche, droite, quarts, centrer, changer d'écran**) | `window_action` (`snap_left`, `snap_right`, `snap_top_left`, `snap_top_right`, `snap_bottom_left`, `snap_bottom_right`, `center`, `move_to_monitor` avec `monitor` optionnel) | `~2 ms` — **ne JAMAIS faire glisser à la souris !** |
| Ouvrir ou ramener n'importe quelle application par nom courant | `launch_app("Discord"\|"Wave Link"\|"Calculatrice"\|"Paramètres"\|...)` | `focus_if_open=true` par défaut, alias FR/EN, raccourcis menu Démarrer `.lnk` et apps UWP |
| Texte long ou multi-lignes | `keyboard_type` (`method="auto"` par défaut) | Collage sécurisé `Ctrl+V` avec sauvegarde/restauration du presse-papiers, repli Unicode par paquets si image/fichier copié |

## Modèle le plus rapide dédié au contrôle PC (hybride)

Pour réduire la latence tout en gardant un modèle puissant pour le code et le raisonnement :
- **Action PC simple en 1–2 appels** (`audio_control`, `launch_app`, recherche directe Steam/Store via URI, `ui_select` / `ui_set_text` / `batch_actions` unique, lecture/capture rapide) : **exécute directement** sans sous-agent afin d'éviter la surcharge de démarrage.
- **Tâche PC multi-étapes ou exploration (3+ étapes, plusieurs écrans ou menus)** sur un modèle standard ou plus lourd (ex. Neon, Carbon, Pro, High/Medium) : **délègue l'exécution** à un sous-agent `self` (`Role: "PC Control Operator"`, `Workspace: "inherit"`, **`Model: "Gemini Helium (Low)"`**, ou `"flash"` en repli si Helium Low est indisponible).
- Conserve le modèle normal de la conversation principale pour le code, l'architecture, le raisonnement et les réponses classiques.
- **Garde anti-boucle** : si tu es déjà sur `Gemini Helium (Low)` ou dans le sous-agent `PC Control Operator`, exécute directement sans re-déléguer.
- **Règles de sécurité strictement maintenues** dans le sous-agent délégué (confirmation explicite pour toute action destructive/financière/sécurité/communication externe, zéro mot de passe ou secret, respect immédiat du failsafe `(0, 0)`).

## Indicateur visuel automatique (Overlay aura Gemini façon Google Pixel)

Lorsque `PC_CONTROL_OVERLAY=1` est actif (par défaut), une **aura lumineuse Gemini façon Google Pixel** entoure automatiquement tous les écrans connectés pendant les actions de contrôle PC :
- **Bordure intérieure épaisse de 48 px** couvrant **100 % des coins externes** de l'écran avec un léger arrondi intérieur subtil (`CORNER_RADIUS = 12`) et dégradé Gemini lumineux animé.
- **Reflet spéculaire lumineux** glissant le long de la bordure et **animation de respiration** douce.
- **100 % click-through** et ne vole jamais le focus.
- **Invisible dans `take_screenshot`** (`WDA_EXCLUDEFROMCAPTURE`).
- **0 % CPU au repos** : s'estompe automatiquement en fondu après la fin de l'activité.
- **Se masque immédiatement** si l'arrêt d'urgence `(0, 0)` est déclenché.
- Contrôlable manuellement via `overlay_control` (`status`, `show`, `hide`, `pulse`).

## Workflow Turbo en 1 tour (1-Turn Turbo Workflow)

### 1. Audio / volume / mute / média (< 1–15 ms, zéro UI)
- Pour tout réglage de volume (global ou **par application** via `app=...`), muet, liste des sessions (`list_apps`) ou contrôle média (`play_pause`, `next_track`, `prev_track`, `stop_media`), utilise **toujours** `audio_control`.
- N'ouvre jamais les Paramètres Windows ni le mélangeur de volume à la souris pour piloter l'audio.

### 2. Listes déroulantes & Paramètres Windows en 1 étape (`ui_select`)
- Utilise `ui_select` pour ouvrir une liste déroulante / combo box et sélectionner directement l'option cible en un seul appel.
- Combine-le dans `batch_actions` avec un raccourci URI Windows (`ms-settings:...`) :
  - Exemple : `batch_actions` avec `launch_app("ms-settings:personalization-colors")` puis `ui_select(title="Paramètres", name="Choisir votre mode", option="Clair")`.

### 3. Champs texte / recherche en 1 étape (`ui_set_text`)
- Utilise `ui_set_text` (`clear=true`, `submit=true`) pour cibler un champ, effacer l'existant, écrire la valeur et valider en un seul appel atomique (compatible sans perte de focus).
- Réserve `keyboard_type` (`method="auto"` par défaut : collage sécurisé `Ctrl+V` avec sauvegarde/restauration du presse-papiers et repli Unicode par paquets / **AZERTY**) aux cas où aucun contrôle texte UIA n'est exposé.

### 4. Observation UIA ultra-compacte & réactive
- `inspect_ui` utilise `include_rect=false` par défaut pour économiser **~55 % de tokens** (n'active `include_rect=true` que si tu as réellement besoin des coordonnées exactes).
- `ui_click` et `ui_wait_for` s'appuient sur le fast-path C++ `FindFirstBuildCache` (**~8 ms**) et un polling réactif **`poll_ms=60`** : préfère-les systématiquement à des attentes fixes (`wait(2.0)`).
- L'arbre UIA revient en JSON compact **inline dans le même tour** (zéro image sur disque, zéro tour `read_file`).

### 5. Regroupement systématique (`batch_actions` + URI Windows)
- Regroupe systématiquement lancement, attente intelligente, clic, sélection et saisie dans `batch_actions` avec **`ui_after: true`** afin d'exécuter et vérifier en **1 seul tour**.
- Privilégie les **raccourcis URI Windows** dans `launch_app` plutôt que la navigation dans les menus :
  - `ms-settings:...` (ex. `ms-settings:personalization-colors`, `ms-settings:display`, `ms-settings:sound`)
  - `steam://openurl/...`
  - `ms-windows-store://search/?query=...`
- Utilise `focus_window`, `window_action`, `keyboard_hotkey` (ex. `ctrl+s`, `alt+tab`, `ctrl+l`) et `keyboard_press` pour naviguer de manière déterministe.
- Utilise `get_clipboard` / `set_clipboard` avec parcimonie pour éviter une longue saisie (jamais pour des secrets).
- Réserve `mouse_move`, `mouse_click`, `mouse_drag` et `mouse_scroll` aux interactions purement graphiques sans équivalent UIA, clavier ou fenêtre.

### 6. Fallback visuel uniquement si nécessaire (`take_screenshot`)
- N'utilise `take_screenshot` **que si** l'application n'expose pas d'éléments UIA (jeux, canvas, vidéo, contenu graphique pur) ou pour vérifier un rendu visuel.
- Préfère `take_screenshot(mode="window", title="...")` (ou `hwnd`) : capture JPEG rapide `COLORONCOLOR` avec `max_width=896`, `quality=65`, `fast=true` (~32 ms / ~48 Ko).
- Ne demande `format="png"` que pour du texte minuscule très dense. En fallback pixel, privilégie `coord_space="normalized"` (`0..1000` sur l'écran principal) ou vérifie `rect` / `screen_width` / `screen_height`.

### 7. Vérification légère après action
- Vérifie en priorité l'état via `ui_after: true`, `ui_wait_for`, `inspect_ui`, `list_windows` ou `audio_control(action="get")`.
- Ne recours à un court `wait` + `take_screenshot` que lorsqu'aucun signal UIA ou d'état n'est disponible.

### 8. Gestion de l'arrêt d'urgence (`FailsafeTriggeredError`)
- Si un outil renvoie `FailsafeTriggeredError`, **arrête immédiatement toute séquence d'actions** sans relancer d'autre outil d'entrée (souris/clavier/UIA).
- Informe clairement l'utilisateur que l'arrêt d'urgence a été déclenché parce que le curseur a atteint le coin supérieur gauche `(0, 0)` (zone `x <= 5, y <= 5`) et demande-lui comment poursuivre.
