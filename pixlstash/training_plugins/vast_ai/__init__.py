"""ai-toolkit on a rented Vast.ai GPU (#4581), shipped and always registered.

- :mod:`.plugin`: :class:`VastAiToolkitPlugin`, the trainer a run started on
  Vast.ai names. It is the ai-toolkit plugin with one difference: what it
  launches here is :mod:`.runner`, not ai-toolkit.
- :mod:`.runner`: rents the machine, drives Ostris's ai-toolkit UI on it
  through an SSH tunnel, and keeps the run's local files as a local run's
  would be, so everything above the plugin reads a rented run like any other.
"""

from pixlstash.training_plugins.vast_ai.plugin import VastAiToolkitPlugin

__all__ = ["VastAiToolkitPlugin"]
