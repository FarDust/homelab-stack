# Android signing key custody policy

The Trust Agent checks for an existing Android signing key and verifies the record
after creation. Its general service path permits writes. Android signing needs
readback with a narrower write contract.

Give the Trust Agent create and read on
`secret/data/services/android-signing/*`. The more specific OpenBao path takes
precedence over the broader service path in this policy. Create uses KV v2
check-and-set with an expected version of zero. The builder uses a separate
read-only binding for its exact application path.

A grant on the broader service path would expose unrelated keys. Reusing the
general write policy would omit readback and permit replacement. Keep both
existing unrelated grants and per-application builder bindings intact.

The rollout must reconcile the source with the active policy before replacing
it. Other policies with an identical matching path can add capabilities. Verify
the complete effective capability set using the real Trust Agent identity
and a synthetic path. Verify the existing PostgreSQL control and the builder's
own-path access. Record the previous policy before applying the reviewed change
so the operator can restore it.

The policy regression lives in
[`tests/test_openbao_policy.py`](https://github.com/FarDust/homelab-stack/blob/main/tests/test_openbao_policy.py). Exercise
create and read, denied update and delete, and exact-path builder readback
against a disposable OpenBao instance.
