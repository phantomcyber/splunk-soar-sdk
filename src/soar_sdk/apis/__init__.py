"""SOAR and ES platform APIs used by connectors."""

ES_RUNTIME_TRANSPORT_PROTOCOL = 1
"""Version of the ``es_poll_api.get_es_transport()`` contract this SDK implements.

Ingestion runtimes may read ``soar_sdk.apis.ES_RUNTIME_TRANSPORT_PROTOCOL`` to know
that direct ES finding requests will be sent through the transport returned by
``get_es_transport()``. The integer increases only on incompatible changes.
"""
