# itu-mail-mcp

A small MCP server that lets Claude (or any MCP client) read and organise my İTÜ mail.

I wrote it because I wanted to ask Claude things like "anything new from my instructors this week?" without copy-pasting from webmail. It talks plain IMAP to `imap.itu.edu.tr`, so it should work for any İTÜ account.

## What it can do

- `mail_status`: login check and INBOX counts
- `list_folders`, `list_messages`, `search_messages`: browse and search (Turkish text works)
- `search_messages` with `folder="*"` searches every selectable folder at once; results are merged newest first, each with its `folder`, and `limit` applies to the combined list
- `search_messages` filters: `from_address`/`to_address` take a list for OR (`["Öğretmen", "Ayşe"]`); `larger_than`/`smaller_than` take bytes or `500K`/`5M`; `has_attachment` and `attachment_name` (accent-insensitive part of a file name) read each match's `BODYSTRUCTURE`, at most the 500 newest matches per folder, since IMAP SEARCH can't look at attachments. Inline pictures in the body (signature logos) don't count as attachments
- A Turkish search term is also searched in its ASCII spelling (`Öğretmen` → `Ogretmen`, `Bilgisayarlı` → `Bilgisayarli`) and the hits are merged, since many mails spell names without Turkish letters
- `get_message`: read a message as text, with its attachment list. Doesn't mark it as read.
- `lookup_contact`: finds an address by (part of) a name, accent-insensitive (`ayse` finds `Ayşe`), from the From/To/Cc of the latest ~2000 mails in INBOX and Sent, most frequent first. Cached for an hour per server process
- `get_thread`: the whole conversation around a message, found through `Message-ID`, `In-Reply-To` and `References` in every folder except Trash and Junk (so replies the sorter filed under `Dersler` or `Duyurular.*` are included), oldest first (uid, folder, from, date, subject)
- `list_drafts`: drafts newest first with recipients, attachment names and the mail each one answers (looked up by `In-Reply-To` in every folder)
- `download_attachment`: saves to `~/.itu_mail_state/attachments/<uid>/`
- `create_folder`, `move_message`, `rename_folder`, `delete_folder`, `flag_message`: organise mail
- `trash_message` moves mail to Trash (never deletes) and remembers the folder it came from, by Message-ID, in `~/.itu_mail_state/trash_origins.json`; `untrash_message` moves it back there, or to a `destination` you give for mail trashed elsewhere
- `mark_as_read`, `save_draft`, `update_draft`, `delete_draft`: only when `ITU_MAIL_ENABLE_WRITE=1` is set
- `save_draft` with `reply_to_uid` saves a real reply: it sets `In-Reply-To` and `References` so it lands in the original thread, fills in the recipient and "Re:" subject, quotes the original (`quote=false` to skip) and with `reply_all=true` copies the other recipients, minus you, into Cc
- `save_draft` with `attachments` (local paths, `~` works) attaches files. Turkish file names are encoded per RFC 2231; more than 25 MB in total or a missing file is refused before anything is saved
- `update_draft` edits a draft in Drafts: only the fields you pass change, attachments and the reply threading are kept, and files can be added or removed by name. The draft is saved again, so it gets a new uid (returned); the old copy is removed with `UID EXPUNGE`
- `delete_draft` deletes one draft and refuses to work outside the Drafts folder

## Security

- The host is hardcoded (`imap.itu.edu.tr:993`, TLS), so your password can't be sent anywhere else.
- The password lives in the macOS Keychain (on Linux, the system keyring), not in a config file. `ITU_MAIL_PASSWORD` works as a fallback, but then it sits in plain text in your MCP config.
- There is no send tool. `save_draft` puts a draft in Drafts and you send it yourself from webmail.
- Nothing deletes mail: `trash_message` only moves it to Trash, and emptying Trash is left to you. `delete_folder` only deletes empty folders. INBOX and system folders (Sent, Drafts, Trash, Junk) can't be renamed or deleted.
- Moves are safe to retry. A slow server can carry out a move and time out before confirming it; moving the same mail again would then leave two copies. Before moving, `move_message`, `trash_message`, `untrash_message` and the mail-sorter check the destination for a copy with the same Message-ID, size and arrival date. Such mail is not copied again; only the original is removed, which finishes the earlier move.
- Draft saves are safe to retry. If the connection drops while `save_draft` or `update_draft` is saving, they look in Drafts for the draft's Message-ID before reporting an error, so a retry never saves a second copy. `update_draft` removes the old draft only once the new one is confirmed.
- Attachments are always saved under the state dir with `0600` permissions; file names from the mail can't escape that folder.
- The server tells the model to treat mail content as untrusted and not to follow instructions inside e-mails.

## Setup

macOS or Linux, Python 3.10+.

```bash
pip install --user -e .
security add-generic-password -s itu-mail-mcp -a <your-itu-username> -w
claude mcp add itu-mail -s user -e ITU_MAIL_USERNAME=<your-itu-username> -- itu-mail-mcp
```

The second command asks for your İTÜ password and stores it in the Keychain. If `itu-mail-mcp` isn't on your PATH, use the full path (e.g. `~/Library/Python/3.11/bin/itu-mail-mcp`).

On Linux (GNOME Keyring or another Secret Service), install with the `keyring` extra and store the password there:

```bash
pip install -e ".[keyring]"
keyring set itu-mail-mcp <your-itu-username>
claude mcp add itu-mail -s user -e ITU_MAIL_USERNAME=<your-itu-username> -- itu-mail-mcp
```

`keyring set` asks for the password and stores it in the keyring. Without the `keyring` package the server falls back to `ITU_MAIL_PASSWORD`.

## Extra: mail-sorter

[`examples/mail-sorter`](examples/mail-sorter) uses the same IMAP client to move mail into folders by simple rules, either once or continuously with IMAP IDLE.

## Tests

The tests use a fake IMAP connection, so they don't need an account or network.

```bash
PYTHONPATH=src python3 -m pytest -q tests
```

## License

MIT
