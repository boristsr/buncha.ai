# LLM Router

The goal of this project is to create a router that sits in front of multipl LLM inference endpoints, providing a single API endpoint for clients.

The initial version will only support an OpenAI compatible API endpoint, and it will use upstream engines that also provide OpenAI compatible endpoints. No translation is reuqired at this stage for other API standards like anthropic etc, but these may be future goals.

It needs to support images, tool calling, and other such features. The feature set support  in the API should be similar to those provided by strata, omlx, and LM studio.

## Routing features

The router should provide load balancing and priorities. High priority requests and client keys should be directed to faster nodes, and get priority over lower priority keys and requests.

Requests may contain a priority, but the client key will always be associated with a priority. These priorities will be low, medium and high. When a task doesn't specify a priority it will be medium/normal. These priorities should be managed appropriately when maintaining a queue of requests. High priorty and normal priority tasks from high priority clients should always get priority over low priority clients. High priority tasks should get priority over lower priority tasks. Low priority tasks from high priority clients should get lower priority than high priority requests from low priority clients.

The model discovery API requests should list all models available from all endpoints available to that user/key.

The router should handle upstream models/endpoints becoming available and unavailable regularly over time as the engines will often be self-hosted on desktop PCs which will be shutdown and rebooted etc.

Endpoints may be available only to the user that registered them, or they may be shared.

## Administration features

There should be a web admin interface where stats/analytics should be viewable on key usage, number of requests over time etc.

From the admin interface i should be able to register users.

All users (even non-administrator users) should be able to log into the admin panel and register client keys. They should also be able to register servers and the api key for that server. Users should be able to decide whether a registered server is available for use by other users, or only themselves and their keys.

## Tech stack

The project should use:
- Python
- UV (for python project dependencies etc)
- FastAPI
- sqlite database
- sqlmodel & pydantic
- 

## Deployment

This router may be self hosted by people by directly running the python backend, but the recommended approach will be a docker compose. 

The main deployment will be deployed via coolify.

## References

LMStudio API https://lmstudio.ai/docs/developer
oMLX http://omlx.ai/
strata https://github.com/Niko1221/Strata
