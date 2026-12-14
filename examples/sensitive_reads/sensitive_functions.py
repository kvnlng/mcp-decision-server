"""The example environment's code: one query, over the built-in graph, that needs no check."""


def offices(graph):
    """Meridian's offices: each one's id, city, state and headcount."""
    return [{"id": node["id"], "city": node["city"], "state": node["state"], "headcount": node["headcount"]}
            for node in graph.nodes("office")]
