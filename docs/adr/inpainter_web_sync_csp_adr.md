# Inpainter Web sync connection policy

## Context

The Web 0.12.1 bundle already calls the Inpainter Data API when the per-user sync flag is active. NGINX's packaged policy omits that API from `connect-src`. A browser blocks the request before the API can evaluate the normal OIDC token or CORS policy.

## Decision

The deployment now supplies `INPAINTER_WEB_SYNC_ORIGIN`, superseding the derived hostname below.
Set it to the previous exact origin before upgrading, then change it only after verifying the selected
private endpoint. Config and CSP share one value. Roll back by restoring that value and redeploying web.

Use a versioned Swarm config to supply the released image's existing `/etc/il/headers.conf.template` input. Swarm renders the one exact HTTPS origin `https://inpainter-data.${LOCAL_DOMAIN}` via `IL_SYNC_ORIGIN`. The image entrypoint still substitutes the existing ComfyUI, Image Review, flag-service and OIDC origins. Keep the origin in sync with the Web build's configured Data API. Add it only to `connect-src`. Retain the existing Web image and the API's auth and CORS policies.

## Alternatives

Adding a variable alone leaves the packaged template unchanged, because the 0.12.1 entrypoint only substitutes the four existing origins. Replacing the entire response policy at Traefik would move it away from the application headers. A new image could make this setting first-class in the image contract, but that is a separate release.

## Verification and rollback

Render the stack with the existing Web image pin and domain. Confirm a single CSP on Web responses, with the original directives and only the exact Data origin added to `connect-src`. Check that browsers outside the authorized audience remain subject to the per-user flag and that the API requires the established OIDC token and configured CORS origin. When changing template bytes, follow the stack config versioning convention.

To roll back the Web policy, restore the previous stack source and redeploy the same image digest. Removing the config mount restores the packaged policy. The Data API's deployment and client flag have separate rollback procedures.
