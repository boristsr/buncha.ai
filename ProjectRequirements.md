# LLM Router

The goal of this project is to create a router that sits in front of multipl LLM inference endpoints, providing a single API endpoint for clients. This is largely a specialised reverse proxy, and not itself a cluster or inference engine.

The initial version will only support an OpenAI compatible API endpoint, and it will use upstream engines that also provide OpenAI compatible endpoints. No translation is reuqired at this stage for other API standards like anthropic etc, but these may be future goals.

It needs to support images, tool calling, and other such features. The feature set support  in the API should be similar to those provided by strata, omlx, and LM studio.

## Routing features

The router should provide load balancing and priorities. High priority requests and client keys should be directed to faster nodes, and get priority over lower priority keys and requests.

the queue is of active client connections that are not yet assigned to an inference engine that is actively answering the request. so the queue is inflight connections. it is not persistent.

Requests may contain a priority, but the client key will always be associated with a priority. These priorities will be low, medium and high. When a task doesn't specify a priority it will be medium/normal. These priorities should be managed appropriately when maintaining a queue of requests. High priorty and normal priority tasks from high priority clients should always get priority over low priority clients. High priority tasks should get priority over lower priority tasks. Low priority tasks from high priority clients should get lower priority than high priority requests from low priority clients.

Ownership will play a part in this priority service. When I build a server and join it to the “cluster” it will be owned by me. As a priority any task I request will take priority on my own servers but when I am not running a process it will be available back in the que to handle any other tasks in priority order.

The priority system is only for ordering a queue and routing of new requests. It should never terminate an active request when higher priority task comes in as this will cause issues with applications and agents downstream.

The model discovery API requests should list all models available from all endpoints available to that user/key.

The router should handle upstream models/endpoints becoming available and unavailable regularly over time as the engines will often be self-hosted on desktop PCs which will be shutdown and rebooted etc.

Endpoints may be available only to the user that registered them, or they may be shared.

Endpoints and models on those endpoints should be monitored for performance and then the router should use this information to inform the routing and load balancing decisions.

The server should be able to provide SSL termination, as well as the various keep-alive strategies for long running prompts. For more information see the strata docs for keep-alive.

## Server connections

Servers will often be privately hosted on home networks, so there should be an easy way for users to connect their servers to the router. Whether this be some kind of tunnel like CloudFlare, tailscale or wireguard, or what have you. The user should be able to get instructions for connecting their server to the router from the administration pages.

## Administration features

There should be a web admin interface where stats/analytics should be viewable on key usage, number of requests over time etc. The analytics should be reasonably detailed such as which keys (by name, not secret), user, up address etc. No secrets should be logged, this includes not logging message contents.

From the admin interface i should be able to register users, and define whether they are administrators or not.

All users (even non-administrator users) should be able to log into the admin panel and register client keys.

Users should also be able to register servers and the API key for that server. Users should be able to decide whether a registered server is available for use by other users (all users or specific users), or only themselves and their keys.

Servers should be able to have some settings, such as maximum concurrent requests and so on provided. The user should also be able to say whether it's a fast or slow node. While online monitoring should make it's own assessment of this, the users initial setting may help with initial routing.

When generating a client key, users should be able to choose whether requests using that key can be routed to other peoples endpoints, allowing more privacy for sensitive tasks.

Users should be able to change their password once logged in.

The configuration should be achievable by an AI agent, so configuration should be available editing plain text files like json or yaml, or some such method, as well as a reasonably powerful API the agents can hit.

## Tech stack

The project should use:
- Python
- UV (for python project dependencies etc)
- FastAPI
- sqlite database
- sqlmodel & pydantic

## Future requirements

Because this is trying to make maximum use of limited hardware, some hardware is fast but has limited ability to handle long context prompts. I would like to add the ability to "pair" models, where 2 instances of a similar model can be merged and a shorter context prompt can be routed to a faster smaller node, but larger prompts can be routed to a larger but perhaps slower node.

In the future i would like to add smart routing capabilities, where a lightning quick assessment can be made about a requests complexity, that can then help inform which engine & model a request is routed to. This will allow efficient usage of the inference engines by applications where the smallest model that has the capability to answer a request is used, keeping the bigger, slower, more exprensive, more capable models free for the tasks that require those capabilities. This may use some kind of JEV style decision model, or perhaps there's a better approach to this.

## Deployment

This router may be self hosted by people by directly running the python backend, but the recommended approach will be a docker compose. 

The main deployment will be deployed via coolify.

## References

- LMStudio API https://lmstudio.ai/docs/developer

- oMLX http://omlx.ai/

- strata https://github.com/Niko1221/Strata

