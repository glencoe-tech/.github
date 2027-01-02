PRAGMA defer_foreign_keys = on;

CREATE TABLE posts (
  id INTEGER PRIMARY KEY,
  author_id INTEGER NOT NULL REFERENCES users (id),
  title TEXT NOT NULL,
  body TEXT NOT NULL
);

/* Posts are never deleted; a trigger body holds semicolons of its own. */
CREATE TRIGGER posts_no_delete BEFORE DELETE ON posts
BEGIN
  SELECT RAISE(ABORT, 'posts are kept; hide one instead');
END;

ALTER TABLE users ADD COLUMN display_name TEXT;
ALTER TABLE posts RENAME COLUMN body TO content;

CREATE VIRTUAL TABLE posts_search USING fts5 (title, content, content = 'posts', content_rowid = 'id');

INSERT INTO users (email, display_name) VALUES ('admin@example.com', 'Admin');
