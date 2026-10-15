# LLM Router

The goal of this project is to create a router that sits in front of multiple LLM inference endpoints, providing a single API endpoint for clients. This is largely a specialised reverse proxy, and not itself a cluster or inference engine.

The initial version will only support an OpenAI compatible API endpoint, and it will use upstream engines that also provide OpenAI compatible endpoints. No translation is required at this stage for other API standards like Anthropic etc, but these may be future goals.

It needs to support images, tool calling, structured output, and other such features. The feature set support in the API should be similar to those provided by Strata, omlx, and LM Studio, covering the OpenAI-compatible endpoints those engines expose: chat completions, model listing, embeddings, legacy text completions, and the OpenAI Responses API. Because the Responses API is stateful, a follow-up request that references a previous response must be routed back to the same upstream server that produced it.

## Routing Features

The router should provide load balancing and priorities. High priority requests and client keys should be directed to faster nodes, and get priority over lower priority keys and requests.

The queue consists of active client connections that are not yet assigned to an inference engine — i.e., inflight connections. It is not persistent.

Requests may contain a priority, but the client key will always be associated with a priority. These priorities will be low, medium, and high. When a task doesn't specify a priority it will be medium/normal. These priorities should be managed appropriately when maintaining a queue of requests:

- High priority and normal priority tasks from high priority clients should always get priority over low priority clients.
- High priority tasks should get priority over lower priority tasks.
- Low priority tasks from high priority clients should get lower priority than high priority requests from low priority clients.

Ownership plays a part in this priority service. When a user builds a server and joins it to the cluster, it will be owned by them. As a priority, any task they request will take priority on their own servers. When they are not running a process, that capacity returns to the shared pool to handle any other tasks in priority order.

The priority system is only for ordering a queue and routing of new requests. It should never terminate an active request when a higher priority task comes in, as this will cause issues with applications and agents downstream. The ordering is strict: a queued request is dispatched purely by its priority rank, so under sustained load a low-priority request may wait until the queue's timeout rather than being served out of order. Mechanisms to stop low-priority requests from starving indefinitely (for example gradually raising the rank of long-waiting requests) are a future consideration rather than part of the initial version.

The model discovery API should list all models available from all endpoints available to that user/key. Only models from endpoints the user's key is authorized to access should be visible.

The router should handle upstream models/endpoints becoming available and unavailable regularly over time, as the engines will often be self-hosted on desktop PCs which will be shut down and rebooted. This applies to individual models as well as whole endpoints: many engines unload a model once it has been idle and report it as unavailable until it is reloaded, which can add a long delay before the first token of a request. The router should prefer routing to a model that is already loaded when an equivalent loaded option exists, and should clearly signal when a model is still loading rather than silently sending a request to a cold engine.

Endpoints may be available only to the user that registered them, or they may be shared (with all users or specific users).

Endpoints and models on those endpoints should be monitored for performance — latency, error rate, token throughput, concurrency, and availability — and the router should use this information to inform routing and load balancing decisions.

Connection pinning should be supported for prompt caching optimization. When a request from a client using a certain key has recently been routed to a server for a specific model, subsequent requests from that same key for the same model should be routed back to that same server (within a reasonable time window). This maximizes the use of KV cache / prompt caching on the inference server. If the pinned server is unavailable, the request falls back to the normal routing logic.

The server should work both behind an existing TLS-terminating reverse proxy (for example one provided by the deployment platform) and, optionally, provide its own SSL termination with Let's Encrypt auto-provisioning when deployed standalone. It should also provide various keep-alive strategies for long running prompts. See the Strata docs for keep-alive details.

the server should also provide some "virtual" models. "any" should point to next available model, "best" should point to the best available model, and "fastest" should point to the cheapest fastest model available. "Best" is defined by an admin-curated quality ranking of the models in the pool, while "fastest" is defined by measured throughput and latency. Optionally, an administrator can assign a cost to a model, which the router uses as a tie-breaker between otherwise-equal candidates. the administration page should allow these virtual profiles to be tweaked to add or remove models from the pool, and change order of the models.

## Server Connections

Inference servers may be hosted in two ways:

- **Publicly reachable** servers (for example on a VPS) that the router can contact directly.
- **Privately hosted** servers on home networks behind NAT and firewalls.

The router must support both. For privately hosted servers, it must provide a way to connect without any port forwarding, manual tunnel configuration, or third-party tunneling services. The solution should enable a server owner to register their server with a single copy-pasted Docker command generated by the admin panel. The connection is established via an outbound-only connection initiated by the server — no public IP or open ports are required on the inference server.

Such private connections must not expose the engine: the inference server's LLM endpoint is never publicly accessible, and traffic flows only through the encrypted connection between the inference server and the router.

See `TechnicalPlan.md` for the detailed architecture.

## Administration Features

There should be a web admin interface (server-side rendered) where stats and analytics are viewable: key usage, number of requests over time, which keys (by name, not secret), which user, which upstream address, etc. No secrets should be logged, including no message contents and no raw tunnel tokens.

From the admin interface:
- Register users and define whether they are administrators or not.
- New accounts are created by an administrator, or through a gated self-signup that requires a valid invite code or administrator approval; the router is not an open public registration service.
- All users (even non-administrators) can log into the admin panel and register client keys.
- Users can register servers and generate connection commands. Users can decide whether a registered server is available for use by other users (all users, specific users, or only themselves).
- Servers can have settings such as maximum concurrent requests, and whether it's a fast or slow node. Online monitoring also assesses this independently.
- When generating a client key, users can choose whether requests using that key can be routed to other people's endpoints (privacy mode for sensitive tasks).
- Users can change their password once logged in.
- Configuration should be achievable by an AI agent — configuration available via plain text files (JSON/YAML) as well as a reasonably powerful API.

## Tech Stack

The project should use:
- Python
- UV (for Python project dependencies)
- FastAPI
- SQLite database (WAL mode for concurrent reads)
- SQLModel & Pydantic
- Jinja2 (server-side templates for the admin UI)

## Future Requirements

Because this is trying to make maximum use of limited hardware, some hardware is fast but has limited ability to handle long context prompts. The ability to "pair" models should be designed for from the start (even if not implemented immediately): two instances of a similar model can be merged, where shorter context prompts are routed to a faster smaller node, but larger prompts are routed to a larger but perhaps slower node.

In the future, smart routing capabilities should be added: a quick assessment of a request's complexity that informs which engine and model a request is routed to. This allows efficient usage of inference engines by routing to the smallest model that can handle the task, keeping bigger, slower, more capable models free for tasks that require them. This may use some kind of JEV style decision model, or perhaps there's a better approach to this.

The router architecture should be designed with abstraction layers for routing decisions so these future features can be added with minimal rework.

## Deployment

This router may be self-hosted by people by directly running the Python backend, but the recommended approach will be Docker Compose.

The main deployment will be deployed via Coolify.

For the initial version the router runs as a single process, which is sufficient for the expected scale of a shared pool of self-hosted engines (tens of concurrent streaming requests). This should be a deliberate choice rather than an accident of the design, so that scaling to multiple processes later does not require reworking the routing logic.

For privately hosted inference servers, the connecting component runs as a single Docker container on each server.

## References

- LMStudio API: https://lmstudio.ai/docs/developer
- oMLX: http://omlx.ai/
- Strata: https://github.com/Niko1221/Strata
