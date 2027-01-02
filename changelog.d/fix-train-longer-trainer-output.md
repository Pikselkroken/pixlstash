- Fixed: Train Longer emptied the run's trainer_output.log, which holds the
  only copy of what the earlier training printed outside its log.txt, such as
  why it failed. Each launch now adds to the file.
