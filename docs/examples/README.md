# Examples — one job, start to finish

For when the router is already running and you want one concrete thing working: a voice on your
assistant, a local model behind a tunnel, or a client talking to it. These pages are the short path,
not the reference.

Reference documentation: [`../api.md`](../api.md) for the client surface,
[`../admin-api.md`](../admin-api.md) for configuration, [`../tunnel-agent.md`](../tunnel-agent.md)
for connecting your own machine, and [`../deployment.md`](../deployment.md) for running the router.
Examples link there instead of repeating them.

## What belongs here

An example earns its place by having been run:

- **One job, one end state.** Start with something installed and finish with something observable — a
  reply, an audio file, a green badge. "Configure X" with no result is reference material.
- **Commands that were actually typed.** Every command block ran on a named setup. Quoted numbers are
  dated measurements, not estimates.
- **The failure you will hit.** Name the symptom in the software's own words, its cause, and the fix.
- **Its limits.** State what the setup does not give you alongside what it does.

Keep each page to about one screen per step. Use consistent placeholders: `router.example.com` for the
router, `OWNER` for the account publishing images, and `<host>` for your engine's machine.

## The examples

- [Serve Kokoro text-to-speech through the router and use it in Home Assistant](kokoro-text-to-speech.md)
  — a self-hosted voice engine registered as a router server and used as the voice of an Assist
  pipeline. Written from a working setup on 2026-11-29, including the setting that otherwise fails
  with `405 Method Not Allowed`.
