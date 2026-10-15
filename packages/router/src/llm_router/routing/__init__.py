"""Routing engine (§6): priority queue, dispatcher, scoring, pins, virtual models,
sticky routing, in-memory metrics. All hot-path state is in-memory; DB persistence
happens via background writers so a request never blocks on a synchronous write."""
