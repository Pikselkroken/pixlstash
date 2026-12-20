"""What ``Vault.search_models_state`` answers.

Apart from the vault, because ``routes._helpers`` needs the names too and the
vault imports it through its tasks.
"""

SEARCH_MODELS_READY = "ready"
SEARCH_MODELS_LOADING = "loading"
SEARCH_MODELS_FAILED = "failed"
