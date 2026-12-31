CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE TABLE IF NOT EXISTS users (
  id uuid PRIMARY KEY,               -- the Cognito sub
  email text NOT NULL UNIQUE,
  name text NOT NULL,
  confirmed boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  last_login timestamptz
);
CREATE TABLE IF NOT EXISTS albums (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id uuid NOT NULL REFERENCES users(id),
  title text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS album_members (
  album_id uuid NOT NULL REFERENCES albums(id),
  user_id uuid NOT NULL REFERENCES users(id),
  role text NOT NULL,
  added_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (album_id, user_id)
);
CREATE INDEX IF NOT EXISTS album_members_user ON album_members(user_id);
CREATE TABLE IF NOT EXISTS photos (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  owner_id uuid NOT NULL REFERENCES users(id),
  s3_key text NOT NULL UNIQUE,
  sha256 text NOT NULL,
  size bigint NOT NULL,
  filename text NOT NULL DEFAULT '',
  content_type text NOT NULL DEFAULT 'image/jpeg',
  taken_at timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS photos_owner ON photos(owner_id, created_at DESC);
CREATE INDEX IF NOT EXISTS photos_owner_sha ON photos(owner_id, sha256);
CREATE TABLE IF NOT EXISTS album_photos (
  album_id uuid NOT NULL REFERENCES albums(id),
  photo_id uuid NOT NULL REFERENCES photos(id),
  added_by uuid NOT NULL REFERENCES users(id),
  added_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (album_id, photo_id)
);
CREATE INDEX IF NOT EXISTS album_photos_photo ON album_photos(photo_id);
CREATE TABLE IF NOT EXISTS uploads (
  id uuid PRIMARY KEY,
  owner_id uuid NOT NULL REFERENCES users(id),
  s3_key text NOT NULL,
  size bigint NOT NULL,
  sha256 text NOT NULL,
  filename text NOT NULL DEFAULT '',
  content_type text NOT NULL,
  taken_at timestamptz,
  part_size int NOT NULL,
  photo_id uuid REFERENCES photos(id),
  created_at timestamptz NOT NULL DEFAULT now(),
  completed_at timestamptz
);
CREATE TABLE IF NOT EXISTS upload_parts (
  upload_id uuid NOT NULL REFERENCES uploads(id),
  part_number int NOT NULL,
  etag text NOT NULL,
  size int NOT NULL,
  PRIMARY KEY (upload_id, part_number)
);
CREATE TABLE IF NOT EXISTS comments (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  photo_id uuid NOT NULL REFERENCES photos(id),
  album_id uuid NOT NULL REFERENCES albums(id),
  author_id uuid NOT NULL REFERENCES users(id),
  body text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS comments_photo ON comments(photo_id, created_at);
CREATE TABLE IF NOT EXISTS invites (
  token text PRIMARY KEY,
  album_id uuid NOT NULL REFERENCES albums(id),
  inviter_id uuid NOT NULL REFERENCES users(id),
  email text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  accepted_by uuid REFERENCES users(id),
  accepted_at timestamptz
);
-- the notifier and the digest write here so a retried message never mails anyone twice
CREATE TABLE IF NOT EXISTS notifications_sent (
  comment_id uuid NOT NULL,
  user_id uuid NOT NULL,
  sent_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (comment_id, user_id)
);
CREATE TABLE IF NOT EXISTS digests_sent (
  period text NOT NULL,
  user_id uuid NOT NULL,
  photos int NOT NULL,
  sent_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (period, user_id)
);
