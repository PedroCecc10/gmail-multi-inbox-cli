# gmail-multi-inbox-cli

A small command-line tool that searches and reads several Gmail inboxes at once, using Gmail's own search syntax. It can also save a draft reply inside a thread. It has no send command, on purpose: drafts wait in Gmail until a person reviews and sends them.

## Why

I read three mailboxes every day: my own, a shared team address and a support address. Switching accounts in the browser is slow, and an AI assistant in the terminal could only see one of them. This tool gives one command line over all of them, with read-only access by default and drafts only where I allow it.

## How it works

```mermaid
flowchart TD
    A["mail --inbox all search 'from:billing newer_than:7d'"] --> B[Look up the signed-in inboxes]
    B --> C[Load each inbox's token from the config folder]
    C --> D{Access token expired?}
    D -- yes --> E[Refresh it with the stored refresh token]
    D -- no --> F[Call the Gmail API for each inbox]
    E --> F
    F --> G[Merge the threads, newest first, tagged with their inbox]
    G --> H[Print text or JSON]
    H --> I["mail --inbox work read THREAD_ID"]
    I --> J{Draft a reply?}
    J -- yes --> K{Inbox signed in with --drafts?}
    K -- no --> L[Refuse: the inbox is read-only]
    K -- yes --> M[Build a threaded reply and save it as a Gmail draft]
    M --> N[A person reviews and sends it in Gmail]
```

- Each inbox signs in once through your own Google OAuth app (a "Desktop app" client), in the browser, with PKCE and a one-time redirect to `127.0.0.1`.
- Every inbox gets the `gmail.readonly` scope. An inbox signed in with `--drafts` also gets `gmail.compose`, which is needed to save drafts. Google has no drafts-only scope, and `compose` would also allow sending, so the tool simply has no send command.
- Tokens and the client file are stored in `~/.config/gmail-multi-inbox/` (or `$MAIL_CLI_HOME`), with mode 600, outside the repository. The code holds no address and no secret: each inbox learns its address from the sign-in.
- A sign-in is refused if you pick an account that is already used by another inbox name, or that does not match `--address`.

## Set up

You need Python 3.9 or newer. There is nothing to install: it uses only the standard library.

1. In Google Cloud, create a project and enable the Gmail API.
2. Under "Google Auth Platform", configure the consent screen. For your own accounts, Internal (Workspace) or a test app with yourself as a test user both work.
3. Create an OAuth client of type **Desktop app** and download its JSON file.
4. Store it:

   ```bash
   ./mail setup ~/Downloads/client_secret_XXXX.json
   ```

   A mailbox that cannot use that app (for example a personal Gmail next to Workspace accounts) can get a client of its own: `./mail setup FILE --for personal`.
5. Sign each inbox in. The browser opens; pick the account and click Allow.

   ```bash
   ./mail login work --drafts      # read + save drafts
   ./mail login personal           # read-only
   ./mail login shared --address shared@example.com
   ./mail inboxes
   ```

## Use it

```bash
./mail --inbox all search "from:billing newer_than:7d"
./mail --inbox work list --unread
./mail --inbox shared list --label SENT --max 10
./mail --inbox work read THREAD_ID
./mail --inbox work read THREAD_ID --last 1
./mail --inbox work draft reply THREAD_ID --body-file reply.txt
./mail --inbox work draft reply THREAD_ID --all --dry-run --body "Thanks, both."
./mail --inbox work draft list
./mail logout personal
```

Sample output, from invented mail:

```text
* 2026-05-30 20:26  [work] t-w1  Mira Okafor <mira@example.com>
      Quarterly report (3)
      Any comments on section 2?
  2026-05-29 20:26  [personal] t-p1  Mira Okafor <mira@example.com>
      Saturday run
      Meet at the park at 8?

2 thread(s). * = unread. Open one with:  mail --inbox NAME read THREAD_ID
```

- `--inbox` can go before or after the command. `all` covers every signed-in inbox.
- `search`, `list`, `read` and `inboxes` take `--json`.
- `read` converts HTML mail to text and keeps link targets. Long bodies are cut at 20,000 characters unless you add `--full`.
- `draft reply` answers the latest message from the other side, honours Reply-To, sets `Re:` and the threading headers, and quotes the original. `--all` puts the other recipients in Cc. Gmail does not add your signature to drafts made through the API.

## Tests

The tests run offline against an in-memory fake of the Gmail API (`tests/fake_gmail.py`). The fake fails the test on any endpoint the CLI should not call, such as `messages/send`.

```bash
python3 -m unittest discover -s tests -v
```

## Code layout

| File | What it does |
|---|---|
| `mail` | Shell launcher: runs `mailcli.py` with the `python3` on your PATH. |
| `mailcli.py` | Command line: argument parsing and the commands (search, list, read, draft, inboxes, setup, login, logout). |
| `gmail_api.py` | Config folder, OAuth sign-in and token refresh, and a small Gmail REST client. |
| `messages.py` | Parses Gmail message resources into text, and builds reply drafts. No network calls. |
| `tests/fake_gmail.py` | In-memory Gmail API with invented sample mail. |
| `tests/test_mailcli.py` | Unit tests for the commands, the reply builder and the local files. |

## Limits

- Attachments are listed, not downloaded.
- It does not label, archive or delete mail.
- A Google app left in "Testing" mode expires its sign-ins after 7 days; run `mail login NAME` again.

## License

MIT. See [LICENSE](LICENSE).
