# Code router for Claude Desktop

Claude Desktop's Code workers send each model request to a small program on this machine (the **router**). The
router sends the request out under the first account in a ranked list that still has quota left for it. The app
itself, Chat, the Usage page and artifacts stay on the account Desktop is signed in as.

It comes with a **quota pill** inside Desktop's window, and a **stable-update checker** for Desktop itself.

## What this is, and what it is not

This is a quota **switch** for one person's own accounts. Every request it touches is a real turn a human
started in Claude Desktop, on accounts that belong to them or that they are allowed to use. It changes only
which of those accounts sends the turn, so a household with two subscriptions can use both of what they
already pay for instead of hitting one limit while the other sits idle.

It is not, and is not meant to become, any of these:

- **Not a scraper or a volume tool.** It does not generate requests, run jobs, crawl, or automate anything. It
  only carries turns that Desktop already started, one per human turn. No account here is ever used more than
  it would be by typing in Desktop directly.
- **Not account sharing or resale.** Nothing here lends an account to another person, and there is no way to
  point it at an account that is not signed in on your own machine. If you are not entitled to use an
  account's quota, you are not entitled to route it either.
- **Not an Anthropic product, and not affiliated with Anthropic.** It works by reading the sign-ins Desktop
  already stores on your machine and by sending requests as those accounts. Check that using it this way fits
  the terms you accepted for your own accounts.

If what you want is more capacity through automation, this repo will not help you, by design.

## What it does

- **Ranked routing.** Requests go to the first account with room in every limit the request needs. An account
  at its cap is skipped; nothing is ever sent to an account on paid usage credit.
- **Remote Control keeps working.** With routing on, a session keeps Anthropic's own address and only its model
  requests are diverted through a local proxy. Using a Code session from the phone works as before.
- **Quota pill.** A small capsule inside Desktop's window showing which account is serving and how much it has
  left. Click it for each account's limits and free resets. Shows only while Desktop is the front window.
- **Update checker.** Checks Claude Desktop's stable feed every 30 minutes and tests a new version offline before
  anything is installed. Installation is currently **held**: see "Desktop updates" below.

## Requirements

