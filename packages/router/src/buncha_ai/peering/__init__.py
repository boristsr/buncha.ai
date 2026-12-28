"""Peering: this router's identity, the handshake that proves another's, and their catalog (#1177).

Stage 1 is identity and the peer registry only. A peer is a *relationship* with another router, and
nothing in this package routes a request: the pseudo-server a peer's catalog lands in behaves like any
other direct-mode server, and the scheduling honesty a remote router deserves (its capacity, stacked
timeouts, attribution) is #1179's stage 2. NAT traversal is #1178's, so every peer here is reachable at
a plain HTTPS URL.
"""
