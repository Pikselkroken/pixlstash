- Fixed: face recognition kept three models in memory that it never uses (face
  landmarks, gender and age; about 150 MB with the default model pack). Only
  the face finder and the face matcher stay in memory now.
