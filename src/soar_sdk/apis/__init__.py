"""Public API clients and the runtime protocol marker."""

# Advertises the ES runtime transport protocol to the ingestion bundle. The bundle
# reads it from sys.modules before returning a gateway context, so it must remain
# a plain int in a module that imports nothing (httpx2 stays a lazy import).
ES_RUNTIME_TRANSPORT_PROTOCOL: int = 1
