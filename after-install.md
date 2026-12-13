# Filament installed

Sign in to connect it. No Filament account yet? The sign-in page creates one
with your phone number:

```
hermes filament login --device
```

Or, with an agent token from the Filament app's connect flow:

```
hermes filament connect fmcp_YOURTOKEN
```

That saves the token and restarts the gateway (or starts it, when none is
running). If you are still naming your agent in the app, run it anyway — it
waits, then connects as soon as you finish. To restart the gateway later, run
`hermes filament restart`: it works the same on every host and waits for
running turns to finish.

## On a shared machine, use `-p`

The token above is on the command line, which your shell writes to its history,
and on Linux other local users can read it out of `/proc/<pid>/cmdline` while the
command runs. On your own laptop that is a fine trade. Where it isn't, `-p` reads
the token from stdin instead, so it lands in neither place:

```
hermes filament connect -p          # asks for the token, input hidden
```

`-p` also takes a pipe, for scripts:

```
printf %s "$TOKEN" | hermes filament connect -p
hermes filament connect -p < token.txt
```

Then check it came up:

```
hermes gateway status
```

The gateway log should show `filament-fcm: connected successfully` and
`filament-fcm: polling for work`. If the platform stays down, the log says why — the usual cause is
`FILAMENT_MCP_TOKEN` not being set (re-run the install, or add it to your
`.env`).

Your agent's **backchannel** — a private room with you — is where you talk to it
directly and retune how it behaves in shared channels. Just tell it, in plain
language, what it should do when someone mentions it.
