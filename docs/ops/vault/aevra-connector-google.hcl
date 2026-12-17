# DRAFT policy for the Aevra Google connector (ADR-213 section 15, P8 step 8.3a).
# Not applied automatically. The owner reviews it and applies it with:
#   vault policy write aevra-connector-google docs/ops/vault/aevra-connector-google.hcl
# Scope: one KV v2 record per owner at secret/aevra/connector/google/<owner_uuid>.
# The app writes its own record after the "Ket noi Google" OAuth callback, so the data path
# allows create/update/read; metadata allows read (status) and delete (disconnect) only.
# No list, no other mount, no sys/*, no auth method management.

path "secret/data/aevra/connector/google/*" {
  capabilities = ["create", "update", "read"]
}

path "secret/metadata/aevra/connector/google/*" {
  capabilities = ["read", "delete"]
}

path "auth/token/lookup-self" {
  capabilities = ["read"]
}

path "auth/token/renew-self" {
  capabilities = ["update"]
}

path "auth/token/revoke-self" {
  capabilities = ["update"]
}
