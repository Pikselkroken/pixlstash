- Fixed: the face clusters view, the Likeness filter and the training-set build
  could take minutes and gigabytes of memory for a person with tens of
  thousands of faces, long enough for the page to give up. Past 5,000 faces a
  sample of 5,000 is clustered and every other face joins the cluster it is
  most like.
