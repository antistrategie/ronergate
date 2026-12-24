# Northland cog

Guild-restricted to `OWNER_GUILD_ID` (Antistratégie). Links Discord accounts
1-to-1 with Steam ID64s and adds them to the Northland lobby allowlist over its
scoped `/api/v1/` HTTP API. Self-serve sign-up is trust-based for the closed
test: confirmation records the member's stated Steam ID rather than proving
Steam account ownership via OpenID.

## Commands

- `/northland join <steam>` · Accepts a 17-digit ASCII Steam ID64, a
  `steamcommunity.com/profiles/...` URL, or a `steamcommunity.com/id/...` URL.
  Resolves the profile name when Steam's public XML feed responds, asks the
  caller to confirm, reserves the link in SQLite, then adds the ID via
  `POST /api/v1/allowlist`. Refuses self-swapping to a different Steam ID. If
  the lobby times out, the reservation stays pending so retrying the same ID or
  running `/northlandadmin sync` reconciles it safely.
- `/northland whoami` · Shows the Steam ID linked (or pending) for the caller.
- `/northland status` · Shows live lobby population, active battles, regions,
  and maintenance state via `GET /api/v1/status`.
- `/northlandadmin set <user> <steam>` · Owner-only override to fix typos or
  reassign a user's Steam ID.
- `/northlandadmin unlink <user>` · Owner-only removal from ROnergate's DB.
- `/northlandadmin sync` · Owner-only batch re-sync of all stored Steam IDs
  (handy after a pre-1.0 lobby database reset or to confirm pending rows).
- `/northlandadmin list [page]` · Owner-only paginated list of linked testers.

## Environment variables

- `OWNER_GUILD_ID` · Required guild ID where Northland commands register.
- `NORTHLAND_API_URL` · Base URL of the lobby (`https://`, for example
  `https://play.northland.gg`, with plain `http://` accepted on loopback only).
- `NORTHLAND_API_TOKEN` · Scoped bearer token (`allowlist:add`, `status:read`).
- `NORTHLAND_LOG_CHANNEL_ID` · Optional channel ID for silent audit lines.
