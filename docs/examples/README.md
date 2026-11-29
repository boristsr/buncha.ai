# Examples — one job, start to finish

Who this is for: you have a router running and you want one concrete thing to work — a voice on your
assistant, a local model behind a tunnel, a client that talks to it. These pages are the short path, not
the reference.

The reference material lives one level up: [`../api.md`](../api.md) for the client surface,
[`../admin-api.md`](../admin-api.md) for configuring the router, [`../tunnel-agent.md`](../tunnel-agent.md)
for connecting a machine you own, [`../deployment.md`](../deployment.md) for running the router itself.
An example page links to those instead of repeating them.

---

## What belongs here

A page in this directory is a **worked example**, and it earns its place by having been run:

- **One job, one end state.** It starts with something installed and ends with something you can observe
  working — a reply, an audio file, a green badge. "Configure X" with no observable result is reference
  material, not an example.
- **Commands that were typed.** Every command block is one that ran, on a named shape of setup. Numbers
  quoted are measurements with a date, not estimates.
- **The failure you will actually hit.** Each page names the symptom in the words the software produced,
  what caused it, and the fix. Most of the value of an example is in that section.
- **Its limits stated.** What the setup does *not* give you, written in the same page as what it does.

Keep each page under about one screen of scrolling per step, and keep the placeholders consistent:
`router.example.com` for the router, `OWNER` for the account that publishes images, `<host>` for your
engine's machine.

## The examples

- [Serve Kokoro text-to-speech through the router, and use it in Home Assistant](kokoro-text-to-speech.md) —
  a self-hosted voice engine registered as a router server, then used as the speaking voice of an Assist
  pipeline. Written from a working setup on 2026-11-29, including the one setting that makes the whole
  thing fail with `405 Method Not Allowed`.
