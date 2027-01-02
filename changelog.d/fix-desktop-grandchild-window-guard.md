- Fixed: in the desktop app, a window opened from a pop-up window was not held
  to the app's navigation rules, so it could load any website with the app's
  bridge still attached. Every window the app opens is now guarded.
