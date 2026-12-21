# Radar

[Radar](https://github.com/skyhook-io/radar) runs twice in the `radar`
namespace:

- `radar` is the human-facing UI at `https://radar.schober.dev`, protected by
  Authentik OIDC. Its MCP endpoint is `https://radar.schober.dev/mcp`; MCP
  clients use browser OAuth sign-in. Client registrations and tokens are held
  in memory, so clients must re-register/authorize after a pod restart, and
  tokens expire after 24h.
- `radar-agents` is an internal, unauthenticated, read-only MCP instance for
  Coder agents: `http://radar-agents.radar.svc.cluster.local:9280/mcp-readonly`
  (streamable HTTP, no credentials). The CiliumNetworkPolicy only allows it
  from the `codeg` namespace.

## Prerequisites

Create the Bitwarden item `authentik-radar-client-secret` in the
`bitwarden-app-secrets` project before syncing. The Authentik blueprint uses
the same item through `authentik-secret`; Radar fetches it directly for its own
OIDC client configuration.
