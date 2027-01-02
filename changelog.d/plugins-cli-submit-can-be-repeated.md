- Fixed: `pixlstash-cli plugins submit` can be run again after its push to
  GitHub failed. It used to stop with "nothing to commit", although the pull
  request had never been opened.
- Fixed: `pixlstash-cli plugins submit` commits only the plugin's own files.
  Anything else you had already staged in that checkout was committed with it.
- Fixed: `pixlstash-cli plugins create --dir` accepts a folder relative to where
  you are, and `plugins submit` works from inside the checkout, as the printed
  steps say.