- Linux, amd64, Debian or Ubuntu, with Claude Desktop installed from Anthropic's apt repository (the `.deb`).
- An X11 session (the pill follows Desktop's window through X11; it does not show on Wayland).
- Python 3.10 or newer with PyGObject (GTK 3), `cryptography` and `secretstorage`.
- For the update checker: `bubblewrap`, `xvfb`, `xdotool`.
- Two or more Claude accounts, each with a Code session on this machine. One of them is the account Desktop is
  signed in as.

## Install

Nothing here is packaged yet: it is a folder and one small command script. In a terminal:

```sh
git clone <this repository> ~/.local/share/claude-code-router
```

Then create `~/.local/bin/code-router` as a two-line script rather than a symlink, because the router has to
start with an isolated Python:

```sh
cat > ~/.local/bin/code-router <<'EOF'
#!/bin/sh
# Code account router for Claude Desktop's Code workers. Help: code-router help
exec /usr/bin/python3 -I "$HOME/.local/share/claude-code-router/run.py" "$@"
EOF
chmod +x ~/.local/bin/code-router
```

Then tell the router about the accounts. For each one you need its long-lived Code token and its account and
organization ids. The token is minted by `claude setup-token` while signed in as that account.

```sh
code-router add first@example.com  --token-file /path/to/token --account-uuid <uuid> --organization-uuid <uuid>
code-router add second@example.com --token-file /path/to/token --account-uuid <uuid> --organization-uuid <uuid> --caps weekly=50
```

The order of `add` is the ranking. Tokens are copied to `~/.config/claude-code-router/accounts/` and never
appear in the settings file. Start Desktop once so it downloads its Code worker, then put the launcher in place:

```sh
code-router install        # replaces the worker program with the launcher (original kept as claude.real)
code-router doctor --check # router, proxy, launcher, every credential, pill
```

If `doctor` ends with `result: all good`, routing is on. The pill's usage numbers and its reset button need
each account's Desktop sign-in on this machine; without one, the pill falls back to what the router has seen.

## Everyday use

Nothing to do. The router and the pill start with Desktop, and the pill puts the launcher back within 30
seconds if a Desktop update replaces the worker program.

The pill is the white capsule at the top right of Desktop's window. Drag it anywhere inside that window; it
remembers where. Click it to open one account at a time (switch with the buttons at the top): "Plan usage",
one block per limit, then "Free resets", one line per limit with a "Reset for free" button where the service
offers one. The last line shows the route each model family takes.

## Commands

    code-router status                 every account: 5-hour, Weekly, Fable: used, cap, left before the router moves on, reset time
    code-router set EMAIL weekly 50     change a cap (5h | weekly | fable; applies from the next request)
    code-router list                   the ranked accounts
    code-router doctor [--check]       router, proxy, launcher, workers, credentials, pill (--check: one free token count per account)
    code-router log                    the last requests: model, account, status (no content)
    code-router add | remove           accounts (see Install)
    code-router seed EMAIL weekly 100 1797044400   note a quota reading nothing else has reported yet
    code-router stop | restart         the router (workers answer "could not reach the model service" until it is back)
    code-router install                put the launcher back for every Desktop profile
    code-router pill [start|stop]      the quota pill;  code-router pill --demo shows it with made-up numbers
    code-router rotate-key             a new access key; workers already running keep the old one until Desktop restarts
    code-router drop-old-key           stop accepting the key from before the last rotation (restarts the router)
    code-router update [status|check|retry|target|off]
                                       the Desktop update checker (see below)

## How a request is placed

1. It needs the 5-hour and the weekly window; a Fable request also needs the Fable window.
2. Accounts are tried in list order. An account is passed over when a needed window is at or over its cap, was
   refused, the account is visibly on usage credit, or its credential was refused in the last 10 minutes.
3. What is used comes from two places: the headers of every reply, and the usage report Desktop itself reads
   (the pill fetches it every 4 minutes per account and writes it into the same state). No extra model requests
   are made for this.
4. Nothing is sent to an account once it is at its cap, even if it could pay with credit.
5. If no account can take the request, the pane shows the ordinary "You've hit your limit · resets <time>".
6. A token count costs nothing and is never held back. A refusal from the service moves the same request on to
   the next account before anything reaches the pane.

Each request carries the chosen account's token and account id. The request content is never logged.

Artifacts: the worker reaches the artifact service at its fixed address with Desktop's own sign-in, not through
the router, so artifacts land on Desktop's account whichever account served the model.

## Desktop updates

Claude Desktop updates can replace the Code worker program or change something the router relies on. The
update checker runs every 30 minutes and, for a new version in Anthropic's **stable** feed:

1. checks that everything the router relies on is working right now (the same checks as `doctor --check`);
2. verifies the package against Anthropic's signed feed;
3. unpacks it and starts it offline, in a sandbox, with a blank profile;
4. checks that the strings the router depends on are still in the app, that the new Code worker still treats
   Anthropic's own address as first-party (which Remote Control needs), and that it still sends its requests
   through the local proxy;
5. has that worker answer one real turn through the router.

Every check must pass. A failing one holds the update and tells you with a desktop notification.

**Installation is held.** The checker does not install anything yet. A version that passes every offline check
can still fail once it opens your real profile, and the checker cannot yet test that without touching your
live setup. Until that gap is closed, `update` only checks and reports:

    code-router update            one check now
    code-router update status     where things stand
    code-router update check      every offline check for the current candidate, one by one
    code-router update target 18.19841.1    pin an exact version, or "stable" for the newest in the stable feed

## Where things are

- Program: `~/.local/share/claude-code-router/`
- Command: `~/.local/bin/code-router`
- Settings: `~/.config/claude-code-router/config.json` (ranked accounts, caps, port, `pill_scale`).
  Tokens are not in it; each account points to its own private token file.
- Beside the settings: `state.json` (what is known about each quota), `requests.jsonl`, `router.log`,
  `pill.json` (pill position), `access-key` (lets only the launcher's workers use the router), `updater.json`.
- Launcher: `~/.config/Claude/claude-code/<version>/<hash>/claude` (a small script; the original program is
  `claude.real` beside it, the same file under a second name).
- Router: `http://127.0.0.1:38767`, proxy: `http://127.0.0.1:38768` (this machine only).
- Tests: `cd ~/.local/share/claude-code-router && python3 -I tests/test_router.py && python3 -I tests/test_updater.py`

## Off, or back to plain

- Routing off, launcher kept: write `A` to `~/.config/claude-code-account-router/setting`, then restart Claude
  Desktop. This is the off switch: the pill then leaves the launcher alone and a new worker uses Desktop's own
  account. Delete the file to switch routing back on.
- Pill off: `code-router pill stop`. Router off: `code-router stop`. In router mode the next worker Desktop
  starts brings both back, so use the setting above to keep routing off.
- Everything off: the setting above, then `code-router pill stop`, `code-router stop`, then in the profile's
  worker folder delete the `claude` script and rename `claude.real` to `claude`.
- A credential that stops working: mint a new token for that account, then `code-router add` it again with the
  same email and ids.

## Known limits

- An account whose quota nothing has reported yet is tried; its reply then tells the truth and the router moves
  on. With a stored Desktop sign-in this lasts at most until the pill's next report.
- A token minted with `claude setup-token` is long-lived. `code-router doctor --check` says whether it still works.
- The usage report of an account needs that account's Desktop sign-in on this machine. Without it, the pill and
  the router fall back to what the router saw in that account's replies.
- Artifacts made while another account was serving belong to that account and are not shared automatically.
- Helper calls that name the model "JuniorTaskDoer" get a 404 from the service with or without the router.
- **"Reset for free" may be declined by the service.** The pill redeems a reset the same way Desktop's Usage
  page does, but the service can refuse a reset that does not come from Desktop itself. It then answers
  "ineligible" and the pill says so and withdraws the button for that account; the reset is not used. In that
  case use Desktop's own Settings → Usage page while signed in as that account.
- The update checker cannot yet install; see "Desktop updates".

## Privacy and what it touches

Everything here runs on your machine and talks only to Anthropic's own services, as your own accounts. There is
no telemetry and no other destination. If you want to check that yourself: every outbound connection in the
code goes to `api.anthropic.com`, `claude.ai` or `downloads.claude.ai`, and the router's own two sockets bind to
`127.0.0.1` only.

What it reads and keeps, so nothing is a surprise:

- **Your accounts' tokens.** Each account's Code token is copied into `~/.config/claude-code-router/accounts/`
  (owner-readable only) and used to send that account's turns. It is never printed, logged or written anywhere
  else.
- **Desktop's own sign-in.** The quota pill reads each account's usage the way Desktop's Usage page does: it
  opens that account's Desktop profile cookie store, in memory, using the encryption key Desktop keeps in your
  login keyring. Nothing from it is written, shown or sent anywhere but claude.ai. If you are not comfortable
  with that, do not use the pill; the router itself does not need it.
- **The text of your turns is never stored here.** The router passes each request through and records only the
  model, the account and the status.
- **One small replacement in Desktop's folder.** `code-router install` swaps Desktop's Code worker program for
  a launcher script and keeps the original beside it as `claude.real`. Delete the script and rename the
  original back and Desktop is exactly as it was.
- **One optional privilege, currently disabled.** The update checker ships a root helper limited to installing
  a signed Claude Desktop package from Anthropic's feed, and nothing else. It is not installed, and the checker
  refuses to install it, until the checker's own installation path is proven.

## License and status

Shared as-is, for personal use, in the hope that it is useful. It is a hobby project with no support and no
warranty; it depends on details of Claude Desktop that Anthropic can change in any release. It has been used on
one machine, on Ubuntu 22.04 with an X11 session, and is untested elsewhere.
