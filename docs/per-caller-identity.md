# Per-caller identity

The connector's default deployment has **one process identity**: one Content
Server credential, and in mirror mode one mirrored principal, for every session
the process serves. That is the right trust model for stdio, where the client
that launched the process is the only caller. It is not a trust model for a
listener several callers can reach, and until now the only answer for that case
was "put authenticated isolation in front of it".

`CSM_PER_CALLER_IDENTITY=true` adds the other answer. The caller hands the
connector **its own Content Server ticket**, on every request, and every upstream
call made while handling that request uses it. Content Server then authorizes as
the caller: the ACLs applied are the caller's, search rows are the caller's, and
the connector holds no standing credential of its own for that call.

It is off by default. Nothing changes for an existing deployment until it is
turned on.

## What a deployer has to change

1. **Set `CSM_PER_CALLER_IDENTITY=true` and `CSM_AUTH_MODE=ticket`.** Per-caller
   identity only makes sense with a ticket, because a ticket is what a caller can
   supply per request. `basic`, `bearer` and `otds_ticket` log in as a process
   account and are refused with this mode.
2. **Drop `CSM_USERNAME` / `CSM_PASSWORD` from the process environment if you
   can.** They are not used for upstream calls in this mode. Leaving them set does
   nothing harmful - they are never sent - but an operator reading the config
   should not believe there is a process credential in play.
3. **Keep `CSM_PERMISSION_MODE=passthrough`.** Mirror mode is refused with
   per-caller identity (see below).
4. **Make sure every client sends the header.** The ticket travels in the header
   named by `CSM_TICKET_HEADER` (default `OTCSTicket`) on each MCP request. A
   client that does not send it gets `caller_identity_required` for every tool
   that talks to Content Server, and nothing falls back to the process account.
5. **Put the ticket in front of the connector, not in the model's context.** The
   header belongs to the client or the gateway that holds the caller's session;
   it is not a tool argument, so an agent cannot choose whose identity it uses.
6. **A shared HTTP binding is then allowed.** With per-caller identity on, the CLI
   no longer refuses a non-loopback `--host`, because there is no shared identity
   left to hand out. It logs, once at startup, that each request must carry a
   ticket. `--allow-shared` is still there for the single-identity mode it was
   written for.

## What does not change

* **Mirror mode still needs one identity.** A mirror evaluates the ACLs of a named
  identity locally; per-caller identity authorizes as whoever is calling. Mixing
  them would gate on one identity while the upstream call acted as another, so
  `Settings.validate` refuses the combination.
* **The mirror is still per deployment.** `cs_local_search` and `cs_changes`
  answer from a mirror synced by the process identity (or the configured identity
  in mirror mode). Per-caller identity changes who the *live* calls act as; it
  does not give each caller a private mirror. Treat local answers as the shared,
  lagging snapshot they are, and use the live tools where the caller's own access
  matters.
* **No refresh.** An expired or invalid caller ticket produces a 401 and the call
  fails. The connector does not re-authenticate: it has no credential for that
  caller and will not borrow one.
* **No session memory of the ticket.** The ticket is read from each request's
  headers and reset when the request ends, so two concurrent callers cannot see
  each other's credential and a request that forgets the header is refused rather
  than inheriting the previous one.

## What the operator still owns

Per-caller identity moves authorization to Content Server, which is where it
belongs, but it is not multi-tenancy by itself:

* the ticket header has to be set by something the connector trusts (a gateway
  that authenticates the caller first, or the client itself);
* anyone who can reach the listener and knows a valid ticket can use it, exactly
  as they could use it against Content Server directly;
* TLS termination, header stripping at the edge, and rate limiting stay the
  deployment's job.

What the connector guarantees is narrower and worth stating exactly: for a
request that carries a ticket, every upstream call made while handling that
request carries that ticket and nothing else.
