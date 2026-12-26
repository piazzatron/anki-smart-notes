Read @README.md and @ARCHITECTURE.md before working here: they cover what the add-on is, how to build, check and test it, the supported Anki versions and how the code fits together. The top-level `specs/` describe behavior in depth (start with `note-generation.md` and `web-ui-architecture.md`). In the monorepo, run checks and tests with `cli/sn check plugin` and `cli/sn test plugin`.

# Logging Levels
- Prefer `info` for lifecycle and support-diagnostic events that help debug real user sessions: startup, shutdown, migrations, retries, auth flow milestones, feature flag refreshes, profile/config transitions, and external-service request outcomes.
- Use `debug` for sensitive data, verbose payloads, prompt/model contents, provider response bodies, API request arguments, stack traces, UI state churn, per-keystroke updates, per-field processing details, and any log that can fire extremely frequently during normal interaction.
- When promoting a log from `debug` to `info`, check whether the message exposes user content, tokens, identifiers, or noisy internals. Prefer redacted summaries at `info` and keep full details at `debug` only when useful.

# Anki Version Compatibility

- Anki's Python API changes between releases (25.09 replaced `SearchNode.Field.is_re` with `mode`; hooks like `addon_manager_will_install_addon` only exist from 2.1.65). Code that touches Anki APIs must work across the whole supported range (see the README): prefer APIs that exist in every version, and guard the ones that don't.
- The maintainer runs Anki 26.09.3. When Anki releases, bump the newest-Anki pin in `requirements-newest.txt` (the README's "Supported Anki versions" says what runs against it).

# Creating New Files
- Every new file starts with the GPL license header: copy lines 1–18 of [`__init__.py`](__init__.py).

# The store
- A one-time flag, a dismissal, a "seen" marker or any other state the add-on keeps for itself goes in the `store` table (`src/services/store_service.py`), per profile, not in `config.json`: declare a typed `StoreKey` there with its fallback and use `get_value` / `set_value`. Config is only for settings, and nobody edits it by hand, so no new key goes there.
- The web app writes the same store (`web/src/services/stored.ts`). A key both sides use is declared in both, with the same name and fallback. Never rename a key or change its shape: a new meaning gets a new key, and a missing key means the fallback.
- What has to work before a profile is open, or the same in every profile, can't go in the store.

# Windows
- Web windows open through `web_app.open_window(surface, params)` and close through `app_windows`. The web build says which surfaces have a window and how each is shaped (`catalog/windows.json`): don't add a size, a title, a per-window open or close function, or a per-window command or event here.
