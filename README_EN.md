# Fanqie Novel Personal Reader

[中文](README.md)

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.8%2B-blue?logo=python" alt="Python Version" />
  <img src="https://img.shields.io/badge/Stdlib-Only-green" alt="No third-party dependencies" />
  <img src="https://img.shields.io/badge/License-MIT-orange" alt="License" />
</p>

A self-hosted web reader for Fanqie Novel: scan a QR code with your own Fanqie account, read novels in the browser, view paragraph comments, and sync reading progress. Qidian-style interface.

> **Live demo**: [https://read.aurorlab.com/](https://read.aurorlab.com/) — open and use right away, no deployment, no sign-up. Click "登录" (Login) at the top right and scan with your Fanqie app to sync your own bookshelf, reading progress, and post paragraph comments. Without logging in you can still search, view book details, read chapters, and read comments.

---

## Features

- **Search / book details / contents / chapter text** — via Fanqie's official app content API (AES-decrypted), full text.
- **Paragraph comments** — browse comments by paragraph; post comments and replies, like others'.
- **Book reviews / ratings** — shown on the book detail page.
- **Bookshelf** — local shelf plus account shelf (synced from Fanqie after QR login).
- **Two-way progress sync** — reading progress syncs between the web reader and the phone app (down to the paragraph).
- **Reader** — Qidian-style UI with switchable themes, fonts, font sizes, column width and line spacing; paged and scrolling modes, keyboard chapter navigation, paragraph-comment bubbles.
- **Login** — browse without logging in (search, book details, chapters, comments all work); after QR login you can sync your account bookshelf and progress, and post paragraph comments.

## Quick Start

```bash
# Requires Python 3.8+, no third-party dependencies (standard library only)
python3 app.py
# Listens on 127.0.0.1:8091 by default; open http://127.0.0.1:8091/ in your browser
```

On first run it registers a device identity (saved to `device.json`); then scan the QR code on the page to log in. The login session is saved to `session.json` (local only, mode 600) — do not share it.

For production, put it behind a reverse proxy (Caddy / Nginx) with an extra auth layer (e.g. Authelia); do not expose it directly to the internet.

Environment variables:

| Variable | Default | Description |
| --- | --- | --- |
| `FQ_PORT` | `8091` | Listen port |
| `FQ_HOST` | `127.0.0.1` | Listen address |
| `FQ_BASE_DIR` | Code directory | Data directory (where login state, shelf and other JSON files live) |
| `FQ_MULTI_USER` | (empty = single user) | Set to `1` to enable multi-user public hosting: each visitor is distinguished by a browser cookie and logs in with their own Fanqie account; shelf and progress are stored under `users/<uid>/` and isolated per visitor. Without it, this is a single-user personal site. |

## Public Hosting (Multi-User)

To let others open your URL and use it without deploying it themselves: set `FQ_MULTI_USER=1` and start it (also set `FQ_BASE_DIR` to put data in a separate directory, and use another port such as `FQ_PORT=8092`). Do not add single-user auth behind the reverse proxy — each visitor gets a browser cookie on first visit and logs in by scanning with their own Fanqie account. Each user's data is isolated; logging out only clears their own login state.

## Files

| File | Description |
| --- | --- |
| `app.py` | Web service (stdlib `http.server`, threaded), serves pages and `/api/*` endpoints |
| `fanqie.py` | Backend layer: search, book details, contents, chapters, paragraph comments, shelf, progress sync |
| `fq_sign_reference.py` | Signing and device registration (ported from the public fanqie.koplugin project) |
| `fq_content_reference.py` | App content API (implemented per the public hesan1232/fanqie.koplugin protocol) |
| `font_decrypt_reference.py` | SSR page font decryption (referencing fanqie-novel-vscode's font.ts) |
| `static/` | Frontend pages and styles (`index.html` shelf, `book.html` book details, `read.html` reader) |

Files generated at runtime (already in `.gitignore`, do not commit): `device.json`, `fq_device.json`, `session.json`, `shelf.json`, `opened.json`, `v1key.json`, `diag.log`, `avatar-cache/`, `cover-cache/`.

## Disclaimer

- This project is for personal learning and use only. Do not batch-scrape, and do not share login state or device identity files such as `session.json` and `device.json` with others or commit them to a repo.
- Content comes from Fanqie Novel's official APIs; read with your own Fanqie account after logging in, and follow Fanqie's terms of service and copyright rules.
- The APIs are reverse-engineered; Fanqie may change them at any time, in which case this project needs a matching update.

## License

MIT
