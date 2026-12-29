# Image Review owner publication runtime

## Context

The signed-in Inpainter user needs to publish to the owner-specific Image Review API. The service distinguishes this human action from its existing agent publisher endpoints. The Inpainter web origin also needs browser CORS on the existing private API route.

## Decision

Wire the service's owner-publication switch (false by default), the existing human realm issuer, and an operator-configured JSON list of exact approved OIDC client IDs in the stack. An empty client list is the default; the application validates a nonempty list when enabled. Retain the service's fixed `image-review-inpainter-owner` role. Provision and verify the dedicated human entitlement through the canonical Trust Agent and Keycloak path before enabling the switch. The separate app flag is scoped to the approved human and enabled only after production verification. Neither flag substitutes for the entitlement.

Extend the existing CORS allowlist to the exact Inpainter web host already defined by its stack, retaining the existing review web host. Keep the router, VPN-only access, methods and permitted headers unchanged.

## Alternatives and consequences

A generic publisher grant widens access to agent-only work. A wildcard origin loses the explicit browser boundary. A human-subject list in Compose duplicates the identity authorization store. Keep the dedicated role and exact existing origins instead. The owner route may remain dark while the service is otherwise healthy.

## Verification and rollback

First verify the exact client and role through the existing identity operator. Confirm the approved human can publish and read the resulting record and that anonymous, unrelated principals and unapproved clients are denied. Real OPTIONS requests must echo each approved web origin and omit that header for an unrelated origin. Verify an existing generic publisher path remains functional. Activate the per-user app flag only after the production client path passes. Roll back by removing the per-user flag and setting `IMAGE_REVIEW_OWNER_PUBLICATION_ENABLED=false`; keep the current service image with owner-visibility enforcement. Do not roll back to an image that predates owner-only access filtering after any owner publication exists.
