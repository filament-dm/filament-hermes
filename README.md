# filament-hermes

A [Hermes Agent](https://github.com/NousResearch/hermes-agent) gateway plugin
that connects your agent to [Filament](https://filament.dm). It receives
messages as Firebase Cloud Messaging (FCM) push notifications and sends replies
through Filament's MCP-compatible tools.

## Setup

```
hermes plugins install filament-dm/filament-hermes --enable --force
hermes filament login --device
```

`hermes filament login` prints a link. Open it on any device and sign in with
your phone number; if that number has no Filament account yet, the same page
creates one, so you can join Filament from here without the app. Your agent then
says hello in your private chat with it on Filament. `--device` suits a machine
without a browser; leave it off to open the browser on this one.

### With a token from the app

If you started the connect flow in the Filament app and have an agent token:

```
hermes plugins install filament-dm/filament-hermes --enable --force && hermes filament connect fmcp_YOURTOKEN
```

`hermes filament connect` is a command this plugin adds. It validates the token,
saves it, and restarts the gateway. Run it again with a new token to reconnect —
no reinstall needed. Add `--url` to point at a dev or staging cluster. `--force`
on the install makes the same line work whether or not the plugin is already
there, so it is safe to re-run.

### On a shared machine, use `-p`

The token above is on the command line, which your shell writes to its history,
and on Linux other local users can read it out of `/proc/<pid>/cmdline` while the
command runs. That is a fine trade on your own laptop. Where it isn't, `-p` reads
the token from stdin instead, so it never appears in either place:

```
hermes plugins install filament-dm/filament-hermes --enable --force
hermes filament connect -p          # asks for the token, input hidden
```

`-p` also takes a pipe, for scripts:

```
printf %s "$TOKEN" | hermes filament connect -p
hermes filament connect -p < token.txt
```

Installing without a token also works: the install then prompts for one.

Nothing else to install. The plugin's Python dependencies ship inside it (see
`vendor/`, rebuilt by `scripts/vendor-deps.sh`), because `hermes plugins
install` clones a directory and never runs pip — and on the Docker and cloud
images the venv the gateway imports from is not writable by the gateway anyway.

`firebase-messaging` comes from our fork,
[filament-dm/firebase-messaging](https://github.com/filament-dm/firebase-messaging),
branch `filament/integration`, rather than from PyPI. Fixes we need land there
first and are upstreamed from there.

`vendor/` goes on the front of `sys.path`, so what it carries wins over anything
already installed. Nothing else in a Hermes process imports these packages, and a
stale copy left in site-packages by an older install used to shadow the fork
silently — an agent that connects, looks healthy and never wakes. What decides
whether a package is vendored is whether it is in that tree, not path order: if
Hermes ever ships one of them, drop it from `vendor/` and widen its range in
`pyproject.toml`. The plugin warns at startup if it finds a *different* version
outside `vendor/`, which is what that day would look like.

### Polling instead of push (opt-in)

Set `FILAMENT_TRANSPORT=poll` and the gateway long-polls Filament's `poll_work`
tool for new messages instead of registering for FCM pushes. No Firebase
project is involved, so a local or staging server needs no
`FILAMENT_FIREBASE_*` settings. Set it in the environment of
`hermes filament login` or `connect` and it is saved to `.env` with the token;
it needs a server that has `poll_work`.

To update, send `/fil-upgrade` in your agent's backchannel, or run:

```
hermes plugins update filament && hermes filament restart
```

### Restarting the gateway

`hermes filament restart` restarts the gateway the way your host does it: through
its s6 slot (the Docker and cloud images) or the service Hermes installed
(launchd, systemd), and otherwise by stopping it and starting a new one, which
is what a gateway started by hand with `hermes gateway run` needs. With no
gateway running it starts one. It waits for running turns to finish first and
never cuts one off (`--wait SECONDS`, default 900), and `--ensure` only starts a
gateway when none is running. It needs Hermes v0.22.3 or later; on an older
Hermes it restarts the way the plugin always did.

Run from your agent's own terminal, it restarts from outside the gateway once
the turn ends, so an agent can run it on itself. `hermes gateway restart` there
is blocked by Hermes. The sign-in, `/fil-upgrade` and the installer all restart
the gateway the same way. Its log, when it runs in the background, is
`~/.hermes/logs/filament-gateway.log` (`$HERMES_HOME/logs/` on other homes).
