- Fixed: a full restore refused before it replaced the library, for example
  because a request did not finish in time, no longer leaves background work
  such as daily snapshots and missing-file checks stopped until a restart.
