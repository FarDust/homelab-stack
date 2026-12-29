# Rollback only: moves the store from the static-key seal back to Shamir shares; see docs/adr/openbao_auto_unseal_adr.md
storage "file" {
  path = "/openbao/data"
}

listener "tcp" {
  address     = "0.0.0.0:8200"
  tls_disable = 1
}

seal "static" {
  current_key_id = "openbao-seal-1"
  current_key    = "file:///run/secrets/openbao_static_seal_key"
  disabled       = "true"
}

ui = true
